"""sizings / workflow_runs sections: emit only when the vendored pin carries the entity; project
the pinned fields; stay under the 500ms process-time bar on the live corpus."""

from __future__ import annotations

import json
import os
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.contract.cockpit_schema.entities.sizing_summary import SizingSummary
from coordinator_core.contract.cockpit_schema.entities.workflow_run import WorkflowRun
from coordinator_core.ops.emit.context import EmitContext
from coordinator_core.ops.emit.sections import sizings, workflow_runs

_REPO_ROOT = Path(__file__).resolve().parents[4]
_BAR_SECS = 0.5


def _ctx(root: Path) -> EmitContext:
    return EmitContext(
        repo_root=root,
        coordinator_root=root,
        central_state_root=root / "state",
        git_branch="main",
        git_sha="deadbeef" * 5,
        git_sha_short="deadbeef",
        observed_at="2026-10-24T12:00:00Z",
        hostname="test-host",
        repo_name="fixture-owner/fixture-repo",
    )


@pytest.fixture
def pinned(monkeypatch):
    """Pretend the vendored bundle already carries both entities."""
    for mod in (sizings, workflow_runs):
        monkeypatch.setattr(mod, "_entity_schema_path", lambda name: Path(__file__))


@pytest.fixture(autouse=True)
def _settings_home(tmp_path_factory, monkeypatch):
    home = tmp_path_factory.mktemp("settings-home")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    return home


def _ceremony(home: Path, run_id: str, ceremony: str, phase: str, result: dict | None) -> Path:
    d = home / "ceremony-runs" / run_id
    d.mkdir(parents=True)
    (d / "request.json").write_text(
        json.dumps({"ceremony": ceremony, "phase": phase, "session_id": "s9"}), encoding="utf-8")
    if result is not None:
        (d / "result.json").write_text(json.dumps({"run_id": run_id, **result}), encoding="utf-8")
    return d


def test_workflow_runs_lists_ceremony_runs_with_distinct_verdicts(tmp_path, pinned, _settings_home, monkeypatch):
    pending_id, done_id, run_id = "a" * 32, "b" * 32, "c" * 32
    _ceremony(_settings_home, pending_id, "pickup", "brief", {
        "state": "phase-done", "ceremony_completed": False, "pending_actions": {"judgment_points": ["j1"], "directives": []}})
    _ceremony(_settings_home, done_id, "pickup", "apply", {"state": "phase-done", "ceremony_completed": True})
    _ceremony(_settings_home, run_id, "handoff", "brief", None)
    _run(tmp_path, "r-warp", _stage("staged"))
    _fires(monkeypatch, tmp_path, f1={"run_id": "r-warp", "state": "exited", "exit_code": 0, "outcome": "clean"})
    records = workflow_runs.collect(_ctx(tmp_path))[0]
    by = {r["run_id"]: r for r in records}
    order = [r["run_id"] for r in records]
    assert order.index("r-warp") < min(order.index(i) for i in (pending_id, done_id, run_id))
    assert by["r-warp"]["outcome"] == "clean"
    assert (by[pending_id]["stage"], by[pending_id]["status"]) == ("staged", "live")
    assert by[pending_id]["outcome"] == "ceremony pickup/brief: pending-judgement (1 pending)"
    assert (by[done_id]["stage"], by[done_id]["status"]) == ("landed", "closed")
    assert by[done_id]["outcome"] == "ceremony pickup/apply: completed"
    assert (by[run_id]["status"], by[run_id]["outcome"]) == ("live", "ceremony handoff/brief: running")
    assert {i: r["scope"] for i, r in by.items()} == {
        "r-warp": "repo", pending_id: "machine", done_id: "machine", run_id: "machine"}
    for r in by.values():
        WorkflowRun.model_validate(r)


def test_workflow_runs_ceremony_rows_are_memoised_and_follow_a_new_result(tmp_path, pinned, _settings_home, monkeypatch):
    rid = "d" * 32
    d = _ceremony(_settings_home, rid, "pickup", "brief", None)
    assert workflow_runs.collect(_ctx(tmp_path))[0][0]["outcome"].endswith("running")
    reads: list[str] = []
    real = workflow_runs._read_json
    monkeypatch.setattr(workflow_runs, "_read_json", lambda p: (reads.append(p), real(p))[1])
    workflow_runs.collect(_ctx(tmp_path))
    assert not [p for p in reads if "ceremony-runs" in p]
    time.sleep(0.01)
    (d / "result.json").write_text(
        json.dumps({"run_id": rid, "state": "phase-done", "ceremony_completed": True}), encoding="utf-8")
    assert workflow_runs.collect(_ctx(tmp_path))[0][0]["outcome"] == "ceremony pickup/brief: completed"


