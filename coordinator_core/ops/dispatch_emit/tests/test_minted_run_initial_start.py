"""Initial-only admission through the registered op, without launching a fire."""

import json
import multiprocessing
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event

import pytest

from coordinator_core import _settings_home, ipc, warp_live
from coordinator_core.ops.dispatch_emit import ask_contract, halted_run, minted_run, run_token
from coordinator_core.ops.dispatch_emit.tests import test_minted_run as fixtures
from coordinator_core.ops.workflow_fire import fire, wait
from coordinator_core.session.core import session_identity_override, warm_served_request


RUN = fixtures.RUN
OWNER = fixtures.DRIVER_B
SCRIPT = f"scratch/warp/{RUN}.workflow.mjs"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    from coordinator_core.session_hub_path import hub_for_common

    registry = hub_for_common(root / ".git") / "workflow-fires"
    registry.mkdir(parents=True)
    monkeypatch.setattr(_settings_home, "machine_local_dir", lambda: tmp_path / "local")
    monkeypatch.setattr(fire, "_registry_dir", lambda *a: registry)
    return root


def _owned_initial(root, stage="minted", escrowed=True):
    rd = fixtures._repo(root, stage=stage)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (rd / "run-stage.json").write_text(json.dumps({
        "stage": stage, "session_id": OWNER, "submitter_session_id": OWNER,
        "last_activity_at": "2020-01-01T00:00:00Z",
    }), encoding="utf-8")
    submission = warp_live._submission_path(root, RUN)
    submission.parent.mkdir(parents=True)
    submission.write_text(json.dumps({
        "run_id": RUN, "session_id": OWNER, "script_path": SCRIPT,
        "tool_use_id": None, "transcript_path": None,
    }), encoding="utf-8")
    token = run_token.mint(root, RUN, SCRIPT, session_id=OWNER)
    assert not escrowed or run_token.escrow(root, RUN, token)
    return rd, token


def _start(root, *, caller=OWNER, initial_only=True, **params):
    handler = ipc.get_op_handler("dispatch.minted_run")
    with warm_served_request(), session_identity_override(caller):
        return handler({"run_id": RUN, "action": "start", "initial_only": initial_only, **params}, root / ".git")


def _snapshot(root):
    rd = root / "state" / "warp" / RUN
    # A competing reservation can still be publishing its activity stamp.
    with ask_contract._DEFERRED_GUARD:
        beat = ask_contract._DEFERRED_HEARTBEATS.get(str(rd))
    if beat is not None:
        beat.join(timeout=2)
        assert not beat.is_alive()
    paths = [rd, root / "scratch" / "warp",
             run_token._record_path(root, RUN).parent]
    return {str(p): p.read_bytes() for directory in paths for p in directory.rglob("*") if p.is_file()}


def _without_activity(snapshot):
    """`snapshot` less `last_activity_at`, which a reserved fire's heartbeat thread writes at any moment."""
    kept = dict(snapshot)
    for path, data in snapshot.items():
        if Path(path).name == "run-stage.json":
            stage = json.loads(data)
            stage.pop("last_activity_at", None)
            kept[path] = stage
    return kept


def _assert_refusal_preserves_records(root, **params):
    before = _snapshot(root)
    out = _start(root, **params)
    assert not out["ok"] and not out.get("next_action"), out
    assert _snapshot(root) == before


def test_initial_start_after_observation_cannot_revive_supersession(repo):
    rd, _ = _owned_initial(repo)
    notice = wait._unfired_run_reply(repo / ".git", RUN, None, caller_sid=OWNER)
    assert notice["state"] == "never_started"
    command = json.loads(notice["reason"].split("dispatch.minted_run '", 1)[1].removesuffix("'"))
    halted_run.write_halt_marker(rd, halted="x", sizing_rel=fixtures.REFIRE_SIZING)
    assert halted_run.mark_superseded_by_refire(rd, prior_engine=None, engine="b" * 40, at="t", successor=None)
    from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage_at

    write_run_stage_at(rd, "staged")
    before = _snapshot(repo)
    with warm_served_request(), session_identity_override(OWNER):
        reply = ipc.get_op_handler("dispatch.minted_run")(command, repo / ".git")
    assert not reply["ok"] and _snapshot(repo) == before
    _assert_refusal_preserves_records(repo)
    recovery = _start(repo, initial_only=False)
    assert recovery["ok"] and recovery["next_action"]["kind"] == "engine-ask-refire"
    assert halted_run._read(rd)["status"] == halted_run.STATUS_HALTED


