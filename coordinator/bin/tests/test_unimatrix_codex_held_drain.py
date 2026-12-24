"""Behavior pins for the Codex held-spool drain and its spool module."""
import importlib.util
import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN.parent.parent))
sys.path.insert(0, str(BIN))

from coordinator_core.agent_pipe import codex_held_spool as spool  # noqa: E402

_spec = importlib.util.spec_from_file_location("unimatrix_codex_held_drain", BIN / "unimatrix-codex-held-drain.py")
drain_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(drain_mod)

pytestmark = [pytest.mark.complete]

SID = "019e-thread-1"
NOW = time.time()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    h = tmp_path / "home"
    (h / "host-sessions" / "codex").mkdir(parents=True)
    (h / "host-sessions" / "codex" / f"{SID}.json").write_text(json.dumps({"name": "em-codex-1"}))
    return h


def _hold(home, msg_id, text, received, thread_id=SID, peer="em-codex-1"):
    spool.append(home, spool.HeldRecord(msg_id, "claude.box", text, thread_id, peer, received))


def _journal(home):
    path = home / "unimatrix" / "codex-outcomes.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_two_held_entries_drain_once_into_one_context_then_empty(home):
    _hold(home, "m2", "second", NOW - 20)
    _hold(home, "m1", "first", NOW - 30)
    text, ids = drain_mod.drain({"session_id": SID})
    assert ids == ["m1", "m2"]
    assert text.startswith("[2 Unimatrix messages arrived while you were away or mid-turn; oldest first]")
    assert text.index("first") < text.index("second")
    assert drain_mod.drain({"session_id": SID}) == ("", [])
    rows = _journal(home)
    assert [(r["msg_id"], r["event"], r["peer"]) for r in rows] == [("m1", "delivered-hook", "em-codex-1"),
                                                                      ("m2", "delivered-hook", "em-codex-1")]
    assert (spool.spool_dir(home) / "m1.hooked").exists()


def test_claims_by_peer_name_and_leaves_other_threads(home):
    _hold(home, "mine", "by peer", NOW - 2, thread_id=None, peer="em-codex-1")
    _hold(home, "other", "elsewhere", NOW - 1, thread_id="another-thread", peer="em-codex-2")
    text, ids = drain_mod.drain({"session_id": SID})
    assert ids == ["mine"] and "by peer" in text
    assert (spool.spool_dir(home) / "other.json").exists()


def test_empty_spool_and_bad_session_ids_return_nothing(home):
    assert drain_mod.drain({"session_id": SID}) == ("", [])
    _hold(home, "m1", "x", NOW - 1)
    for bad in ("", "../x", "a/b", "a\\b"):
        assert drain_mod.drain({"session_id": bad}) == ("", [])
    assert (spool.spool_dir(home) / "m1.json").exists()


def test_settings_home_env_first_else_install_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "from-env"))
    installed = tmp_path / "inst" / "unimatrix" / "unimatrix-codex-held-drain.py"
    assert spool.resolve_settings_home(installed) == tmp_path / "from-env"
    assert spool.spool_dir(tmp_path / "from-env") == tmp_path / "from-env" / "unimatrix" / "router" / "held-spool"
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME")
    assert spool.resolve_settings_home(installed) == tmp_path / "inst"


def test_unresolvable_home_is_typed_refusal_naming_key(tmp_path, monkeypatch):
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    with pytest.raises(spool.SettingsHomeError, match="COORDINATOR_SETTINGS_HOME"):
        spool.resolve_settings_home(tmp_path / "bin" / "unimatrix-codex-held-drain.py")


def test_unsafe_message_id_is_refused(home):
    with pytest.raises(ValueError):
        spool.spool_path(home, "../escape")


def test_second_claimer_gets_nothing(home):
    _hold(home, "m1", "once", NOW - 1)
    assert [r.msg_id for r in spool.claim(home, thread_id=SID)] == ["m1"]
    assert spool.claim(home, thread_id=SID) == []


