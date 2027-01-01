"""session_sizing_state: route/plan semantics and the fail-safe default."""

from __future__ import annotations

import json
import os
import time

import pytest

from coordinator_core import warp_live
from coordinator_core.hooks import flag_em_poll_in_flight as poll
from coordinator_core.hooks import nudge_unrouted_sizing as sizing
from coordinator_core.session import engine_route_state
from coordinator_core.session.engine_route_state import ProbeFault, is_non_em_worker_payload, session_route_phase, session_sizing_state
from coordinator_core.tui_status.session_status import SessionStatusStore
from pathlib import Path


def test_worker_fallback_needs_a_distinct_parent_with_a_bound_or_live_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    payload = {"session_id": "worker-1", "cwd": str(tmp_path),
               "env": {"COORDINATOR_PARENT_SESSION_ID": "parent-1"}}
    monkeypatch.setattr(SessionStatusStore, "bound_run", lambda self, sid, root: None)
    monkeypatch.setattr(warp_live, "live_run_for_session", lambda root, sid: None)
    assert is_non_em_worker_payload(payload) is False
    monkeypatch.setattr(warp_live, "live_run_for_session", lambda root, sid: "run-1")
    assert is_non_em_worker_payload(payload) is True
    monkeypatch.setattr(warp_live, "live_run_for_session", lambda root, sid: None)
    monkeypatch.setattr(SessionStatusStore, "bound_run", lambda self, sid, root: (object(), "run-1", None))
    assert is_non_em_worker_payload(payload) is True


def test_executor_main_session_with_a_foreign_submitted_live_run_is_a_worker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import ask_contract

    payload = {"session_id": "executor-1", "cwd": str(tmp_path), "env": {}}
    monkeypatch.setattr(warp_live, "live_run_for_session", lambda root, sid: "run-9")
    monkeypatch.setattr(ask_contract, "read_run_stage", lambda root, run: {"session_id": "em-1"})
    assert is_non_em_worker_payload(payload) is True
    monkeypatch.setattr(ask_contract, "read_run_stage", lambda root, run: {"session_id": "executor-1"})
    assert is_non_em_worker_payload(payload) is False
    muse_parent = {"session_id": "child-1", "cwd": str(tmp_path), "env": {"MUSE_SESSION_ID": "executor-1"}}
    monkeypatch.setattr(warp_live, "live_run_for_session", lambda root, sid: "run-9" if sid == "executor-1" else None)
    monkeypatch.setattr(ask_contract, "read_run_stage", lambda root, run: {"session_id": "em-1"})
    assert is_non_em_worker_payload(muse_parent) is True


def test_admission_attempts_pid_proves_a_mid_flight_worker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import json as _json

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    native = tmp_path / "data/muse/runtime/muse/sessions/worker-2.json"
    native.parent.mkdir(parents=True)
    native.write_text(_json.dumps({"process_generation_hint": "pid=4242"}))
    agent = tmp_path / ".coordinator-local/coordinator-sessions/workflow-fires/headless/fire-1/agents/0"
    agent.mkdir(parents=True)
    (agent / "attempts.json").write_text(_json.dumps([{"attempt": 0, "pid": 4242}]))
    (agent / "admission.json").write_text(_json.dumps({"session_id": "em-1"}))
    payload = {"session_id": "worker-2", "cwd": str(tmp_path), "env": {}}
    assert is_non_em_worker_payload(payload) is True
    (agent / "admission.json").write_text(_json.dumps({"session_id": "worker-2"}))
    assert is_non_em_worker_payload(payload) is False


