"""Mistral (vibe) adapter, peer factory and live detection against observed vibe 3.1.5 stdout."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.agent_pipe import contract, live, peer
from coordinator_core.agent_pipe.mistral import MistralAdapter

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


def test_spawn_argv_is_headless_streaming() -> None:
    assert MistralAdapter().spawn_argv("hi") == ["vibe", "-p", "hi", "--output", "streaming", "--auto-approve"]


def test_spawn_with_conversation_resumes() -> None:
    a = MistralAdapter()
    assert a.spawn_argv("hi", SID) == a.resume_argv(SID, "hi")


def test_resume_argv_carries_session_id() -> None:
    assert MistralAdapter().resume_argv(SID, "next") == [
        "vibe", "--resume", SID, "-p", "next", "--output", "streaming", "--auto-approve"]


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


@pytest.fixture(autouse=True)
def _posix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live.sys, "platform", "darwin")


def test_classifies_vibe_processes() -> None:
    assert live._classify(VIBE_TUI.split(None, 2)[2]) == "mistral"
    assert live._classify(VIBE_SERVER.split(None, 2)[2]) == "mistral-server"
    assert live._classify("vibe-background") is None


def test_vibe_tui_via_app_server_lock(tmp_path: Path) -> None:
    out = live.find_live(pid=700, run=_vibe_runner(_vibe_lsof(tmp_path)), home=tmp_path)
    assert out == {"sessions": [{"agent": "mistral", "pid": 700, "cwd": "/work/proj", "conversation": VIBE_CONV}]}


def test_vibe_lock_held_by_tui_itself(tmp_path: Path) -> None:
    text = f"p700\nfcwd\nn/work/proj\nf9\nn{tmp_path}/.vibe/logs/session/active/{VIBE_CONV}.lock\n"
    out = live.find_live(pid=700, run=_vibe_runner(text), home=tmp_path)
    assert out["sessions"][0]["conversation"] == VIBE_CONV and "ambiguous" not in out["sessions"][0]


def test_vibe_no_lock_observed_fails_safe(tmp_path: Path) -> None:
    text = "p700\nfcwd\nn/work/proj\nf4\nn%s/.vibe/logs/vibe-rs.log\np710\n" % tmp_path
    assert live.find_live(pid=700, run=_vibe_runner(text), home=tmp_path) == {"sessions": []}


def test_vibe_two_servers_no_tty_pairing_is_ambiguous(tmp_path: Path) -> None:
    ps = "\n".join([VIBE_TUI, "  710 ?? vibe-app-server", "  720 ?? vibe-app-server"])
    lock = lambda pid, c: f"p{pid}\nf9\nn{tmp_path}/.vibe/logs/session/active/{c}.lock\n"
    other = "aaaaaaaa-0000-4000-8000-000000000009"
    text = lock(710, VIBE_CONV) + lock(720, other)

    def run(argv, **kw):
        return SimpleNamespace(returncode=0, stdout=ps if argv[0] == "ps" else text, stderr="")

    out = live.find_live(pid=700, run=run, home=tmp_path)
    assert len(out["sessions"]) == 2 and all(s["ambiguous"] for s in out["sessions"])
    assert {s["conversation"] for s in out["sessions"]} == {VIBE_CONV, other}
