"""Manifest pins: dispatch closure, cost rows, stage order, record shape, cadence gates."""
from __future__ import annotations

import datetime as dt
import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.authz.dispatchable import ASSEMBLER_DISPATCHABLE
from coordinator_core.contract.decision_object.reader_result import build_directive
from coordinator_core.workday_start import briefing, contract, manifest

BIN_DIR = Path(__file__).resolve().parents[3] / "coordinator" / "bin"
TODAY = dt.date(2026, 10, 12)
ALL_STAGES = contract.LAUNCH_STAGES + contract.FINISH_STAGES
_KIND_KEYS = ("op", "inproc")


def _kind(record: dict) -> str:
    return next((k for k in _KIND_KEYS if k in record), "cli")


def _costs() -> dict:
    return json.loads(manifest.STEP_COSTS_PATH.read_text(encoding="utf-8"))["steps"]


def _all(tmp_path: Path, **kw):
    return manifest.steps_for(ALL_STAGES, repo_root=tmp_path, today=TODAY, **kw)


def test_dispatch_row_equals_consumes_manifest() -> None:
    assert ASSEMBLER_DISPATCHABLE["workday_start"] == manifest.CONSUMES_MANIFEST


def test_every_cli_step_is_dispatchable_and_has_a_bin_file() -> None:
    clis = {r["cli"] for r in manifest.STEP_TABLE if "cli" in r}
    assert clis <= ASSEMBLER_DISPATCHABLE["workday_start"]
    missing = sorted(
        c for c in manifest.CONSUMES_MANIFEST
        if not any((BIN_DIR / f"{c}{ext}").exists() for ext in (".py", ".cmd", ".ps1"))
    )
    assert missing == []


def test_queue_append_is_admitted() -> None:
    assert "coordinator-queue-append" in manifest.CONSUMES_MANIFEST


def test_engine_steps_cost_at_or_under_the_bar() -> None:
    costs = _costs()
    over = []
    for spec in _all(Path(".")):
        if spec.cost_class != "engine":
            continue
        row = costs[spec.id]
        if row["process_ms_median"] is None or row["process_ms_median"] > 500:
            over.append(spec.id)
    assert over == []


KILLED_IDS = (
    "memo-outbox-surface", "sentinel-memo-outbox-tracking-guard", "triage-stale-plans",
    "hyg-watch-state-gitignore-fleet", "rollup-counters-local-ahead", "orient-assemble-brief-day",
    "gap-commit-closure", "gap-recheck-due", "gap-source-guard-drift",
)


def test_the_nine_killed_ids_are_in_no_table_and_no_cost_row() -> None:
    assert not set(KILLED_IDS) & {r["id"] for r in manifest.STEP_TABLE}
    assert not set(KILLED_IDS) & set(manifest.RUN_FIELDS)
    assert not set(KILLED_IDS) & set(_costs())
    assert not [r["id"] for r in manifest.STEP_TABLE if r["id"].startswith("gap-")]


def test_the_structural_index_refresh_step_is_the_admitted_inproc_step() -> None:
    sid = "index-structural-index-refresh"
    by_id = {r["id"]: r for r in manifest.STEP_TABLE}
    assert by_id[sid]["inproc"].endswith(":structural_index_refresh_admitted")
    assert manifest.RUN_FIELDS[sid]["stage"] == "structural-index" and sid in _costs()
    assert "structural-index-refresh" not in {r["cli"] for r in manifest.STEP_TABLE if "cli" in r}


