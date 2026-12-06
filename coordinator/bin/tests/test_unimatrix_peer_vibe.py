"""Behavior pins for the Vibe (Mistral) peer receive leg: adapter, facade and drain hook."""
import asyncio
import importlib.util
import io
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix.adapters.base import HostAdapter  # noqa: E402
from _unimatrix.adapters.vibe import (SPOOL_MAX_BYTES, VibeAdapter, drain, journal_path, pending,  # noqa: E402
                                      push_inject, spool_append, spool_path)

spec = importlib.util.spec_from_file_location("peer_vibe", BIN / "unimatrix-peer-vibe.py")
facade = importlib.util.module_from_spec(spec)
spec.loader.exec_module(facade)

spec = importlib.util.spec_from_file_location("vibe_drain", BIN / "unimatrix-vibe-hook-preagent-drain.py")
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)

SID = "1f0e6d2e-8a41-4c66-9b2e-000000000002"


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))


def test_spool_append_drain_roundtrip(tmp_path):
    home = tmp_path / "settings"
    spool_append(SID, "hello", from_="agy-peer", settings_home=home)
    spool_append(SID, "second", from_="codex-peer", settings_home=home)
    path = spool_path(SID, home)
    assert path.is_file() and path.parent.name == "vibe-legs"
    msgs = drain(SID, home)
    assert [m["text"] for m in msgs] == ["hello", "second"]
    assert [m["from"] for m in msgs] == ["agy-peer", "codex-peer"]
    assert msgs[0]["ts"].endswith("Z")
    assert drain(SID, home) == []  # drain truncates
    assert path.read_text() == ""


def test_drain_journals_read_evidence(tmp_path):
    home = tmp_path / "settings"
    spool_append(SID, "hello", from_="agy-peer", settings_home=home)
    drain(SID, home)
    journal = journal_path(SID, home)
    rows = [json.loads(l) for l in journal.read_text().splitlines()]
    assert [r["text"] for r in rows] == ["hello"]
    assert rows[0]["from"] == "agy-peer" and rows[0]["drained_at"].endswith("Z")
    # a second drain with an empty spool appends nothing
    drain(SID, home)
    assert len(journal.read_text().splitlines()) == 1


def test_pending_reports_unread_count_and_oldest(tmp_path):
    home = tmp_path / "settings"
    assert pending(SID, home) == {"unread": 0, "oldest_ts": None}
    spool_append(SID, "one", settings_home=home)
    spool_append(SID, "two", settings_home=home)
    info = pending(SID, home)
    assert info["unread"] == 2 and info["oldest_ts"] and info["oldest_ts"].endswith("Z")
    drain(SID, home)
    assert pending(SID, home) == {"unread": 0, "oldest_ts": None}


def test_push_inject_returns_none_without_live_app_servers(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "vibe-home"))
    assert push_inject(SID, "hello") is None


def test_push_inject_sends_held_context_inject_and_accepts_held_reply(tmp_path, monkeypatch):
    home = tmp_path / "vibe-home"
    servers = home / "active" / "app-servers"
    servers.mkdir(parents=True)
    (servers / "abc.json").write_text(json.dumps(
        {"process_id": os.getpid(), "port": 59999, "token": "tok"}))
    monkeypatch.setenv("VIBE_HOME", str(home))
    seen = []

    def fake_ask(server, session_id, request, params, timeout=5.0):
        seen.append((server["id"], session_id, request, params))
        return {"held": True, "result": {"entries": []}}

    monkeypatch.setattr(
        "_unimatrix.adapters.vibe._ask_app_server", fake_ask)
    out = push_inject(SID, "ping from peer")
    assert out == {"pushed": True, "via": "abc"}
    _, session_id, request, params = seen[0]
    assert session_id == SID and request == "session/context/inject"
    assert params["sessionId"] == SID and params["asMessage"] is True
    assert params["input"] == [{"type": "text", "text": "ping from peer"}]


