
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from coordinator_core.updatedocs._common import UpdatedocsTargetMissing
from coordinator_core.updatedocs.plan_prune import (
    DEFAULT_AGE_FLOOR_DAYS,
    TERMINAL_PLAN_STATUSES,
    compute_plan_prune_candidates,
)

OLD_MTIME_DAYS = 30
FRESH_MTIME_DAYS = 1


def _write_plan(root: Path, name: str, fm_lines: list[str], age_days: float) -> Path:
    plans_dir = root / "docs" / "plans"
    plans_dir.mkdir(parents=True, exist_ok=True)
    p = plans_dir / name
    body = "---\n" + "\n".join(fm_lines) + "\n---\n\nBody text.\n"
    p.write_text(body, encoding="utf-8")
    ts = time.time() - age_days * 86400.0
    os.utime(p, (ts, ts))
    return p


def test_no_status_key_lands_in_indeterminate_never_prunable(tmp_path):
    _write_plan(
        tmp_path,
        "2026-01-01-no-status-plan.md",
        ["plan_id: \"pln-no-status-aaaaaa\"", "title: no status"],
        age_days=OLD_MTIME_DAYS,
    )

    result = compute_plan_prune_candidates(tmp_path)

    assert result.indeterminate == ["docs/plans/2026-01-01-no-status-plan.md"]
    assert result.prunable == []
    assert result.retained == []


def test_terminal_status_old_and_unreferenced_is_prunable(tmp_path):
    status = sorted(TERMINAL_PLAN_STATUSES)[0]
    name = "2026-01-01-terminal-unreferenced.md"
    _write_plan(
        tmp_path,
        name,
        ['plan_id: "pln-terminal-unref-bbbbbb"', f"status: {status}"],
        age_days=OLD_MTIME_DAYS,
    )

    result = compute_plan_prune_candidates(tmp_path)

    assert result.prunable == [f"docs/plans/{name}"]
    assert result.retained == []
    assert result.indeterminate == []


def test_terminal_status_but_too_fresh_is_retained(tmp_path):
    status = sorted(TERMINAL_PLAN_STATUSES)[0]
    _write_plan(
        tmp_path,
        "2026-01-01-terminal-fresh.md",
        [f"status: {status}"],
        age_days=FRESH_MTIME_DAYS,
    )

    result = compute_plan_prune_candidates(tmp_path)

    assert result.prunable == []
    assert len(result.retained) == 1


def test_non_terminal_status_is_retained_not_indeterminate(tmp_path):
    _write_plan(
        tmp_path,
        "2026-01-01-draft-plan.md",
        ["status: draft"],
        age_days=OLD_MTIME_DAYS,
    )

    result = compute_plan_prune_candidates(tmp_path)

    assert result.prunable == []
    assert result.indeterminate == []
    assert result.retained == ["docs/plans/2026-01-01-draft-plan.md"]


def test_terminal_status_but_referenced_is_retained(tmp_path):
    status = sorted(TERMINAL_PLAN_STATUSES)[0]
    plan_name = "2026-01-01-terminal-referenced.md"
    _write_plan(
        tmp_path,
        plan_name,
        [f"status: {status}"],
        age_days=OLD_MTIME_DAYS,
    )

    handoffs_dir = tmp_path / "state" / "handoffs"
    handoffs_dir.mkdir(parents=True)
    (handoffs_dir / "some-handoff.md").write_text(
        "---\n"
        f'governing_plan: "docs/plans/{plan_name}"\n'
        "status: open\n"
        "---\n\nBody.\n",
        encoding="utf-8",
    )

    result = compute_plan_prune_candidates(tmp_path)

    assert result.prunable == []
    assert result.retained == [f"docs/plans/{plan_name}"]


def test_referenced_via_origin_plan_id_in_tasks(tmp_path):
    status = sorted(TERMINAL_PLAN_STATUSES)[0]
    plan_id = "pln-referenced-by-id-cccccc"
    name = "2026-01-01-terminal-id-referenced.md"
    _write_plan(
        tmp_path,
        name,
        [f'plan_id: "{plan_id}"', f"status: {status}"],
        age_days=OLD_MTIME_DAYS,
    )

    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir(parents=True)
    (tasks_dir / "some-task.md").write_text(
        "---\n"
        f'origin_plan_id: "{plan_id}"\n'
        "status: open\n"
        "---\n\nBody.\n",
        encoding="utf-8",
    )

    result = compute_plan_prune_candidates(tmp_path)

    assert result.prunable == []
    assert result.retained == [f"docs/plans/{name}"]


