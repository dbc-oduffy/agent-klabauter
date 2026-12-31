"""The drain over held (queued) entries: skip until ready, rehold without a failure, fire as the recorded driver, survive failed launches."""

from __future__ import annotations

import subprocess
import hashlib
import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, held, record
from coordinator_core.testing import git_setup
from coordinator_core.hooks.postuse_advisory_dispatch import _ask_spool_notice_sync
from coordinator_core.ops.dispatch_emit import blocker_check, requirements_ledger
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, write_run_stage_at
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head
from coordinator_core.ops.workflow_fire import authority, headless_em_grant, queue_grant
from coordinator_core.ops.workflow_fire import fire as fire_registry
from coordinator_core.ops.workflow_fire import headless

BLOCKER = {"kind": "run_end", "ref": "ask-20261104T090000-aaaaaa"}
PRINCIPAL = {"session_id": "sess1", "role": "em", "grant_verified": False}
_evaluate_blocker = blocker_check.evaluate
_default_fire = drain._default_fire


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
        queued = payload.get("queue_fire") or {}
        route = queued.get("verified_em_route")
        if route:
            requirements_ledger.start(self.root, run_id, session_id=payload["session_id"], verified_em_route=route)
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
    route = {"version": 1, "provider": backend, "session_id": PRINCIPAL["session_id"]}
    return {"backend": backend, "executor": "headless", "notify_to": "peer", "caller_session_id": "sess1",
            "verified_em_route": route,
            "private_engine": None, "start": True, "principal": dict(PRINCIPAL), **extra}


def _read(root, sid, suffix):
    return record.read_entry(record.entry_path(str(root), sid, suffix))[0]


def _notices(root, session="sess1"):
    path = root / ".coordinator-local" / "ask-spool" / "notices" / f"{session}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class Start:
    """Stand in for the headless adapter and publish its durable startup evidence."""

    def __init__(self, fail=0, reply=None, exc=None):
        self.calls, self.fail, self.reply, self.exc = [], fail, reply, exc

    def __call__(self, script_path, **kw):
        self.calls.append({"script_path": script_path, **kw})
        fire_id = f"fire-{len(self.calls)}"
        if len(self.calls) <= self.fail:
            if self.exc is None:
                _stub_reservation(script_path, kw, fire_id, started=False)
            raise self.exc or TimeoutError("launch timed out")
        if self.reply is not None:
            if self.reply.get("execution_started") is False:
                _stub_reservation(script_path, kw, self.reply["fire_id"], started=False)
            return {**self.reply, "notify_to": kw.get("notify_to")}
        return _stub_reservation(script_path, kw, fire_id, started=True)


def _stub_reservation(script_path, args, fire_id, *, started):
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_run_fire

    root, run_id = Path(args["cwd"]), args["run_id"]
    stage_dir = root / RECORD_DIR_ROOT / run_id
    if not (stage_dir / "run-stage.json").exists():
        write_run_stage_at(stage_dir, "minted", session_id="sess1")
    assert stamp_run_fire(root, run_id, fire_id)
    registry = fire_registry._registry_dir(str(root))
    return fire_registry._write_record(fire_registry._record_path(registry, fire_id), {
        "fire_id": fire_id, "run_id": run_id, "script_path": str(Path(script_path).resolve()),
        "sha256": args["expected"], "state": "exited", "execution_started": started,
        "notify_to": args.get("notify_to"), "exit_code": 0 if started else 1,
    })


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