def test_push_inject_skips_error_replies_and_falls_back(tmp_path, monkeypatch):
    home = tmp_path / "vibe-home"
    servers = home / "active" / "app-servers"
    servers.mkdir(parents=True)
    (servers / "abc.json").write_text(json.dumps(
        {"process_id": os.getpid(), "port": 59999, "token": "tok"}))
    monkeypatch.setenv("VIBE_HOME", str(home))
    monkeypatch.setattr("_unimatrix.adapters.vibe._ask_app_server",
                        lambda *a, **k: {"held": False, "error": {"code": -32602}})
    assert push_inject(SID, "ping") is None


def test_spool_append_rejects_empty_text(tmp_path):
    home = tmp_path / "settings"
    for text in ("", "   ", None):
        assert spool_append(SID, text, settings_home=home) == {"written": False, "reason": "empty"}
    assert drain(SID, home) == []


def test_drain_drops_malformed_lines_without_raising(tmp_path):
    home = tmp_path / "settings"
    path = spool_path(SID, home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not-json\n{\"no_text\": 1}\n{\"text\": \"kept\"}\n\n")
    msgs = drain(SID, home)
    assert [m["text"] for m in msgs] == ["kept"]
    assert path.read_text() == ""


def test_overflow_keeps_newest_lines_and_drops_oldest(tmp_path, monkeypatch):
    import _unimatrix.adapters.vibe as vibe_mod
    monkeypatch.setattr(vibe_mod, "SPOOL_MAX_BYTES", 200)
    home = tmp_path / "settings"
    for i in range(6):
        spool_append(SID, f"message number {i} with some padding text", settings_home=home)
    msgs = drain(SID, home)
    texts = [m["text"] for m in msgs]
    assert texts and texts[-1] == "message number 5 with some padding text"
    assert all(len(json.dumps(m)) <= SPOOL_MAX_BYTES for m in msgs)


def test_vibe_adapter_satisfies_host_adapter_protocol(tmp_path, monkeypatch):
    # Hermetic: a live box's real VIBE_HOME can hold live session locks (this very test
    # runs inside one), so point the discovery read at an empty home.
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "empty-vibe-home"))
    inst = VibeAdapter()
    assert isinstance(inst, HostAdapter)
    assert inst.vendor == "mistral"
    assert inst.discover_peers() == [] and inst.owned_endpoints() == set()


def test_adapter_deliver_writes_spool_and_receipts(tmp_path):
    home = tmp_path / "settings"
    receipt = asyncio.run(VibeAdapter().deliver({"target": SID}, "hi", from_="me"))
    assert receipt.startswith("[unimatrix-peer-vibe]") and SID in receipt
    assert [m["text"] for m in drain(SID, home)] == ["hi"]


def test_adapter_deliver_empty_text_fails_without_a_receipt():
    out = asyncio.run(VibeAdapter().deliver({"target": SID}, "   "))
    assert out.startswith("delivery failed:") and "empty" in out


def test_adapter_own_session_reads_vibe_session_id_env():
    assert VibeAdapter().own_session({"VIBE_SESSION_ID": SID}) == SID
    assert VibeAdapter().own_session({}) is None
    got = VibeAdapter().own_session()
    assert got is None or isinstance(got, str)


@pytest.fixture
def launches(monkeypatch):
    """Replace the detached launch so no test starts a real vibe; each launch is recorded."""
    calls = []

    def fake(argv, log_path):
        calls.append(argv)
        return 4242

    monkeypatch.setattr(facade._vibe(), "_launch", fake)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(facade._vibe()._proc, "pid_alive", lambda pid: False)
    return calls


def test_facade_main_happy_path_prints_receipt(tmp_path, capsys, launches):
    assert facade.main([SID, "via facade"]) == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("[unimatrix-peer-vibe]")
    assert [m["text"] for m in drain(SID, tmp_path / "settings")] == ["via facade"]


def test_an_enqueued_message_fires_the_vibe_wake(capsys, launches):
    assert facade.main([SID, "wake me"]) == 0
    assert launches == [["/usr/bin/vibe", "--resume", SID, "--max-turns", facade.WAKE_MAX_TURNS,
                         "--time-limit", facade.WAKE_TIME_LIMIT_SECS, "-p", facade.WAKE_PROMPT]]
    assert "Vibe woken (pid 4242)" in capsys.readouterr().out


