"""The drain over held (queued) entries: skip until ready, rehold without a failure, fire as the recorded driver, survive failed launches."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, held, record
from coordinator_core.ops.dispatch_emit import blocker_check
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, write_run_stage_at
from coordinator_core.ops.workflow_fire import authority, headless_em_grant, queue_grant
from coordinator_core.ops.workflow_fire import fire as fire_registry
from coordinator_core.ops.workflow_fire import headless

BLOCKER = {"kind": "run_end", "ref": "ask-20261104T090000-aaaaaa"}
PRINCIPAL = {"session_id": "sess1", "role": "em", "grant_verified": False}


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(drain, "_gem_session", lambda: None)
    monkeypatch.setattr(drain, "_default_fire", lambda root, run_id: {"fire_id": "default-" + run_id, "state": "running"})
    state ={"state": blocker_check.LIVE}
    monkeypatch.setattr(blocker_check, "evaluate", lambda root, blocker: blocker_check.Verdict(state["state"], {}))
    return state


@pytest.fixture
def gate(_isolated):
    return _isolated


def _counts(**kw):
    return {"minted": 0, "skipped": 0, "failed": 0, "notified": 0, "coalesced": 0, "withdrawn": 0, **kw}


class Engine:
    """Stands in for the submit hook: mints a run, writes its submission record and a real script."""

    def __init__(self, root):
        self.root, self.calls, self.rehold = root, 0, None

    def __call__(self, payload):
        self.calls += 1
        if self.rehold:
            held.rehold(self.rehold, on_blocker_dead="surface")
            return {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "QUEUED as x"}}
        run_id = f"ask-20261104T14{self.calls:04d}-{self.calls:06x}"
        sub = self.root / RUN_DIR_ROOT / run_id
        sub.mkdir(parents=True, exist_ok=True)
        (sub / "submission.json").write_text(
            json.dumps({"run_id": run_id, "session_id": payload["session_id"], "tool_use_id": payload.get("tool_use_id")}),
            encoding="utf-8",
        )
        script = self.root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
        script.write_text("// script " + run_id, encoding="utf-8")
        return {
            "hookSpecificOutput": {
                "permissionDecision": "allow",
                "updatedInput": {"scriptPath": str(script), "args": {"runToken": "t"}},
                "permissionDecisionReason": f"Submitted to the engine as run {run_id}.",
                "additionalContext": f"Submitted to the engine as run {run_id}.",
            }
        }


def _grant_for(root, fire):
    """A callback issuing a real queue grant for the principal the `fire` spec names; None for a spec with none."""
    if not (fire and fire.get("principal")):
        return None
    who = fire["principal"]
    principal = authority.Principal(who["session_id"], who["role"], {}, bool(who.get("grant_verified")))
    return lambda raw: queue_grant.issue(principal, hashlib.sha256(raw).hexdigest(), fire, repo_root=str(root))


def _hold(root, fire=None, tuid="tu1", grant=True):
    payload = {"tool_name": "Workflow", "session_id": "sess1", "tool_use_id": tuid, "tool_input": {"name": "ask", "args": {"ask": tuid}}}
    return held.hold(
        root, payload, [BLOCKER], session_id="sess1", tool_use_id=tuid, fire=fire, grant=_grant_for(root, fire) if grant else None
    )


def _spec(backend="codex", **extra):
    return {"backend": backend, "executor": "headless", "notify_to": "peer", "caller_session_id": "sess1",
            "private_engine": None, "start": True, "principal": dict(PRINCIPAL), **extra}


def _read(root, sid, suffix):
    return record.read_entry(record.entry_path(str(root), sid, suffix))[0]


def _notices(root, session="sess1"):
    path = root / ".coordinator-local" / "ask-spool" / "notices" / f"{session}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class Start:
    """Stands in for `headless.start`: raises for the first `fail` calls, then answers a running fire."""

    def __init__(self, fail=0, reply=None, exc=None):
        self.calls, self.fail, self.reply, self.exc = [], fail, reply, exc

    def __call__(self, script_path, **kw):
        self.calls.append({"script_path": script_path, **kw})
        if len(self.calls) <= self.fail:
            raise self.exc or TimeoutError("launch timed out")
        if self.reply is not None:
            return self.reply
        return {"fire_id": f"fire-{len(self.calls)}", "state": "running", "notify_to": "peer"}


def test_a_held_entry_is_not_claimed_counted_or_noticed_until_its_blocker_clears(tmp_path, gate):
    sid = _hold(tmp_path)
    engine = Engine(tmp_path)
    assert drain.run(str(tmp_path), evaluate=engine) == _counts()
    assert engine.calls == 0 and _notices(tmp_path) == []
    assert "attempts" not in _read(tmp_path, sid, record.PENDING_SUFFIX)
    gate["state"] = blocker_check.CLEARED
    assert drain.run(str(tmp_path), evaluate=engine) == _counts(minted=1, notified=1)
    minted = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert minted["released"] is True and engine.calls == 1


def test_a_mint_that_reholds_rewrites_the_header_once_and_counts_no_failure(tmp_path, gate):
    gate["state"] = blocker_check.CLEARED
    sid = _hold(tmp_path)
    engine = Engine(tmp_path)
    engine.rehold = [{"kind": "run_end", "ref": "ask-20261104T100000-bbbbbb"}]
    gate["state"] = blocker_check.CLEARED
    assert drain.run(str(tmp_path), evaluate=engine) == _counts()
    header = _read(tmp_path, sid, record.PENDING_SUFFIX)
    assert header["typed_blockers"][0]["ref"] == "ask-20261104T100000-bbbbbb"
    assert "attempts" not in header and header["released"] is True
    assert [s for s, _ in held.held_entries(str(tmp_path))] == [sid] and _notices(tmp_path) == []
    assert engine.calls == 1
    gate["state"] = blocker_check.LIVE
    drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 1


def test_a_drained_unheld_entry_meeting_an_overlap_becomes_held_under_its_own_id(tmp_path, gate):
    sid, _ = record.spool_ask(
        str(tmp_path), json.dumps({"session_id": "sess1", "tool_use_id": "tu9", "tool_input": {"name": "ask"}}).encode(),
        session_id="sess1", tool_use_id="tu9", reason="engine_unreachable",
    )
    engine = Engine(tmp_path)
    engine.rehold = [dict(BLOCKER)]
    assert drain.run(str(tmp_path), evaluate=engine) == _counts()
    header = _read(tmp_path, sid, record.PENDING_SUFFIX)
    assert header["queued"] is True and "attempts" not in header and record.list_pending(str(tmp_path)) == [sid]


@pytest.mark.parametrize("backend", ["codex", "muse"])
def test_a_drained_entry_fires_through_headless_start_as_the_recorded_principal(tmp_path, gate, monkeypatch, backend):
    gate["state"] = blocker_check.CLEARED
    start = Start()
    monkeypatch.setattr(headless, "start", start)
    sid = _hold(tmp_path, fire=_spec(backend))
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    assert len(start.calls) == 1
    call = start.calls[0]
    assert call["backend"] == backend and call["caller_session_id"] == "sess1" and call["notify_to"] == "peer"
    assert call["args"] == {"runToken": "t"}
    minted = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert minted["fired"] == "fire-1" and not os.path.exists(drain._retry_path(str(tmp_path), sid))
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    assert len(start.calls) == 1


def test_a_start_false_entry_mints_and_is_never_fired(tmp_path, gate, monkeypatch):
    gate["state"] = blocker_check.CLEARED
    start = Start()
    monkeypatch.setattr(headless, "start", start)
    sid = _hold(tmp_path, fire={"start": False, "backend": "codex", "executor": "headless"})
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    assert start.calls == [] and "minted_here" not in _read(tmp_path, sid, record.MINTED_SUFFIX)


def test_thirty_five_timed_out_launches_then_a_success_fire_exactly_once_and_no_sweep_halts_it(tmp_path, gate, monkeypatch):
    gate["state"] = blocker_check.CLEARED
    start = Start(fail=35)
    monkeypatch.setattr(headless, "start", start)
    swept: list = []
    sid = _hold(tmp_path, fire=_spec())
    engine = Engine(tmp_path)
    moment = time.time()
    drain.run(str(tmp_path), evaluate=engine, now=moment, fire=lambda r, i: swept.append(i))
    run_id = _read(tmp_path, sid, record.MINTED_SUFFIX)["run_id"]
    stage_dir = tmp_path / RECORD_DIR_ROOT / run_id
    stage_dir.mkdir(parents=True, exist_ok=True)
    write_run_stage_at(stage_dir, "minted", session_id="sess1")
    for _ in range(35):
        moment += 301.0
        os.utime(stage_dir, (moment - 5000, moment - 5000))
        drain.run(str(tmp_path), evaluate=engine, now=moment, fire=lambda r, i: swept.append(i))
    assert len(start.calls) == 36
    header = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert header["fired"] == "fire-36" and header["fire_attempts"] == 36 and "fire_failed" not in header
    assert not (stage_dir / "halted.json").exists() and swept == [] and engine.calls == 1
    assert not os.path.exists(drain._retry_path(str(tmp_path), sid))


def test_a_failed_fire_keeps_the_entry_and_stamps_fire_failed_with_a_doubling_next_attempt(tmp_path, gate, monkeypatch):
    gate["state"] = blocker_check.CLEARED
    start = Start(fail=3)
    monkeypatch.setattr(headless, "start", start)
    sid = _hold(tmp_path, fire=_spec())
    moment = time.time()
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), now=moment)
    first = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert first["fire_failed"].startswith("fire_preflight_failed") and first["next_attempt_at"] == moment + 30.0
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), now=moment + 10.0)
    assert len(start.calls) == 1
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), now=moment + 31.0)
    assert _read(tmp_path, sid, record.MINTED_SUFFIX)["next_attempt_at"] == moment + 31.0 + 60.0
    assert [drain._backoff(n) for n in (1, 2, 3, 4, 5, 60)] == [30.0, 60.0, 120.0, 240.0, 300.0, 300.0]


@pytest.mark.parametrize(
    "reply",
    [{"refused": "bad-request", "reason": "no"}, {"state": "exited", "execution_started": False, "fire_id": "f"}, {"state": "running"}],
)
def test_a_refused_unstarted_or_idless_fire_is_a_failure_not_a_fire(tmp_path, gate, monkeypatch, reply):
    gate["state"] = blocker_check.CLEARED
    monkeypatch.setattr(headless, "start", Start(reply=reply))
    sid = _hold(tmp_path, fire=_spec())
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    header = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert "fired" not in header and header["fire_failed"] and os.path.exists(drain._retry_path(str(tmp_path), sid))


def test_a_spawn_indeterminate_is_reconciled_against_the_fire_registry_before_another_fire(tmp_path, gate, monkeypatch):
    from coordinator_core.warm.sandboxed_spawn import SpawnIndeterminate

    gate["state"] = blocker_check.CLEARED
    start = Start(fail=1, exc=SpawnIndeterminate("r", {"message": "unanswered"}))
    monkeypatch.setattr(headless, "start", start)
    sid = _hold(tmp_path, fire=_spec())
    moment = time.time()
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), now=moment)
    header = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert header["fire_indeterminate"] is True and header["fire_failed"].startswith("fire_indeterminate")
    registered = {"fire_id": "reg1", "sha256": header["sha256"], "script_path": header["script_path"], "state": "running"}
    monkeypatch.setattr(fire_registry, "_registry_dir", lambda cwd=None: tmp_path)
    monkeypatch.setattr(fire_registry, "_list_records", lambda directory: [registered])
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), now=moment + 31.0)
    assert len(start.calls) == 1 and _read(tmp_path, sid, record.MINTED_SUFFIX)["fired"] == "reg1"


def test_a_retrying_entry_whose_run_was_halted_returns_to_pending_and_mints_afresh(tmp_path, gate, monkeypatch):
    gate["state"] = blocker_check.CLEARED
    start = Start(fail=1)
    monkeypatch.setattr(headless, "start", start)
    sid = _hold(tmp_path, fire=_spec())
    moment = time.time()
    engine = Engine(tmp_path)
    drain.run(str(tmp_path), evaluate=engine, now=moment)
    old = _read(tmp_path, sid, record.MINTED_SUFFIX)["run_id"]
    halted = tmp_path / RECORD_DIR_ROOT / old
    halted.mkdir(parents=True, exist_ok=True)
    (halted / "halted.json").write_text(json.dumps({"status": "halted", "halted": "x"}), encoding="utf-8")
    drain.run(str(tmp_path), evaluate=engine, now=moment + 31.0)
    pending = _read(tmp_path, sid, record.PENDING_SUFFIX)
    assert "run_id" not in pending and "fired" not in pending and not os.path.exists(drain._retry_path(str(tmp_path), sid))
    assert "spool_id" not in json.loads((tmp_path / RUN_DIR_ROOT / old / "submission.json").read_text(encoding="utf-8"))
    drain.run(str(tmp_path), evaluate=engine, now=moment + 32.0)
    fresh = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert fresh["run_id"] != old and fresh["fired"] == "fire-2" and engine.calls == 2


def test_a_retrying_entry_whose_token_outlived_its_ttl_mints_afresh(tmp_path, gate, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_token

    gate["state"] = blocker_check.CLEARED
    monkeypatch.setattr(headless, "start", Start(fail=1))
    sid = _hold(tmp_path, fire=_spec())
    moment = time.time()
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), now=moment)
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), now=moment + run_token.TTL_SECONDS + 100.0)
    assert "run_id" not in _read(tmp_path, sid, record.PENDING_SUFFIX)


def test_a_queued_entry_is_never_withdrawn_unfireable_except_for_a_run_another_session_drives():
    base = {"queued": True, "attempts": 500, "spooled_at": 1.0, "last_error": "TimeoutError: x"}
    assert drain._is_unfireable({**base, "queued": False}) is True
    assert drain._is_unfireable(base) is False
    assert drain._is_unfireable({**base, "last_error": "the run is driven by session abc"}) is True


def test_a_failed_mint_of_a_queued_entry_retries_on_the_backoff_and_notices_the_g_em(tmp_path, gate, monkeypatch):
    gate["state"] = blocker_check.CLEARED
    monkeypatch.setattr(drain, "_gem_session", lambda: "gem-sess")
    sid = _hold(tmp_path)

    def refuse(payload):
        return {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "HandoverPending"}}

    moment = time.time()
    assert drain.run(str(tmp_path), evaluate=refuse, now=moment)["failed"] == 1
    header = _read(tmp_path, sid, record.PENDING_SUFFIX)
    assert header["attempts"] == 1 and header["next_attempt_at"] >= moment + 29.0
    assert drain.run(str(tmp_path), evaluate=refuse, now=moment + 5.0) == _counts()
    assert _read(tmp_path, sid, record.PENDING_SUFFIX)["attempts"] == 1


def _edit(root, sid, suffix, change):
    path = record.entry_path(str(root), sid, suffix)
    header, payload = record.read_entry(path)
    drain._rewrite(path, change(header), payload)


def _edit_payload(root, sid, suffix, text):
    path = record.entry_path(str(root), sid, suffix)
    header, payload = record.read_entry(path)
    drain._rewrite(path, header, payload + text)


def _fire_edit(**fields):
    return lambda header: {**header, "fire": {**header["fire"], **fields}}


@pytest.mark.parametrize(
    "tamper",
    [
        _fire_edit(principal={**PRINCIPAL, "role": "workflow-agent"}),
        _fire_edit(principal={**PRINCIPAL, "grant_verified": True}),
        _fire_edit(backend="muse"),
        _fire_edit(notify_to="elsewhere"),
    ],
)
def test_an_entry_whose_principal_or_spec_was_edited_in_the_spool_launches_nothing(tmp_path, gate, monkeypatch, tamper):
    gate["state"] = blocker_check.CLEARED
    start = Start()
    monkeypatch.setattr(headless, "start", start)
    sid = _hold(tmp_path, fire=_spec())
    _edit(tmp_path, sid, record.PENDING_SUFFIX, tamper)
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), now=time.time())
    header = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert start.calls == [] and "fired" not in header and "grant does not verify" in header["fire_failed"]


def test_an_entry_whose_payload_was_edited_in_the_spool_launches_nothing(tmp_path, gate, monkeypatch):
    gate["state"] = blocker_check.CLEARED
    start = Start()
    monkeypatch.setattr(headless, "start", start)
    sid = _hold(tmp_path, fire=_spec())
    _edit_payload(tmp_path, sid, record.PENDING_SUFFIX, b" ")
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), now=time.time())
    assert start.calls == [] and "grant does not verify" in _read(tmp_path, sid, record.MINTED_SUFFIX)["fire_failed"]


def test_an_entry_held_with_no_grant_launches_nothing(tmp_path, gate, monkeypatch):
    gate["state"] = blocker_check.CLEARED
    start = Start()
    monkeypatch.setattr(headless, "start", start)
    sid = _hold(tmp_path, fire=_spec(), grant=False)
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), now=time.time())
    assert start.calls == [] and "grant does not verify" in _read(tmp_path, sid, record.MINTED_SUFFIX)["fire_failed"]


@pytest.mark.parametrize("key", ["script_path", "run_id", "fire_args"])
def test_a_minted_entry_whose_bound_mint_values_were_edited_launches_nothing(tmp_path, gate, monkeypatch, key):
    gate["state"] = blocker_check.CLEARED
    start = Start(fail=1)
    monkeypatch.setattr(headless, "start", start)
    sid = _hold(tmp_path, fire=_spec())
    moment = time.time()
    engine = Engine(tmp_path)
    drain.run(str(tmp_path), evaluate=engine, now=moment)
    assert len(start.calls) == 1
    other = {"script_path": str(tmp_path / "other.mjs"), "run_id": "ask-20261104T090000-zzzzzz", "fire_args": {"runToken": "x"}}
    (tmp_path / "other.mjs").write_text("// other", encoding="utf-8")
    run_id = _read(tmp_path, sid, record.MINTED_SUFFIX)["run_id"]
    _edit(tmp_path, sid, record.MINTED_SUFFIX, lambda h: {**h, key: other[key]})
    if key == "run_id":
        (tmp_path / RUN_DIR_ROOT / f"{other[key]}.workflow.mjs").write_text("// z", encoding="utf-8")
    drain.run(str(tmp_path), evaluate=engine, now=moment + 31.0)
    assert len(start.calls) == 1 and run_id


def test_an_entry_whose_headless_grant_was_withdrawn_before_the_fire_launches_nothing(tmp_path, gate, monkeypatch):
    gate["state"] = blocker_check.CLEARED
    start = Start()
    monkeypatch.setattr(headless, "start", start)
    headless_em_grant.write_headless_em_grant("sess1", "codex")
    verified = {"session_id": "sess1", "role": "unknown", "grant_verified": True}
    sid = _hold(tmp_path, fire=_spec(principal=verified))
    headless_em_grant.grant_path("sess1").unlink()
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), now=time.time())
    assert start.calls == [] and "grant does not verify" in _read(tmp_path, sid, record.MINTED_SUFFIX)["fire_failed"]


def test_a_granted_headless_entry_fires_with_no_session_alive_and_revokes_its_grant(tmp_path, gate, monkeypatch):
    gate["state"] = blocker_check.CLEARED
    start = Start()
    monkeypatch.setattr(headless, "start", start)
    headless_em_grant.write_headless_em_grant("sess1", "muse")
    verified = {"session_id": "sess1", "role": "unknown", "grant_verified": True}
    sid = _hold(tmp_path, fire=_spec("muse", principal=verified))
    token = _read(tmp_path, sid, record.PENDING_SUFFIX)["fire"]["token"]
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), now=time.time())
    assert len(start.calls) == 1 and start.calls[0]["backend"] == "muse"
    assert not queue_grant._grant_file(token).exists()


def test_a_twin_resubmitted_under_another_tool_use_id_keeps_one_entry_and_fires_once(tmp_path, gate, monkeypatch):
    gate["state"] = blocker_check.CLEARED
    start = Start()
    monkeypatch.setattr(headless, "start", start)
    first = _hold(tmp_path, fire=_spec(), tuid="tu1")
    payload = {"tool_name": "Workflow", "session_id": "sess1", "tool_use_id": "tu2", "tool_input": {"name": "ask", "args": {"ask": "tu1"}}}
    again = held.hold(tmp_path, payload, [BLOCKER], session_id="sess1", tool_use_id="tu2", fire=_spec(), grant=_grant_for(tmp_path, _spec()))
    assert again == first and record.list_pending(str(tmp_path)) == [first]
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), now=time.time())
    assert len(start.calls) == 1


def test_a_spec_bearing_twin_with_no_verifying_grant_takes_the_callers_spec_and_a_new_grant(tmp_path, gate, monkeypatch):
    first = _hold(tmp_path, fire=_spec(), grant=False)
    assert "token" not in _read(tmp_path, first, record.PENDING_SUFFIX)["fire"]
    again = _hold(tmp_path, fire=_spec(), grant=True)
    assert again == first
    stored = _read(tmp_path, first, record.PENDING_SUFFIX)["fire"]
    _, payload = record.read_entry(record.entry_path(str(tmp_path), first))
    assert queue_grant.verify(stored, hashlib.sha256(payload).hexdigest(), str(tmp_path))
    kept = _hold(tmp_path, fire=_spec(), grant=True)
    assert kept == first and _read(tmp_path, first, record.PENDING_SUFFIX)["fire"]["token"] == stored["token"]


_RUN = "ask-20261129T211524-d9664c"


def _hold_refire(root):
    payload = {
        "tool_name": "Workflow", "session_id": "pending-oracle", "tool_use_id": "tu-refire",
        "tool_input": {"name": "ask", "args": {"resume_run_id": _RUN}},
    }
    (root / "scratch" / "warp" / _RUN).mkdir(parents=True, exist_ok=True)
    return held.hold(root, payload, [BLOCKER], session_id="pending-oracle", tool_use_id="tu-refire")


def _tick_refused(root, reason):
    def refuse(payload):
        return {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": reason}}

    ticks = []
    drain.held_tick([root], lambda r: ticks.append(drain.run(str(r), evaluate=refuse)))
    assert ticks, "the held refire was never kicked"
    return ticks[0]


def _gem_elsewhere(monkeypatch, tmp_path):
    from coordinator_core.group_em import gem_home

    monkeypatch.setattr(drain, "_gem_session", lambda: "other-repo-sess")
    monkeypatch.setattr(
        gem_home, "gem_holder", lambda: {"session_id": "other-repo-sess", "repo_root": str(tmp_path.parent / "example-stats-repo"), "live": True}
    )


@pytest.mark.parametrize("reason", ["LockTimeout: engine busy", "the run is driven by session abc"])
def test_a_refused_refire_notifies_no_unrelated_live_session_and_the_label_inbox_stays_empty(tmp_path, gate, monkeypatch, reason):
    from coordinator_core.ops.dispatch_emit import run_token

    gate["state"] = blocker_check.CLEARED
    monkeypatch.setattr(run_token, "_read_rec", lambda root, run_id, **kw: None)
    _gem_elsewhere(monkeypatch, tmp_path)
    _hold_refire(tmp_path)
    _tick_refused(tmp_path, reason)
    notices = tmp_path / ".coordinator-local" / "ask-spool" / "notices"
    assert not notices.exists() or list(notices.iterdir()) == []


@pytest.mark.parametrize("reason", ["LockTimeout: engine busy", "the run is driven by session abc"])
def test_a_refused_refire_notice_is_addressed_to_the_run_owner_in_the_spools_own_repo(tmp_path, gate, monkeypatch, reason):
    from coordinator_core.ops.dispatch_emit import run_token

    gate["state"] = blocker_check.CLEARED
    monkeypatch.setattr(run_token, "_read_rec", lambda root, run_id, **kw: {"run_id": run_id, "session_id": "sess-owner"})
    _gem_elsewhere(monkeypatch, tmp_path)
    sid = _hold_refire(tmp_path)
    counts = _tick_refused(tmp_path, reason)
    assert counts["notified"] == 1
    (note,) = _notices(tmp_path, "sess-owner")
    assert note["spool_id"] == sid and note["status"] == ("withdrawn" if "driven" in reason else "failed")
    assert _notices(tmp_path, "pending-oracle") == [] and _notices(tmp_path, "other-repo-sess") == []


def test_a_refused_refire_with_no_owner_still_notifies_a_g_em_serving_the_spools_own_repo(tmp_path, gate, monkeypatch):
    from coordinator_core.group_em import gem_home
    from coordinator_core.ops.dispatch_emit import run_token

    gate["state"] = blocker_check.CLEARED
    monkeypatch.setattr(run_token, "_read_rec", lambda root, run_id, **kw: None)
    monkeypatch.setattr(drain, "_gem_session", lambda: "gem-sess")
    monkeypatch.setattr(gem_home, "gem_holder", lambda: {"session_id": "gem-sess", "repo_root": str(tmp_path), "live": True})
    sid = _hold_refire(tmp_path)
    _tick_refused(tmp_path, "LockTimeout: engine busy")
    (note,) = _notices(tmp_path, "gem-sess")
    assert note["spool_id"] == sid and note["status"] == "failed"