@pytest.fixture
def native_reservations(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    launches = []
    outcome = {"execution_started": True}
    monkeypatch.setattr(headless, "_worker_engine_root", lambda: root)
    monkeypatch.setattr(headless.backend_preflight, "preflight", lambda backend: {"status": "ok"})
    monkeypatch.setattr(fire_registry, "_LIVENESS_POLL_ATTEMPTS", 1)

    class Child:
        pid = os.getpid()

        def poll(self):
            if outcome["execution_started"] is None:
                return None
            path = launches[-1]
            launch = fire_registry._read_record(path)
            fire_registry._write_record(path, {**launch, **outcome, "state": "exited", "exit_code": 0})
            return 0

    def spawn(command, **kwargs):
        launches.append(Path(command[-1]))
        return Child()

    monkeypatch.setattr(headless, "_spawn_worker", spawn)
    return root, launches, outcome


@pytest.fixture
def held_reservation(native_reservations, gate):
    root, launches, outcome = native_reservations
    sid = _hold(root, fire={**_spec(), "notify_to": None})
    reader = lambda: _ask_spool_notice_sync("sess1", root)
    assert reader() == ""
    gate["state"] = blocker_check.CLEARED
    return root, sid, launches, outcome, reader


def _run_held_reservation(root, now=None):
    from coordinator_core.ops.workflow_fire.receipt import write_fire_receipt

    def mint(payload):
        emitted = Engine(root)(payload)
        script = Path(emitted["hookSpecificOutput"]["updatedInput"]["scriptPath"])
        run_id = script.name.split(".workflow.mjs")[0]
        write_run_stage_at(root / RECORD_DIR_ROOT / run_id, "minted", session_id="sess1")
        write_fire_receipt(script)
        return emitted

    drain.run(str(root), evaluate=mint, now=now)


def _assert_follow(text, sid, launch):
    fire_id, run_id = launch["fire_id"], launch["run_id"]
    assert sid in text and run_id in text and fire_id in text
    assert f"""coordinator-invoke workflow.fire_status '{{"fire_id":"{fire_id}"}}'""" in text
    assert "Start it" not in text


def test_engine_ask_submit_promotes_through_warm_drain_and_runs_the_follow_command(native_reservations, monkeypatch):
    import asyncio
    import shlex

    from coordinator_core.ipc import dispatch_message
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.warm.server import _run_ask_spool_drain

    root, launches, _ = native_reservations
    blocker = "ask-20261104T090000-aaaaaa"
    script = root / RUN_DIR_ROOT / (blocker + ".workflow.mjs")
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// blocker", encoding="utf-8")
    run_token.mint(root, blocker, str(script), session_id="other")
    monkeypatch.setattr(blocker_check, "evaluate", _evaluate_blocker)
    monkeypatch.setattr(authority, "caller_principal", lambda *args: authority.Principal("sess1", "em", {}))
    monkeypatch.setenv("CODEX_THREAD_ID", "sess1")
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")

    def invoke(method, params):
        reply = asyncio.run(dispatch_message({
            "jsonrpc": "2.0", "id": 1, "method": method, "params": params, "_origin_worktree": str(root),
        }))
        return reply["result"]

    submitted = invoke("engine_ask.submit", {
        "ask": "Update the approved smoke repository marker to ready and verify it.",
        "ask_source": "pm", "session_id": "sess1", "caller": "codex-em", "cwd": str(root),
        "after_run": {"run_id": blocker},
    })
    assert submitted["queued"] is True
    assert _ask_spool_notice_sync("sess1", root) == ""
    run_token.consume(root, blocker)
    _run_ask_spool_drain(root)
    (path,) = launches
    launch = fire_registry._read_record(path)
    text = _ask_spool_notice_sync("sess1", root)
    _assert_follow(text, submitted["spool_id"], launch)
    _, op, params = shlex.split(text.split("Follow: ", 1)[1])
    result = invoke(op, json.loads(params))
    assert (result["fire_id"], result["run_id"]) == (launch["fire_id"], launch["run_id"])
    _run_ask_spool_drain(root)
    assert _ask_spool_notice_sync("sess1", root) == "" and len(launches) == 1


@pytest.mark.parametrize("notice_interrupted", [False, True])
def test_held_authorization_io_failure_without_a_reservation_surfaces_blocked_state(
    held_reservation, monkeypatch, notice_interrupted,
):
    from coordinator_core.ops.workflow_fire import op

    root, sid, launches, _, reader = held_reservation
    attempts = []

    def fail(params, *args):
        attempts.append(params["run_id"])
        raise OSError("registry unavailable before reservation")

    monkeypatch.setattr(op, "_fire_authorized", fail)
    notify = drain._notify

    def interrupt(root, header, fields):
        if fields["status"] == "fire_indeterminate":
            raise OSError("blocked notice unavailable")
        return notify(root, header, fields)

    if notice_interrupted:
        monkeypatch.setattr(drain, "_notify", interrupt)
    now = time.time()
    _run_held_reservation(root, now)
    header = _read(root, sid, record.MINTED_SUFFIX)
    assert header["fire_indeterminate"] is True
    assert header["fire_failed"].startswith("fire_indeterminate:")
    if notice_interrupted:
        assert "confirmation is blocked" not in reader()
        monkeypatch.setattr(drain, "_notify", notify)
        drain.run(str(root), now=now + drain.FIRE_RETRY_FIRST_S + 1)
    text = reader()
    assert "confirmation is blocked" in text and "registry unavailable before reservation" in text
    assert "Start it" not in text and "workflow.fire_status" not in text
    drain.run(str(root), now=now + drain._token_ttl() + 1)
    assert _read(root, sid, record.MINTED_SUFFIX)["fire_failed"] == header["fire_failed"]
    assert queue_grant._grant_file(header["fire"]["token"]).exists()
    assert Path(drain._retry_path(str(root), sid)).is_file()
    assert reader() == "" and attempts == [header["run_id"]] and launches == []


def test_held_binding_failure_recovers_the_same_exited_fire_before_cleanup(held_reservation, monkeypatch):
    root, sid, launches, _, reader = held_reservation
    minted = record.entry_path(str(root), sid, record.MINTED_SUFFIX)
    rewrite = drain._rewrite
    failures = []

    def interrupt(path, header, payload):
        if path == minted and header.get("fired") and not failures:
            failures.append(header["fired"])
            assert "Start it" not in (queued := reader())
            assert "workflow.fire_status" not in queued
            assert queue_grant._grant_file(header["fire"]["token"]).exists()
            assert Path(drain._retry_path(str(root), sid)).is_file()
            raise OSError("before binding replace")
        rewrite(path, header, payload)

    monkeypatch.setattr(drain, "_rewrite", interrupt)
    _run_held_reservation(root)
    launch = fire_registry._read_record(launches[0])
    assert launch["state"] == "exited" and launch["execution_started"] is True
    assert failures == [launch["fire_id"]]
    header = _read(root, sid, record.MINTED_SUFFIX)
    assert "fired" not in header
    grant = queue_grant._grant_file(header["fire"]["token"])
    assert grant.exists()
    write_run_stage_at(root / RECORD_DIR_ROOT / launch["run_id"], "landed")
    Path(launch["script_path"]).unlink()
    drain.run(str(root), now=time.time() + drain._token_ttl() + 1)
    header = _read(root, sid, record.MINTED_SUFFIX)
    assert header["fired"] == launch["fire_id"] and header["run_id"] == launch["run_id"]
    assert not {"fire_failed", "next_attempt_at", "fire_indeterminate"} & header.keys()
    assert not grant.exists() and not Path(drain._retry_path(str(root), sid)).exists()
    _assert_follow(reader(), sid, launch)
    assert reader() == "" and len(launches) == 1


@pytest.mark.parametrize("published", [False, True])
def test_held_notice_retry_delivers_once_across_reader_consumption(held_reservation, monkeypatch, published):
    from coordinator_core.ask_spool import notice

    root, sid, launches, _, reader = held_reservation
    append = getattr(notice, "append_follow_notice", None)
    observed = []

    def interrupt(*args):
        if not observed:
            if published:
                append(*args)
            observed.append(reader())
            raise OSError("interrupted follow notice delivery")
        return append(*args)

    monkeypatch.setattr(notice, "append_follow_notice", interrupt, raising=False)
    _run_held_reservation(root)
    launch = fire_registry._read_record(launches[0])
    header = _read(root, sid, record.MINTED_SUFFIX)
    assert header["fired"] == launch["fire_id"] and header["follow_notice"] == "pending"
    assert not queue_grant._grant_file(header["fire"]["token"]).exists()
    assert Path(drain._retry_path(str(root), sid)).is_file()
    if published:
        _assert_follow(observed[0], sid, launch)
    else:
        assert "workflow.fire_status" not in observed[0]
    write_run_stage_at(root / RECORD_DIR_ROOT / launch["run_id"], "landed")
    drain.run(str(root), now=time.time() + drain._token_ttl() + 1)
    if not published:
        _assert_follow(reader(), sid, launch)
    assert reader() == "" and len(launches) == 1


@pytest.mark.parametrize("identity", [
    "same", "wrong-run", "missing-run", "wrong-reservation", "conflicting-stamp", "missing-stamps",
    "wrong-script", "wrong-digest", "refused",
])
def test_held_launch_waits_for_exact_durable_execution(held_reservation, identity):
    root, sid, launches, outcome, reader = held_reservation
    outcome["execution_started"] = None
    _run_held_reservation(root)
    (path,) = launches
    launch = fire_registry._read_record(path)
    text = reader()
    assert sid in text and "workflow.fire_status" not in text and "Start it" not in text
    assert _read(root, sid, record.MINTED_SUFFIX)["fire_indeterminate"] is True
    confirmed = {**launch, "execution_started": True, "state": "exited", "exit_code": 0}
    if identity == "wrong-run":
        confirmed["run_id"] = "another-run"
    elif identity == "missing-run":
        del confirmed["run_id"]
    elif identity == "wrong-reservation":
        confirmed["fire_id"] = "another-fire"
    elif identity == "conflicting-stamp":
        from coordinator_core.ops.workflow_fire.receipt import stamp_fire_ownership

        assert stamp_fire_ownership(Path(launch["script_path"]), "another-fire", "token")
    elif identity == "missing-stamps":
        script = Path(launch["script_path"])
        script.with_name(script.name + ".emitted.json").unlink()
        (root / RECORD_DIR_ROOT / launch["run_id"] / "run-stage.json").unlink()
    elif identity == "wrong-script":
        confirmed["script_path"] += ".other"
    elif identity == "wrong-digest":
        confirmed["sha256"] = "0" * 64
    elif identity == "refused":
        confirmed["execution_started"] = False
    fire_registry._write_record(path, confirmed)
    drain.run(str(root))
    header = _read(root, sid, record.MINTED_SUFFIX)
    if identity == "same":
        _assert_follow(reader(), sid, launch)
        assert header["fired"] == launch["fire_id"]
    else:
        assert "fired" not in header and "workflow.fire_status" not in reader()
        if identity == "refused":
            assert "fire_indeterminate" not in header and header["fire_failed"]
        else:
            assert header["fire_indeterminate"] is True
    assert len(launches) == 1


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
    header = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert start.calls == [] and "minted_here" not in header
    write_run_stage_at(tmp_path / RECORD_DIR_ROOT / header["run_id"], "minted")
    text = _ask_spool_notice_sync("sess1", tmp_path)
    assert "Start it" in text and "workflow.fire_status" not in text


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
def test_only_a_durable_unstarted_reservation_can_be_retried(tmp_path, gate, monkeypatch, reply):
    gate["state"] = blocker_check.CLEARED
    monkeypatch.setattr(headless, "start", Start(reply=reply))
    sid = _hold(tmp_path, fire=_spec())
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    header = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert "fired" not in header and os.path.exists(drain._retry_path(str(tmp_path), sid))
    if reply.get("execution_started") is False:
        assert header["fire_failed"] and "fire_indeterminate" not in header
    else:
        assert header["fire_indeterminate"] is True


def test_a_spawn_indeterminate_is_reconciled_against_the_fire_registry_before_another_fire(tmp_path, gate, monkeypatch):
    from coordinator_core.warm.sandboxed_spawn import SpawnIndeterminate

    gate["state"] = blocker_check.CLEARED
    start = Start(fail=1, exc=SpawnIndeterminate("r", {"message": "unanswered"}))
    monkeypatch.setattr(headless, "start", start)
    sid = _hold(tmp_path, fire=_spec())
    moment = time.time()
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), now=moment)
    header = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert header["fire_indeterminate"] is True and "fired" not in header
    _stub_reservation(header["script_path"], start.calls[0], "reg1", started=True)
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), now=moment + 31.0)
    assert len(start.calls) == 1 and _read(tmp_path, sid, record.MINTED_SUFFIX)["fired"] == "reg1"