def test_a_wake_in_flight_is_not_doubled_and_a_stale_marker_is_replaced(tmp_path, launches, monkeypatch):
    home = tmp_path / "settings"
    spool_append(SID, "one", settings_home=home)
    assert facade.wake(SID, settings_home=home, now=lambda: 1000.0)["woke"] is True
    monkeypatch.setattr(facade._vibe()._proc, "pid_alive", lambda pid: True)
    again = facade.wake(SID, settings_home=home, now=lambda: 1010.0)
    assert again["woke"] is False and "in flight" in again["reason"] and len(launches) == 1
    expired = facade.wake(SID, settings_home=home, now=lambda: 1000.0 + facade.WAKE_INFLIGHT_SECS + 1)
    assert expired["woke"] is True and len(launches) == 2


def test_wake_refuses_an_empty_spool_a_bad_id_and_a_missing_vibe(tmp_path, launches):
    home = tmp_path / "settings"
    assert facade.wake(SID, settings_home=home)["reason"] == "nothing pending"
    spool_append("not-a-uuid", "x", settings_home=home)
    assert facade.wake("not-a-uuid", settings_home=home)["woke"] is False
    spool_append(SID, "x", settings_home=home)
    assert facade.wake(SID, settings_home=home, which=lambda name: None)["reason"] == "vibe not found on PATH"
    assert launches == []


def test_router_delivery_to_a_live_root_queues_and_a_dead_root_neither_queues_nor_wakes(launches, monkeypatch):
    # A live root is never woken (697caccfe5): its own pre_agent drain hook empties the
    # spool at its next turn — or instantly when push_inject reached it. Wake serves
    # dead roots only.
    vibe = facade._vibe()
    monkeypatch.setattr(vibe, "_active_pid", lambda path, sid: 99)
    out = asyncio.run(vibe.deliver_root({"target": SID, "source_name": "machine-a"}, "via router"))
    assert out["queued"] is True and launches == []
    monkeypatch.setattr(vibe, "_active_pid", lambda path, sid: None)
    dead = asyncio.run(vibe.deliver_root({"target": SID}, "nobody home"))
    assert dead.startswith("delivery failed") and launches == []


def test_a_failed_delivery_never_wakes(launches):
    out = asyncio.run(facade.deliver_and_wake(SID, "   "))
    assert out.startswith("delivery failed:") and launches == []


def test_facade_usage_error_on_wrong_arity():
    with pytest.raises(SystemExit, match="usage"):
        facade.main([SID])


def test_hook_pending_payload_yields_additional_context_with_all_messages(tmp_path):
    home = tmp_path / "settings"
    spool_append(SID, "first", from_="agy-peer", settings_home=home)
    spool_append(SID, "second", from_="codex-peer", settings_home=home)
    out = hook.drain_for_payload(json.dumps({"hook_event_name": "pre_agent", "session_id": SID}).encode())
    obj = json.loads(out)
    ctx = obj["hook_specific_output"]["additional_context"]
    assert obj["decision"] == "allow"
    assert "[unimatrix from agy-peer] first" in ctx and "[unimatrix from codex-peer] second" in ctx
    assert drain(SID, home) == []  # the hook drained the spool


def test_a_message_spooled_mid_turn_reaches_the_model_on_the_next_post_tool(tmp_path):
    home = tmp_path / "settings"
    assert hook.drain_for_payload(json.dumps({"hook_event_name": "pre_agent", "session_id": SID}).encode()) is None
    spool_append(SID, "nonce-mid-turn", from_="claude-peer", settings_home=home)
    payload = {"hook_event_name": "post_tool", "session_id": SID, "tool_name": "file_system.bash",
               "tool_status": "success", "tool_output_text": "slept"}
    ctx = json.loads(hook.drain_for_payload(json.dumps(payload).encode()))["hook_specific_output"]["additional_context"]
    assert ctx == "[unimatrix from claude-peer] nonce-mid-turn"
    assert drain(SID, home) == []


def test_hook_empty_spool_prints_nothing(tmp_path):
    assert hook.drain_for_payload(json.dumps({"session_id": SID}).encode()) is None