def _fake_run(monkeypatch: pytest.MonkeyPatch, admit_rc: int) -> list[list[str]]:
    import subprocess

    calls: list[list[str]] = []

    def run(argv, **kw):
        calls.append([Path(a).name if i == 1 else a for i, a in enumerate(argv)])
        assert kw["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
        rc = admit_rc if "box-memory-snapshot.py" in argv[1] else 0
        return subprocess.CompletedProcess(argv, rc, stdout="structural-index: cold build started\n", stderr="")

    monkeypatch.setattr(manifest.subprocess, "run", run)
    return calls


def test_refresh_launches_only_after_the_admit_admits(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = _fake_run(monkeypatch, 0)
    code, out = manifest.structural_index_refresh_admitted(tmp_path)
    assert (code, out) == (0, "structural-index: cold build started")
    assert [c[1] for c in calls] == ["box-memory-snapshot.py", "structural-index-refresh.py"]
    assert "--admit-peak" in calls[0] and "--timeout" in calls[1]
    assert "--local" in calls[0]  # only the exit code is read: asking the other boxes would cost an ssh each


def _window(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, minutes: float) -> None:
    from coordinator_core import machine_resolver, quiet_window
    from coordinator_core.testing.registry_sandbox import sandbox_registry_dir

    sandbox_registry_dir(monkeypatch, tmp_path / "reg")
    expires = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=minutes)).replace(microsecond=0).isoformat()
    machine_resolver.registry_set(
        quiet_window.KEY, json.dumps({"owner": "bench", "reason": "timing", "expires_at": expires})
    )