def test_initial_start_cannot_rebind_unfired_resume_launcher(repo):
    rd, _ = _owned_initial(repo, stage="staged")
    halted_run.write_halt_marker(rd, halted="criterion_not_met", sizing_rel=fixtures.REFIRE_SIZING)
    halted_run.mark_resumed(rd)
    rel = f"scratch/warp/resume-{RUN}-a1b2c3.workflow.mjs"
    fixtures._park_launcher(repo, rel)
    pending = rd / "refire-pending.json"
    record = json.loads(pending.read_text(encoding="utf-8"))
    record["launched_at"] = time.time() - warp_live.UNLAUNCHED_GRACE_SECONDS - 60
    pending.write_text(json.dumps(record), encoding="utf-8")
    assert minted_run._never_fired_resume_script(repo, RUN) == rel
    _assert_refusal_preserves_records(repo)
    recovery = _start(repo, initial_only=False)
    assert recovery["ok"] and recovery["run_script"] == rel


def test_halt_published_during_start_preparation_is_preserved(repo, monkeypatch):
    rd, _ = _owned_initial(repo)
    prepare = minted_run.start_args
    published = {}

    def publish_after_preparation(*args, **kwargs):
        out = prepare(*args, **kwargs)
        assert out["ok"]
        halted_run.write_halt_marker(rd, halted="run_failed", sizing_rel=None, marker_only=True)
        published.update(_snapshot(repo))
        return out

    monkeypatch.setattr(minted_run, "start_args", publish_after_preparation)
    out = _start(repo)
    assert not out["ok"] and not out.get("next_action")
    assert published and _snapshot(repo) == published


def test_halt_published_before_driver_write(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import ask_contract

    rd, _ = _owned_initial(repo)
    record_driver = ask_contract.record_driver_session_at
    published = {}

    def publish_halt():
        halted_run.write_halt_marker(rd, halted="run_failed", sizing_rel=None, marker_only=True)
        published.update(_snapshot(repo))

    def driver_after_halt(*args, **kwargs):
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(publish_halt).result(timeout=2)
        return record_driver(*args, **kwargs)

    monkeypatch.setattr(ask_contract, "record_driver_session_at", driver_after_halt)
    out = _start(repo)
    assert published and not out["ok"], out
    assert _snapshot(repo) == published


def test_timed_out_halt_during_stage_write_restores_original_bytes(repo, monkeypatch):
    rd, _ = _owned_initial(repo)
    write = ask_contract.atomic_write_bytes
    published = {}

    def publish_halt():
        halted_run.write_halt_marker(rd, halted="run_failed", sizing_rel=None, marker_only=True)
        published.update(_snapshot(repo))

    def write_after_halt(path, data, *args, **kwargs):
        if path == rd / "run-stage.json" and not published:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(publish_halt).result(timeout=2)
        return write(path, data, *args, **kwargs)

    monkeypatch.setattr(ask_contract, "atomic_write_bytes", write_after_halt)
    assert not _start(repo)["ok"]
    assert published and _snapshot(repo) == published


@pytest.mark.parametrize("evidence", ["halt", "native", "driver", "claimed", "foreign", "resume_record"])
def test_initial_start_refuses_contrary_evidence(repo, evidence):
    rd, token = _owned_initial(repo)
    caller = OWNER
    if evidence == "halt":
        halted_run.write_halt_marker(rd, halted="run_failed", sizing_rel=None, marker_only=True)
    elif evidence == "native":
        path = warp_live._submission_path(repo, RUN)
        sub = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**sub, "tool_use_id": "toolu_native"}), encoding="utf-8")
    elif evidence == "driver":
        from coordinator_core.ops.dispatch_emit.ask_contract import record_driver_session_at

        record_driver_session_at(rd, OWNER)
    elif evidence == "claimed":
        assert run_token.redeem(repo, RUN, token, SCRIPT)
    elif evidence == "foreign":
        caller = fixtures.DRIVER_C
    else:
        (rd / "refire-pending.json").write_text("{}", encoding="utf-8")
    _assert_refusal_preserves_records(repo, caller=caller)


