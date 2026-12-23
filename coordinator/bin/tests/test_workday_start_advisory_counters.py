from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.cadence

_BIN_DIR = Path(__file__).parent.parent


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "workday_start_advisory_counters",
        _BIN_DIR / "workday-start-advisory-counters.py",
    )
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    assert spec.loader is not None
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


_mod = _load_module()


def test_improvement_queue_central_resolved_and_oldest(tmp_path, monkeypatch):
    central_state = tmp_path / "central-state"
    iq_dir = central_state / "improvement-queue"
    iq_dir.mkdir(parents=True)
    (iq_dir / "2026-06-01-first.yaml").write_text("title: First\nbody: x\n", encoding="utf-8")
    (iq_dir / "2026-07-01-second.yaml").write_text("title: Second\nbody: y\n", encoding="utf-8")

    monkeypatch.setattr(
        "coordinator_core.state_root.coordinator_state_root_central",
        lambda: str(central_state),
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    result = _mod.cmd_improvement_queue(repo_root)

    assert result["central"]["resolved"] is True
    assert result["central"]["count"] == 2
    assert result["central"]["oldest"] == "2026-06-01-first.yaml"
    assert result["central"]["error"] is None
    assert result["local"]["present"] is False
    assert result["local"]["count"] == 0


def test_improvement_queue_central_unresolved_surfaces_error(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "coordinator_core.state_root.coordinator_state_root_central",
        lambda: "",
    )
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    result = _mod.cmd_improvement_queue(repo_root)

    assert result["central"]["resolved"] is False
    assert result["central"]["count"] == 0
    assert result["central"]["error"] is not None
    assert "do not report the queue as empty" in result["central"]["error"]


def test_improvement_queue_recurring_field_surfaced_and_bool_excluded(tmp_path, monkeypatch):
    central_state = tmp_path / "central-state"
    iq_dir = central_state / "improvement-queue"
    iq_dir.mkdir(parents=True)
    (iq_dir / "2026-06-01-recurring.yaml").write_text(
        "title: Recurring thing\nrecurring: 4\n", encoding="utf-8"
    )
    (iq_dir / "2026-06-02-bool-recurring.yaml").write_text(
        "title: Bool flagged, not a count\nrecurring: true\n", encoding="utf-8"
    )
    (iq_dir / "2026-06-03-below-threshold.yaml").write_text(
        "title: Only twice\nrecurring: 2\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        "coordinator_core.state_root.coordinator_state_root_central",
        lambda: str(central_state),
    )

    repo_root = tmp_path / "repo"
    local_iq_dir = repo_root / "state" / "improvement-queue"
    local_iq_dir.mkdir(parents=True)
    (local_iq_dir / "2026-06-04-local-recurring.yaml").write_text(
        "title: Local recurring\nrecurring: 5\n", encoding="utf-8"
    )

    result = _mod.cmd_improvement_queue(repo_root)

    recurring_titles = {(entry["scope"], entry["title"]) for entry in result["recurring"]}
    assert ("central", "Recurring thing") in recurring_titles
    assert ("local", "Local recurring") in recurring_titles
    assert not any(title == "Bool flagged, not a count" for _, title in recurring_titles)
    assert not any(title == "Only twice" for _, title in recurring_titles)
    assert result["local"]["present"] is True
    assert result["local"]["count"] == 1


def test_improvement_queue_commitments_open_count_and_oldest_days(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "coordinator_core.state_root.coordinator_state_root_central",
        lambda: "",
    )
    repo_root = tmp_path / "repo"
    commitments_dir = repo_root / "state" / "cross-repo-commitments"
    commitments_dir.mkdir(parents=True)
    (commitments_dir / "a.yaml").write_text(
        "status: open\nobserved: \"2026-07-01\"\n", encoding="utf-8"
    )
    (commitments_dir / "b.yaml").write_text(
        "status: open\nobserved: \"2026-07-10\"\n", encoding="utf-8"
    )
    (commitments_dir / "c.yaml").write_text(
        "status: fulfilled\nobserved: \"2026-01-01\"\n", encoding="utf-8"
    )

    result = _mod.cmd_improvement_queue(repo_root)

    assert result["commitments"]["present"] is True
    assert result["commitments"]["open_count"] == 2
    assert result["commitments"]["oldest_days"] is not None
    assert result["commitments"]["oldest_days"] >= 0


def test_commitments_counted_flat_sharded_and_moved(tmp_path):
    ledger = tmp_path / "state" / "cross-repo-commitments"
    (ledger / "2026-08").mkdir(parents=True)
    body = "status: open\nobserved: \"2026-07-01\"\n"
    (ledger / "2026-07-01-flat.yaml").write_text(body, encoding="utf-8")
    (ledger / "2026-08" / "2026-08-01-sharded.yaml").write_text(body, encoding="utf-8")
    (ledger / "2026-08" / "2026-07-02-moved.yaml").write_text(body, encoding="utf-8")
    (ledger / "REDIRECTS.md").write_text(
        "| state/cross-repo-commitments/2026-07-02-moved.yaml "
        "| state/cross-repo-commitments/2026-08/2026-07-02-moved.yaml |\n",
        encoding="utf-8",
    )

    assert _mod._cross_repo_commitments(tmp_path)["open_count"] == 3


def test_push_failures_delegates_to_engine_op(tmp_path, monkeypatch):
    called_with = {}

    def _fake_surface(repo_root: str):
        called_with["repo_root"] = repo_root
        return {"total": 3, "recent_24h": 1, "last_line": "[..] PUSH FAILED"}

    monkeypatch.setattr(
        "coordinator_core.ops.workday_surface_auto_push_failure_stats.surface_auto_push_failure_stats",
        _fake_surface,
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    result = _mod.cmd_push_failures(repo_root)

    assert result == {"total": 3, "recent_24h": 1, "last_line": "[..] PUSH FAILED", "error": None}
    assert called_with["repo_root"] == str(repo_root)


def test_push_failures_engine_error_degrades_to_error_field(tmp_path, monkeypatch):
    from coordinator_core.ops.workday_surface_auto_push_failure_stats import (
        PushFailureStatsError,
    )

    def _raise(_repo_root: str):
        raise PushFailureStatsError("boom")

    monkeypatch.setattr(
        "coordinator_core.ops.workday_surface_auto_push_failure_stats.surface_auto_push_failure_stats",
        _raise,
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    result = _mod.cmd_push_failures(repo_root)

    assert result["total"] == 0
    assert result["recent_24h"] == 0
    assert result["last_line"] is None
    assert "boom" in result["error"]


def test_stale_stashes_delegates_to_engine_op(tmp_path, monkeypatch):
    called_with = {}

    def _fake_surface(repo_root: str, threshold_days: int = 7):
        called_with["repo_root"] = repo_root
        called_with["threshold_days"] = threshold_days
        return {
            "threshold_days": threshold_days,
            "total": 2,
            "stale": [{"ref": "stash@{0}", "age_days": 10, "subject": "On main: x"}],
            "advice": "inspect then scope",
            "error": None,
        }

    monkeypatch.setattr(
        "coordinator_core.ops.workday_surface_stale_stash_entries.surface_stale_stash_entries",
        _fake_surface,
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    result = _mod.cmd_stale_stashes(repo_root, threshold_days=7)

    assert result["total"] == 2
    assert len(result["stale"]) == 1
    assert called_with == {"repo_root": str(repo_root), "threshold_days": 7}


def test_stale_stashes_engine_error_degrades_to_error_field(tmp_path, monkeypatch):
    from coordinator_core.ops.workday_surface_stale_stash_entries import (
        StaleStashEntriesError,
    )

    def _raise(_repo_root: str, threshold_days: int = 7):
        raise StaleStashEntriesError("boom")

    monkeypatch.setattr(
        "coordinator_core.ops.workday_surface_stale_stash_entries.surface_stale_stash_entries",
        _raise,
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    result = _mod.cmd_stale_stashes(repo_root, threshold_days=7)

    assert result["total"] == 0
    assert result["stale"] == []
    assert "boom" in result["error"]


def test_main_improvement_queue_prints_one_json_line_and_exits_zero(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        "coordinator_core.state_root.coordinator_state_root_central",
        lambda: "",
    )
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    rc = _mod.main(["improvement-queue", "--repo-root", str(repo_root)])
    out = capsys.readouterr().out

    assert rc == 0
    lines = out.strip("\n").splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert "central" in payload and "local" in payload and "recurring" in payload


def test_main_never_raises_on_unexpected_exception(tmp_path, monkeypatch, capsys):
    def _boom(_repo_root):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(_mod, "cmd_push_failures", _boom)

    rc = _mod.main(["push-failures", "--repo-root", str(tmp_path)])
    out = capsys.readouterr().out

    assert rc == 0
    payload = json.loads(out.strip())
    assert "kaboom" in payload["error"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