def test_worker_fallback_never_admits_a_self_parent_or_a_plain_em(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(SessionStatusStore, "bound_run", lambda self, sid, root: (object(), "run-1", None))
    self_parent = {"session_id": "s-1", "cwd": str(tmp_path), "env": {"COORDINATOR_PARENT_SESSION_ID": "s-1"}}
    assert is_non_em_worker_payload(self_parent) is False
    assert is_non_em_worker_payload({"session_id": "em-1", "cwd": str(tmp_path), "env": {}}) is False
    assert is_non_em_worker_payload({"session_id": "em-1", "env": {"COORDINATOR_AGENT_ROLE": "workflow-agent"}}) is True
    assert engine_route_state.is_non_em_worker_payload({"agent_id": "a-1"}) is True


def _touched(monkeypatch, rels, route: str = "dispatch", plans=()) -> None:
    monkeypatch.setattr(sizing, "_repo_root", lambda p: "/repo")
    monkeypatch.setattr(sizing, "_session_touched_sizing_files", lambda s, r: rels)
    monkeypatch.setattr(sizing, "_load_sizing_object", lambda r, rel: {"route": route})
    monkeypatch.setattr(sizing, "_session_touched_plan_files", lambda s, r: list(plans))


@pytest.mark.parametrize("route,plans,pending", [
    ("plan", [], True), ("spec-dispatch", [], True),
    ("plan", ["docs/plans/p.md"], False), ("dispatch", [], False),
])
def test_touched_sizing_reads_the_route(monkeypatch: pytest.MonkeyPatch, route, plans, pending) -> None:
    _touched(monkeypatch, ["state/sizings/a.yaml"], route, plans)
    assert session_sizing_state({"cwd": "/repo"}, "s") == (True, pending)


@pytest.mark.parametrize("runs,expected", [(["r1"], True), ([], False)])
def test_no_sizing_falls_back_to_session_workflow_runs(monkeypatch: pytest.MonkeyPatch, runs, expected) -> None:
    _touched(monkeypatch, [])
    monkeypatch.setattr(poll, "session_workflow_run_ids", lambda s: runs)
    assert session_sizing_state({"cwd": "/repo"}, "s") == (expected, False)


def test_any_exception_fails_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(p):
        raise RuntimeError("x")

    monkeypatch.setattr(sizing, "_repo_root", boom)
    state = session_sizing_state({"cwd": "/repo"}, "s")
    assert state == (True, False) and isinstance(state, ProbeFault)


def test_no_repo_root_fails_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sizing, "_repo_root", lambda p: None)
    state = session_sizing_state({"cwd": "/repo"}, "s")
    assert state == (True, False) and not isinstance(state, ProbeFault)


def _route(monkeypatch, runs, live) -> None:
    from coordinator_core import warp_live

    monkeypatch.setattr(poll, "session_workflow_run_ids", lambda s: runs)
    monkeypatch.setattr(warp_live, "live_run_for_session", lambda root, sid: live)


def _marker(tmp_path, run_id, status=None) -> None:
    d = tmp_path / "state" / "warp" / run_id
    d.mkdir(parents=True)
    if status:
        (d / "halted.json").write_text(json.dumps({"status": status}), encoding="utf-8")