@pytest.fixture
def recovery_entry(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import pending_oracle
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    root = write_checkout_head(tmp_path.resolve())
    sizing = "sizing.yaml"
    (root / sizing).write_text("deliverable_id: delivery\n", encoding="utf-8")
    monkeypatch.setattr(blocker_check, "evaluate", lambda root, blocker: blocker_check.Verdict(
        blocker_check.CLEARED, {"sha": "a" * 40},
    ))
    event = {"repo": str(root), "delivery_id": "delivery",
             "clearing_witness": {"kind": "run_landed", "ref": BLOCKER["ref"], "sha": "a" * 40}}
    predecessor = "ask-20261104T090000-bbbbbb"
    assert pending_oracle.spool_refire(root, predecessor, sizing, 5, prior=4, recovery_event=event)
    (sid,) = record.list_pending(str(root))
    return root, sid, record_dir(root, predecessor)


def test_automatic_recovery_without_backend_never_launches_claude(recovery_entry, monkeypatch):
    root, sid, _ = recovery_entry
    engine = Engine(root)
    notices = []

    def unexpected_launch(*args, **kwargs):
        pytest.fail("An automatic recovery without backend authority reached the Claude launcher")

    monkeypatch.setattr(fire_registry, "fire_workflow", unexpected_launch)
    monkeypatch.setattr(drain, "_notify", lambda _repo, _header, fields: notices.append(fields))
    drain.run(str(root), evaluate=engine)
    drain.run(str(root), evaluate=engine)
    header = _read(root, sid, record.MINTED_SUFFIX)
    assert header["recovery_routing_hold"].startswith("routing-unresolved:")
    assert header["fire_failed"] == header["recovery_routing_hold"]
    assert "recovery_retired" not in header
    assert [notice["error"] for notice in notices if notice["status"] == "fire_failed"] == [header["fire_failed"]]
    assert not header.get("fired")
    assert not header.get("recovery_launch_claim")
    assert not header.get("next_attempt_at")
    assert engine.calls == 1


@pytest.mark.parametrize("witness", ["no-spawn", "ended-launch", "unknown", "old-refusal"])
def test_restart_reconciles_the_same_recovery_event_across_the_spawn_boundary(recovery_entry, monkeypatch, witness):
    root, sid, _ = recovery_entry
    engine = Engine(root)
    launches = []
    registry = []
    monkeypatch.setattr(fire_registry, "_registry_dir", lambda cwd=None: root)
    monkeypatch.setattr(fire_registry, "_list_records", lambda directory: list(registry))

    def fire(repo, run_id):
        script = repo / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
        launch = {"fire_id": "fire", "script_path": str(script), "state": "running",
                  "sha256": hashlib.sha256(script.read_bytes()).hexdigest(), "execution_started": True}
        launches.append(launch)
        return launch

    def interrupted(repo, run_id):
        script = repo / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
        if witness == "ended-launch":
            registry.append({**fire(repo, run_id), "state": "exited"})
        elif witness in ("no-spawn", "old-refusal"):
            registry.append({
                "fire_id": "refused", "script_path": str(script), "state": "exited",
                "sha256": hashlib.sha256(script.read_bytes()).hexdigest(), "execution_started": False,
                "reserved_at": time.time() if witness == "no-spawn" else 1.0,
            })
        raise SystemExit("drain interrupted")

    with pytest.raises(SystemExit):
        drain.run(str(root), evaluate=engine, fire=interrupted)
    assert _read(root, sid, record.MINTED_SUFFIX)["recovery_launch_claim"]
    drain.run(str(root), evaluate=engine, fire=fire)
    drain.run(str(root), evaluate=engine, fire=fire)
    header = _read(root, sid, record.MINTED_SUFFIX)
    assert engine.calls == 1
    if witness in ("unknown", "old-refusal"):
        assert launches == [] and not header.get("fired")
        assert header["recovery_wait"]["owner"] == header["run_id"]
        assert "unconfirmed" in header["recovery_wait"]["cause"]
    else:
        assert len(launches) == 1
        assert header["fired"] == "fire"


@pytest.mark.parametrize("change", ["owner", "cancelled", "landed", "external-gate"])
def test_recovery_rechecks_ownership_and_terminal_state_after_launch_claim(recovery_entry, monkeypatch, change):
    from coordinator_core.ops.dispatch_emit import run_cancel
    from coordinator_core.warm import live_runs

    root, sid, predecessor = recovery_entry
    rewrite = drain._rewrite
    changed = []

    def obstruct_after_claim(path, header, payload):
        rewrite(path, header, payload)
        if not header.get("recovery_launch_claim") or changed:
            return
        changed.append(header["recovery_launch_claim"])
        if change == "owner":
            monkeypatch.setattr(live_runs, "run_owner_holds", lambda root, run_id: run_id == predecessor.name)
        elif change == "external-gate":
            (root / "sizing.yaml").write_text("deliverable_id: delivery\nplan: plan.md\n", encoding="utf-8")
            (root / "plan.md").write_text(
                "## Tasks\n\n```yaml plan-tasks\n- id: C1\n  disposition: open\n"
                "  external_gate: {owner_repo: producer, condition: source ready}\n```\n", encoding="utf-8",
            )
        else:
            predecessor.mkdir(parents=True, exist_ok=True)
            marker = {"status": "landed", "sha": "a" * 40}
            if change == "cancelled":
                marker = {"status": "halted", "halted": run_cancel.CANCELLED}
            (predecessor / "halted.json").write_text(json.dumps(marker), encoding="utf-8")

    def unexpected_fire(repo, run_id):
        raise AssertionError(f"launched after {change}: {run_id}")

    monkeypatch.setattr(drain, "_rewrite", obstruct_after_claim)
    drain.run(str(root), evaluate=Engine(root), fire=unexpected_fire)
    assert changed
    header = _read(root, sid, record.MINTED_SUFFIX)
    assert not header.get("fired")
    if change == "owner":
        assert header["recovery_wait"]["owner"] == predecessor.name
        assert "owner" in header["recovery_wait"]["cause"]
    elif change == "external-gate":
        assert header["recovery_wait"]["owner"] == "producer"
        assert "source ready" in header["recovery_wait"]["cause"]
    else:
        assert header["recovery_retired"] == (run_cancel.CANCELLED if change == "cancelled" else "landed")


def test_restart_uses_durable_launch_receipt_before_acknowledgement(recovery_entry, monkeypatch):
    root, sid, _ = recovery_entry
    engine = Engine(root)
    calls = []
    rewrite = drain._rewrite

    def fire(repo, run_id):
        calls.append(run_id)
        return {"fire_id": "launched", "state": "running", "execution_started": True}

    def interrupt_ack(path, header, payload):
        if header.get("fired"):
            raise SystemExit("interrupted before queue acknowledgement")
        rewrite(path, header, payload)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(drain, "_rewrite", interrupt_ack)
        with pytest.raises(SystemExit):
            drain.run(str(root), evaluate=engine, fire=fire)
    assert not _read(root, sid, record.MINTED_SUFFIX).get("fired")
    drain.run(str(root), evaluate=engine, fire=fire)
    assert len(calls) == engine.calls == 1
    assert _read(root, sid, record.MINTED_SUFFIX)["fired"] == "launched"


def test_delivery_between_enqueue_and_launch_retires_the_recovery_event(recovery_entry):
    root, sid, predecessor = recovery_entry
    engine = Engine(root)

    def mint_and_deliver(payload):
        result = engine(payload)
        predecessor.mkdir(parents=True, exist_ok=True)
        (predecessor / "halted.json").write_text('{"status":"landed","sha":"a"}', encoding="utf-8")
        return result

    def unexpected_fire(repo, run_id):
        pytest.fail(f"launched after delivery: {run_id}")

    drain.run(str(root), evaluate=mint_and_deliver, fire=unexpected_fire)
    assert engine.calls == 1
    assert _read(root, sid, record.MINTED_SUFFIX)["recovery_retired"] == "landed"


@pytest.mark.parametrize("reopens_after_mint", [False, True])
def test_reopened_stage_wait_prevents_mint_or_launch(tmp_path, monkeypatch, reopens_after_mint):
    from coordinator_core.ops.dispatch_emit import pending_oracle, stage_wait

    root = write_checkout_head(tmp_path.resolve())
    sizing = "sizing.yaml"
    (root / sizing).write_text("deliverable_id: delivery\n", encoding="utf-8")
    monkeypatch.setattr(blocker_check, "evaluate", _evaluate_blocker)
    run_id = "ask-20261104T090000-bbbbbb"
    blockers = [{"kind": "file_state", "ref": name} for name in ("a.ready", "b.ready")]
    stage_wait.park(root, run_id, blockers, [], sizing_rel=sizing)
    for blocker in blockers:
        (root / blocker["ref"]).touch()
    event = {"repo": str(root), "delivery_id": "delivery",
             "clearing_witness": stage_wait.recovery_witness(root, run_id, blockers)}
    assert pending_oracle.spool_refire(root, run_id, sizing, 5, recovery_event=event)
    reopened = root / "b.ready"
    engine = Engine(root)
    launches = []
    now = time.time()

    def mint(payload):
        result = engine(payload)
        reopened.unlink()
        return result

    def fire(repo, successor):
        launches.append(successor)
        return {"fire_id": "fire", "state": "running"}

    if not reopens_after_mint:
        reopened.unlink()
    drain.run(str(root), evaluate=mint, fire=fire, now=now)
    assert engine.calls == int(reopens_after_mint) and launches == []

    reopened.touch()
    drain.run(str(root), evaluate=engine, fire=fire, now=now + drain.FIRE_RETRY_FIRST_S)
    assert engine.calls == len(launches) == 1


def test_live_owner_after_mint_holds_the_same_recovery_until_release(recovery_entry, monkeypatch):
    from coordinator_core.warm import live_runs

    root, sid, predecessor = recovery_entry
    engine = Engine(root)
    live = False
    launches = []
    monkeypatch.setattr(live_runs, "run_owner_holds", lambda repo, run_id: live and run_id == predecessor.name)
    moment = time.time()

    def mint_and_acquire(payload):
        nonlocal live
        result = engine(payload)
        live = True
        return result

    def fire(repo, run_id):
        launches.append(run_id)
        return {"fire_id": "fire", "state": "running"}

    drain.run(str(root), evaluate=mint_and_acquire, fire=fire, now=moment)
    assert launches == []
    assert _read(root, sid, record.MINTED_SUFFIX)["recovery_wait"]["cause"] == f"owner: {predecessor.name}"

    live = False
    drain.run(str(root), evaluate=engine, fire=fire, now=moment + drain.FIRE_RETRY_FIRST_S)
    header = _read(root, sid, record.MINTED_SUFFIX)
    assert engine.calls == 1 and launches == [header["run_id"]] and header["fired"] == "fire"


def test_interrupted_mint_acknowledgement_adopts_the_same_successor(recovery_entry, monkeypatch):
    root, sid, _ = recovery_entry
    engine = Engine(root)
    launches = []

    def interrupted(payload):
        engine(payload)
        raise SystemExit("interrupted after mint")

    with pytest.raises(SystemExit):
        drain.run(str(root), evaluate=interrupted)
    assert Path(record.entry_path(str(root), sid, record.CLAIMED_SUFFIX)).is_file()
    monkeypatch.setattr(record, "_holder_dead", lambda repo, spool_id: True)

    def fire(repo, run_id):
        launches.append(run_id)
        return {"fire_id": "recovered", "state": "running"}

    drain.run(str(root), evaluate=engine, stale_after_s=0, fire=fire)
    assert engine.calls == 1
    header = _read(root, sid, record.MINTED_SUFFIX)
    assert header["fired"] == "recovered" and launches == [header["run_id"]]


def test_legacy_refire_is_retired_without_a_launch(tmp_path, gate):
    engine = Engine(tmp_path)
    key = f"unlanded-ask-{_RUN}-4"
    payload = {
        "tool_name": "Workflow", "session_id": "pending-oracle", "tool_use_id": key,
        "tool_input": {"name": "coordinator:engine-ask", "args": {"resume_run_id": _RUN}},
    }
    sid = held.hold(tmp_path, payload, [BLOCKER], session_id="pending-oracle", tool_use_id=key)
    results = []
    drain.held_tick([tmp_path], lambda root: results.append(drain.run(str(root), evaluate=engine)))
    assert results[0]["withdrawn"] == 1
    assert engine.calls == 0
    assert "fresh recovery evidence" in _read(tmp_path, sid, record.WITHDRAWN_SUFFIX)["withdraw_reason"]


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
    assert drain._is_unfireable({**base, "queued": False}) is False
    assert drain._is_unfireable(base) is False
    assert drain._is_unfireable({**base, "last_error": "the run is driven by session abc"}) is True
    assert drain._is_unfireable({**base, "queued": False, "last_error": drain._CROSS_REPO_REFUSAL}) is True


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
    header = _read(tmp_path, sid, record.WITHDRAWN_SUFFIX)
    assert start.calls == [] and "run_id" not in header and header["withdraw_reason"] == "stale: routing-unresolved"


def test_an_entry_whose_payload_was_edited_in_the_spool_launches_nothing(tmp_path, gate, monkeypatch):
    gate["state"] = blocker_check.CLEARED
    start = Start()
    monkeypatch.setattr(headless, "start", start)
    sid = _hold(tmp_path, fire=_spec())
    _edit_payload(tmp_path, sid, record.PENDING_SUFFIX, b" ")
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), now=time.time())
    assert start.calls == [] and _read(tmp_path, sid, record.WITHDRAWN_SUFFIX)["withdraw_reason"] == "stale: routing-unresolved"