def test_workflow_runs_ceremony_rows_outside_the_recent_window_are_skipped(tmp_path, pinned, _settings_home):
    import os

    d = _ceremony(_settings_home, "e" * 32, "pickup", "apply", {"state": "phase-done", "ceremony_completed": True})
    old = 1_760_000_000
    for f in d.iterdir():
        os.utime(f, (old, old))
    assert workflow_runs.collect(_ctx(tmp_path))[0] == []


@pytest.fixture
def unpinned(monkeypatch):
    for mod in (sizings, workflow_runs):
        monkeypatch.setattr(mod, "_entity_schema_path", lambda name: Path("absent.schema.json"))


def _sizing(root: Path, name: str, body: str) -> None:
    d = root / "state" / "sizings"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(body, encoding="utf-8")


_BASE = """schema: sizing-object
intent: do a thing
estimate:
  tshirt: M
route: plan
xl_exit: null
status: {status}
{extra}"""


def _run(root: Path, run_id: str, stage: dict | None, sizing_rel: str | None = "state/sizings/x.yaml") -> None:
    d = root / "state" / "warp" / run_id
    d.mkdir(parents=True)
    (d / "run.json").write_text(json.dumps({"sizing_rel": sizing_rel}), encoding="utf-8")
    if stage is not None:
        (d / "run-stage.json").write_text(json.dumps(stage), encoding="utf-8")


def _stage(stage: str, last: str = "2026-10-24T11:00:00Z", **kw) -> dict:
    return {
        "session_id": "s1",
        "started_at": "2026-10-24T10:00:00Z",
        "stage": stage,
        "last_activity_at": last,
        "steps_planned": None,
        **kw,
    }


def test_sizings_unpinned_emits_nothing(tmp_path, unpinned):
    _sizing(tmp_path, "2026-10-01-a.yaml", _BASE.format(status="routed", extra=""))
    assert sizings.collect(_ctx(tmp_path)) == ([], [])


def test_workflow_runs_unpinned_emits_nothing(tmp_path, unpinned):
    _run(tmp_path, "ask-1", _stage("staged"))
    assert workflow_runs.collect(_ctx(tmp_path)) == ([], [])


def test_sizings_pinned_projects_and_resolves(tmp_path, pinned):
    _sizing(tmp_path, "2026-10-01-planned.yaml", _BASE.format(status="routed", extra="plan: docs/plans/p.md\nexit_criterion:\n  accepted:\n    rule: r\n"))
    _sizing(tmp_path, "2026-10-02-closed.yaml", _BASE.format(status="closed", extra=""))
    _sizing(tmp_path, "2026-10-03-open.yaml", _BASE.format(status="routed", extra=""))
    _sizing(tmp_path, "2026-10-04-bad.yaml", "schema: sizing-object\nstatus: routed\n")
    records, malformed = sizings.collect(_ctx(tmp_path))
    by = {r["path"].rsplit("/", 1)[-1]: r for r in records}
    assert by["2026-10-01-planned.yaml"]["resolution"] == "planned"
    assert by["2026-10-01-planned.yaml"]["linked_plan"] == "docs/plans/p.md"
    assert by["2026-10-01-planned.yaml"]["exit_criterion_accepted"] is True
    assert by["2026-10-01-planned.yaml"]["created"] == "2026-10-01"
    assert by["2026-10-01-planned.yaml"]["tshirt"] == "M"
    assert by["2026-10-02-closed.yaml"]["resolution"] == "closed"
    assert by["2026-10-02-closed.yaml"]["exit_criterion_accepted"] is False
    assert by["2026-10-03-open.yaml"]["resolution"] == "unresolved"
    assert by["2026-10-03-open.yaml"]["linked_plan"] is None
    for r in records:
        SizingSummary.model_validate(r)
    assert [m["path"].rsplit("/", 1)[-1] for m in malformed] == ["2026-10-04-bad.yaml"]