def test_phase_unfired_without_run_ids(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _route(monkeypatch, [], None)
    phase = session_route_phase(tmp_path, "s")
    assert phase == "unfired" and phase.run_id is None


def test_phase_in_flight_names_the_live_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _route(monkeypatch, ["w1"], "ask-1")
    phase = session_route_phase(tmp_path, "s")
    assert phase == "in_flight" and phase.run_id == "ask-1"


def test_phase_landed_green_with_no_marker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _route(monkeypatch, ["w1"], None)
    _marker(tmp_path, "ask-1")
    phase = session_route_phase(tmp_path, "s", "ask-1")
    assert phase == "landed_green" and phase.run_id == "ask-1"


def test_phase_landed_green_with_landed_marker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _route(monkeypatch, ["w1"], None)
    _marker(tmp_path, "ask-1", "landed")
    assert session_route_phase(tmp_path, "s", "ask-1") == "landed_green"


def test_phase_halted_on_halted_marker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _route(monkeypatch, ["w1"], None)
    _marker(tmp_path, "ask-1", "halted")
    phase = session_route_phase(tmp_path, "s", "ask-1")
    assert phase == "halted" and phase.run_id == "ask-1"


def test_phase_unknown_without_a_remembered_engine_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _route(monkeypatch, ["w1"], None)
    assert session_route_phase(tmp_path, "s") == "unknown"


def test_phase_unknown_on_exception(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def boom(s):
        raise RuntimeError("x")

    monkeypatch.setattr(poll, "session_workflow_run_ids", boom)
    assert session_route_phase(tmp_path, "s") == "unknown"


def _native(monkeypatch, tmp_path, live=None, records=(), driver_live=True):
    from coordinator_core import warp_live
    from coordinator_core.ops.workflow_fire import fire

    monkeypatch.setattr(poll, "session_workflow_run_ids", lambda s: [])
    monkeypatch.setattr(warp_live, "live_run_for_session", lambda root, sid: live)
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: tmp_path / "fires")
    monkeypatch.setattr(
        fire, "open_records_of_run",
        lambda d, run_id: [r for r in records if r.get("run_id") == run_id and r.get("state") != "exited"])
    monkeypatch.setattr(fire, "_driver_live", lambda record: driver_live)
    monkeypatch.setattr(fire, "_log_size_bytes", lambda p: 0)


def _fire_record(state="running", started=True):
    return {"fire_id": "92dae153", "run_id": "7be471", "execution_started": started,
            "state": state, "pid": 1, "log_path": "", "log_size_bytes": 0}


def test_native_token_record_is_in_flight_without_harness_runs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _native(monkeypatch, tmp_path, live="7be471")
    phase = session_route_phase(tmp_path, "codex-sid")
    assert phase == "in_flight" and phase.run_id == "7be471"


def test_native_prior_run_with_a_live_started_fire_is_in_flight(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _native(monkeypatch, tmp_path, records=[_fire_record()])
    phase = session_route_phase(tmp_path, "codex-sid", "7be471")
    assert phase == "in_flight" and phase.run_id == "7be471"


@pytest.mark.parametrize("record,driver_live", [
    (_fire_record("exited"), True),
    (_fire_record("running"), False),
    (_fire_record(started=False), True),
    ({**_fire_record(), "run_id": "other"}, True),
])
def test_native_prior_run_not_live_is_still_unfired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, record, driver_live) -> None:
    _native(monkeypatch, tmp_path, records=[record], driver_live=driver_live)
    assert session_route_phase(tmp_path, "codex-sid", "7be471") == "unfired"


def test_native_prior_run_with_halted_marker_is_halted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _native(monkeypatch, tmp_path)
    _marker(tmp_path, "7be471", "halted")
    phase = session_route_phase(tmp_path, "codex-sid", "7be471")
    assert phase == "halted" and phase.run_id == "7be471"


def test_native_no_token_no_prior_is_unfired_and_never_reads_the_registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.workflow_fire import fire

    _native(monkeypatch, tmp_path, records=[_fire_record()])
    monkeypatch.setattr(fire, "open_records_of_run", lambda d, run_id: pytest.fail("registry read without a prior id"))
    assert session_route_phase(tmp_path, "codex-sid") == "unfired"


@pytest.mark.parametrize("legacy_binding", [False, True])
@pytest.mark.parametrize("state,exit_code,driver_live,reservation_age,expected", [
    ("running", None, True, 0, "in_flight"),
    ("running", None, False, 0, "unknown"),
    ("pending", None, False, 1, "in_flight"),
    ("pending", None, False, 31, "unknown"),
    ("exited", 1, False, 0, "halted"),
    ("exited", 0, False, 0, "unknown"),
])
def test_native_guard_uses_bound_fire_without_harness_record(
    monkeypatch, tmp_path, state, exit_code, driver_live, reservation_age, expected, legacy_binding,
):
    from coordinator_core.hooks import _em_post_fire
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, stamp_run_fire, write_run_stage_at
    from coordinator_core.ops.workflow_fire import fire
    from coordinator_core.tui_status import session_status

    sid = "00000000-0000-4000-8000-000000000002"
    run_id = "ask-native"
    owner = session_status.SessionOwner(sid, "registration", repo_root=tmp_path)
    store = session_status.SessionStatusStore(tmp_path / "status", resolve_owner=lambda _: owner)
    monkeypatch.setattr(session_status, "SessionStatusStore", lambda: store)
    _route(monkeypatch, [], None)
    _touched(monkeypatch, [])
    monkeypatch.setattr(sizing, "_repo_root", lambda _: str(tmp_path))
    registry = tmp_path / "fire-records"
    registry.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda _: registry)
    monkeypatch.setattr(fire, "_driver_live", lambda _: driver_live)

    store.bind_run(owner, tmp_path, run_id, fire_id=None if legacy_binding else "native-fire")
    stage_dir = record_dir(tmp_path, run_id)
    write_run_stage_at(stage_dir, "staged", session_id=sid)
    if legacy_binding:
        assert stamp_run_fire(tmp_path, run_id, "native-fire", owner.generation)
    receipt = {
        "fire_id": "native-fire", "run_id": run_id, "executor": "headless", "caller_session_id": sid,
        "registration_generation": owner.generation, "repo_root": str(tmp_path),
        "state": state, "exit_code": exit_code, "reserved_at": time.time() - reservation_age,
    }
    path = registry / "native-fire.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")

    phase = session_route_phase(tmp_path, sid)
    assert (phase, phase.run_id) == (expected, run_id)
    assert _em_post_fire.live_run_ids(sid, str(tmp_path)) == ([run_id] if expected == "in_flight" else [])
    assert session_sizing_state({"cwd": str(tmp_path)}, sid) == (True, False)

    path.write_text(json.dumps({**receipt, "registration_generation": "retired"}), encoding="utf-8")
    assert session_route_phase(tmp_path, sid) == "unfired"
    assert _em_post_fire.live_run_ids(sid, str(tmp_path)) == []