def test_an_entry_held_with_no_grant_launches_nothing(tmp_path, gate, monkeypatch):
    gate["state"] = blocker_check.CLEARED
    start = Start()
    monkeypatch.setattr(headless, "start", start)
    sid = _hold(tmp_path, fire=_spec(), grant=False)
    drain.run(str(tmp_path), evaluate=Engine(tmp_path), now=time.time())
    assert start.calls == [] and _read(tmp_path, sid, record.WITHDRAWN_SUFFIX)["withdraw_reason"] == "stale: routing-unresolved"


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
    assert start.calls == [] and _read(tmp_path, sid, record.WITHDRAWN_SUFFIX)["withdraw_reason"] == "stale: routing-unresolved"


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


def test_recovery_gate_retires_a_malformed_entry_instead_of_raising(tmp_path):
    from coordinator_core.ask_spool import drain

    assert drain._recovery_gate(tmp_path, {"recovery_event": {}}, {"tool_input": {}}) == (
        "terminal", "malformed recovery entry")
    assert drain._recovery_gate(tmp_path, {}, {}) == ("terminal", "malformed recovery entry")


def test_legacy_payload_unparsable_is_retired_but_valid_non_legacy_is_kept():
    from coordinator_core.ask_spool import drain

    assert drain._legacy_payload({"session_id": "x"}, "{not json") is True
    assert drain._legacy_payload({"session_id": "x"}, '{"tool_use_id": "zzz"}') is False