def test_the_advertised_start_works_when_the_token_went_out_in_the_submit_reply(repo):
    """Only a launcher child's token is escrowed at emit."""
    rd, sent = _owned_initial(repo, escrowed=False)
    before = _snapshot(repo)
    assert _start(repo, dry_run=True)["ok"] and _snapshot(repo) == before
    notice = wait._unfired_run_reply(repo / ".git", RUN, None, caller_sid=OWNER)
    command = json.loads(notice["reason"].split("dispatch.minted_run '", 1)[1].removesuffix("'"))
    with warm_served_request(), session_identity_override(OWNER):
        out = ipc.get_op_handler("dispatch.minted_run")(command, repo / ".git")
    assert out["ok"], out
    token = run_token.escrowed(repo, RUN)
    assert token and token in Path(out["script_path"]).read_text(encoding="utf-8")
    live = run_token._read_rec(repo, RUN)
    assert all(run_token._matches(live, RUN, held, SCRIPT, repo) for held in (sent, token))
    assert fixtures._drivers(rd) == [OWNER]
    _assert_refusal_preserves_records(repo)


def test_the_mint_runs_after_the_stage_lock_and_only_for_the_winner(repo, monkeypatch):
    rd, _ = _owned_initial(repo, escrowed=False)
    bind = run_token.bind_resume_token
    calls = []

    def outside_the_lock(*args, **kwargs):
        assert not getattr(ask_contract._RUN_STAGE_HELD, "keys", set())
        assert fixtures._drivers(rd) == [OWNER]
        calls.append(args)
        return bind(*args, **kwargs)

    monkeypatch.setattr(run_token, "bind_resume_token", outside_the_lock)
    assert _start(repo)["ok"]
    _assert_refusal_preserves_records(repo)
    assert len(calls) == 1


@pytest.mark.parametrize("retry", ["named", "plain"])
@pytest.mark.parametrize("stage", ["minted", "staged"])
def test_a_failed_mint_releases_the_start_and_the_named_retry_works(repo, monkeypatch, stage, retry):
    _owned_initial(repo, stage, escrowed=False)
    before = _snapshot(repo)
    with monkeypatch.context() as patched:
        patched.setattr(run_token, "bind_resume_token", lambda *a, **k: None)
        out = _start(repo)
    assert not out["ok"] and out["refusal"].startswith(minted_run.REFUSAL_NO_RUN_TOKEN)
    assert _snapshot(repo) == before
    command = json.loads(out["refusal"].split(f"{minted_run.OP_NAME} ", 1)[1])
    if retry == "plain":
        del command["initial_only"]
    with warm_served_request(), session_identity_override(OWNER):
        again = ipc.get_op_handler("dispatch.minted_run")(command, repo / ".git")
    assert again["ok"], again


@pytest.mark.parametrize("change", ["stage", "driver", "halt", "fire"])
@pytest.mark.parametrize("stage", ["minted", "staged"])
def test_a_failed_mint_keeps_a_competing_change(repo, monkeypatch, stage, change):
    rd, token = _owned_initial(repo, stage, escrowed=False)
    published = {}

    def change_then_fail(*args, **kwargs):
        if change == "stage":
            ask_contract.write_run_stage_at(rd, "halted")
        elif change == "driver":
            ask_contract.record_driver_session_at(rd, fixtures.DRIVER_C)
        elif change == "halt":
            halted_run.write_halt_marker(rd, halted="run_failed", sizing_rel=None, marker_only=True)
        else:
            from coordinator_core.hooks.submit_engine_ask import write_direct_start_script

            script = write_direct_start_script(repo, RUN, SCRIPT, {"repoRoot": str(repo), "runToken": token})
            _, _, _, record = fire.reserve_fire(script, str(repo), "digest", concurrency_cap=None)
            assert record.get("run_id") == RUN
        published.update(_snapshot(repo))
        return None

    monkeypatch.setattr(run_token, "bind_resume_token", change_then_fail)
    out = _start(repo)
    assert not out["ok"] and out["refusal"].startswith(minted_run.REFUSAL_INITIAL_ONLY), out
    assert published and _without_activity(_snapshot(repo)) == _without_activity(published)


