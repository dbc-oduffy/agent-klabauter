"""Unit tests for HEADLESS_EM_NOTE one-shot injection in unimatrix-agy-hook-pretool.py."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from coordinator_core.session import skill_engine_role

ENGINE_ROOT = Path(skill_engine_role.__file__).resolve().parents[2]
BIN_DIR = Path(__file__).resolve().parents[1]


def _load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, BIN_DIR / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pretool = _load_module("unimatrix_agy_hook_pretool", "unimatrix-agy-hook-pretool.py")
sessionstart = _load_module("unimatrix_agy_hook_sessionstart", "unimatrix-agy-hook-sessionstart.py")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER", raising=False)
    monkeypatch.delenv("COORDINATOR_AGENT_ROLE", raising=False)
    monkeypatch.delenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", raising=False)
    monkeypatch.delenv("COORDINATOR_PARENT_SESSION_ID", raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setenv("UNIMATRIX_AGY_CONVERSATIONS_DIR", str(tmp_path))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "brain"))


def _store(root, conv, proof=b"root"):
    with sqlite3.connect(root / f"{conv}.db") as db:
        db.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
        db.execute("INSERT INTO gen_metadata VALUES (?, ?)", (0, proof))


def test_headless_em_note_contains_required_directives():
    for token in ("engine_ask.submit", "em-submit.json", "ask_source", "fire_wait"):
        assert token in pretool.HEADLESS_EM_NOTE
    assert "Before reading code" in pretool.HEADLESS_EM_NOTE
    assert "opt-in" not in pretool.HEADLESS_EM_NOTE and "do it yourself" not in pretool.HEADLESS_EM_NOTE
    assert "<prompt verbatim>" in pretool.HEADLESS_EM_NOTE
    assert "git show --stat" not in pretool.HEADLESS_EM_NOTE
    assert len(pretool.HEADLESS_EM_NOTE.encode("utf-8")) <= 300
    assert sessionstart.HEADLESS_EM_NOTE == pretool.HEADLESS_EM_NOTE


def test_one_shot_injection_and_silence_on_second(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", "tok-123")
    _store(tmp_path, "conv-1")

    payload = {"conversationId": "conv-1"}
    first = pretool.pre_invocation_reply(payload)
    assert first == {"injectSteps": [{"systemMessage": {"systemMessage": pretool.HEADLESS_EM_NOTE}}]}
    assert (pretool.advisory_dir() / "conv-1.headless-em-noted").exists()

    second = pretool.pre_invocation_reply(payload)
    assert second == {}


@pytest.mark.parametrize("token", [None, "", "   "])
def test_silence_when_token_unset_or_blank(monkeypatch, tmp_path, token):
    if token is None:
        monkeypatch.delenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", raising=False)
    else:
        monkeypatch.setenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", token)
    _store(tmp_path, "conv-blank")

    reply = pretool.pre_invocation_reply({"conversationId": "conv-blank"})
    assert reply == {}
    assert not (pretool.advisory_dir() / "conv-blank.headless-em-noted").exists()


def test_child_refusal_when_proven_child(monkeypatch):
    monkeypatch.setenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", "tok-123")
    monkeypatch.setattr(pretool, "_proven_child", lambda conv: True)

    reply = pretool.pre_invocation_reply({"conversationId": "conv-child"})
    assert reply == {}
    assert not (pretool.advisory_dir() / "conv-child.headless-em-noted").exists()


def test_ordering_ahead_of_queued_and_stashed(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", "tok-123")
    _store(tmp_path, "conv-order")
    monkeypatch.setattr(pretool, "spool_steps", lambda conv: [{"systemMessage": {"systemMessage": "queued-msg"}}])

    adv_folder = pretool.advisory_dir() / "conv-order"
    adv_folder.mkdir(parents=True, exist_ok=True)
    (adv_folder / "01.txt").write_text("stashed-msg", encoding="utf-8")

    reply = pretool.pre_invocation_reply({"conversationId": "conv-order"})
    assert reply == {
        "injectSteps": [
            {"systemMessage": {"systemMessage": pretool.HEADLESS_EM_NOTE}},
            {"systemMessage": {"systemMessage": "queued-msg"}},
            {"systemMessage": {"systemMessage": "stashed-msg"}},
        ]
    }


@pytest.fixture
def scripts(tmp_path):
    root = BIN_DIR.parents[1]
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR") if key in os.environ}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path),
               COORDINATOR_SETTINGS_HOME=str(tmp_path),
               UNIMATRIX_AGY_CONVERSATIONS_DIR=str(tmp_path),
               AGY_BRAIN_DIR=str(tmp_path / "brain"),
               ANTIGRAVITY_APP_DATA_DIR=str(tmp_path / "app"),
               COORDINATOR_ENGINE_ROOT=str(root), CLAUDE_PLUGIN_ROOT=str(tmp_path / "plugin"),
               PYTHONDONTWRITEBYTECODE="1", COORDINATOR_ALLOW_HEADLESS_EM_TOKEN="synthetic")
    (tmp_path / ".git").mkdir()
    (tmp_path / "plugin" / "snippets").mkdir(parents=True)
    (tmp_path / "CLAUDE.md").write_text("Synthetic repo doctrine", encoding="utf-8")

    def run(hook, conv="conv", extra=None, owner=None, **overrides):
        args = ["--event", "PreInvocation"] if hook == "pretool" else []
        payload = {"conversationId": conv, "cwd": str(tmp_path), **(extra or {})}
        child_env = {key: value for key, value in {**env, **overrides}.items() if value is not None}
        command = [sys.executable, str(BIN_DIR / f"unimatrix-agy-hook-{hook}.py"), *args]
        if owner is not None:
            command = [str(owner), "-c", "import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:]).returncode)", *command]
        result = subprocess.run(command,
                                input=json.dumps(payload), cwd=tmp_path, env=child_env,
                                capture_output=True, text=True, check=True, timeout=2,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return [step["systemMessage"]["systemMessage"] for step in json.loads(result.stdout).get("injectSteps", [])]

    return run


def _notes(texts):
    return sum(text.count(pretool.HEADLESS_EM_NOTE) for text in texts)


@pytest.mark.parametrize("first,second", [("sessionstart", "pretool"), ("pretool", "sessionstart")])
def test_script_fallback_and_once_per_conversation(scripts, tmp_path, first, second):
    assert _notes(scripts(first)) == 0  # no positive store yet
    _store(tmp_path, "conv")
    assert _notes(scripts(second, None)) == 0
    assert _notes(scripts(second)) == 1
    assert _notes(scripts(first)) == _notes(scripts(second)) == 0
    _store(tmp_path, "other")
    assert _notes(scripts(first, "other")) == 1  # either hook works alone
    assert _notes(scripts(second, "other")) == 0


def test_script_concurrent_claim(scripts, tmp_path):
    _store(tmp_path, "conv")
    with ThreadPoolExecutor(max_workers=2) as threads:
        results = list(threads.map(scripts, ["sessionstart", "pretool"] * 2))
    assert sum(map(_notes, results)) == 1


@pytest.mark.parametrize("overrides,extra", [
    ({"COORDINATOR_ALLOW_HEADLESS_EM_TOKEN": None}, {}),
    ({"COORDINATOR_ALLOW_HEADLESS_EM_TOKEN": ""}, {}),
    ({"COORDINATOR_ALLOW_HEADLESS_EM_TOKEN": "  "}, {}),
    ({"COORDINATOR_AGENT_WORKER": " YES "}, {}),
    ({"COORDINATOR_AGENT_ROLE": "reviewer"}, {}),
    ({"COORDINATOR_PARENT_SESSION_ID": "parent"}, {}),
    ({}, {"agentId": "child"}),
    ({}, {"agent_id": "child"}),
])
def test_script_exclusions_leave_eligibility(scripts, tmp_path, overrides, extra):
    _store(tmp_path, "conv")
    assert _notes(scripts("sessionstart", extra=extra, **overrides)) == 0
    assert _notes(scripts("pretool", extra=extra, **overrides)) == 0
    assert _notes(scripts("pretool")) == 1


def test_script_child_store_and_worker_pointer(scripts, tmp_path):
    _store(tmp_path, "conv", b"parent_cascade_id")
    assert _notes(scripts("pretool")) == _notes(scripts("sessionstart")) == 0
    texts = scripts("sessionstart", COORDINATOR_AGENT_WORKER="1")
    assert any("worker-mode.md" in text for text in texts)
    assert not any("Synthetic repo doctrine" in text for text in texts)


def test_script_sessionstart_uses_host_conversation_env(scripts, tmp_path):
    _store(tmp_path, "conv")
    assert _notes(scripts("pretool", None, ANTIGRAVITY_CONVERSATION_ID="conv")) == 0
    assert _notes(scripts("sessionstart", None, ANTIGRAVITY_CONVERSATION_ID="conv")) == 1
    assert _notes(scripts("pretool")) == 0


def test_script_engine_free_until_next_ordinary_prompt(scripts, tmp_path):
    _store(tmp_path, "conv")
    skill = tmp_path / "plugin" / "skills" / "free-skill" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: free-skill\nengine-role: 'none' # declaration\n---\n", encoding="utf-8")
    log = tmp_path / "brain" / "conv" / ".system_generated" / "logs" / "transcript_full.jsonl"
    log.parent.mkdir(parents=True)

    def prompt(text, **fields):
        with log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT",
                                     "content": f"<USER_REQUEST>{text}</USER_REQUEST>", **fields}) + "\n")

    prompt("/coordinator:free-skill now")
    assert _notes(scripts("sessionstart")) == _notes(scripts("pretool")) == 0
    prompt("[from peer] fix the parser")
    assert _notes(scripts("pretool")) == 0
    prompt("fix the parser", isSidechain=True)
    assert _notes(scripts("sessionstart")) == 0
    # A large assistant record can push the current PM request past the bounded tail.
    with log.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"type": "MODEL_OUTPUT", "content": "x" * (1 << 20)}) + "\n")
    assert _notes(scripts("pretool")) == 0
    prompt("fix the parser")
    assert _notes(scripts("pretool")) == 1
    assert _notes(scripts("sessionstart")) == 0


def test_script_engine_free_uses_host_default_paths(scripts, tmp_path):
    _store(tmp_path, "conv")
    plugin = tmp_path / ".claude" / "plugins" / "agent-coordinator" / "coordinator"
    (plugin / "snippets").mkdir(parents=True)
    skill = plugin / "skills" / "free-skill" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nengine-role: none\n---\n", encoding="utf-8")
    log = tmp_path / "app" / "brain" / "conv" / ".system_generated" / "logs" / "transcript_full.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT",
                               "content": "<USER_REQUEST>$free-skill</USER_REQUEST>"}) + "\n", encoding="utf-8")
    overrides = {"AGY_BRAIN_DIR": None, "CLAUDE_PLUGIN_ROOT": None}
    assert _notes(scripts("sessionstart", **overrides)) == 0
    assert _notes(scripts("pretool", **overrides)) == 0


def test_script_engine_skill_prompt_at_tail_boundary(scripts, tmp_path):
    _store(tmp_path, "conv")
    skill = tmp_path / "plugin" / "skills" / "engine-work" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: engine-work\n---\n", encoding="utf-8")
    log = tmp_path / "brain" / "conv" / ".system_generated" / "logs" / "transcript_full.jsonl"
    log.parent.mkdir(parents=True)
    prompt = json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT",
                         "content": "<USER_REQUEST>/engine-work fix the parser</USER_REQUEST>"}).encode() + b"\n"
    output = b'{"type":"MODEL_OUTPUT","content":""}\n'
    padding = b"x" * ((1 << 20) - len(prompt) - len(output))
    log.write_bytes(b'{}\n' + prompt + output.replace(b'""', b'"' + padding + b'"'))
    assert _notes(scripts("sessionstart")) == 1
    assert _notes(scripts("pretool")) == 0


def test_script_note_order_with_doctrine_and_spool(scripts, tmp_path):
    _store(tmp_path, "conv")
    assert scripts("sessionstart") == [pretool.HEADLESS_EM_NOTE,
                                       f"[Project standing conventions: {tmp_path / 'CLAUDE.md'}]\nSynthetic repo doctrine"]
    _store(tmp_path, "queued")
    legs = pretool.state_dir()
    legs.mkdir(parents=True, exist_ok=True)
    (legs / "queued.json").write_text(json.dumps({"mode": "pending", "conversation": "queued"}))
    (legs / "queued.queue.jsonl").write_text(json.dumps({"text": "queued-msg"}) + "\n")
    advisories = pretool.advisory_dir() / "queued"
    advisories.mkdir(parents=True)
    (advisories / "01.txt").write_text("stashed-msg")
    assert scripts("pretool", "queued") == [pretool.HEADLESS_EM_NOTE, "queued-msg", "stashed-msg"]
    assert scripts("pretool", "queued") == []


@pytest.mark.skipif(sys.platform != "linux", reason="Synthetic Agy ancestor uses Linux process names")
def test_script_registration_stays_ahead_of_note(scripts, tmp_path):
    _store(tmp_path, "conv")
    owner = tmp_path / "agy"
    shutil.copy2(sys.executable, owner)
    # external-constraint: a copied interpreter finds its library only by name where Python is not in its built-in prefix.
    texts = scripts("sessionstart", owner=owner, PYTHONHOME=sys.base_prefix)
    assert texts[0] == f"{sessionstart.NOTE}\n{pretool.HEADLESS_EM_NOTE}"
    assert "Synthetic repo doctrine" in texts[1]
    assert json.loads((pretool.state_dir() / "conv.json").read_text())["mode"] == "pending"
    assert _notes(scripts("pretool")) == 0


def _agy_prompt(monkeypatch, tmp_path, conv: str, *prompts: str) -> dict:
    """An Agy conversation file holding `prompts`, a repo folder and a plugin with one engine-free skill."""
    if not (tmp_path / f"{conv}.db").exists():
        _store(tmp_path, conv)
    repo, brain, plugin = tmp_path / "repo", tmp_path / "brain", tmp_path / "plugin"
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    for name, head in (("tidy-up", "engine-role: none\n"), ("engine-work", "")):
        (plugin / "skills" / name).mkdir(parents=True, exist_ok=True)
        (plugin / "skills" / name / "SKILL.md").write_text(f"---\nname: {name}\n{head}---\n", encoding="utf-8")
    log = brain / conv / ".system_generated" / "logs" / "transcript_full.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("".join(json.dumps({
        "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": f"<USER_REQUEST>\n{p}\n</USER_REQUEST>",
    }) + "\n" for p in prompts), encoding="utf-8")
    monkeypatch.setenv("AGY_BRAIN_DIR", str(brain))
    monkeypatch.setattr(skill_engine_role, "resolve_plugin_root", lambda: str(plugin))
    return {"conversationId": conv, "workspacePaths": [str(repo)]}


def test_no_note_for_a_prompt_naming_an_engine_free_skill_until_an_ordinary_prompt(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", "tok-123")
    monkeypatch.setattr(pretool, "_proven_child", lambda conv: False)
    note = {"systemMessage": {"systemMessage": pretool.HEADLESS_EM_NOTE}}
    payload = _agy_prompt(monkeypatch, tmp_path, "conv-free", "/tidy-up the branches")
    assert note not in pretool.pre_invocation_reply(payload, str(ENGINE_ROOT)).get("injectSteps", [])
    payload = _agy_prompt(monkeypatch, tmp_path, "conv-free", "/tidy-up the branches", "now fix the parser")
    assert note in pretool.pre_invocation_reply(payload, str(ENGINE_ROOT)).get("injectSteps", [])


def test_a_prompt_naming_an_engine_skill_gets_the_note(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", "tok-123")
    monkeypatch.setattr(pretool, "_proven_child", lambda conv: False)
    payload = _agy_prompt(monkeypatch, tmp_path, "conv-engine", "/engine-work on the parser")
    steps = pretool.pre_invocation_reply(payload, str(ENGINE_ROOT))["injectSteps"]
    assert {"systemMessage": {"systemMessage": pretool.HEADLESS_EM_NOTE}} in steps