def test_sizings_newest_reads_only_what_it_serves_across_month_folders(tmp_path, pinned, monkeypatch):
    from coordinator_core.ops import records_query

    good = _BASE.format(status="routed", extra="")
    (tmp_path / "state" / "sizings" / "2026-10").mkdir(parents=True)
    for name in ("2026-08-01-a", "2026-10-05-moved", "2026-09-01-b", "undated", "2026-10/2026-10-09-c", "2026-10/2026-10-02-d"):
        _sizing(tmp_path, f"{name}.yaml", good)
    _sizing(tmp_path, "2026-10/2026-10-08-bad.yaml", "schema: sizing-object\nstatus: routed\n")
    loaded: list[str] = []
    real = records_query._load_record_uncached
    monkeypatch.setattr(records_query, "_load_record_uncached",
                        lambda p, *a, **kw: (loaded.append(p.stem), real(p, *a, **kw))[1])

    records, malformed, total = sizings.newest(_ctx(tmp_path), 2)
    assert [r["path"].rsplit("/", 1)[-1] for r in records] == ["2026-10-09-c.yaml", "2026-10-05-moved.yaml"]
    assert loaded == ["2026-10-09-c", "2026-10-08-bad", "2026-10-05-moved"]
    assert [m["path"] for m in malformed] == ["state/sizings/2026-10/2026-10-08-bad.yaml"]
    assert total == 6
    assert not [p for p in records_query._LISTING if str(p).startswith(str(tmp_path))]

    records, malformed, total = sizings.newest(_ctx(tmp_path), None)
    assert [r["created"] for r in records] == ["2026-10-09", "2026-10-05", "2026-10-02", "2026-09-01", "2026-08-01"]
    assert sorted(m["path"].rsplit("/", 1)[-1] for m in malformed) == ["2026-10-08-bad.yaml", "undated.yaml"]
    assert total == 5


def test_workflow_runs_pinned_selects_window_and_status(tmp_path, pinned):
    _run(tmp_path, "r-live", _stage("staged", last="2026-01-01T00:00:00Z", steps_planned=4))
    _run(tmp_path, "r-halted-recent", _stage("halted", last="2026-10-20T00:00:00Z"))
    _run(tmp_path, "r-landed-old", _stage("landed", last="2026-10-01T00:00:00Z"))
    _run(tmp_path, "r-landed-recent", _stage("landed", last="2026-10-23T00:00:00Z"), sizing_rel=None)
    _run(tmp_path, "r-legacy", None)
    _run(tmp_path, "r-bad", _stage("bogus"))
    records, malformed = workflow_runs.collect(_ctx(tmp_path))
    by = {r["run_id"]: r for r in records}
    assert sorted(by) == ["r-halted-recent", "r-landed-recent", "r-live"]
    assert by["r-live"]["status"] == "live" and by["r-live"]["steps_planned"] == 4
    assert by["r-halted-recent"]["status"] == "halted"
    assert by["r-landed-recent"]["status"] == "closed"
    assert by["r-landed-recent"]["sizing_rel"] is None
    assert by["r-live"]["sizing_rel"] == "state/sizings/x.yaml"
    for r in records:
        WorkflowRun.model_validate(r)
    assert [m["path"] for m in malformed] == ["state/warp/r-bad/run-stage.json"]


def test_workflow_runs_includes_in_flight_run_recorded_only_under_scratch(tmp_path, pinned):
    d = tmp_path / "scratch" / "warp" / "r-scratch"
    d.mkdir(parents=True)
    (d / "run.json").write_text(json.dumps({"sizing_rel": None}), encoding="utf-8")
    (d / "run-stage.json").write_text(json.dumps(_stage("minted")), encoding="utf-8")
    records, _ = workflow_runs.collect(_ctx(tmp_path))
    assert [r["run_id"] for r in records] == ["r-scratch"]
    assert records[0]["status"] == "live"


def test_workflow_runs_memo_holds_a_bounded_number_of_roots(tmp_path, pinned):
    workflow_runs._MEMO.clear()
    for i in range(workflow_runs._MEMO_MAX_ROOTS + 4):
        root = tmp_path / f"root{i}"
        root.mkdir()
        workflow_runs.collect(_ctx(root))
    assert len(workflow_runs._MEMO) == workflow_runs._MEMO_MAX_ROOTS
    assert str(tmp_path / f"root{workflow_runs._MEMO_MAX_ROOTS + 3}") in workflow_runs._MEMO
    assert str(tmp_path / "root0") not in workflow_runs._MEMO