def test_a_halt_published_during_the_mint_hands_out_no_token(repo, monkeypatch):
    rd, _ = _owned_initial(repo, escrowed=False)
    bind = run_token.bind_resume_token

    def halt_then_bind(*args, **kwargs):
        halted_run.write_halt_marker(rd, halted="run_failed", sizing_rel=None, marker_only=True)
        return bind(*args, **kwargs)

    monkeypatch.setattr(run_token, "bind_resume_token", halt_then_bind)
    out = _start(repo)
    assert not out["ok"] and not out.get("fire_args") and not out.get("script_path")


@pytest.mark.parametrize("defect", ["other_script", "expired", "claimed", "absent"])
def test_an_unescrowed_start_needs_a_fresh_unclaimed_record_of_the_initial_script(repo, defect):
    _, token = _owned_initial(repo, escrowed=False)
    path = run_token._record_path(repo, RUN)
    record = json.loads(path.read_text(encoding="utf-8"))
    if defect == "other_script":
        path.write_text(json.dumps({**record, "script_path": "scratch/warp/other.workflow.mjs"}), encoding="utf-8")
    elif defect == "expired":
        path.write_text(json.dumps({**record, "minted_at": time.time() - run_token.TTL_SECONDS - 60}), encoding="utf-8")
    elif defect == "claimed":
        assert run_token.redeem(repo, RUN, token, SCRIPT)
    else:
        path.unlink()
    _assert_refusal_preserves_records(repo)


@pytest.mark.parametrize("escrowed", [True, False])
@pytest.mark.parametrize("stage", ["minted", "staged"])
def test_initial_start_has_one_winner_before_any_fire(repo, stage, escrowed):
    rd, token = _owned_initial(repo, stage, escrowed)
    ready = Barrier(2)

    def request():
        ready.wait(timeout=2)
        return _start(repo)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: request(), range(2)))
    winners = [out for out in results if out["ok"]]
    assert len(winners) == 1, results
    assert winners[0]["run_script"] == SCRIPT
    token = token if escrowed else run_token.escrowed(repo, RUN)
    assert token in (repo / winners[0]["script_path"]).read_text(encoding="utf-8")
    assert fixtures._drivers(rd) == [OWNER]
    _assert_refusal_preserves_records(repo)


def test_initial_dry_run_and_legacy_start_args_are_read_only(repo):
    _owned_initial(repo)
    before = _snapshot(repo)
    assert _start(repo, dry_run=True)["ok"]
    assert minted_run.start_args(repo, RUN, wait=False, mint=False)["ok"]
    assert _snapshot(repo) == before
    assert _start(repo)["ok"]


def test_initial_pending_and_stale_engine_do_not_recompose(repo, monkeypatch):
    _, _ = _owned_initial(repo)
    script = repo / SCRIPT
    script.unlink()
    before = _snapshot(repo)
    out = _start(repo)
    assert not out["ok"] and out["status"] == minted_run.STATUS_EMIT_PENDING
    assert _snapshot(repo) == before
    script.write_text("// initial\n", encoding="utf-8")
    monkeypatch.setattr(minted_run, "script_emitted_under_other_engine", lambda *_: True)
    before = _snapshot(repo)
    assert _start(repo)["refusal"].startswith(minted_run.REFUSAL_STALE_ENGINE)
    assert _snapshot(repo) == before


def _hold_stage_lock(record_dir, ready, release):
    with ask_contract.run_stage_section(record_dir):
        ready.set()
        release.wait(10)


def _hold_stage_lock_briefly(record_dir, ready, go):
    with ask_contract.run_stage_section(record_dir):
        ready.set()
        assert go.wait(5)
        time.sleep(0.4)


