"""The shared `engine-role: none` reader, on a fixture plugin root; no case may start a process."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.session import em_turn_count as etc
from coordinator_core.session import skill_engine_role as ser

_SID = "sess-1"


@pytest.fixture(autouse=True)
def _no_process(monkeypatch):
    def _refuse(*a, **k):
        raise AssertionError("process started")

    monkeypatch.setattr(subprocess, "Popen", _refuse)
    monkeypatch.setattr(os, "system", _refuse)


def _skill(plugin: Path, name: str, body: str) -> Path:
    path = plugin / "skills" / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


@pytest.fixture
def plugin(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "plugin"
    (root / "snippets").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    _skill(root, "tidy", "---\nname: tidy\nengine-role: none\n---\nbody\n")
    _skill(root, "ask", "---\nengine-role: engine-ask\n---\n")
    _skill(root, "backlog", "---\nengine-role: backlog-workflow\n---\n")
    _skill(root, "bare", "---\nname: bare\n---\n")
    _skill(root, "body-only", "---\nname: b\n---\nengine-role: none\n")
    _skill(root, "binary", "x").write_bytes(b"---\nengine-role: none\n---\n\xff\xfe")
    return root


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    return root


@pytest.mark.parametrize("name", ["tidy", "coordinator:tidy", "/coordinator:tidy", "/tidy"])
def test_declared_none_is_engine_free(plugin, name):
    assert ser.is_engine_free_skill(name)


@pytest.mark.parametrize("name", ["ask", "backlog", "bare", "body-only", "missing", "binary", "other:tidy", None])
def test_anything_else_is_not(plugin, name):
    assert not ser.is_engine_free_skill(name)


@pytest.mark.parametrize("name", ["../skills/tidy", "a/../tidy", "..", "tidy/", "a\\tidy"])
def test_path_shaped_name_reads_no_file(plugin, monkeypatch, name):
    monkeypatch.setattr(ser, "_declares_none", lambda p: pytest.fail(f"read {p}"))
    assert not ser.is_engine_free_skill(name)


def test_edited_skill_is_honoured_without_restart(plugin):
    path = _skill(plugin, "tidy", "---\nengine-role: none\n---\n")
    assert ser.is_engine_free_skill("tidy")
    path.write_text("---\nengine-role: engine-ask\n---\n", encoding="utf-8")
    assert not ser.is_engine_free_skill("tidy")


@pytest.mark.parametrize(
    "prompt",
    ["/tidy", "please run /tidy now", "use $tidy.", "then coordinator:tidy", "go (/coordinator:tidy), thanks"],
)
def test_invocation_is_found_anywhere(plugin, prompt):
    assert ser.prompt_invokes_engine_free_skill(prompt)


@pytest.mark.parametrize(
    "prompt",
    ["see skills/tidy/SKILL.md", "open /tidy/x", "edit /tidy.md", "the tidy skill", "~/tidy", "/ask then /missing"],
)
def test_non_invocation_is_not(plugin, prompt):
    assert not ser.prompt_invokes_engine_free_skill(prompt)


def _turn_state(repo: Path, text: str) -> None:
    path = etc.state_path(repo, _SID).with_name("em-turn-state.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    ("text", "expected"),
    [('{"engine_free": true}', True), ('{"engine_free": false}', False), ('{"engine_free": "true"}', False),
     ("{}", False), ("[1]", False), ("{not json", False)],
)
def test_turn_state_flag(plugin, repo, text, expected):
    _turn_state(repo, text)
    assert ser.engine_free_in_force(repo, _SID) is expected


def test_no_state_and_bad_sid_are_not_in_force(plugin, repo):
    assert not ser.engine_free_in_force(repo, _SID)
    assert not ser.engine_free_in_force(repo, "../x")


def _rec(role: str, content, **extra) -> str:
    return json.dumps({"message": {"role": role, "content": content}, **extra}, separators=(",", ":")) + "\n"


def _load(skill: str) -> str:
    return _rec("assistant", [{"type": "tool_use", "name": "Skill", "input": {"skill": skill}}])


def _append(path: Path, *lines: str) -> str:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("".join(lines))
    return str(path)


def test_skill_load_holds_until_the_next_pm_turn(plugin, repo, tmp_path):
    t = tmp_path / "t.jsonl"
    _turn_state(repo, '{"engine_free": false}')
    path = _append(t, _rec("user", "tidy up"), _load("coordinator:tidy"))
    assert ser.engine_free_in_force(repo, _SID, path)
    _append(t, _rec("user", [{"type": "tool_result", "content": "ok"}]), _rec("user", "<task-notification>x"))
    assert ser.engine_free_in_force(repo, _SID, path)
    _append(t, _rec("user", "now something else"))
    assert not ser.engine_free_in_force(repo, _SID, path)


@pytest.mark.parametrize(
    "lines",
    [
        [_rec("user", "please /tidy")],
        [_rec("user", "<command-message>tidy</command-message>\n<command-name>/coordinator:tidy</command-name>")],
    ],
)
def test_named_in_the_pm_record(plugin, repo, tmp_path, lines):
    assert ser.engine_free_in_force(repo, _SID, _append(tmp_path / "t.jsonl", *lines))


@pytest.mark.parametrize(
    "lines",
    [
        [_load("ask")],
        [_load("missing")],
        [_rec("assistant", [{"type": "text", "text": "run /tidy"}])],
        [_rec("user", "please /tidy", isSidechain=True)],
    ],
)
def test_other_records_do_not_set_it(plugin, repo, tmp_path, lines):
    assert not ser.engine_free_in_force(repo, _SID, _append(tmp_path / "t.jsonl", *lines))


def test_over_cap_delta_reads_the_tail_and_drops_the_carried_flag(plugin, repo, tmp_path, monkeypatch):
    monkeypatch.setattr(etc, "READ_CAP", 512)
    t = tmp_path / "t.jsonl"
    path = _append(t, _load("tidy"))
    assert ser.engine_free_in_force(repo, _SID, path)
    _append(t, _rec("assistant", [{"type": "text", "text": "x" * 2000}]))
    assert not ser.engine_free_in_force(repo, _SID, path)


@pytest.mark.parametrize(("next_id", "expected"), [("t1", True), ("t2", False)])
def test_over_cap_delta_keeps_the_flag_only_within_the_same_pm_turn(
    plugin, repo, tmp_path, monkeypatch, next_id, expected
):
    monkeypatch.setattr(etc, "READ_CAP", 512)
    t = tmp_path / "t.jsonl"
    _turn_state(repo, '{"turn_id": "t1", "engine_free": false}')
    path = _append(t, _load("tidy"))
    assert ser.engine_free_in_force(repo, _SID, path)
    _turn_state(repo, json.dumps({"turn_id": next_id, "engine_free": False}))
    _append(t, _rec("assistant", [{"type": "text", "text": "x" * 2000}]))
    assert ser.engine_free_in_force(repo, _SID, path) is expected


def test_unreadable_transcript_is_not_in_force(plugin, repo, tmp_path):
    assert not ser.engine_free_in_force(repo, _SID, str(tmp_path / "absent.jsonl"))


def _grok(text, **extra):
    return {"type": "user", "content": [{"type": "text", "text": text}], "prompt_index": 0, **extra}


def _agy(text):
    return {"source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": text}


@pytest.fixture(params=["grok", "agy"])
def host_session(request, tmp_path, monkeypatch):
    """Writes the PM prompts of a Grok or Agy session where that host keeps them."""
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grok"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "brain"))
    if request.param == "grok":
        path = tmp_path / "grok" / "sessions" / "%2Frepo" / _SID / "chat_history.jsonl"
        shape = lambda words: _grok(f"<user_query>\n{words}\n</user_query>")  # noqa: E731
    else:
        path = tmp_path / "brain" / _SID / ".system_generated" / "logs" / "transcript_full.jsonl"
        shape = lambda words: _agy(  # noqa: E731
            f"<USER_REQUEST>\n{words}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nskills: /tidy\n</ADDITIONAL_METADATA>"
        )
    path.parent.mkdir(parents=True)

    def say(*prompts):
        with path.open("a", encoding="utf-8") as fh:
            fh.writelines(json.dumps(shape(p)) + "\n" for p in prompts)

    return say


def test_a_grok_or_agy_prompt_that_names_the_skill_is_in_force_until_the_next_prompt(plugin, repo, host_session):
    host_session("fix the parser")
    assert not ser.engine_free_in_force(repo, _SID)
    host_session("/coordinator:tidy the notes")
    assert ser.engine_free_in_force(repo, _SID)
    host_session("[from workflow.fire (unknown) via bridge]\nReminder 1", "<system-reminder>\nx\n</system-reminder>")
    assert ser.engine_free_in_force(repo, _SID)
    host_session("now fix the parser")
    assert not ser.engine_free_in_force(repo, _SID)


@pytest.mark.parametrize(
    "words",
    [
        "[from workflow.fire (unknown) via bridge]\nReminder 1",
        "[coordinator-content-repo-3b] [from coordinator-content-repo-3b on mac-mini \u00b7 482a1800] updated",
        "[A long session title] [from A long session title on machine-a] hello",
        "[unimatrix-transport-3a39-on-box] [peer-126 via Unimatrix transport] hello",
        "[coordinator-content-repo-da] From coordinator-content-repo EM: agreed",
        "[agy-example-retrieval-repo-f325-on-mac-mini] PM invoked /handoff",
        "[2 messages arrived while you were mid-turn; oldest first; late]\nhello",
        "[agent-klabauter] ping\n\nFrom agent agent-klabauter, not the PM. Never answer them in plain text",
    ],
)
def test_a_relayed_message_leaves_the_turn_as_it_was(plugin, repo, host_session, words):
    host_session("/coordinator:tidy the notes", words)
    assert ser.engine_free_in_force(repo, _SID)


@pytest.mark.parametrize("words", ["[Image #1] fix the parser", "[urgent] fix the parser", "[follow-up] fix the parser", "[feature-add] fix the parser"])
def test_a_pm_prompt_may_open_with_a_bracket(plugin, repo, host_session, words):
    host_session("/coordinator:tidy the notes", words)
    assert not ser.engine_free_in_force(repo, _SID)


def test_a_synthetic_grok_record_is_no_prompt(plugin, repo, tmp_path, monkeypatch):
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grok"))
    path = tmp_path / "grok" / "sessions" / "%2Frepo" / _SID / "chat_history.jsonl"
    path.parent.mkdir(parents=True)
    record = _grok("<user_query>\n/tidy\n</user_query>", synthetic_reason="system_reminder")
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    assert not ser.engine_free_in_force(repo, _SID)