def test_implemented_plan_without_archived_spec_is_ripe_unharvested_and_retained(tmp_path):
    name = "2026-01-01-implemented-unharvested.md"
    _write_plan(tmp_path, name, ["status: implemented"], age_days=OLD_MTIME_DAYS)

    result = compute_plan_prune_candidates(tmp_path)

    assert result.prunable == []
    assert result.retained == [f"docs/plans/{name}"]


def test_implemented_plan_with_archived_spec_counterpart_is_prunable(tmp_path):
    name = "2026-01-01-implemented-harvested.md"
    _write_plan(tmp_path, name, ["status: implemented"], age_days=OLD_MTIME_DAYS)
    specs = tmp_path / "archive" / "specs" / "2026-01"
    specs.mkdir(parents=True)
    (specs / name).write_text("trimmed\n", encoding="utf-8")

    result = compute_plan_prune_candidates(tmp_path)

    assert result.prunable == [f"docs/plans/{name}"]


def test_abandoned_status_family_is_prunable_without_archived_spec(tmp_path):
    for status in ("superseded", "closed", "abandoned", "cancelled"):
        _write_plan(tmp_path, f"2026-01-01-{status}.md", [f"status: {status}"], age_days=OLD_MTIME_DAYS)

    result = compute_plan_prune_candidates(tmp_path)

    assert len(result.prunable) == 4
    assert result.retained == []


def test_age_floor_is_a_parameter_not_a_hardcoded_literal(tmp_path):
    status = sorted(TERMINAL_PLAN_STATUSES)[0]
    _write_plan(
        tmp_path,
        "2026-01-01-terminal-five-days.md",
        [f"status: {status}"],
        age_days=5,
    )

    default_result = compute_plan_prune_candidates(tmp_path)
    assert default_result.prunable == []

    lowered_result = compute_plan_prune_candidates(tmp_path, age_days=1)
    assert len(lowered_result.prunable) == 1


def test_absent_plans_dir_raises_rather_than_returning_a_clean_empty_result(tmp_path):
    """An absent docs/plans/ is UNAVAILABLE, never CLEAN.

    Regression guard: this returned an empty PlanPruneResult, which the gate
    layer would have reported as "nothing to prune" — indistinguishable from a
    real zero. The whole package exists to keep those two apart.
    """
    with pytest.raises(UpdatedocsTargetMissing) as excinfo:
        compute_plan_prune_candidates(tmp_path)
    assert excinfo.value.missing_path == tmp_path / "docs" / "plans"


def test_plan_vanishing_between_listing_and_stat_is_indeterminate_not_dropped(tmp_path, monkeypatch):
    plans = tmp_path / "docs" / "plans"
    plans.mkdir(parents=True)
    (plans / "vanisher.md").write_text("---\nstatus: implemented\n---\n", encoding="utf-8")

    from coordinator_core.updatedocs import _stamp_cache

    real_list = _stamp_cache.list_md

    def _vanished(directory):
        return [(n, None if n == "vanisher.md" else st) for n, st in real_list(directory)]

    monkeypatch.setattr(_stamp_cache, "list_md", _vanished)

    result = compute_plan_prune_candidates(tmp_path)

    assert "docs/plans/vanisher.md" in result.indeterminate
    assert result.prunable == []
    assert result.retained == []


def test_cached_verdict_follows_an_edit_and_a_corrupt_cache_reads_as_empty(tmp_path):
    (tmp_path / ".git").mkdir()
    plans = tmp_path / "docs" / "plans"
    plans.mkdir(parents=True)
    plan = plans / "2026-01-01-p.md"
    plan.write_text("---\nstatus: closed\n---\n", encoding="utf-8")
    old = 1_600_000_000
    os.utime(plan, (old, old))

    first = compute_plan_prune_candidates(tmp_path)
    assert first.prunable == ["docs/plans/2026-01-01-p.md"]
    assert compute_plan_prune_candidates(tmp_path) == first

    plan.write_text("---\nstatus: in-progress\n---\n", encoding="utf-8")
    os.utime(plan, (old, old))
    assert compute_plan_prune_candidates(tmp_path).retained == ["docs/plans/2026-01-01-p.md"]

    (tmp_path / ".git" / "agent-klabauter-updatedocs-plan-prune.json").write_text("{not json", encoding="utf-8")
    assert compute_plan_prune_candidates(tmp_path).retained == ["docs/plans/2026-01-01-p.md"]