@pytest.mark.parametrize("prior,stage", [(None, "minted"), ("minted", "staged"),
                                        ("staged", "halted"), ("staged", "landed")])
def test_durable_stage_waits_for_cross_process_holder(repo, monkeypatch, prior, stage):
    rd = fixtures._repo(repo, stage=prior)
    context = multiprocessing.get_context("spawn")
    ready, go = context.Event(), context.Event()
    process = context.Process(target=_hold_stage_lock_briefly, args=(rd, ready, go))
    process.start()
    try:
        assert ready.wait(5)
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("stage stamp spawned a child"))
        go.set()
        start, cpu = time.monotonic(), time.process_time()
        if stage in ("minted", "landed"):
            ask_contract.write_run_stage_at(rd, stage, session_id=OWNER)
        else:
            ask_contract.stamp_run_stage(repo, RUN, stage, session_id=OWNER)
        elapsed, process_ms = time.monotonic() - start, (time.process_time() - cpu) * 1000
        assert json.loads((rd / "run-stage.json").read_bytes())["stage"] == stage
        print(f"durable {stage}: elapsed_ms={elapsed * 1000:.2f}, process_ms={process_ms:.2f}, spawns=0")
        assert elapsed < 2 and process_ms < 500
    finally:
        go.set()
        process.join(5)
        if process.is_alive():
            process.terminate()
            process.join(5)
    assert process.exitcode == 0


@pytest.mark.parametrize("caller", ["direct", "stamp", "research"])
def test_mandatory_timeout_reports_at_source_and_preserves_stage(repo, caplog, caller):
    rd, _ = _owned_initial(repo)
    context = multiprocessing.get_context("spawn")
    ready, release = context.Event(), context.Event()
    process = context.Process(target=_hold_stage_lock, args=(rd, ready, release))
    process.start()
    try:
        assert ready.wait(5)
        original = (rd / "run-stage.json").read_bytes()
        key = ask_contract.os.path.normcase(str(ask_contract._run_stage_lock_path(rd)))
        with ask_contract._RUN_STAGE_LOCKS_GUARD:
            local_lock = ask_contract._RUN_STAGE_LOCKS.setdefault(key, ask_contract.threading.RLock())
        local_ready, go = Event(), Event()

        def hold_thread():
            with local_lock:
                local_ready.set()
                assert go.wait(5)
                time.sleep(0.3)

        with ThreadPoolExecutor(max_workers=1) as pool:
            holder = pool.submit(hold_thread)
            assert local_ready.wait(5)
            start, cpu = time.monotonic(), time.process_time()
            go.set()
            if caller == "direct":
                with pytest.raises(ask_contract.RunStageLockTimeout):
                    ask_contract.write_run_stage_at(rd, "landed")
            elif caller == "stamp":
                ask_contract.stamp_run_stage(repo, RUN, "landed")
            else:
                assert ask_contract.stamp_closed_research_asks(repo, RUN, None) == []
            elapsed, process_ms = time.monotonic() - start, (time.process_time() - cpu) * 1000
            holder.result(timeout=5)
        assert 0.75 <= elapsed < 1.15
        assert "RunStageLockTimeout" in caplog.text and RUN in caplog.text
        assert (rd / "run-stage.json").read_bytes() == original
        print(f"timeout {caller}: elapsed_ms={elapsed * 1000:.2f}, process_ms={process_ms:.2f}")
        assert process_ms < 500
    finally:
        release.set()
        process.join(5)
        if process.is_alive():
            process.terminate()
            process.join(5)