@pytest.mark.parametrize("run_id, suffix", [
    ("ask-20261024T005053-977f90", "ba9a95"),
    ("ask-20261023T031315-eb8ea0", "2644c3"),
    ("ask-20261023T064251-0b04de", "c15cd8"),
    ("ask-20261024T005053-977f90", None),
])
def test_recovery_missing_backend_holds_recorded_and_legacy_scripts(
    tmp_path, monkeypatch, run_id, suffix,
):
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.workflow_fire import fire

    script_name = f"resume-{run_id}-{suffix}.launcher.workflow.mjs" if suffix else f"{run_id}.workflow.mjs"
    script = tmp_path / RUN_DIR_ROOT / script_name
    script.parent.mkdir(parents=True)
    script.write_bytes(b"// queued recovery launcher")
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    fields = {"script_path": str(script), "sha256": digest} if suffix else {}
    sid, path = _minted_recovery_fixture(tmp_path, monkeypatch, run_id=run_id, **fields)
    record_dir(tmp_path, run_id).mkdir(parents=True, exist_ok=True)
    def fire_workflow(script_path, **kwargs):
        pytest.fail(f"Unresolved recovery launched {script_path}")

    monkeypatch.setattr(fire, "fire_workflow", fire_workflow)
    monkeypatch.setattr(drain, "_default_fire", _default_fire)
    drain._fire_minted(str(tmp_path), None, 20.0)
    drain._fire_minted(str(tmp_path), None, 50.0)

    header, _ = record.read_entry(path)
    assert header["recovery_routing_hold"].startswith("routing-unresolved:")
    assert not header.get("fired")
    assert not (record_dir(tmp_path, run_id) / "recovery-launch.jsonl").exists()
    assert script.read_bytes() == b"// queued recovery launcher"
    assert not os.path.exists(drain._retry_path(str(tmp_path), sid))