def test_workflow_runs_rereads_only_runs_whose_files_moved(tmp_path, pinned, monkeypatch):
    for i in range(30):
        _run(tmp_path, f"r-old-{i:02d}", _stage("landed", last="2026-01-01T00:00:00Z"))
    _run(tmp_path, "r-live", _stage("staged", steps_planned=2))
    ctx = _ctx(tmp_path)
    reads: list[str] = []
    real = workflow_runs._read_json
    monkeypatch.setattr(workflow_runs, "_read_json", lambda p: (reads.append(p), real(p))[1])

    first, _ = workflow_runs.collect(ctx)
    assert [r["run_id"] for r in first] == ["r-live"]
    assert len([p for p in reads if p.endswith("run-stage.json")]) == 31

    reads.clear()
    again, _ = workflow_runs.collect(ctx)
    assert again == first
    assert reads == []  # unchanged corpus: no JSON read, old terminal runs included

    stage_file = tmp_path / "state" / "warp" / "r-live" / "run-stage.json"
    stage_file.write_text(json.dumps(_stage("landed", last="2026-10-24T11:30:00Z", steps_planned=22)), encoding="utf-8")
    reads.clear()
    moved, _ = workflow_runs.collect(ctx)
    assert [r["steps_planned"] for r in moved] == [22] and moved[0]["status"] == "closed"
    assert [Path(p).parent.name for p in reads] == ["r-live", "r-live"]  # its stage and run.json, nothing else

    (stage_file.parent / "run.json").write_text(json.dumps({"sizing_rel": "state/sizings/y.yaml"}), encoding="utf-8")
    refreshed, _ = workflow_runs.collect(ctx)
    assert refreshed[0]["sizing_rel"] == "state/sizings/y.yaml"


def test_workflow_runs_cold_engine_adopts_the_snapshot_without_reading_run_files(tmp_path, pinned, monkeypatch):
    (tmp_path / ".coordinator-local").mkdir()
    for i in range(20):
        _run(tmp_path, f"r-old-{i:02d}", _stage("landed", last="2026-01-01T00:00:00Z"))
    (tmp_path / "state" / "warp" / "r-empty").mkdir()
    _run(tmp_path, "r-live", _stage("staged", steps_planned=2))
    ctx = _ctx(tmp_path)
    first, _ = workflow_runs.collect(ctx)
    assert (tmp_path / ".coordinator-local" / "workflow-runs-index.json").is_file()

    workflow_runs._MEMO.clear()  # engine restart
    reads: list[str] = []
    real = workflow_runs._read_json
    monkeypatch.setattr(workflow_runs, "_read_json", lambda p: (reads.append(p), real(p))[1])
    cold, _ = workflow_runs.collect(ctx)
    assert cold == first == [r for r in first if r["run_id"] == "r-live"]
    assert [p for p in reads if p.startswith(str(tmp_path / "state" / "warp"))] == []  # no run file read; only the snapshot itself

    # A run dir whose mtime moved is re-read; the rest stay snapshot-served.
    workflow_runs._MEMO.clear()
    reads.clear()
    atomic_write_bytes(
        tmp_path / "state" / "warp" / "r-live" / "run-stage.json",
        json.dumps(_stage("landed", last="2026-10-24T11:30:00Z", steps_planned=9)).encode("utf-8"),
    )
    moved, _ =workflow_runs.collect(ctx)
    assert [(r["steps_planned"], r["status"]) for r in moved] == [(9, "closed")]
    assert {Path(p).parent.name for p in reads if p.startswith(str(tmp_path / "state" / "warp"))} == {"r-live"}


def test_workflow_runs_ignores_a_snapshot_from_another_schema(tmp_path, pinned):
    (tmp_path / ".coordinator-local").mkdir()
    _run(tmp_path, "r-live", _stage("staged", steps_planned=2))
    ctx = _ctx(tmp_path)
    workflow_runs.collect(ctx)
    snap = tmp_path / ".coordinator-local" / "workflow-runs-index.json"
    data = json.loads(snap.read_text(encoding="utf-8"))
    data["f"] = [-1, 0]
    data["e"] = {k: [v[0], 1, "staged", v[3], {"run_id": "stale"}, None] for k, v in data["e"].items()}
    snap.write_text(json.dumps(data), encoding="utf-8")
    workflow_runs._MEMO.clear()
    again, _ = workflow_runs.collect(ctx)
    assert [r["run_id"] for r in again] == ["r-live"]


def _fires(monkeypatch, tmp_path, **records):
    from coordinator_core.ops.workflow_fire import fire

    reg = tmp_path / "fires"
    reg.mkdir()
    for fire_id, rec in records.items():
        (reg / f"{fire_id}.json").write_text(json.dumps({"fire_id": fire_id, **rec}), encoding="utf-8")
    monkeypatch.setattr(fire, "_registry_dir", lambda *a: reg)
    return reg