@pytest.mark.deliberate_wall_clock(reason="another process holds the lock; the timeout must end the wait")
def test_cross_process_lock_timeout_and_dead_holder_release(repo):
    rd, _ = _owned_initial(repo)
    context = multiprocessing.get_context("spawn")
    ready, release = context.Event(), context.Event()
    process = context.Process(target=_hold_stage_lock, args=(repo / "scratch" / "warp" / RUN, ready, release))
    process.start()
    try:
        assert ready.wait(5)
        before = _snapshot(repo)
        moment = time.monotonic()
        out = _start(repo)
        assert not out["ok"] and "lock timed out" in out["refusal"], out
        elapsed = time.monotonic() - moment
        print(f"contended initial start: elapsed_ms={elapsed * 1000:.2f}")
        assert elapsed < 0.5
        assert _snapshot(repo) == before
        heartbeat_start = time.monotonic()
        assert not ask_contract.touch_run_activity(rd)
        assert time.monotonic() - heartbeat_start < 0.5
        assert _snapshot(repo) == before
        with pytest.raises(ask_contract.RunStageLockTimeout):
            ask_contract.write_run_stage_at(rd, "staged")
        with pytest.raises(ask_contract.RunStageLockTimeout):
            fire.reserve_fire(repo / SCRIPT, str(repo), "digest", concurrency_cap=None)
        assert not list(fire._registry_dir().glob("*.json"))
    finally:
        process.terminate()
        process.join(5)
    assert not process.is_alive()
    assert _start(repo)["ok"]


def test_halt_is_published_even_when_another_process_holds_lock(repo):
    rd, _ = _owned_initial(repo)
    context = multiprocessing.get_context("spawn")
    ready, release = context.Event(), context.Event()
    process = context.Process(target=_hold_stage_lock, args=(rd, ready, release))
    process.start()
    try:
        assert ready.wait(5)
        target = halted_run.write_halt_marker(rd, halted="run_failed", sizing_rel=None, marker_only=True)
        assert target.is_file()
        _assert_refusal_preserves_records(repo)
    finally:
        release.set()
        process.join(5)
        if process.is_alive():
            process.terminate()
            process.join(5)
    _assert_refusal_preserves_records(repo)


@pytest.mark.parametrize("direct_launcher", [False, True])
def test_fire_reservation_after_preparation_refuses_initial_start(repo, monkeypatch, direct_launcher):
    rd, token = _owned_initial(repo)
    # Keep token admission's deferred heartbeat from racing the record snapshots.
    assert ask_contract.touch_run_activity(rd)
    script = repo / SCRIPT
    if direct_launcher:
        from coordinator_core.hooks.submit_engine_ask import write_direct_start_script

        script = write_direct_start_script(repo, RUN, SCRIPT, {"repoRoot": str(repo), "runToken": token})
    prepare = minted_run.start_args
    published = {}

    def reserve_after_preparation(*args, **kwargs):
        out = prepare(*args, **kwargs)
        assert out["ok"]
        _, _, path, record = fire.reserve_fire(script, str(repo), "digest", concurrency_cap=None)
        assert record.get("run_id") == (RUN if direct_launcher else None)
        assert record["state"] == "pending"
        published.update(_snapshot(repo))
        published[str(path)] = path.read_bytes()
        return out

    monkeypatch.setattr(minted_run, "start_args", reserve_after_preparation)
    out = _start(repo)
    assert not out["ok"], out
    assert {name: Path(name).read_bytes() for name in published} == published


@pytest.mark.parametrize("explicit", [True, False])
def test_headless_reservation_and_publication_keep_the_same_run(repo, monkeypatch, explicit):
    from coordinator_core.ops.workflow_fire import headless
    from coordinator_core.warm import sandboxed_spawn

    _, token = _owned_initial(repo)
    script = repo / SCRIPT
    if explicit:
        script = script.with_name("launcher.workflow.mjs")
        script.write_text("return {};", encoding="utf-8")
    monkeypatch.setattr(sandboxed_spawn, "caller_is_sandboxed", lambda: False)
    monkeypatch.setattr(headless, "_worker_engine_root", lambda: repo)
    monkeypatch.setattr(headless.backend_preflight, "preflight", lambda *_: {})
    monkeypatch.setattr(fire, "_resolve_target_repo", lambda *_: str(repo))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("spawn before reservation check"))

    class Captured(Exception):
        pass

    def capture(record, root, fire_id, run_id, caller):
        path = fire._registry_dir(str(repo)) / f"{fire_id}.json"
        pending = json.loads(path.read_bytes())
        assert pending["state"] == "pending"
        assert pending.get("run_id") == record.get("run_id") == run_id == RUN
        assert not getattr(ask_contract._RUN_STAGE_HELD, "keys", set())
        raise Captured

    monkeypatch.setattr(headless, "_publish_owned_fire", capture)
    with pytest.raises(Captured):
        headless.start(str(script), cwd=str(repo), run_id=RUN if explicit else None,
                       args=None if explicit else {"runToken": token}, concurrency_cap=None)
    _assert_refusal_preserves_records(repo)