@pytest.mark.parametrize("provider, expected_count", [("claude", 0), ("codex", 1)])
def test_native_quota_evidence_holds_only_recoveries_for_that_provider(tmp_path, monkeypatch, provider, expected_count):
    from coordinator_core.ops.workflow_fire import fire

    now = time.time()
    log = tmp_path / "driver.jsonl"
    log.write_text(json.dumps({
        "type": "result", "is_error": True, "apiErrorStatus": 429,
        "quotaLimits": {"status": "rejected", "resetsAt": int(now + 300)},
    }), encoding="utf-8")
    fire._observe_quota_log({"fire_id": "quota", "run_id": _RUN, "repo_root": str(tmp_path)}, str(log), "claude")
    sid, path = _minted_recovery_fixture(tmp_path, monkeypatch)
    route = {"version": 1, "session_id": "sess1", "provider": provider}
    requirements_ledger.bind_verified_route(tmp_path, _RUN, route)
    script = tmp_path / RUN_DIR_ROOT / f"{_RUN}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// queued recovery", encoding="utf-8")
    launched = []
    monkeypatch.setattr(headless, "start", lambda script_path, **kw: (
        launched.append(kw["backend"]) or {"fire_id": "same-run", "state": "running", "execution_started": True}
    ))
    monkeypatch.setattr(drain, "_default_fire", _default_fire)
    drain._fire_minted(str(tmp_path), None, now)
    drain._fire_minted(str(tmp_path), None, now + 1)
    assert launched == [provider] * expected_count
    header, _ = record.read_entry(path)
    if provider == "claude":
        assert header["recovery_quota_hold"] == "claude" and header["next_attempt_at"] == int(now + 300)
        assert "recovery_launch_claim" not in header and "recovery_retired" not in header
        drain._fire_minted(str(tmp_path), None, now + 301)
        assert launched == ["claude"]
    assert _read(tmp_path, sid, record.MINTED_SUFFIX)["fired"] == "same-run"