def test_script_prints_hook_json_and_empty_object(home):
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(home)}
    run = lambda: subprocess.run([sys.executable, str(BIN / "unimatrix-codex-held-drain.py")], input=json.dumps({"session_id": SID}),
                                 capture_output=True, text=True, env=env, timeout=30)
    assert run().stdout.strip() == "{}"
    _hold(home, "m1", "hello mid-turn", NOW - 5)
    out = json.loads(run().stdout)
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "hello mid-turn" in out["hookSpecificOutput"]["additionalContext"]
    assert run().stdout.strip() == "{}"


def test_an_aged_row_is_still_claimed(home):
    _hold(home, "old", "hours old", time.time() - 6 * 3600)
    _hold(home, "fresh", "recent", time.time() - 5)
    text, ids = drain_mod.drain({"session_id": SID})
    assert ids == ["old", "fresh"] and "hours old" in text
    assert (spool.spool_dir(home) / "old.hooked").exists()


def test_row_lacking_peer_is_never_claimed(home):
    _hold(home, "nopeer", "pre-peer row", NOW - 5, peer=None)
    assert drain_mod.drain({"session_id": SID}) == ("", [])
    assert (spool.spool_dir(home) / "nopeer.json").exists()


def test_a_claim_older_than_the_bound_is_released_and_redelivered(home):
    _hold(home, "k1", "killed hook", NOW - 5)
    spool.claim(home, thread_id=SID, peer="em-codex-1")
    claimed = spool.spool_dir(home) / "k1.claimed"
    old = time.time() - spool.CLAIM_STALE_S - 10
    os.utime(claimed, (old, old))
    text, ids = drain_mod.drain({"session_id": SID})
    assert ids == ["k1"] and "killed hook" in text
    assert (spool.spool_dir(home) / "k1.hooked").exists()


def test_a_fresh_claim_is_not_released(home):
    _hold(home, "k2", "in flight", NOW - 5)
    spool.claim(home, thread_id=SID, peer="em-codex-1")
    assert spool.release_stale(home) == []
    assert drain_mod.drain({"session_id": SID}) == ("", [])
    assert (spool.spool_dir(home) / "k2.claimed").exists()


def test_the_spool_carries_no_age_bound():
    assert not hasattr(spool, "MAX_AGE_S") and not hasattr(spool, "INFLIGHT_AGE_BOUND_S")