def test_workflow_runs_outcome_comes_from_the_fire_record_not_null(tmp_path, pinned, monkeypatch):
    _run(tmp_path, "r-halted", _stage("halted", last="2026-10-23T00:00:00Z"))
    _run(tmp_path, "r-landed", _stage("landed", last="2026-10-23T00:00:00Z"))
    _run(tmp_path, "r-running", _stage("staged"))
    _run(tmp_path, "r-nofire", _stage("halted", last="2026-10-23T00:00:00Z"))
    _fires(monkeypatch, tmp_path,
           f1={"run_id": "r-halted", "state": "exited", "exit_code": 1, "outcome": "failed"},
           f2={"run_id": "r-landed", "state": "exited", "exit_code": 0, "outcome": "clean"},
           f3={"run_id": "r-running", "state": "running"})
    by = {r["run_id"]: r for r in workflow_runs.collect(_ctx(tmp_path))[0]}
    assert by["r-halted"]["outcome"] == "failed"
    assert by["r-landed"]["outcome"] == "clean"
    assert by["r-running"]["outcome"] is None
    assert by["r-nofire"]["outcome"] is None
    for r in by.values():
        WorkflowRun.model_validate(r)


def test_workflow_runs_outcome_follows_a_fire_exit_without_a_stage_change(tmp_path, pinned, monkeypatch):
    _run(tmp_path, "r1", _stage("staged"))
    reg = _fires(monkeypatch, tmp_path, f1={"run_id": "r1", "state": "running"})
    assert workflow_runs.collect(_ctx(tmp_path))[0][0]["outcome"] is None
    time.sleep(0.01)
    (reg / "f1.json").write_text(
        json.dumps({"fire_id": "f1", "run_id": "r1", "state": "exited", "exit_code": 2}), encoding="utf-8")
    (reg / "touch").write_text("x", encoding="utf-8")
    assert workflow_runs.collect(_ctx(tmp_path))[0][0]["outcome"] == "failed"


def test_run_snapshot_serves_row_and_stage_record_and_tolerates_absence(tmp_path, pinned):
    _run(tmp_path, "r1", _stage("staged", phase="review"))
    _run(tmp_path, "r-legacy", None)
    workflow_runs.collect(_ctx(tmp_path))
    row, stage_rec = workflow_runs.run_snapshot(tmp_path, "r1")
    assert row["run_id"] == "r1" and row["outcome"] is None and stage_rec["phase"] == "review"
    assert workflow_runs.run_snapshot(tmp_path, "r-legacy") == (None, None)
    assert workflow_runs.run_snapshot(tmp_path, "absent") == (None, None)
    assert workflow_runs.run_snapshot(tmp_path, "../escape") == (None, None)


def test_live_corpus_sections_stay_under_the_500ms_bar(pinned):
    if len(list((_REPO_ROOT / "state" / "sizings").glob("*.yaml"))) < 100:
        pytest.skip("live sizing corpus absent")
    ctx = _ctx(_REPO_ROOT)
    ctx.observed_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # the fixture clock would make every live-corpus run "recent"
    sizings.collect(ctx)  # populate the parse memo and per-worktree record cache
    workflow_runs.collect(ctx)  # populate the per-run memo the warm engine carries
    t = time.process_time()
    records, _ = sizings.collect(ctx)
    sizings_secs = time.process_time() - t
    t = time.process_time()
    workflow_runs.collect(ctx)
    runs_secs = time.process_time() - t
    print(f"sizings: {len(records)} rows {sizings_secs * 1000:.0f}ms process; workflow_runs {runs_secs * 1000:.0f}ms")
    assert records
    assert sizings_secs < _BAR_SECS
    assert runs_secs < _BAR_SECS


def test_workflow_runs_ceremony_row_follows_a_request_rewrite_after_result(tmp_path, pinned, _settings_home):
    rid = "f" * 32
    d = _ceremony(_settings_home, rid, "pickup", "brief", {"state": "phase-done", "ceremony_completed": True})
    assert workflow_runs.collect(_ctx(tmp_path))[0][0]["outcome"] == "ceremony pickup/brief: completed"
    time.sleep(0.01)
    (d / "request.json").write_text(
        json.dumps({"ceremony": "pickup", "phase": "apply", "session_id": "s9", "x": 1}), encoding="utf-8")
    assert workflow_runs.collect(_ctx(tmp_path))[0][0]["outcome"] == "ceremony pickup/apply: completed"


def test_workflow_runs_malformed_ceremony_directive_does_not_break_the_section(tmp_path, pinned, _settings_home):
    _ceremony(_settings_home, "a" * 32, "pickup", "brief", {
        "state": "phase-done", "pending_actions": {"judgment_points": [], "directives": ["bad"]}})
    rows = workflow_runs.collect(_ctx(tmp_path))[0]
    assert rows[0]["outcome"] == "ceremony pickup/brief: incomplete"


