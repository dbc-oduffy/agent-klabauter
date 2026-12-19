"""A busy Grok is offered pending mail after a tool call, and the offer is proven before it counts as shown."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN))
from _unimatrix.adapters import grok as pg  # noqa: E402

SID = "01a1c000-0000-7000-8000-00000000d0d0"
OTHER = "01a1c000-0000-7000-8000-00000000d0d1"
FOREIGN = "01a1c000-0000-7000-8000-00000000d0d2"
OWN_RUN = "global/unimatrix-agent-mail:post_tool_use[0].hooks[0]"
FOREIGN_RUN = "global/some-other-plugin:post_tool_use[0].hooks[0]"


def _stop():
    spec = importlib.util.spec_from_file_location("unimatrix_grok_stop", BIN / "unimatrix-grok-stop.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    for key in ("GROK_SESSION_ID", "COORDINATOR_PARENT_SESSION_ID", "COORDINATOR_AGENT_WORKER",
                "COORDINATOR_AGENT_ROLE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(pg, "native_session_kind", lambda *a, **k: "headless")


def _home(tmp_path, rows=None):
    (tmp_path / "active_sessions.json").write_text(
        json.dumps(rows if rows is not None else [{"session_id": SID, "pid": os.getpid(), "cwd": str(tmp_path)}]),
        encoding="utf-8")
    return tmp_path


def _queue(home, text, sid=SID):
    msg_id = os.urandom(16).hex()
    pending = pg.inbox_root(home, sid) / "pending"
    pending.mkdir(parents=True, exist_ok=True)
    record = {"msg_id": msg_id, "role": "agent", "text": text, "sender": "peer", "queued_at": time.time()}
    (pending / f"{msg_id}.json").write_text(json.dumps(record), encoding="utf-8")
    return msg_id


def _pending(home, sid=SID):
    return sorted(p.stem for p in (pg.inbox_root(home, sid) / "pending").glob("*.json"))


def _shown(home, sid=SID):
    path = pg.inbox_root(home, sid) / "shown.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.is_file() else []


def _tool_payload(tool_use_id="t1", sid=SID, **extra):
    return {"hookEventName": "post_tool_use", "sessionId": sid, "toolUseId": tool_use_id, "toolName": "bash", **extra}


def _row(update, at, agent=False):
    row = {"timestamp_us": int(at * 1e6), "method": "_x.ai/session/update",
           "params": {"sessionId": SID, "update": update}}
    if agent:
        row["params"]["_meta"] = {"agentTimestampMs": int(at * 1e3)}
    return row


def own_run(at, status="success", name=OWN_RUN):
    return _row({"sessionUpdate": "hook_execution", "event_name": "post_tool_use", "tool_name": "bash",
                 "runs": [{"name": name, "status": {"status": status}}]}, at)


def agent(at):
    return _row({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "x"}}, at, agent=True)


def boundary(at, kind="turn_completed"):
    if kind == "turn_completed":
        return _row({"sessionUpdate": "turn_completed"}, at)
    return _row({"sessionUpdate": "hook_execution", "event_name": "user_prompt_submit", "runs": []}, at)


def _write_updates(home, rows, sid=SID, cwd=None):
    path = pg.session_updates_path(home, cwd or str(home), sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _offer(home, text="hello", tool_use_id="t1"):
    """Queue one message and offer it through the hook at a fixed past time; returns (msg_id, at)."""
    mid = _queue(home, text)
    at = time.time() - 100
    assert pg.offer_tool_mail(home, SID, tool_use_id, at=at) == pg.shown_line(text)
    return mid, at


def test_a_post_tool_payload_with_mail_prints_the_display_line_as_additional_context(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path)
    monkeypatch.setenv("GROK_HOME", str(home))
    _queue(home, "reply with the nonce")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_tool_payload())))
    assert _stop().main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert out["hookSpecificOutput"]["additionalContext"] == pg.shown_line("reply with the nonce")
    assert len(_pending(home)) == 1


def test_two_concurrent_post_tool_calls_offer_a_message_once(tmp_path):
    home = _home(tmp_path)
    _queue(home, "only once")
    stop = _stop()
    results, gate = [], threading.Barrier(2)

    def call(tool_use_id):
        gate.wait()
        results.append(stop.decide_tool(_tool_payload(tool_use_id), home=home))

    threads = [threading.Thread(target=call, args=(f"t{i}",)) for i in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(r is None for r in results) == [False, True]
    entries = json.loads((pg.inbox_root(home, SID) / "tool-offers.json").read_text(encoding="utf-8"))
    assert len(entries) == 1 and entries[0]["session_id"] == SID and entries[0]["tool_use_id"] in {"t0", "t1"}


def test_mail_stays_pending_until_updates_prove_an_agent_update_followed_the_hook_run(tmp_path):
    home = _home(tmp_path)
    mid, at = _offer(home)
    assert pg.confirm_tool_offers(home, SID) == [] and _pending(home) == [mid] and _shown(home) == []
    _write_updates(home, [own_run(at + 1)])
    assert pg.confirm_tool_offers(home, SID) == [] and _pending(home) == [mid]
    _write_updates(home, [own_run(at + 1), agent(at + 2)])
    assert pg.confirm_tool_offers(home, SID) == [mid]
    assert _pending(home) == [] and _shown(home)[0]["msg_id"] == mid
    assert not (pg.inbox_root(home, SID) / "tool-offers.json").exists()


def test_an_offer_whose_turn_was_cancelled_is_offered_again_at_the_next_stop(tmp_path):
    home = _home(tmp_path)
    mid, _at = _offer(home, "cancelled")
    decision = _stop().decide({"promptId": "p2", "session_id": SID}, home=home)
    assert decision == {"decision": "block", "reason": pg.shown_line("cancelled")}
    assert _pending(home) == [mid] and _shown(home) == []
    assert not (pg.inbox_root(home, SID) / "tool-offers.json").exists()


def test_a_stop_proves_a_tool_offer_without_the_continuing_shortcut(tmp_path):
    home = _home(tmp_path)
    mid, at = _offer(home, "proven by log")
    _write_updates(home, [own_run(at + 1), agent(at + 2)])
    assert _stop().decide({"promptId": "p2", "stopHookActive": True, "session_id": SID}, home=home) is None
    assert _shown(home)[0]["msg_id"] == mid and _pending(home) == []


def test_a_continuing_stop_never_proves_a_tool_offer(tmp_path):
    home = _home(tmp_path)
    mid, _at = _offer(home, "not proven")
    decision = _stop().decide({"promptId": "p2", "stopHookActive": True, "session_id": SID}, home=home)
    assert decision is not None and _shown(home) == [] and _pending(home) == [mid]


def test_a_later_post_tool_call_marks_a_proven_offer_shown_and_keeps_an_unproven_one(tmp_path):
    home = _home(tmp_path)
    first = _queue(home, "first")
    at1 = time.time() - 100
    pg.offer_tool_mail(home, SID, "t1", at=at1)
    second = _queue(home, "second")
    at2 = time.time() - 50
    pg.offer_tool_mail(home, SID, "t2", at=at2)
    _write_updates(home, [own_run(at1 + 1), agent(at1 + 2)])
    third = _queue(home, "third")
    out = _stop().decide_tool(_tool_payload("t3"), home=home)
    assert out["hookSpecificOutput"]["additionalContext"] == pg.shown_line("third")
    assert [row["msg_id"] for row in _shown(home)] == [first]
    entries = json.loads((pg.inbox_root(home, SID) / "tool-offers.json").read_text(encoding="utf-8"))
    assert sorted(e["tool_use_id"] for e in entries) == ["t2", "t3"]
    assert _pending(home) == sorted([second, third])


def test_mail_a_stop_just_offered_is_not_offered_again_by_a_tool_call(tmp_path):
    home = _home(tmp_path)
    _queue(home, "stop offered")
    assert _stop().decide({"promptId": "p1", "session_id": SID}, home=home) is not None
    assert _stop().decide_tool(_tool_payload("t1"), home=home) is None


def test_a_subagent_a_worker_and_an_empty_inbox_print_nothing(tmp_path, monkeypatch):
    home = _home(tmp_path)
    stop = _stop()
    assert stop.decide_tool(_tool_payload(), home=home) is None
    _queue(home, "waiting")
    assert stop.decide_tool(_tool_payload(subagentType="explore"), home=home) is None
    monkeypatch.setenv("COORDINATOR_AGENT_WORKER", "1")
    assert stop.decide_tool(_tool_payload(), home=home) is None
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER")
    assert stop.decide_tool(_tool_payload(), home=home) is not None


def test_an_empty_inbox_never_imports_the_adapter(tmp_path):
    (tmp_path / "active_sessions.json").write_text("[]", encoding="utf-8")
    code = ("import importlib.util, sys\n"
            f"spec = importlib.util.spec_from_file_location('s', {str(BIN / 'unimatrix-grok-stop.py')!r})\n"
            "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n"
            f"out = mod.decide_tool({_tool_payload()!r}, home={str(tmp_path)!r})\n"
            "print(out is None, '_unimatrix.adapters.grok' in sys.modules)\n")
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.stdout.split() == ["True", "False"], done.stderr


def test_mail_in_another_session_of_the_same_process_is_offered(tmp_path):
    home = _home(tmp_path, [{"session_id": SID, "pid": os.getpid(), "cwd": str(tmp_path)},
                            {"session_id": OTHER, "pid": os.getpid(), "cwd": str(tmp_path)}])
    _queue(home, "shared inbox", sid=OTHER)
    assert _stop().decide_tool(_tool_payload(), home=home) is not None


def test_a_message_over_the_cap_waits_for_the_stop_and_the_rest_is_offered(tmp_path):
    home = _home(tmp_path)
    big = _queue(home, "x" * 9_500)
    small = _queue(home, "small")
    out = _stop().decide_tool(_tool_payload(), home=home)
    assert out["hookSpecificOutput"]["additionalContext"] == pg.shown_line("small")
    assert big in _pending(home) and small in _pending(home)
    assert len(pg.offer_mail(home, SID, "p1")) > 9_000


def test_the_offer_text_stays_within_the_cap(tmp_path):
    home = _home(tmp_path)
    for i in range(10):
        _queue(home, f"{i} " + "y" * 2_000)
    text = pg.offer_tool_mail(home, SID, "t1")
    assert text is not None and len(text) <= pg.TOOL_OFFER_MAX_CHARS


@pytest.mark.parametrize("name,rows", [
    ("another plugin's run only", lambda at: [own_run(at + 1, name=FOREIGN_RUN), agent(at + 2)]),
    ("an own run older than the offer", lambda at: [own_run(at - 1), agent(at + 2)]),
    ("a parallel success beside an own failure",
     lambda at: [own_run(at + 1, "failed"), own_run(at + 1.1), agent(at + 2)]),
    ("no agent update after the run", lambda at: [own_run(at + 1)]),
    ("a turn boundary before the agent update", lambda at: [own_run(at + 1), boundary(at + 1.5), agent(at + 2)]),
    ("a prompt submit before the agent update",
     lambda at: [own_run(at + 1), boundary(at + 1.5, "submit"), agent(at + 2)]),
    ("an agent update before any own run", lambda at: [agent(at + 0.5), own_run(at + 1), agent(at + 2)]),
])
def test_rows_that_do_not_prove_the_offer_leave_it_outstanding(tmp_path, name, rows):
    home = _home(tmp_path)
    mid, at = _offer(home)
    _write_updates(home, rows(at))
    assert pg.confirm_tool_offers(home, SID) == [], name
    assert _pending(home) == [mid] and _shown(home) == []
    assert (pg.inbox_root(home, SID) / "tool-offers.json").exists()


def test_a_run_logged_for_another_session_of_the_process_does_not_prove_the_offer(tmp_path):
    home = _home(tmp_path, [{"session_id": SID, "pid": os.getpid(), "cwd": str(tmp_path)},
                            {"session_id": FOREIGN, "pid": os.getpid(), "cwd": str(tmp_path)}])
    mid, at = _offer(home)
    _write_updates(home, [own_run(at + 1), agent(at + 2)], sid=FOREIGN)
    assert pg.confirm_tool_offers(home, SID) == [] and _pending(home) == [mid]


def test_a_row_without_a_time_is_unproven(tmp_path):
    home = _home(tmp_path)
    mid, at = _offer(home)
    bare = {"params": {"update": {"sessionUpdate": "agent_message_chunk"}}}
    _write_updates(home, [own_run(at + 1), bare])
    assert pg.confirm_tool_offers(home, SID) == [] and _pending(home) == [mid]


def test_the_proof_falls_back_to_the_agent_timestamp_in_meta(tmp_path):
    home = _home(tmp_path)
    mid, at = _offer(home)
    late = agent(at + 2)
    del late["timestamp_us"]
    _write_updates(home, [own_run(at + 1), late])
    assert pg.confirm_tool_offers(home, SID) == [mid]