def test_exited_bound_fire_yields_to_current_owned_stage(tmp_path, monkeypatch):
    from coordinator_core.hooks import _em_post_fire
    from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage
    from coordinator_core.ops.workflow_fire import fire, headless
    from coordinator_core.tui_status import session_status

    sid = "00000000-0000-4000-8000-000000000002"
    run_id = "ask-native"
    owner = session_status.SessionOwner(sid, "registration", repo_root=tmp_path)
    store = session_status.SessionStatusStore(tmp_path / "status", resolve_owner=lambda _: owner)
    monkeypatch.setattr(session_status, "SessionStatusStore", lambda: store)
    monkeypatch.setattr(session_status, "registered_session_owner", lambda _: owner)
    _route(monkeypatch, [], None)
    registry = tmp_path / "fires"
    registry.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda _: registry)
    monkeypatch.setattr(fire, "_driver_live", lambda _: True)
    monkeypatch.setattr(fire, "open_records_of_run", lambda _, run_id: pytest.fail("listed the fire registry"))

    store.bind_run(owner, tmp_path, run_id, fire_id="old-fire")
    write_run_stage(tmp_path, run_id, "staged")
    old = {
        "fire_id": "old-fire", "run_id": run_id, "executor": "headless",
        "caller_session_id": sid, "registration_generation": owner.generation,
        "repo_root": str(tmp_path), "state": "exited", "exit_code": 1,
    }
    (registry / "old-fire.json").write_text(json.dumps(old), encoding="utf-8")
    current = dict(old, fire_id="current-fire", state="running", pid=1, execution_started=True)
    with monkeypatch.context() as failed_binding:
        def busy(*args, **kwargs):
            raise OSError("status publication busy")

        failed_binding.setattr(store, "bind_run", busy)
        headless._publish_owned_fire(current, tmp_path, "current-fire", run_id, sid)
    assert store.bound_run(sid, tmp_path)[2] == "old-fire"

    entry = registry / "current-fire.json"
    entry.write_text(json.dumps(current), encoding="utf-8")
    phase = session_route_phase(tmp_path, sid, run_id)
    assert (phase, phase.run_id) == ("in_flight", run_id)
    assert _em_post_fire.live_run_ids(sid, str(tmp_path)) == [run_id]

    for field, value in (
        ("caller_session_id", "foreign"), ("registration_generation", "retired"),
        ("run_id", "ask-foreign"), ("repo_root", str(tmp_path / "foreign")),
    ):
        entry.write_text(json.dumps({**current, field: value}), encoding="utf-8")
        assert session_route_phase(tmp_path, sid, run_id) == "halted", field
        assert _em_post_fire.live_run_ids(sid, str(tmp_path)) == [], field