_OWNER = "11111111-1111-4111-8111-111111111111"
_WORKER = "22222222-2222-4222-8222-222222222222"
_FIRE = "a" * 32
_IDS = ("fire_id", "parent_run_id", "worker_session_id")


def _roster(reg: Path, fire_id: str, workers: list[dict], parent: str = _OWNER) -> None:
    d = reg / "headless" / fire_id
    d.mkdir(parents=True)
    (d / "worker-bindings.json").write_text(
        json.dumps({"schema_version": 1, "fire_id": fire_id, "parent_session_id": parent, "workers": workers}),
        encoding="utf-8")


def _listed(tmp_path, monkeypatch) -> dict[str, dict]:
    from coordinator_core.ops import cockpit_sections_query as q

    monkeypatch.setattr(q.resolvers, "resolve_context", lambda root: _ctx(tmp_path))
    monkeypatch.setattr(q, "main_worktree_root", lambda root: root)
    return {r["run_id"]: r for r in q._workflow_runs_list({}, tmp_path)["records"]}


def _child_fixture(tmp_path, monkeypatch, workers) -> Path:
    _run(tmp_path, "r-child", _stage("staged", session_id=_OWNER, fire_id=_FIRE, parent_run_id="r-parent"))
    _run(tmp_path, "r-legacy", _stage("staged"))
    reg = _fires(monkeypatch, tmp_path,
                 **{_FIRE: {"run_id": "r-child", "state": "running", "caller_session_id": _OWNER}})
    _roster(reg, _FIRE, workers)
    return reg


_READY = {"state": "ready", "native_uuid": _WORKER}


@pytest.mark.parametrize("cold", [False, True])
def test_workflow_runs_list_projects_a_verified_child_and_leaves_legacy_rows_alone(tmp_path, pinned, monkeypatch, cold):
    (tmp_path / ".coordinator-local").mkdir()
    _child_fixture(tmp_path, monkeypatch, [_READY])
    _listed(tmp_path, monkeypatch)
    if cold:
        workflow_runs._MEMO.clear()
    by = _listed(tmp_path, monkeypatch)
    child, legacy = by["r-child"], by["r-legacy"]
    assert (child["fire_id"], child["parent_run_id"], child["worker_session_id"]) == (_FIRE, "r-parent", _WORKER)
    assert child["session_id"] == _OWNER != child["worker_session_id"]
    assert not any(k in legacy for k in _IDS)
    for r in by.values():
        WorkflowRun.model_validate(r)


def test_workflow_runs_list_does_not_project_an_ambiguous_or_unowned_worker(tmp_path, pinned, monkeypatch):
    other = "33333333-3333-4333-8333-333333333333"
    _child_fixture(tmp_path, monkeypatch, [_READY, {"state": "ready", "native_uuid": other}])
    child = _listed(tmp_path, monkeypatch)["r-child"]
    assert child["fire_id"] == _FIRE and "worker_session_id" not in child and "parent_run_id" not in child
    assert child["session_id"] == _OWNER


def test_workflow_runs_list_drops_worker_named_by_another_callers_roster(tmp_path, pinned, monkeypatch):
    _run(tmp_path, "r-child", _stage("staged", session_id=_OWNER))
    reg = _fires(monkeypatch, tmp_path, **{_FIRE: {"run_id": "r-child", "state": "running", "caller_session_id": _OWNER}})
    _roster(reg, _FIRE, [_READY], parent=_WORKER.replace("2", "4"))
    child = _listed(tmp_path, monkeypatch)["r-child"]
    assert "worker_session_id" not in child and "parent_run_id" not in child


def test_workflow_runs_stage_claims_without_a_fire_record_are_not_projected(tmp_path, pinned, monkeypatch):
    _run(tmp_path, "r-claim", _stage("staged", fire_id=_FIRE, parent_run_id="r-parent"))
    _fires(monkeypatch, tmp_path)
    row = _listed(tmp_path, monkeypatch)["r-claim"]
    assert not any(k in row for k in _IDS)
    assert workflow_runs.run_snapshot(tmp_path, "r-claim")[0].keys() == row.keys()


def test_workflow_runs_late_roster_reaches_a_row_the_memo_already_holds(tmp_path, pinned, monkeypatch):
    _run(tmp_path, "r-child", _stage("staged", session_id=_OWNER))
    reg = _fires(monkeypatch, tmp_path, **{_FIRE: {"run_id": "r-child", "state": "running", "caller_session_id": _OWNER}})
    assert "worker_session_id" not in _listed(tmp_path, monkeypatch)["r-child"]
    _roster(reg, _FIRE, [_READY])
    assert _listed(tmp_path, monkeypatch)["r-child"]["worker_session_id"] == _WORKER