def test_routing_hold_only_settles_from_verified_owner_resume(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_run_fire

    sid, path = _minted_recovery_fixture(tmp_path, monkeypatch)
    _edit(tmp_path, sid, record.MINTED_SUFFIX, lambda h: {**h, "recovery_routing_hold": "routing-unresolved"})
    assert stamp_run_fire(tmp_path, _RUN, "owner-resume") is False
    run_dir = tmp_path / RECORD_DIR_ROOT / _RUN
    write_run_stage_at(run_dir, "minted", session_id="sess1")
    assert stamp_run_fire(tmp_path, _RUN, "owner-resume")
    receipt = fire_registry._registry_dir(str(tmp_path)) / "owner-resume.json"
    bound = {"fire_id": "owner-resume", "run_id": _RUN, "repo_root": str(tmp_path),
             "execution_started": True, "state": "running", "backend": "codex"}
    fire_registry._write_record(receipt, {**bound, "caller_session_id": "other"})
    requirements_ledger.bind_verified_route(tmp_path, _RUN, {"version": 1, "session_id": "sess1", "provider": "codex"})
    drain._fire_minted(str(tmp_path), None, 20.0)
    assert record.read_entry(path)[0]["recovery_routing_hold"]
    fire_registry._write_record(receipt, {**bound, "caller_session_id": "sess1"})
    submission = tmp_path / RUN_DIR_ROOT / _RUN / "submission.json"
    submission.parent.mkdir(parents=True, exist_ok=True)
    submission.write_text(json.dumps({"spool_id": sid}), encoding="utf-8")
    os.utime(path, (1, 1))
    drain.settle_owner_resumed_hold(tmp_path, _RUN)
    header, _ = record.read_entry(path)
    assert "recovery_routing_hold" not in header and header.get("fired") == "owner-resume"


def _minted_recovery_fixture(root, monkeypatch, *, run_id=_RUN, **fields):
    sid = _hold_refire(root)
    assert record.claim(str(root), sid)
    path = record.mark_minted(str(root), sid)
    _edit(root, sid, record.MINTED_SUFFIX, lambda header: {
        **header, "minted_here": True, "run_id": run_id, "recovery_event": {"delivery_id": "delivery"}, **fields,
    })
    drain._owe_fire(str(root), sid, 10.0)
    monkeypatch.setattr(drain, "_recovery_gate", lambda *args, **kwargs: None)
    monkeypatch.setattr(drain.notice, "run_disposition", lambda *args: "minted")
    return sid, path


@pytest.mark.parametrize("terminal", [False, True])
def test_recovery_without_a_script_records_a_refusal_or_retires_the_terminal_run(tmp_path, monkeypatch, terminal):
    path_missing = tmp_path / RUN_DIR_ROOT / f"resume-{_RUN}.launcher.workflow.mjs"
    sid, path = _minted_recovery_fixture(tmp_path, monkeypatch, script_path=str(path_missing))
    if terminal:
        monkeypatch.setattr(drain.notice, "run_disposition", lambda *args: "landed")

    def unexpected_fire(*args):
        pytest.fail("recovery must not dispatch")

    drain._fire_minted(str(tmp_path), unexpected_fire, 20.0)
    header, _ = record.read_entry(path)
    assert "recovery_launch_claim" not in header and "recovery_wait" not in header
    if terminal:
        assert header["recovery_retired"] == "landed"
        assert "fire_failed" not in header
    else:
        assert header["fire_failed"].startswith("fire_script_absent:")
        assert path_missing.name in header["fire_failed"]
    assert not os.path.exists(drain._retry_path(str(tmp_path), sid))


def test_recovery_refuses_changed_launcher_before_recording_a_claim(tmp_path, monkeypatch):
    script = tmp_path / RUN_DIR_ROOT / f"resume-{_RUN}.launcher.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_bytes(b"// replacement launcher")
    original_digest = hashlib.sha256(b"// original launcher").hexdigest()
    sid, path = _minted_recovery_fixture(tmp_path, monkeypatch, script_path=str(script), sha256=original_digest)

    def unexpected_fire(*args):
        pytest.fail("recovery must not dispatch a changed launcher")

    drain._fire_minted(str(tmp_path), unexpected_fire, 20.0)
    drain._fire_minted(str(tmp_path), unexpected_fire, 50.0)
    header, _ = record.read_entry(path)

    assert "recovery_launch_claim" not in header and "recovery_launch_sha256" not in header
    assert header["sha256"] == original_digest
    assert header["fire_failed"].startswith("fire_script_drifted:")
    assert script.name in header["fire_failed"]
    assert header["recovery_retired"] == header["fire_failed"]
    assert not os.path.exists(drain._retry_path(str(tmp_path), sid))


@pytest.mark.parametrize("run_id, suffix", [
    ("ask-20261024T005053-977f90", "ba9a95"),
    ("ask-20261023T031315-eb8ea0", "2644c3"),
    ("ask-20261023T064251-0b04de", "c15cd8"),
])
def test_same_handle_recovery_can_launch_the_exact_halt_at_its_mint_head(tmp_path, monkeypatch, run_id, suffix):
    import subprocess

    sid, path, marker, script = _same_halt_recovery_fixture(tmp_path, monkeypatch, run_id, suffix)
    git_setup.run(["git", "init", "-q"], cwd=tmp_path, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    git_setup.run(["git", "add", "--", marker.relative_to(tmp_path).as_posix()], cwd=tmp_path, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    git_setup.run(["git", "-c", "user.name=Recovery fixture", "-c", "user.email=recovery@example.invalid",
                    "-c", "commit.gpgsign=false", "commit", "-qm", "Record the historical halt"], cwd=tmp_path, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).strip()
    _stamp_fixture_submission(tmp_path, sid, run_id, script, head)
    launched = []

    def fire(root, firing_run):
        launched.append((root, firing_run))
        return {"fire_id": "resumed-fire", "state": "running"}

    drain._fire_minted(str(tmp_path), fire, 20.0)
    drain._fire_minted(str(tmp_path), fire, 50.0)
    assert launched == [(tmp_path, run_id)]
    assert record.read_entry(path)[0]["fired"] == "resumed-fire"
    assert not os.path.exists(drain._retry_path(str(tmp_path), sid))


def _same_halt_recovery_fixture(root, monkeypatch, run_id=_RUN, suffix="ba9a95"):
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    script = root / RUN_DIR_ROOT / f"resume-{run_id}-{suffix}.launcher.workflow.mjs"
    script.parent.mkdir(parents=True)
    script.write_bytes(b"// recovery launcher")
    with monkeypatch.context() as setup:
        sid, path = _minted_recovery_fixture(
            root, setup, run_id=run_id, script_path=str(script), sha256=hashlib.sha256(script.read_bytes()).hexdigest(),
        )
    h, raw = record.read_entry(path)
    parsed = json.loads(raw)
    parsed["tool_input"]["args"]["resume_run_id"] = run_id
    drain._rewrite(path, {**h, "minted_at": 10.0}, json.dumps(parsed).encode())
    marker = record_dir(root, run_id) / "halted.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text('{"status":"halted","halted":"ledger-check"}', encoding="utf-8")
    os.utime(marker, (5.0, 5.0))
    monkeypatch.setattr(drain, "_recovery_gate", lambda *args, **kwargs: None)
    return sid, path, marker, script


def _stamp_fixture_submission(root, sid, rid, script, head):
    stamp = root / RUN_DIR_ROOT / rid / "submission.json"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(json.dumps({
        "run_id": rid, "spool_id": sid, "tool_use_id": "tu-refire", "script_path": str(script),
        "run_base_sha": head, "submitted_at": 9.0,
    }), encoding="utf-8")


@pytest.mark.parametrize(("change", "refusal"), [
    ("newer", "recovery_halt_newer_than_mint"),
    ("changed", "recovery_halt_changed"),
    ("abandoned", "abandoned"),
    ("superseded", "superseded"),
    ("landed", "landed"),
])
def test_same_handle_recovery_retires_an_invalidated_debt(tmp_path, monkeypatch, change, refusal):
    sid, path, marker, _ = _same_halt_recovery_fixture(tmp_path, monkeypatch)
    _edit(tmp_path, sid, record.MINTED_SUFFIX, lambda h: {
        **h, "recovery_halt_sha256": hashlib.sha256(marker.read_bytes()).hexdigest(),
    })
    if change in ("abandoned", "superseded", "landed"):
        status = "halted" if change == "abandoned" else change
        marker.write_text(json.dumps({"status": status, "halted": change}), encoding="utf-8")
        os.utime(marker, (5.0, 5.0))
    elif change == "changed":
        marker.write_text('{"status":"halted","halted":"different-halt"}', encoding="utf-8")
        os.utime(marker, (5.0, 5.0))
    else:
        os.utime(marker, (12.0, 12.0))

    def unexpected_fire(*args):
        pytest.fail("an invalidated same-handle recovery must not fire")

    drain._fire_minted(str(tmp_path), unexpected_fire, 20.0)
    h, _ = record.read_entry(path)
    assert h["recovery_retired"] == refusal
    assert "recovery_launch_claim" not in h and not os.path.exists(drain._retry_path(str(tmp_path), sid))


def test_same_handle_recovery_rechecks_the_halt_after_persisting_its_claim(tmp_path, monkeypatch):
    sid, path, marker, _ = _same_halt_recovery_fixture(tmp_path, monkeypatch)
    _edit(tmp_path, sid, record.MINTED_SUFFIX, lambda h: {
        **h, "recovery_halt_sha256": hashlib.sha256(marker.read_bytes()).hexdigest(),
    })
    rewrite = drain._rewrite

    def replace_halt_after_claim(entry, header, payload):
        rewrite(entry, header, payload)
        if header.get("recovery_launch_claim"):
            os.utime(marker, (12.0, 12.0))

    def unexpected_fire(*args):
        pytest.fail("a new halt appeared before dispatch")

    monkeypatch.setattr(drain, "_rewrite", replace_halt_after_claim)
    drain._fire_minted(str(tmp_path), unexpected_fire, 20.0)
    header, _ = record.read_entry(path)
    assert header["recovery_retired"] == "recovery_halt_newer_than_mint"
    assert "recovery_launch_claim" not in header
    assert not os.path.exists(drain._retry_path(str(tmp_path), sid))


def test_mint_captures_the_halt_before_asking_for_a_resume_launcher(tmp_path, monkeypatch):
    sid, path, marker, script = _same_halt_recovery_fixture(tmp_path, monkeypatch)
    header, payload = record.read_entry(path)
    original_digest = hashlib.sha256(marker.read_bytes()).hexdigest()
    reply = {}

    def evaluate(_payload):
        marker.write_text('{"status":"halted","halted":"new-during-mint"}', encoding="utf-8")
        return {"hookSpecificOutput": {
            "permissionDecision": "allow",
            "permissionDecisionReason": f"Minted {_RUN}",
            "updatedInput": {"scriptPath": str(script)},
        }}

    assert drain._mint(tmp_path, header, json.loads(payload), evaluate, set(), reply) == _RUN
    assert reply["recovery_halt_sha256"] == original_digest
    assert reply["recovery_halt_sha256"] != hashlib.sha256(marker.read_bytes()).hexdigest()


def test_same_handle_recovery_with_no_mint_witness_keeps_debt_without_dispatch(tmp_path, monkeypatch):
    sid, path, _, _ = _same_halt_recovery_fixture(tmp_path, monkeypatch)

    def unexpected_fire(*args):
        pytest.fail("an unverifiable historical halt must not dispatch")

    drain._fire_minted(str(tmp_path), unexpected_fire, 20.0)
    header, _ = record.read_entry(path)
    assert header["recovery_wait"]["cause"].startswith("recovery_halt_unverified:")
    assert "recovery_retired" not in header and "recovery_launch_claim" not in header
    assert os.path.exists(drain._retry_path(str(tmp_path), sid))
