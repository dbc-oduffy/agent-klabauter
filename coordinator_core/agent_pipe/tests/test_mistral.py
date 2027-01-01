"""Mistral (vibe) adapter, peer factory and live detection against observed vibe 3.1.5 stdout."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.agent_pipe import contract, live, peer, reviewer_run
from coordinator_core.agent_pipe.mistral import MistralAdapter
from coordinator_core.agent_pipe.reviewer_provider import ProviderChoice
from coordinator_core.agent_pipe.start_context import reduction

SID = "47dbd426-ab35-aa8f-3bb0-68d541d53487"

# Verbatim shapes captured from `vibe -p ... --output streaming --max-turns 1`.
USER_LINE = json.dumps({
    "id": "user-turn-x-2", "sessionId": SID, "turnId": "turn-x", "type": "message",
    "role": "user", "content": [{"type": "text", "text": "hi"}],
})
ASSISTANT_LINE = json.dumps({
    "id": "assistant-x", "sessionId": SID, "turnId": "turn-x", "type": "message",
    "role": "assistant", "content": [{"type": "text", "text": "ok"}],
})
REASONING_LINE = json.dumps({
    "id": "reasoning-x", "sessionId": SID, "turnId": "turn-x", "type": "reasoning",
    "text": "thinking", "summary": [],
})


# --- adapter ---


@pytest.fixture
def empty_vibe_catalog(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))


def _listing(tmp_path, *gated):
    models = [{"id": m, "requires": {"kind": "higher_plan"} if m in gated else None}
              for m in ("mistral-5-0-flash", "mistral-5-0-nano")]
    cache = {"a": {"stored_at_timestamp": 1, "payload": {"models": models}}}
    (tmp_path / "model_catalog_cache.json").write_text(json.dumps(cache), encoding="utf-8")


@pytest.mark.parametrize("gated,asked,started,warnings", [
    ((), None, "mistral-5-0-flash", 0),
    (("mistral-5-0-flash",), None, "mistral-5-0-nano", 1),
    (("mistral-5-0-flash",), "mistral-5-0-flash", "mistral-5-0-nano", 1),
    (("mistral-5-0-flash",), "mistral-large-4", "mistral-large-4", 0),
])
def test_spawn_takes_nano_only_where_the_list_refuses_flash(
    tmp_path, empty_vibe_catalog, capsys, gated, asked, started, warnings,
) -> None:
    _listing(tmp_path, *gated)
    argv = MistralAdapter(model=asked).spawn_argv("hi")
    assert argv[argv.index("--model") + 1] == started
    assert len(capsys.readouterr().err.splitlines()) == warnings


def test_spawn_argv_is_headless_streaming(empty_vibe_catalog) -> None:
    assert MistralAdapter().spawn_argv("hi") == [
        "vibe", "-p", "hi", "--output", "streaming", "--auto-approve", *reduction("mistral", "code"),
        "--model", "mistral-5-0-flash", "--thinking", "high",
    ]


def test_fresh_spawn_profile_selects_the_table_entry_and_resume_stays_unreduced(empty_vibe_catalog, monkeypatch) -> None:
    relay = MistralAdapter().spawn_argv("hi", profile="relay")
    assert relay[6:6 + len(reduction("mistral", "relay"))] == list(reduction("mistral", "relay"))
    assert relay.count("--enabled-tools") == len(reduction("mistral", "relay")) // 2 and "write_file" not in relay
    assert "--enabled-tools" not in MistralAdapter().resume_argv(SID, "hi")
    monkeypatch.setattr("coordinator_core.agent_pipe.mistral.reduction", lambda family, profile: ())
    assert MistralAdapter().spawn_argv("hi") == [
        "vibe", "-p", "hi", "--output", "streaming", "--auto-approve",
        "--model", "mistral-5-0-flash", "--thinking", "high",
    ]


@pytest.mark.parametrize("extra, reduced", [({"prompt": "hi"}, True), ({"conversation": SID, "text": "t"}, False)])
def test_relay_child_env_carries_the_code_env_reduction_on_a_fresh_spawn_only(
    tmp_path, monkeypatch, extra, reduced
) -> None:
    from coordinator_core.agent_pipe import __main__ as relay
    from coordinator_core.agent_pipe.start_context import reduction_env

    captured: list[dict] = []
    child = SimpleNamespace(stdout=[], wait=lambda: 0, poll=lambda: 0)
    monkeypatch.setattr(relay.subprocess, "Popen", lambda *a, **kw: captured.append(kw) or child)
    monkeypatch.chdir(tmp_path)
    for key, _ in reduction_env("mistral", "code"):
        monkeypatch.delenv(key, raising=False)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    relay._run_child(run_dir, {"agent": "mistral", "reply_to": "r", **extra}, MistralAdapter(), "mistral", "r")
    env = captured[0]["env"]
    for key, value in reduction_env("mistral", "code"):
        assert (env.get(key) == value) is reduced


def test_spawn_with_conversation_resumes() -> None:
    a = MistralAdapter()
    assert a.spawn_argv("hi", SID) == a.resume_argv(SID, "hi")


def test_resume_argv_carries_session_id() -> None:
    assert MistralAdapter().resume_argv(SID, "next") == [
        "vibe", "--resume", SID, "-p", "next", "--output", "streaming", "--auto-approve",
    ]


@pytest.mark.parametrize("role,effort", [("scout", "low"), ("em", "high"), ("planner", "max"), ("reviewer", "max")])
def test_spawn_pins_role_thinking(role, effort, empty_vibe_catalog) -> None:
    assert MistralAdapter(role=role).spawn_argv("hi") == [
        "vibe", "-p", "hi", "--output", "streaming", "--auto-approve", *reduction("mistral", "code"),
        "--model", "mistral-5-0-flash", "--thinking", effort,
    ]


def test_parse_line_reads_assistant_message_with_session() -> None:
    assert MistralAdapter().parse_line(ASSISTANT_LINE) == (SID, "ok")


def test_parse_line_skips_user_reasoning_and_junk() -> None:
    a = MistralAdapter()
    assert a.parse_line(USER_LINE) is None
    assert a.parse_line(REASONING_LINE) is None
    assert a.parse_line("Reading API keys from the macOS Keychain") is None
    assert a.parse_line("") is None
    assert a.parse_line("[1, 2]") is None
    assert a.parse_line(json.dumps({"type": "message", "role": "assistant", "content": []})) is None


def test_parse_line_joins_text_blocks() -> None:
    line = json.dumps({"type": "message", "role": "assistant", "sessionId": SID,
                       "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]})
    assert MistralAdapter().parse_line(line) == (SID, "a\nb")


# --- contract / peer ---


def test_mistral_is_a_kind_but_not_a_roster_agent() -> None:
    assert contract.KIND_MISTRAL == "mistral" and "mistral" in contract.KINDS
    assert "mistral" not in contract.AGENTS
    assert contract.provenance_envelope("mistral", "src")["from_kind"] == "mistral"
    with pytest.raises(ValueError):
        contract.provenance_envelope("vibe", "src")


def test_mistral_participant_is_resume_mode() -> None:
    p = peer.mistral_participant("m1", "hi", conversation=SID)
    assert p.name == "m1" and p.mode == peer.RESUME and p.conversation == SID
    assert isinstance(p.adapter, MistralAdapter)


# --- spawned-child identity ---

MISTRAL_EM_IDENTITY = {
    "CODEX_THREAD_ID": "em-codex-thread",
    "COORDINATOR_AGENT_SESSION": "mistral-em-session",
    "COORDINATOR_AGENT_VENDOR": "mistral",
    "VIBE_SESSION_ID": "mistral-em-vibe-session",
}


def _mistral_em(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import core as session_core
    for key, value in MISTRAL_EM_IDENTITY.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("VIBE_HOME", "/vibe-home")
    monkeypatch.setattr(session_core, "attributable_session_id", lambda cwd=None: "mistral-em-attributable")


def _spawned_env(monkeypatch: pytest.MonkeyPatch, participant: "peer.Participant") -> dict:
    captured: list[dict] = []
    child = SimpleNamespace(pid=1, stdout=[], stdin=None)
    monkeypatch.setattr(peer.subprocess, "Popen", lambda argv, **kw: captured.append(kw) or child)
    rel = peer._Relay([participant], {}, "log", 1.0, 1.0, 1)
    assert rel._try_spawn(participant, ["vibe"], peer.subprocess.DEVNULL) is child
    return captured[0]["env"]


@pytest.mark.parametrize("conversation", ["", SID], ids=["fresh", "resumed"])
def test_mistral_peer_child_carries_its_own_worker_identity(monkeypatch, conversation) -> None:
    _mistral_em(monkeypatch)
    env = _spawned_env(monkeypatch, peer.mistral_participant("m1", "hi", conversation=conversation))
    for key in ("CODEX_THREAD_ID", "COORDINATOR_AGENT_SESSION", "VIBE_SESSION_ID"):
        assert key not in env, f"{key} leaked into the mistral child"
    assert env["COORDINATOR_AGENT_ROLE"] == "worker"
    assert env["COORDINATOR_AGENT_VENDOR"] == "mistral"
    assert env["COORDINATOR_PARENT_SESSION_ID"] == "mistral-em-attributable"
    assert env["VIBE_HOME"] == "/vibe-home"


def test_codex_child_of_a_mistral_hosted_em_is_a_worker(monkeypatch, tmp_path) -> None:
    from coordinator_core.codex_runner import codex_spawn_env
    from coordinator_core.ops import agent_pipe as op
    _mistral_em(monkeypatch)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(codex_spawn_env, "shape_codex_child", lambda env, **kw: env)
    calls: list[dict] = []
    monkeypatch.setattr(op.subprocess, "Popen", lambda argv, **kw: calls.append(kw) or SimpleNamespace(pid=1))
    op._spawn("agent_pipe.test", {"agent": "codex", "reply_to": "s1"}, {"conversation": "c", "text": "t"})
    env = calls[0]["env"]
    for key in ("CODEX_THREAD_ID", "COORDINATOR_AGENT_SESSION", "VIBE_SESSION_ID"):
        assert key not in env
    assert env["COORDINATOR_AGENT_ROLE"] == "worker"


# --- live detection ---


VIBE_CONV = "947d8f79-6168-b0c9-cf42-d37c5eaeba89"
VIBE_TUI = "  700 ttys003 /opt/uv/mistral-vibe/site-packages/vibe/_bin/vibe-rs"
VIBE_SERVER = "  710 ttys003 vibe-app-server"


def _vibe_lsof(home: Path, tui: bool = True, server: bool = True, conv: str = VIBE_CONV) -> str:
    lines = ["p700", "fcwd", "n/work/proj"]
    if tui:
        lines += ["f4", f"n{home}/.vibe/logs/vibe-rs.log"]
    lines += ["p710"]
    if server:
        lines += ["f9", f"n{home}/.vibe/logs/session/active/{conv}.lock"]
    return "\n".join(lines) + "\n"


def _vibe_runner(lsof_text: str):
    ps = "\n".join(["  100 ttys001 /opt/bin/agy", VIBE_TUI, VIBE_SERVER, "  500 ?? /usr/bin/vim notes"])
    return lambda argv, **kw: SimpleNamespace(
        returncode=0, stdout=ps if argv[0] == "ps" else lsof_text, stderr="")


def _files_of(lsof_text: str):
    table: dict[int, dict] = {}
    pid, kind = None, None
    for line in lsof_text.splitlines():
        tag, val = line[0], line[1:]
        if tag == "p":
            pid = int(val)
            table[pid] = {"cwd": None, "names": []}
        elif tag == "f":
            kind = val
        elif tag == "n" and pid is not None:
            if kind == "cwd":
                table[pid]["cwd"] = val
            else:
                table[pid]["names"].append(val)
    return lambda pids: {p: table[p] for p in pids if p in table}


@pytest.fixture(autouse=True)
def _posix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live.sys, "platform", "darwin")


def test_classifies_vibe_processes() -> None:
    assert live._classify(VIBE_TUI.split(None, 2)[2]) == "mistral"
    assert live._classify(VIBE_SERVER.split(None, 2)[2]) == "mistral-server"
    assert live._classify("vibe-background") is None


def test_vibe_tui_via_app_server_lock(tmp_path: Path) -> None:
    text = _vibe_lsof(tmp_path)
    out = live.find_live(pid=700, run=_vibe_runner(text), home=tmp_path, files_of=_files_of(text))
    assert out == {"sessions": [{"agent": "mistral", "pid": 700, "cwd": "/work/proj", "conversation": VIBE_CONV}]}


def test_vibe_lock_held_by_tui_itself(tmp_path: Path) -> None:
    text = f"p700\nfcwd\nn/work/proj\nf9\nn{tmp_path}/.vibe/logs/session/active/{VIBE_CONV}.lock\n"
    out = live.find_live(pid=700, run=_vibe_runner(text), home=tmp_path, files_of=_files_of(text))
    assert out["sessions"][0]["conversation"] == VIBE_CONV and "ambiguous" not in out["sessions"][0]


def test_vibe_no_lock_observed_fails_safe(tmp_path: Path) -> None:
    text = "p700\nfcwd\nn/work/proj\nf4\nn%s/.vibe/logs/vibe-rs.log\np710\n" % tmp_path
    assert live.find_live(pid=700, run=_vibe_runner(text), home=tmp_path, files_of=_files_of(text)) == {"sessions": []}


def test_vibe_two_servers_no_tty_pairing_is_ambiguous(tmp_path: Path) -> None:
    ps = "\n".join([VIBE_TUI, "  710 ?? vibe-app-server", "  720 ?? vibe-app-server"])
    lock = lambda pid, c: f"p{pid}\nf9\nn{tmp_path}/.vibe/logs/session/active/{c}.lock\n"
    other = "aaaaaaaa-0000-4000-8000-000000000009"
    text = lock(710, VIBE_CONV) + lock(720, other)

    def run(argv, **kw):
        return SimpleNamespace(returncode=0, stdout=ps if argv[0] == "ps" else text, stderr="")

    out = live.find_live(pid=700, run=run, home=tmp_path, files_of=_files_of(text))
    assert len(out["sessions"]) == 2 and all(s["ambiguous"] for s in out["sessions"])
    assert {s["conversation"] for s in out["sessions"]} == {VIBE_CONV, other}


@pytest.mark.parametrize("gated,started", [((), "mistral-5-0-flash"), (("mistral-5-0-flash",), "mistral-5-0-nano")])
def test_named_review_runs_and_reports_the_model_the_plan_serves(
    tmp_path, empty_vibe_catalog, monkeypatch, gated, started,
) -> None:
    _listing(tmp_path, *gated)
    agents = tmp_path / ".claude" / "plugins" / "coord" / "agents"
    agents.mkdir(parents=True)
    (agents / "rev.md").write_text("---\nname: rev\nmodel: opus\n---\nReview.\n", encoding="utf-8")
    reply = json.dumps({"type": "message", "role": "assistant", "sessionId": "s",
                        "content": [{"type": "text", "text": '{"verdict": "READY", "findings": []}'}]})
    spawned = []

    def argv(prompt, model):
        spawned.append(model)
        return [sys.executable, "-c", f"print({reply!r})"]

    monkeypatch.setitem(reviewer_run._PROVIDERS, "mistral", (argv, MistralAdapter))
    out = reviewer_run.run_reviewer(
        "coord:rev", "b", ProviderChoice("mistral", "mistral-5-0-flash"), home=tmp_path,
    )
    assert out["verdict"] == "READY"
    assert spawned == [started] and out["model"] == started