@pytest.mark.parametrize("caller, same_repo, started, driver_live, expected", [
    ("requesting-codex", True, True, True, "in_flight"),
    ("other-codex", True, True, True, "unfired"),
    ("requesting-codex", False, True, True, "unfired"),
    ("requesting-codex", True, False, True, "unfired"),
    ("requesting-codex", True, True, False, "unfired"),
])
def test_native_prior_fire_requires_the_same_caller_and_repo(
    monkeypatch, tmp_path, caller, same_repo, started, driver_live, expected,
):
    from coordinator_core.hooks import _em_post_fire
    from coordinator_core.session import em_turn_count
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_run_fire, write_run_stage
    from coordinator_core.ops.workflow_fire import fire
    from coordinator_core.tui_status import session_status

    _route(monkeypatch, [], None)
    monkeypatch.setattr(run_token, "live_records", lambda _: iter(()))
    monkeypatch.setattr(run_token, "session_records", lambda *_: [])
    store =session_status.SessionStatusStore(tmp_path / "status", resolve_owner=lambda _: None)
    monkeypatch.setattr(session_status, "SessionStatusStore", lambda: store)
    registry = tmp_path / "fire-records"
    registry.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda _: registry)
    monkeypatch.setattr(fire, "_driver_live", lambda _: driver_live)
    read_record = fire._read_record
    reads = []

    def read_one(path):
        reads.append(path)
        return read_record(path)

    monkeypatch.setattr(fire, "_read_record", read_one)
    monkeypatch.setattr(fire, "open_records_of_run", lambda _, run_id: pytest.fail("listed the fire registry"))
    receipt = {
        "fire_id": "native-fire", "run_id": "ask-native", "executor": "headless",
        "caller_session_id": caller, "repo_root": str(tmp_path if same_repo else tmp_path / "other"),
        "execution_started": started, "state": "running", "pid": 1,
    }
    (registry / "native-fire.json").write_text(json.dumps(receipt), encoding="utf-8")

    write_run_stage(tmp_path, "ask-native", "staged")
    assert stamp_run_fire(tmp_path, "ask-native", "native-fire")

    phase = session_route_phase(tmp_path, "requesting-codex", "ask-native")
    assert (phase, phase.run_id) == (expected, "ask-native" if expected == "in_flight" else None)

    state = tmp_path / "em-turns.json"
    state.write_text(json.dumps({**em_turn_count.fresh_state(), "last_engine_run_id": "ask-native"}), encoding="utf-8")
    monkeypatch.setattr(em_turn_count, "state_path", lambda *_: state)
    assert _em_post_fire.live_run_ids("requesting-codex", str(tmp_path)) == (
        ["ask-native"] if expected == "in_flight" else []
    )

    run = tmp_path / "state" / "warp" / "ask-native"
    run.mkdir(parents=True, exist_ok=True)
    (run / "run.json").write_text("{}", encoding="utf-8")
    (run / "run.spine.md").write_text(
        "```yaml plan-tasks\n- id: C1\n  performer: em\n  disposition: open\n"
        "  writes:\n    - docs/verdict.md\n```\n", encoding="utf-8",
    )
    assert _em_post_fire._is_em_row_surface(
        os.path.normcase(str(tmp_path / "docs" / "verdict.md")), str(tmp_path), "requesting-codex",
    ) == (expected == "in_flight")

    assert reads == [registry / "native-fire.json"] * 3

    if expected == "in_flight":
        monkeypatch.setattr(run_token, "session_records", lambda _, session: [
            r for r in (
                {"session_id": "different-session", "run_id": "ask-unrelated"},
                {"session_id": "requesting-codex", "run_id": "ask-native"},
            ) if r["session_id"] == session
        ])
        assert session_route_phase(tmp_path, "requesting-codex").run_id == "ask-native"
        assert reads[-1] == registry / "native-fire.json"
        stamps = iter((0.0, 0.1, 0.2, 0.251))
        monkeypatch.setattr(_em_post_fire, "_now", lambda: next(stamps))
        assert _em_post_fire.live_run_ids("requesting-codex", str(tmp_path)) == []