def test_refresh_is_held_by_an_open_quiet_window_before_any_spawn(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _window(monkeypatch, tmp_path, 10)
    calls = _fake_run(monkeypatch, 0)
    code, out = manifest.structural_index_refresh_admitted(tmp_path)
    assert code == 0 and "held by quiet window" in out and "bench" in out and "timing" in out
    assert calls == []


def test_refresh_launches_after_the_quiet_window_expires(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _window(monkeypatch, tmp_path, -5)
    calls = _fake_run(monkeypatch, 0)
    code, out = manifest.structural_index_refresh_admitted(tmp_path)
    assert (code, out) == (0, "structural-index: cold build started")
    assert [c[1] for c in calls] == ["box-memory-snapshot.py", "structural-index-refresh.py"]


@pytest.mark.parametrize("rc", [manifest.ADMIT_HOLD_EXIT, 1, 6])
def test_refresh_is_skipped_when_the_admit_holds_or_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rc: int
) -> None:
    calls = _fake_run(monkeypatch, rc)
    code, out = manifest.structural_index_refresh_admitted(tmp_path)
    assert code == 0 and out.startswith("structural-index: refresh ")
    assert [c[1] for c in calls] == ["box-memory-snapshot.py"]


def test_every_non_inproc_manifest_step_has_a_cost_row() -> None:
    table_ids = {r["id"] for r in manifest.STEP_TABLE}
    costs = set(_costs())
    inproc_only = {r["id"] for r in manifest.STEP_TABLE if "inproc" in r}
    assert table_ids - costs <= inproc_only


REBUILT_IDS = (
    "hyg-watch-state-ignore", "orient-day-envelope", "triage-stale-executing-plans",
    "memo-outbox-stale-drafts", "rollup-local-ahead-unpublished", "rollup-recheck-due-markers",
)


def test_rebuilt_steps_are_inproc_targets_that_resolve_with_measured_engine_rows() -> None:
    import importlib

    by_id = {r["id"]: r for r in manifest.STEP_TABLE}
    costs = _costs()
    assert not set(REBUILT_IDS) & set(KILLED_IDS)
    for sid in REBUILT_IDS:
        module, _, func = by_id[sid]["inproc"].partition(":")
        assert callable(getattr(importlib.import_module(module), func)), sid
        row = costs[sid]
        assert row["cost_class"] == "engine" and row["basis"] == "measured", sid
        assert row["samples"] == 5 and row["process_ms_median"] < 500 and row["spawns"] == 0, sid


def test_reap_abandoned_runs_step_is_wired_as_an_engine_op() -> None:
    by_id = {r["id"]: r for r in manifest.STEP_TABLE}
    assert by_id["hyg-reap-abandoned-runs"]["op"] == "dispatch.reap_abandoned_runs"
    assert manifest.RUN_FIELDS["hyg-reap-abandoned-runs"] == {"stage": "hygiene", "heading": "Observations"}
    assert _costs()["hyg-reap-abandoned-runs"]["basis"] == "measured"
    spec = next(s for s in _all(Path(".")) if s.id == "hyg-reap-abandoned-runs")
    assert spec.cost_class == "engine"


def test_class_comes_from_the_costs_file() -> None:
    costs = _costs()
    for spec in _all(Path(".")):
        if spec.id in costs:
            assert spec.cost_class == costs[spec.id]["cost_class"]
        else:
            assert spec.kind == "inproc" and spec.cost_class == "unmeasured"


def test_every_step_stage_is_in_the_contract_tuples_and_in_order() -> None:
    order = {s: i for i, s in enumerate(ALL_STAGES)}
    stages = [manifest.RUN_FIELDS[r["id"]]["stage"] for r in manifest.STEP_TABLE]
    assert set(stages) <= set(order)
    assert stages == sorted(stages, key=order.__getitem__)
    assert set(manifest.RUN_FIELDS) == {r["id"] for r in manifest.STEP_TABLE}
    assert len({r["id"] for r in manifest.STEP_TABLE}) == len(manifest.STEP_TABLE)


def test_decide_has_one_entry_and_the_judgment_finish_stages_have_none() -> None:
    by_stage: dict[str, list[str]] = {}
    for r in manifest.STEP_TABLE:
        by_stage.setdefault(manifest.RUN_FIELDS[r["id"]]["stage"], []).append(_kind(r))
    assert by_stage["decide"] == ["inproc"]
    assert "decisions" not in by_stage and "failure-backlog" not in by_stage


def test_records_have_exactly_the_directive_keys() -> None:
    live = set(build_directive("x", "y", [], "z"))
    for r in manifest.STEP_TABLE:
        kind = _kind(r)
        assert (set(r) - {kind}) | {"cli"} == live, r["id"]
        assert r["depends_on"] is None and r["already_satisfied"] is False, r["id"]


def test_on_exit_values_are_contract_rule_ids_and_only_step0_gates() -> None:
    gating = [
        (sid, f) for sid, f in manifest.RUN_FIELDS.items() if f.get("gates_next")
    ]
    assert [sid for sid, _ in gating] == ["step0-branch-setup"]
    on_exit = gating[0][1]["on_exit"]
    assert on_exit == {2: "step0-stale-branch", 3: "step0-reconcile-outcome"}
    assert set(on_exit.values()) <= set(contract.RULE_IDS)


def test_headings_are_briefing_sections() -> None:
    for spec in _all(Path(".")):
        assert spec.heading in briefing.SECTION_ORDER, spec.id


def test_doe_manifest_gap_legs_are_present() -> None:
    by_id = {r["id"]: r for r in manifest.STEP_TABLE}
    assert by_id["hyg-check-bin-forwarders"]["cli"] == "check-bin-forwarders"
    assert by_id["hyg-fleet-claude-md-handoff-convention"]["cli"] == "check-fleet-claude-md-handoff-convention"
    assert by_id["read-mcp-registration"]["inproc"].endswith(":mcp_registration")
    assert by_id["sentinel-check-fixture-sync"]["inproc"].endswith(":fixture_sync_presence")
    costs = _costs()
    for sid in ("hyg-check-bin-forwarders", "hyg-fleet-claude-md-handoff-convention"):
        assert costs[sid]["cost_class"] == "engine" and costs[sid]["process_ms_median"] <= 500


def test_killed_steps_are_not_entries() -> None:
    ids = " ".join(r["id"] for r in manifest.STEP_TABLE)
    for killed in ("reconcile-sweep", "cruft-sweep", "roadmap", "severity"):
        assert killed not in ids


def _touch_marker(root: Path, age_days: int) -> None:
    marker = root / manifest.WEEKLY_MARKER
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    t = time.time() - age_days * 86400
    os.utime(marker, (t, t))


def _real_today() -> dt.date:
    return dt.date.today()


def _weekly_ids(root: Path, today: dt.date, **kw) -> tuple[set[str], set[str]]:
    owed = manifest.steps_for(("weekly",), repo_root=root, today=today, **kw)
    skipped = manifest.cadence_skipped(("weekly",), repo_root=root, today=today, **kw)
    return {s.id for s in owed}, {s.id for s, _ in skipped}


def test_weekly_group_skips_on_a_fresh_marker(tmp_path: Path) -> None:
    _touch_marker(tmp_path, 1)
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    owed, skipped = _weekly_ids(tmp_path, _real_today(), freshness={"stdout": '{"doc_commit_delta": 3}'})
    assert owed == set()
    assert "weekly-orphan-branch-sweep" in skipped and "weekly-central-run-due" in skipped
    assert "weekly-check-harvest-debt" in skipped


def test_weekly_group_runs_on_a_stale_marker(tmp_path: Path) -> None:
    _touch_marker(tmp_path, 30)
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    owed, skipped = _weekly_ids(tmp_path, _real_today())
    assert "weekly-orphan-branch-sweep" in owed and "weekly-central-run-due" in owed
    assert skipped == {"weekly-draft-plan-aging"}


def test_weekly_group_runs_with_no_marker(tmp_path: Path) -> None:
    owed, _ = _weekly_ids(tmp_path, _real_today())
    assert "weekly-orphan-branch-sweep" in owed


def test_draft_plan_aging_needs_five_plans(tmp_path: Path) -> None:
    plans = tmp_path / "docs" / "plans"
    plans.mkdir(parents=True)
    for i in range(4):
        (plans / f"p{i}.md").write_text("x")
    assert "weekly-draft-plan-aging" in _weekly_ids(tmp_path, TODAY)[1]
    (plans / "p4.md").write_text("x")
    assert "weekly-draft-plan-aging" in _weekly_ids(tmp_path, TODAY)[0]


def test_harvest_debt_is_daily_only_at_the_sentinel(tmp_path: Path) -> None:
    _touch_marker(tmp_path, 1)
    today = _real_today()
    sentinel = {"stdout": json.dumps({"result": {"doc_commit_delta": 99}})}
    assert "weekly-check-harvest-debt" in _weekly_ids(tmp_path, today, freshness=sentinel)[0]
    assert "weekly-check-harvest-debt" in _weekly_ids(tmp_path, today, freshness=None)[0]
    recent = {"stdout": json.dumps({"doc_commit_delta": 4})}
    assert "weekly-check-harvest-debt" in _weekly_ids(tmp_path, today, freshness=recent)[1]


def test_snippet_sync_runs_early_when_step0_changed_snippets(tmp_path: Path) -> None:
    _touch_marker(tmp_path, 1)
    today = _real_today()
    assert "weekly-verify-snippet-sync" in _weekly_ids(tmp_path, today)[1]
    changed = ["coordinator\\snippets\\example-retrieval-repo-preamble.md"]
    assert "weekly-verify-snippet-sync" in _weekly_ids(tmp_path, today, step0_changed_paths=changed)[0]


def test_weekly_touch_runs_only_when_the_weekly_group_did(tmp_path: Path) -> None:
    _touch_marker(tmp_path, 1)
    fresh = manifest.steps_for(("marker",), repo_root=tmp_path, today=_real_today())
    assert "marker-weekly-touch" not in {s.id for s in fresh}
    stale_root = tmp_path / "stale"
    _touch_marker(stale_root, 30)
    stale = manifest.steps_for(("marker",), repo_root=stale_root, today=_real_today())
    assert "marker-weekly-touch" in {s.id for s in stale}


def test_touch_weekly_marker_creates_the_marker(tmp_path: Path) -> None:
    assert manifest.touch_weekly_marker(tmp_path) == (0, "")
    assert (tmp_path / manifest.WEEKLY_MARKER).is_file()


def test_placeholders_are_expanded(tmp_path: Path) -> None:
    specs = {s.id: s for s in _all(tmp_path)}
    assert "created>=2026-09-12" in specs["triage-query-completions"].args
    assert specs["rollup-stall-report"].args == ('{"today":"2026-10-12"}',)
    assert json.loads(specs["hyg-git-maintenance-daily"].args[0])["repo"] == tmp_path.as_posix()
    assert not [
        a for s in specs.values() for a in s.args if "{" in a and not a.startswith(("{\"", "{}"))
    ]


def test_goal_event_and_orientation_cache_gates(tmp_path: Path) -> None:
    def skipped(stage: str) -> set[str]:
        return {s.id for s, _ in manifest.cadence_skipped((stage,), repo_root=tmp_path, today=TODAY)}

    assert skipped("goal-event") == {"goal-append-goal-event"}
    assert skipped("orientation-cache") == {"cache-orientation-cache"}
    (tmp_path / "tasks").mkdir()
    target = tmp_path / manifest.GOAL_EVENT_TEXT
    target.parent.mkdir(parents=True)
    target.write_text("x")
    assert skipped("goal-event") == set() and skipped("orientation-cache") == set()


def test_step0_is_first_of_its_stage_and_gates() -> None:
    spec = next(s for s in _all(Path(".")) if s.stage == "step0")
    assert spec.id == "step0-branch-setup" and spec.gates_next
    assert dict(spec.on_exit) == {2: "step0-stale-branch", 3: "step0-reconcile-outcome"}


def test_unknown_gate_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        manifest._gate_reason(
            "nope", repo_root=tmp_path, today=TODAY, freshness=None, step0_changed_paths=()
        )


def _gh_run(monkeypatch: pytest.MonkeyPatch, *, rc: int = 0, stdout: str = "", exc: Exception | None = None) -> list[list[str]]:
    import subprocess

    calls: list[list[str]] = []

    def run(argv, **kw):
        calls.append(list(argv))
        assert kw["timeout"] == manifest._NEWER_INDEX_PROBE_TIMEOUT_SECS
        if exc:
            raise exc
        return subprocess.CompletedProcess(argv, rc, stdout=stdout, stderr="")

    monkeypatch.setattr(manifest.subprocess, "run", run)
    return calls


_RELEASE = json.dumps({"tagName": "example-retrieval-repo-index", "publishedAt": "2026-10-28T20:00:00Z"})


def test_newer_index_step_follows_the_structural_step_in_the_default_manifest() -> None:
    ids = [r["id"] for r in manifest.STEP_TABLE]
    assert ids.index(manifest.NEWER_INDEX_STEP) == ids.index(manifest.STRUCTURAL_INDEX_STEP) + 1
    by_id = {r["id"]: r for r in manifest.STEP_TABLE}
    assert by_id[manifest.NEWER_INDEX_STEP]["inproc"].endswith(":newer_index_check")


def test_newer_index_check_spawns_nothing_on_a_fresh_marker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.index_distribution import newer_index_marker as nim

    nim.write_marker(tmp_path, {"kind": "structural", "checked_at": time.time(), "newer_available": False})
    monkeypatch.setenv(manifest.NEWER_INDEX_RELEASE_REPO_ENV, "o/r")
    calls = _gh_run(monkeypatch, stdout=_RELEASE)
    assert manifest.newer_index_check(tmp_path) == (0, "")
    assert calls == []


@pytest.mark.parametrize("stale", [False, True])
def test_newer_index_check_probes_once_and_rewrites_a_missing_or_stale_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stale: bool
) -> None:
    from coordinator_core.index_distribution import newer_index_marker as nim

    if stale:
        nim.write_marker(tmp_path, {"kind": "structural", "checked_at": time.time() - 3 * nim.TTL_SECONDS})
    (tmp_path / ".structural-index").mkdir()
    (tmp_path / manifest.LOCAL_INDEX_REV_RELPATH).write_text('{"finished_at": "2026-10-28T18:13:45Z"}', encoding="utf-8")
    monkeypatch.setenv(manifest.NEWER_INDEX_RELEASE_REPO_ENV, "o/r")
    calls = _gh_run(monkeypatch, stdout=_RELEASE)
    code, out = manifest.newer_index_check(tmp_path)
    assert code == 0 and "newer structural index" in out
    assert len(calls) == 1 and calls[0][:4] == ["gh", "release", "view", manifest.NEWER_INDEX_RELEASE_TAG]
    assert "o/r" in calls[0]
    marker = nim.read_marker(tmp_path)
    assert marker["newer_available"] is True and marker["local_rev"] == "2026-10-28T18:13:45Z"
    assert nim.is_fresh(marker, time.time())