def test_hook_malformed_stdin_fails_open(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["hook"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("not-json"))
    assert hook.main() == 0
    assert capsys.readouterr().out == ""


def test_spool_depth_counts_lines_and_is_zero_for_a_missing_spool(tmp_path):
    from _unimatrix.adapters.vibe import spool_depth
    home = tmp_path / "settings"
    assert spool_depth(SID, home) == 0
    for text in ("a", "b", "c"):
        spool_append(SID, text, settings_home=home)
    assert spool_depth(SID, home) == 3
    drain(SID, home)
    assert spool_depth(SID, home) == 0


def test_spool_depth_is_none_when_the_spool_cannot_be_read(tmp_path):
    from _unimatrix.adapters.vibe import spool_depth
    home = tmp_path / "settings"
    spool_path(SID, home).mkdir(parents=True)
    assert spool_depth(SID, home) is None


def test_drain_journals_each_message_append_only_oldest_first(tmp_path):
    from _unimatrix.adapters.vibe import journal_path, journal_rows
    home = tmp_path / "settings"
    assert journal_rows(SID, home) == []
    spool_append(SID, "one", from_="agy-peer", settings_home=home)
    spool_append(SID, "two", from_="codex-peer", settings_home=home)
    drain(SID, home)
    first = journal_path(SID, home).read_bytes()
    rows = journal_rows(SID, home)
    assert [(r["from"], r["text"]) for r in rows] == [("agy-peer", "one"), ("codex-peer", "two")]
    assert all(set(r) == {"ts", "id", "drained_at", "from", "text"} and r["id"] for r in rows)
    spool_append(SID, "three", from_="x", settings_home=home)
    drain(SID, home)
    assert journal_path(SID, home).read_bytes().startswith(first)
    assert [r["text"] for r in journal_rows(SID, home)] == ["one", "two", "three"]
    assert drain(SID, home) == [] and len(journal_rows(SID, home)) == 3


def test_log_hook_error_appends_a_row_and_one_stderr_line_and_never_raises(tmp_path, capsys):
    from _unimatrix.adapters.vibe import log_hook_error
    home = tmp_path / "settings"
    log_hook_error("pre_agent", ValueError("boom"), home)
    log_hook_error("session_start", RuntimeError("bang"), home)
    rows = [json.loads(l) for l in (home / "unimatrix" / "vibe-hook-errors.jsonl").read_text().splitlines()]
    assert [(r["hook"], r["type"], r["message"]) for r in rows] == [
        ("pre_agent", "ValueError", "boom"), ("session_start", "RuntimeError", "bang")]
    assert capsys.readouterr().err.splitlines() == [
        "[unimatrix] pre_agent: ValueError: boom", "[unimatrix] session_start: RuntimeError: bang"]
    blocker = tmp_path / "file"
    blocker.write_text("x")
    log_hook_error("h", OSError("e"), blocker)
    assert "[unimatrix] h: OSError: e" in capsys.readouterr().err


def _router_readiness(peers):
    """Router.peer_readiness run against a bare stand-in carrying only the peers it reads."""
    import types
    spec = importlib.util.spec_from_file_location("vibe_ready_router", BIN / "unimatrix-peer-router.py")
    router = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(router)
    hub = types.SimpleNamespace(peers=peers, dead_holders=set(), codex_home=None,
                                _orphaned_agy_targets=lambda: set(), _vibe_root_ready=router.Router._vibe_root_ready)
    return router.Router.peer_readiness(hub)


def test_router_lists_a_live_vibe_root_ready_and_a_dead_or_unwritable_one_not(tmp_path, monkeypatch):
    vibe = facade._vibe()
    peers = {"vibe-a": {"vendor": "mistral", "target": SID}}
    monkeypatch.setattr(vibe, "_active_pid", lambda path, sid: 99)
    assert _router_readiness(peers) == {"vibe-a": True}
    monkeypatch.setattr(vibe, "_active_pid", lambda path, sid: None)
    assert _router_readiness(peers) == {"vibe-a": False}
    monkeypatch.setattr(vibe, "_active_pid", lambda path, sid: 99)
    import os
    monkeypatch.setattr(os, "access", lambda path, mode: False)
    assert _router_readiness(peers) == {"vibe-a": False}