def test_workflow_runs_ignores_a_snapshot_written_before_identity_projection(tmp_path, pinned, monkeypatch):
    (tmp_path / ".coordinator-local").mkdir()
    _child_fixture(tmp_path, monkeypatch, [_READY])
    _listed(tmp_path, monkeypatch)
    snap = tmp_path / ".coordinator-local" / "workflow-runs-index.json"
    data = json.loads(snap.read_text(encoding="utf-8"))
    data["f"][0] = 1
    snap.write_text(json.dumps(data), encoding="utf-8")
    workflow_runs._MEMO.clear()
    assert workflow_runs._load_snapshot(tmp_path) == {}
    assert _listed(tmp_path, monkeypatch)["r-child"]["worker_session_id"] == _WORKER


def _age_roots(root: Path, seconds: float = 3600.0) -> None:
    """Backdate the run-dir roots past the racy window so the root-mtime gate trusts them."""
    past = time.time() - seconds
    for rel in ("state/warp", "scratch/warp"):
        d = root / rel
        if d.is_dir():
            os.utime(d, (past, past))


def _count_scandirs(monkeypatch, root: Path) -> list[str]:
    seen: list[str] = []
    real = os.scandir

    def spy(path="."):
        if str(path).startswith(str(root / "state")) or str(path).startswith(str(root / "scratch")):
            seen.append(str(path))
        return real(path)

    monkeypatch.setattr(workflow_runs.os, "scandir", spy)
    return seen


def test_workflow_runs_warm_call_with_unchanged_roots_skips_the_scandir(tmp_path, pinned, monkeypatch):
    for i in range(5):
        _run(tmp_path, f"r-old-{i}", _stage("landed", last="2026-01-01T00:00:00Z"))
    _run(tmp_path, "r-live", _stage("staged", steps_planned=2))
    _age_roots(tmp_path)
    workflow_runs._MEMO.clear()
    ctx = _ctx(tmp_path)
    first, _ = workflow_runs.collect(ctx)
    scans = _count_scandirs(monkeypatch, tmp_path)
    again, _ = workflow_runs.collect(ctx)
    assert again == first and [r["run_id"] for r in again] == ["r-live"]
    assert scans == []


def test_workflow_runs_young_root_mtime_is_not_trusted_as_a_gate(tmp_path, pinned, monkeypatch):
    _run(tmp_path, "r-live", _stage("staged"))
    workflow_runs._MEMO.clear()
    ctx = _ctx(tmp_path)
    workflow_runs.collect(ctx)
    scans = _count_scandirs(monkeypatch, tmp_path)
    workflow_runs.collect(ctx)
    assert any(s.endswith("warp") for s in scans)  # root mtime inside the racy window: rescanned


def test_workflow_runs_new_and_removed_dirs_are_reflected_through_the_gate(tmp_path, pinned):
    _run(tmp_path, "r-a", _stage("staged"))
    _age_roots(tmp_path)
    workflow_runs._MEMO.clear()
    ctx = _ctx(tmp_path)
    assert [r["run_id"] for r in workflow_runs.collect(ctx)[0]] == ["r-a"]
    _run(tmp_path, "r-b", _stage("staged"))
    assert [r["run_id"] for r in workflow_runs.collect(ctx)[0]] == ["r-a", "r-b"]
    _age_roots(tmp_path)
    workflow_runs.collect(ctx)
    shutil.rmtree(tmp_path / "state" / "warp" / "r-a")
    assert [r["run_id"] for r in workflow_runs.collect(ctx)[0]] == ["r-b"]


def test_workflow_runs_live_stage_change_is_reflected_with_roots_unchanged(tmp_path, pinned, monkeypatch):
    _run(tmp_path, "r-live", _stage("staged", steps_planned=2))
    _age_roots(tmp_path)
    workflow_runs._MEMO.clear()
    ctx = _ctx(tmp_path)
    workflow_runs.collect(ctx)
    scans = _count_scandirs(monkeypatch, tmp_path)
    (tmp_path / "state" / "warp" / "r-live" / "run-stage.json").write_text(
        json.dumps(_stage("staged", steps_planned=7)), encoding="utf-8")
    rows, _ = workflow_runs.collect(ctx)
    assert [r["steps_planned"] for r in rows] == [7]
    assert scans == []