def test_newer_index_check_records_not_newer_when_local_is_current(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.index_distribution import newer_index_marker as nim

    (tmp_path / ".structural-index").mkdir()
    (tmp_path / manifest.LOCAL_INDEX_REV_RELPATH).write_text('{"finished_at": "2026-10-29T00:00:00Z"}', encoding="utf-8")
    monkeypatch.setenv(manifest.NEWER_INDEX_RELEASE_REPO_ENV, "o/r")
    _gh_run(monkeypatch, stdout=_RELEASE)
    assert manifest.newer_index_check(tmp_path) == (0, "")
    assert nim.read_marker(tmp_path)["newer_available"] is False


def test_newer_index_check_leaves_the_marker_alone_while_a_refresh_is_running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from coordinator_core.index_distribution import newer_index_marker as nim

    (tmp_path / ".structural-index").mkdir()
    (tmp_path / manifest.LOCAL_INDEX_REV_RELPATH).write_text(
        '{"started_at": "2026-10-29T00:00:00Z", "finished_at": null, "exit_code": null, "pending": true}',
        encoding="utf-8",
    )
    monkeypatch.setenv(manifest.NEWER_INDEX_RELEASE_REPO_ENV, "o/r")
    calls = _gh_run(monkeypatch, stdout=_RELEASE)
    code, out = manifest.newer_index_check(tmp_path)
    assert code == 0 and "still running" in out
    assert calls == [] and nim.read_marker(tmp_path) is None


def test_newer_index_check_unreadable_local_rev_writes_null_and_does_not_raise(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from coordinator_core.index_distribution import newer_index_marker as nim

    monkeypatch.setenv(manifest.NEWER_INDEX_RELEASE_REPO_ENV, "o/r")
    _gh_run(monkeypatch, stdout=_RELEASE)
    manifest.newer_index_check(tmp_path)
    assert nim.read_marker(tmp_path)["local_rev"] is None


@pytest.mark.parametrize(
    "kw",
    [{"exc": FileNotFoundError()}, {"exc": __import__("subprocess").TimeoutExpired("gh", 1)},
     {"rc": 1}, {"stdout": "not json"}],
)
def test_newer_index_check_probe_failure_exits_zero_and_keeps_the_old_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kw: dict
) -> None:
    from coordinator_core.index_distribution import newer_index_marker as nim

    old = {"kind": "structural", "checked_at": time.time() - 3 * nim.TTL_SECONDS, "newer_available": False}
    nim.write_marker(tmp_path, old)
    monkeypatch.setenv(manifest.NEWER_INDEX_RELEASE_REPO_ENV, "o/r")
    _gh_run(monkeypatch, **kw)
    code, out = manifest.newer_index_check(tmp_path)
    assert code == 0 and out.startswith("newer-index: check skipped")
    assert nim.read_marker(tmp_path) == old


def test_newer_index_check_without_a_configured_repo_spawns_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(manifest.NEWER_INDEX_RELEASE_REPO_ENV, raising=False)
    calls = _gh_run(monkeypatch, stdout=_RELEASE)
    code, out = manifest.newer_index_check(tmp_path)
    assert code == 0 and "unset" in out and calls == []