@pytest.mark.parametrize("unusable_stage", [None, "halted", "stale_pointer"])
def test_native_stage_index_miss_uses_admission_or_stays_unknown(tmp_path, monkeypatch, unusable_stage):
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_run_fire, write_run_stage
    from coordinator_core.ops.workflow_fire import fire
    from coordinator_core.ops.workflow_fire.receipt import stamp_fire_ownership
    from coordinator_core.session import engine_route_state as routes

    session_id, run_id, fire_id = "requesting-codex", "ask-native", "native-fire"
    script = tmp_path / "native.workflow.mjs"
    script.write_text("return {};", encoding="utf-8")
    script.with_name(script.name + ".emitted.json").write_text("{}", encoding="utf-8")
    if unusable_stage == "stale_pointer":
        write_run_stage(tmp_path, run_id, "staged")
        assert stamp_run_fire(tmp_path, run_id, "old-fire")
    else:
        if unusable_stage:
            write_run_stage(tmp_path, run_id, unusable_stage)
        assert not stamp_run_fire(tmp_path, run_id, fire_id)

    _route(monkeypatch, [], None)
    monkeypatch.setattr(routes, "native_session_route_phase", lambda *_: None)
    token = {"session_id": session_id, "run_id": run_id, "script_path": str(script)}
    monkeypatch.setattr(run_token, "session_records", lambda _, session: [token] if token["session_id"] == session else [])
    registry = tmp_path / "fires"
    registry.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda _: registry)
    monkeypatch.setattr(fire, "_driver_live", lambda _: True)
    monkeypatch.setattr(fire, "open_records_of_run", lambda _, run_id: pytest.fail("listed the fire registry"))
    receipt = {
        "fire_id": fire_id, "run_id": run_id, "executor": "headless",
        "caller_session_id": session_id, "repo_root": str(tmp_path), "script_path": str(script),
        "execution_started": True, "state": "running", "pid": 1,
    }
    (registry / f"{fire_id}.json").write_text(json.dumps(receipt), encoding="utf-8")
    if unusable_stage == "stale_pointer":
        old = dict(receipt, fire_id="old-fire", state="exited")
        (registry / "old-fire.json").write_text(json.dumps(old), encoding="utf-8")

    remembered = session_route_phase(tmp_path, session_id, run_id)
    if unusable_stage == "stale_pointer":
        assert remembered == "unfired"
    else:
        assert (remembered, remembered.run_id) == ("unknown", run_id)
    assert session_route_phase(tmp_path, session_id) == "unfired"
    assert stamp_fire_ownership(script, fire_id, "fixture-token")
    for prior in (None, run_id):
        admitted = session_route_phase(tmp_path, session_id, prior)
        assert (admitted, admitted.run_id) == ("in_flight", run_id)

    with monkeypatch.context() as exact_lookup:
        exact_lookup.setattr(run_token, "_record_home", lambda _: tmp_path / "tokens")
        run_token.mint(tmp_path, run_id, str(script), session_id=session_id)
        exact_lookup.setattr(run_token, "live_records", lambda _: pytest.fail("listed run tokens"))
        exact_lookup.setattr(run_token, "session_records", lambda *_: pytest.fail("listed run tokens"))
        admitted = session_route_phase(tmp_path, session_id, run_id)
        assert (admitted, admitted.run_id) == ("in_flight", run_id)

    (registry / f"{fire_id}.json").unlink()
    missing = session_route_phase(tmp_path, session_id)
    assert (missing, missing.run_id) == ("unknown", run_id)