def test_workflow_runs_dormant_run_revived_in_place_shows_within_the_slice_bound(tmp_path, pinned, monkeypatch):
    monkeypatch.setattr(workflow_runs, "_DORMANT_SLICE", 4)
    for i in range(10):
        _run(tmp_path, f"r-old-{i:02d}", _stage("landed", last="2026-01-01T00:00:00Z"))
    _age_roots(tmp_path)
    workflow_runs._MEMO.clear()
    ctx = _ctx(tmp_path)
    assert workflow_runs.collect(ctx)[0] == []
    (tmp_path / "state" / "warp" / "r-old-07" / "run-stage.json").write_text(
        json.dumps(_stage("staged", steps_planned=3)), encoding="utf-8")
    bound = -(-10 // 4)
    seen_on = None
    for call in range(1, bound + 1):
        if [r["run_id"] for r in workflow_runs.collect(ctx)[0]] == ["r-old-07"]:
            seen_on = call
            break
    assert seen_on is not None and seen_on <= bound
    # Once revived it is live and sig-checked every call: a further change shows at once.
    (tmp_path / "state" / "warp" / "r-old-07" / "run-stage.json").write_text(
        json.dumps(_stage("staged", steps_planned=8)), encoding="utf-8")
    assert [r["steps_planned"] for r in workflow_runs.collect(ctx)[0]] == [8]


def test_workflow_runs_dormant_runs_are_not_stated_outside_the_slice(tmp_path, pinned, monkeypatch):
    monkeypatch.setattr(workflow_runs, "_DORMANT_SLICE", 3)
    for i in range(20):
        _run(tmp_path, f"r-old-{i:02d}", _stage("landed", last="2026-01-01T00:00:00Z"))
    _age_roots(tmp_path)
    workflow_runs._MEMO.clear()
    ctx = _ctx(tmp_path)
    workflow_runs.collect(ctx)
    stats: list[str] = []
    real = workflow_runs._sig
    monkeypatch.setattr(workflow_runs, "_sig", lambda p: (stats.append(p), real(p))[1])
    workflow_runs.collect(ctx)
    assert len([p for p in stats if p.endswith("run-stage.json")]) == 3


def test_workflow_runs_cold_snapshot_with_unchanged_roots_resigs_a_live_run_replaced_in_place(tmp_path, pinned, monkeypatch):
    (tmp_path / ".coordinator-local").mkdir()
    for i in range(5):
        _run(tmp_path, f"r-old-{i}", _stage("landed", last="2026-01-01T00:00:00Z"))
    _run(tmp_path, "r-live", _stage("staged", steps_planned=2))
    _age_roots(tmp_path)
    workflow_runs._MEMO.clear()
    ctx = _ctx(tmp_path)
    workflow_runs.collect(ctx)
    snap = json.loads((tmp_path / ".coordinator-local" / "workflow-runs-index.json").read_text(encoding="utf-8"))
    assert snap["r"] is not None

    atomic_write_bytes(
        tmp_path / "state" / "warp" / "r-live" / "run-stage.json",
        json.dumps(_stage("staged", steps_planned=9)).encode("utf-8"),
    )
    workflow_runs._MEMO.clear()  # engine restart
    scans = _count_scandirs(monkeypatch, tmp_path)
    rows, _ = workflow_runs.collect(ctx)
    assert [(r["run_id"], r["steps_planned"]) for r in rows] == [("r-live", 9)]
    assert scans == []  # roots unchanged: adopted from the snapshot, no per-dir scan

    # Later a run.json change on that adopted entry still projects a complete row.
    (tmp_path / "state" / "warp" / "r-live" / "run.json").write_text(json.dumps({"sizing_rel": "state/sizings/z.yaml"}), encoding="utf-8")
    rows, _ = workflow_runs.collect(ctx)
    assert rows[0]["sizing_rel"] == "state/sizings/z.yaml" and rows[0]["steps_planned"] == 9


def test_workflow_runs_cold_snapshot_gate_refuses_when_a_root_moved(tmp_path, pinned, monkeypatch):
    (tmp_path / ".coordinator-local").mkdir()
    _run(tmp_path, "r-live", _stage("staged"))
    _age_roots(tmp_path)
    workflow_runs._MEMO.clear()
    ctx = _ctx(tmp_path)
    workflow_runs.collect(ctx)
    _run(tmp_path, "r-new", _stage("staged"))  # moves the root mtime
    workflow_runs._MEMO.clear()
    assert [r["run_id"] for r in workflow_runs.collect(ctx)[0]] == ["r-live", "r-new"]