def test_unadmitted_direct_launcher_cannot_assign_a_fire_to_a_run(repo):
    from coordinator_core.hooks.submit_engine_ask import write_direct_start_script

    _owned_initial(repo)
    launcher = write_direct_start_script(repo, RUN, SCRIPT, {"repoRoot": str(repo), "runToken": "0" * 32})
    _, _, _, record = fire.reserve_fire(launcher, str(repo), "digest", concurrency_cap=None)
    assert "run_id" not in record


def test_stage_section_is_reentrant_and_releases_on_exception(repo):
    rd, _ = _owned_initial(repo)
    with pytest.raises(RuntimeError):
        with ask_contract.run_stage_section(rd):
            with ask_contract.run_stage_section(repo / "scratch" / "warp" / RUN):
                raise RuntimeError("synthetic failure")
    assert _start(repo)["ok"]


def test_direct_launcher_running_receipt_refuses_initial_start(repo, monkeypatch):
    from coordinator_core.hooks.submit_engine_ask import write_direct_start_script
    from coordinator_core.ops.workflow_fire.tests.test_fire import _FakePopen, _patch_plugin_dir

    _, token = _owned_initial(repo)
    launcher = write_direct_start_script(repo, RUN, SCRIPT, {"repoRoot": str(repo), "runToken": token})
    _patch_plugin_dir(monkeypatch)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *a, **k: _FakePopen(*a, **k))
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)
    record = fire.fire_workflow(str(launcher), cwd=str(repo), concurrency_cap=None)
    assert record["state"] == "running" and record["run_id"] == RUN
    _assert_refusal_preserves_records(repo)


def _request_initial_start(root, ready, go, result):
    from unittest.mock import patch

    with patch.object(_settings_home, "machine_local_dir", lambda: root.parent / "local"):
        ready.set()
        if go.wait(5):
            result.send(_start(root))
        result.close()


def test_cross_process_initial_starts_have_one_receipt(repo):
    rd, _ = _owned_initial(repo)
    context = multiprocessing.get_context("spawn")
    go = context.Event()
    ready = [context.Event(), context.Event()]
    pipes = [context.Pipe(duplex=False), context.Pipe(duplex=False)]
    processes = [context.Process(target=_request_initial_start, args=(repo, event, go, pipe[1]))
                 for event, pipe in zip(ready, pipes)]
    for process in processes:
        process.start()
    try:
        assert all(event.wait(5) for event in ready)
        go.set()
        assert all(pipe[0].poll(5) for pipe in pipes)
        replies = [pipe[0].recv() for pipe in pipes]
        assert sum(reply["ok"] for reply in replies) == 1, replies
        assert fixtures._drivers(rd) == [OWNER]
    finally:
        for process in processes:
            process.join(5)
            if process.is_alive():
                process.terminate()
                process.join(5)
        for pipe in pipes:
            for end in pipe:
                end.close()


@pytest.mark.parametrize("escrowed", [True, False])
def test_uncontended_start_process_budget(repo, monkeypatch, escrowed):
    _owned_initial(repo, escrowed=escrowed)
    spawn = subprocess.Popen
    commands = []

    def track_spawn(*args, **kwargs):
        assert not getattr(ask_contract._RUN_STAGE_HELD, "keys", set()), args
        commands.append(args[0])
        return spawn(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", track_spawn)
    started = time.process_time()
    out = _start(repo)
    elapsed_ms = (time.process_time() - started) * 1000
    assert out["ok"], out
    print(f"initial start: process_ms={elapsed_ms:.2f}, spawns={len(commands)}")
    assert elapsed_ms < 500