def _mcp_server():
    spec = importlib.util.spec_from_file_location("unimatrix_codex_hook_mcp_t", BIN / "unimatrix-codex-hook-mcp.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_mcp_post_tool_use_delivers_held_messages_mid_turn(home, monkeypatch):
    _hold(home, "m1", "GO from group-em", NOW - 5)
    server = _mcp_server()
    bridge = server._load("_coordinator_external_session", "coordinator-external-session.py")
    monkeypatch.setattr(bridge, "_engine_root", lambda _args: Path("/engine"))
    monkeypatch.setattr(bridge, "handle", lambda *_a: ({"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                                                                "additionalContext": "lifecycle"}}, []))
    out = server.answer({"hook_event_name": "PostToolUse", "session_id": SID}, {"threadId": SID}, None)
    context = out["hookSpecificOutput"]["additionalContext"]
    assert context.startswith("lifecycle\n\n[1 Unimatrix message arrived while you were away or mid-turn")
    assert "GO from group-em" in context
    assert (spool.spool_dir(home) / "m1.hooked").exists()


def test_mcp_post_tool_use_delivers_held_messages_when_engine_degrades(home, monkeypatch):
    _hold(home, "m1", "GO from group-em", NOW - 5)
    server = _mcp_server()
    bridge = server._load("_coordinator_external_session", "coordinator-external-session.py")
    monkeypatch.setattr(bridge, "_engine_root", lambda _args: Path("/engine"))

    def refuse(*_a):
        raise RuntimeError("engine down")

    monkeypatch.setattr(bridge, "handle", refuse)
    out = server.answer({"hook_event_name": "PostToolUse", "session_id": SID}, {"threadId": SID}, None)
    assert "GO from group-em" in out["hookSpecificOutput"]["additionalContext"]
    assert "degraded" in out["systemMessage"]


def test_subagent_post_tool_use_leaves_parent_mail_for_the_parent(home, monkeypatch):
    _hold(home, "parent-mail", "parent-only message", NOW - 2)
    server = _mcp_server()
    bridge = server._load("_coordinator_external_session", "coordinator-external-session.py")
    monkeypatch.setattr(bridge, "_engine_root", lambda _args: Path("/engine"))
    monkeypatch.setattr(bridge, "handle", lambda *_args: ({}, []))
    event = {"hook_event_name": "PostToolUse", "session_id": SID}

    assert server.answer(event, {"threadId": "child-thread"}, None) == {}
    assert bridge.held_drain({**event, "parent_session_id": SID}) == ""
    assert drain_mod.drain({**event, "agent_id": "child-thread"}, home, spool) == ("", [])
    assert (spool.spool_dir(home) / "parent-mail.json").is_file()
    assert _journal(home) == []

    parent = server.answer(event, {"threadId": SID}, None)
    assert "parent-only message" in parent["hookSpecificOutput"]["additionalContext"]
    assert server.answer(event, {"threadId": SID}, None) == {}
    assert [row["msg_id"] for row in _journal(home)] == ["parent-mail"]


def _prompt_call(thread=SID) -> str:
    return json.dumps({"id": 1, "method": "tools/call", "params": {
        "name": "hook", "_meta": {"threadId": thread},
        "arguments": {"event": {"hook_event_name": "UserPromptSubmit", "session_id": SID, "prompt": "go"}}}}) + "\n"


def _prompt_server(monkeypatch, handle) -> object:
    monkeypatch.setenv("CODEX_THREAD_ID", SID)
    server = _mcp_server()
    bridge = server._load("_coordinator_external_session", "coordinator-external-session.py")
    monkeypatch.setattr(bridge, "_engine_root", lambda _args: Path("/engine"))
    monkeypatch.setattr(bridge, "handle", handle)
    return server


def _serve_prompt(server, thread=SID) -> dict:
    out = io.StringIO()
    server.serve(io.StringIO(_prompt_call(thread)), out, None)
    return json.loads(json.loads(out.getvalue())["result"]["content"][0]["text"])


def _engine_down(*_args) -> None:
    raise RuntimeError("engine down")


@pytest.mark.parametrize("handle", [lambda *_a: ({}, []), _engine_down, lambda *_a: None],
                         ids=["engine-ok", "engine-fault", "engine-returns-garbage"])
def test_user_prompt_submit_hands_held_text_over_and_leaves_it_hooked(home, monkeypatch, handle) -> None:
    _hold(home, "m1", "GO from group-em", NOW - 5)
    out = _serve_prompt(_prompt_server(monkeypatch, handle))
    assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "GO from group-em" in out["hookSpecificOutput"]["additionalContext"]
    assert (spool.spool_dir(home) / "m1.hooked").exists()
    assert [(r["msg_id"], r["event"]) for r in _journal(home)] == [("m1", "delivered-hook")]


def test_user_prompt_submit_past_the_deadline_still_carries_the_held_text(home, monkeypatch) -> None:
    _hold(home, "m1", "GO from group-em", NOW - 5)
    gate = threading.Event()
    server = _prompt_server(monkeypatch, lambda *_a: gate.wait(5) and ({}, []))
    monkeypatch.setattr(server, "OTHER_DEADLINE_SECS", 0.2)
    try:
        out = _serve_prompt(server)
    finally:
        gate.set()
    assert "no answer within" in out["systemMessage"]
    assert "GO from group-em" in out["hookSpecificOutput"]["additionalContext"]
    assert (spool.spool_dir(home) / "m1.hooked").exists()
    assert [r["msg_id"] for r in _journal(home)] == ["m1"]


def test_user_prompt_submit_releases_the_row_when_the_answer_is_not_written(home, monkeypatch) -> None:
    _hold(home, "m1", "GO from group-em", NOW - 5)
    server = _prompt_server(monkeypatch, lambda *_a: ({}, []))

    class Broken:
        def write(self, _text: str) -> None:
            raise BrokenPipeError

        def flush(self) -> None:
            pass

    with pytest.raises(BrokenPipeError):
        server.serve(io.StringIO(_prompt_call()), Broken(), None)
    assert (spool.spool_dir(home) / "m1.json").exists() and _journal(home) == []


def test_user_prompt_submit_from_a_subagent_claims_nothing(home, monkeypatch) -> None:
    _hold(home, "m1", "parent only", NOW - 5)
    out = _serve_prompt(_prompt_server(monkeypatch, lambda *_a: ({}, [])), thread="child-thread")
    assert out == {}
    assert (spool.spool_dir(home) / "m1.json").exists() and _journal(home) == []


def test_a_message_sent_on_an_earlier_day_renders_its_date(home) -> None:
    earlier = NOW - 3 * 86400
    _hold(home, "old", "from before", earlier)
    _hold(home, "new", "from now", NOW)
    text, _ids = drain_mod.drain({"session_id": SID})
    assert time.strftime("at %Y-%m-%d %H:%M:%S", time.localtime(earlier)) in text
    assert time.strftime("at %H:%M:%S ---\nfrom now", time.localtime(NOW)) in text


def test_bridge_falls_back_to_a_settings_home_drain_with_only_held_context(monkeypatch):
    server = _mcp_server()
    bridge = server._load("_coordinator_external_session", "coordinator-external-session.py")
    legacy = type(sys)("legacy_drain")
    legacy.held_context = lambda payload: f"held for {payload['session_id']}"
    monkeypatch.setattr(bridge, "_HELD_DRAIN", [legacy])
    assert bridge.held_drain({"session_id": SID}) == f"held for {SID}"


def test_status_reads_a_hook_drained_message_as_drained_not_unknown(home):
    ms = importlib.util.module_from_spec(importlib.util.spec_from_file_location("ms_drain", BIN / "_unimatrix" / "message_status.py"))
    sys.path.insert(0, str(BIN))
    ms.__spec__.loader.exec_module(ms)
    _hold(home, "m-status", "text", NOW - 5)
    assert ms.lookup("m-status", settings_home=home)["state"] == "unknown"
    drain_mod.drain({"session_id": SID})
    result = ms.lookup("m-status", settings_home=home)
    assert result["state"] == "queued" and result["route"] == "codex"
    assert "drained by em-codex-1's hook" in ms.describe(result)


def test_hook_outage_notices_share_a_bounded_thread_window(home, monkeypatch):
    server = _mcp_server()
    bridge = server._load("_coordinator_external_session", "coordinator-external-session.py")
    real_load = server._load
    now = 100.0
    healthy = False
    guard_ready = False
    deny = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny"}}

    def handle(*_args):
        if not healthy:
            raise RuntimeError("engine down")
        return {"systemMessage": "recovered"}, []

    def load(name, filename):
        if name == "_unimatrix_host_guard":
            if guard_ready:
                return SimpleNamespace(guard=lambda *_args, **_kwargs: (deny, "engine"), _record_degrade=lambda *_a, **_k: None)
            raise RuntimeError("guard down")
        return real_load(name, filename)

    monkeypatch.setattr(server, "_load", load)
    monkeypatch.setattr(server, "_monotonic", lambda: now)
    monkeypatch.setattr(bridge, "_engine_root", lambda _args: Path("/engine"))
    monkeypatch.setattr(bridge, "handle", handle)

    def call(event, thread=None, session=None):
        request = {"id": 1, "method": "tools/call", "params": {
            "name": "hook", "_meta": {"threadId": thread}, "arguments": {
                "event": {"hook_event_name": event, "session_id": session},
            },
        }}
        return json.loads(server.respond(request, None)["result"]["content"][0]["text"])

    assert "degraded" in call("PreToolUse", SID, SID)["systemMessage"]
    _hold(home, "m1", "held through suppression", NOW - 5)
    suppressed = call("PostToolUse", SID, SID)
    assert "systemMessage" not in suppressed
    assert "held through suppression" in suppressed["hookSpecificOutput"]["additionalContext"]
    guard_ready = True
    assert call("PreToolUse", SID, SID) == deny
    assert "degraded" in call("Stop", "other", SID)["systemMessage"]
    assert "degraded" in call("Stop")["systemMessage"]
    assert call("Stop") == {}

    now += server._DEGRADED_TTL_S
    assert "degraded" in call("Stop", SID, SID)["systemMessage"]
    healthy = True
    assert call("Stop", SID, SID) == {"systemMessage": "recovered"}

    healthy = False
    monkeypatch.setattr(server, "_DEGRADED_MAX_THREADS", 2)
    for thread in ("new-1", "new-2", "new-3"):
        assert "degraded" in call("Stop", thread, SID)["systemMessage"]
    assert len(server._DEGRADED_UNTIL) == 2


def test_a_running_server_with_the_old_hook_body_still_keeps_parent_mail_from_a_subagent(home, monkeypatch):
    _hold(home, "m1", "first", NOW - 30)
    monkeypatch.setenv("CODEX_THREAD_ID", "019e-child")
    assert spool.claim(home, thread_id=SID, peer="em-codex-1") == []
    monkeypatch.setenv("CODEX_THREAD_ID", SID)
    assert [r.msg_id for r in spool.claim(home, thread_id=SID, peer="em-codex-1")] == ["m1"]


def _row_states(home, msg_id):
    return sorted(p.suffix for p in spool.spool_dir(home).glob(f"{msg_id}.*"))


def test_a_claim_is_not_a_delivery_until_it_settles(home):
    _hold(home, "m1", "first", NOW - 30)
    text, claim = drain_mod.drain_for_response({"session_id": SID})
    assert "first" in text and claim.ids == ["m1"]
    assert _row_states(home, "m1") == [".claimed"] and _journal(home) == []
    assert drain_mod.drain_for_response({"session_id": SID}) == ("", None)
    assert claim.settle() == ["m1"]
    assert _row_states(home, "m1") == [".hooked"]
    assert [(r["msg_id"], r["event"]) for r in _journal(home)] == [("m1", "delivered-hook")]
    assert claim.settle() == [] and len(_journal(home)) == 1


def test_a_released_claim_is_pending_again_and_journals_nothing(home):
    _hold(home, "m1", "first", NOW - 30)
    _text, claim = drain_mod.drain_for_response({"session_id": SID})
    assert claim.release() == ["m1"]
    assert _row_states(home, "m1") == [".json"] and _journal(home) == []
    assert claim.settle() == [] and _row_states(home, "m1") == [".json"]
    text, again = drain_mod.drain_for_response({"session_id": SID})
    assert "first" in text and again.ids == ["m1"]


def test_settle_skips_a_row_the_router_already_took_back(home):
    _hold(home, "m1", "first", NOW - 30)
    _text, claim = drain_mod.drain_for_response({"session_id": SID})
    (spool.spool_dir(home) / "m1.claimed").unlink()
    assert claim.settle() == [] and _journal(home) == []


def test_script_does_not_settle_when_the_answer_cannot_be_written(home, monkeypatch):
    _hold(home, "m1", "first", NOW - 30)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": SID})))

    class Broken:
        def write(self, _text):
            raise BrokenPipeError

        def flush(self):
            raise BrokenPipeError

    monkeypatch.setattr(sys, "stdout", Broken())
    with pytest.raises(BrokenPipeError):
        drain_mod.main()
    assert _row_states(home, "m1") == [".json"] and _journal(home) == []


def test_script_settles_only_after_the_answer_is_written(home, monkeypatch):
    _hold(home, "m1", "first", NOW - 30)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": SID})))
    seen = {}

    class Out:
        def write(self, text):
            seen["states"] = _row_states(home, "m1")
            seen["text"] = seen.get("text", "") + text

        def flush(self):
            pass

    monkeypatch.setattr(sys, "stdout", Out())
    drain_mod.main()
    assert seen["states"] == [".claimed"] and "first" in seen["text"]
    assert _row_states(home, "m1") == [".hooked"]


def _call_request(thread=SID, tool="shell"):
    return json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {
        "name": "hook", "_meta": {"threadId": thread}, "arguments": {
            "event": {"hook_event_name": "PostToolUse", "session_id": SID, "tool_name": tool}}}}) + "\n"


def test_mcp_server_settles_only_after_the_reply_is_written(home, monkeypatch):
    monkeypatch.setenv("CODEX_THREAD_ID", SID)  # the server overlays this env var per call; setenv makes teardown undo it
    _hold(home, "m1", "GO from group-em", NOW - 5)
    server = _mcp_server()
    seen = {}

    class Out:
        def write(self, text):
            seen["states"] = _row_states(home, "m1")
            seen["text"] = text

        def flush(self):
            pass

    server.serve(io.StringIO(_call_request()), Out(), None)
    assert seen["states"] == [".claimed"] and "GO from group-em" in seen["text"]
    assert _row_states(home, "m1") == [".hooked"]
    assert [(r["msg_id"], r["event"]) for r in _journal(home)] == [("m1", "delivered-hook")]


def test_mcp_server_releases_the_claim_when_the_reply_cannot_be_written(home, monkeypatch):
    monkeypatch.setenv("CODEX_THREAD_ID", SID)
    _hold(home, "m1", "GO from group-em", NOW - 5)
    server = _mcp_server()

    class Broken:
        def write(self, _text):
            raise BrokenPipeError

        def flush(self):
            pass

    with pytest.raises(BrokenPipeError):
        server.serve(io.StringIO(_call_request()), Broken(), None)
    assert _row_states(home, "m1") == [".json"] and _journal(home) == []


def test_mcp_server_releases_the_claim_when_the_body_overruns_its_deadline(home, monkeypatch):
    monkeypatch.setenv("CODEX_THREAD_ID", SID)
    _hold(home, "m1", "GO from group-em", NOW - 5)
    server = _mcp_server()
    bridge = server._load("_coordinator_external_session", "coordinator-external-session.py")
    gate = threading.Event()
    monkeypatch.setattr(bridge, "_engine_root", lambda _args: Path("/engine"))
    monkeypatch.setattr(bridge, "handle", lambda *_a: gate.wait(5) and ({}, []))
    monkeypatch.setattr(server, "OTHER_DEADLINE_SECS", 0.2)
    try:
        out = server.answer_bounded({"hook_event_name": "PostToolUse", "session_id": SID, "tool_name": "close_agent"}, {"threadId": SID}, None)
    finally:
        gate.set()
    assert "no answer within" in out["systemMessage"] and "GO from group-em" not in json.dumps(out)
    assert _row_states(home, "m1") == [".json"] and server._UNSETTLED == [] and _journal(home) == []


def test_the_handed_suffix_is_named_and_the_two_optional_row_fields_round_trip():
    assert spool.HANDED_SUFFIX == ".handed"
    plain = spool.HeldRecord(msg_id="m1", sender="s", text="t", thread_id=SID, peer="p", received=5.0)
    assert "client_message_id" not in plain.to_row() and "reported_at" not in plain.to_row()  # an unset field is left out of the row
    full = spool.HeldRecord(msg_id="m1", sender="s", text="t", thread_id=SID, peer="p", received=5.0,
                            client_message_id="cid-1", reported_at=9.0)
    row = full.to_row()
    assert row["client_message_id"] == "cid-1" and row["reported_at"] == 9.0
    assert spool.HeldRecord.from_row(row) == full


def test_an_old_row_without_the_new_fields_still_loads_and_a_malformed_field_is_ignored():
    old = {"id": "m1", "sender": "s", "text": "t", "thread_id": SID, "peer": "p", "received": 5.0}
    loaded = spool.HeldRecord.from_row(old)
    assert loaded.client_message_id is None and loaded.reported_at is None and loaded.text == "t"
    bad = spool.HeldRecord.from_row({**old, "client_message_id": 7, "reported_at": "soon"})
    assert bad.client_message_id is None and bad.reported_at is None
