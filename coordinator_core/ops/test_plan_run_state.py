"""`plan_run_state`: the sizing-to-run join over hand-written record trees."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core.ops import plan_run_state as prs
from coordinator_core.ops.dispatch_emit import live_run_writes

SIZING = "state/sizings/2026-12/2026-12-01-thing-aaaaaa.yaml"
FLAT = "state/sizings/2026-12-01-thing-aaaaaa.yaml"
STEM = "2026-12-01-thing-aaaaaa"
OLD = "ask-20261201T000000-000001"
NEW = "ask-20261202T000000-000002"


def _write(root: Path, rel: str, payload) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
    return path


def _run(root: Path, run_id: str, *, sizing=SIZING, marker=None, stage=None, run_json=True):
    base = f"state/warp/{run_id}"
    (root / base).mkdir(parents=True, exist_ok=True)
    if run_json:
        _write(root, f"{base}/run.json", {"sizing_rel": sizing})
    if marker is not None:
        _write(root, f"{base}/halted.json", {"sizing_rel": sizing, **marker})
    if stage is not None:
        _write(root, f"{base}/run-stage.json", stage)


def _evidence(root: Path, run_id: str, **outcome):
    _write(root, f"state/run-evidence/{run_id}/outcome.json", {"run_id": run_id, **outcome})


@pytest.fixture(autouse=True)
def live(monkeypatch):
    ids: set = set()
    monkeypatch.setattr(live_run_writes, "live_footprints", lambda root, exclude_run_id: dict.fromkeys(ids))
    return ids


def _state(root: Path, sizing=SIZING) -> dict:
    return prs.run_state(root, prs.build_run_index(root), sizing)


def test_live_run_wins_over_newer_ended_one(tmp_path, live):
    _run(tmp_path, OLD)
    _run(tmp_path, NEW, marker={"status": "halted", "halted": "commit"})
    live.add(OLD)
    assert _state(tmp_path) == {"state": "live", "run_id": OLD}


@pytest.mark.parametrize("source", ["marker", "run_stage", "marker_mtime"])
def test_halted_at_sources(tmp_path, source):
    marker = {"status": "halted", "halted": "commit"}
    stage = {"stage": "halted", "last_activity_at": "2026-12-02T01:00:00Z"}
    if source == "marker":
        marker["halted_at"] = "2026-12-02T02:00:00+00:00"
    _run(tmp_path, NEW, marker=marker, stage=None if source == "marker_mtime" else stage)
    if source == "marker_mtime":
        os.utime(tmp_path / f"state/warp/{NEW}/halted.json", (0, 0))
    expected = {"marker": "2026-12-02T02:00:00+00:00", "run_stage": "2026-12-02T01:00:00Z",
                "marker_mtime": "1970-01-01T00:00:00Z"}[source]
    assert _state(tmp_path) == {
        "state": "ended", "run_id": NEW, "record": "state/warp", "status": "halted",
        "halt_kind": "commit", "halted_at": expected, "halted_at_source": source,
    }


@pytest.mark.parametrize("status", ["superseded", "landed", "resumed"])
def test_marker_status_is_reported(tmp_path, status):
    _run(tmp_path, NEW, marker={"status": status, "halted": "commit"})
    got = _state(tmp_path)
    assert (got["state"], got["status"], got["halt_kind"]) == ("ended", status, "commit")


def test_free_text_halt_maps_to_its_kind(tmp_path):
    from coordinator_core.ops.dispatch_emit import phase_ledger

    _run(tmp_path, NEW, marker={"status": "halted", "halted": phase_ledger.NO_SLICES_HALT_PREFIX + " x"})
    assert _state(tmp_path)["halt_kind"] == phase_ledger.REVIEW_NO_SLICES_HALT


def test_run_without_marker_is_unrecorded(tmp_path):
    _run(tmp_path, NEW, stage={"stage": "executing", "last_activity_at": "2026-12-02T01:00:00Z"})
    got = _state(tmp_path)
    assert got["status"] == "unrecorded"
    assert got["halt_kind"] == "run-ended-unrecorded"
    assert got["halted_at_source"] == "run_stage"


def test_minted_run_without_marker_has_no_halt_kind(tmp_path):
    _run(tmp_path, NEW)
    got = _state(tmp_path)
    assert (got["status"], got["halt_kind"], got["halted_at"]) == ("unrecorded", None, None)


def test_no_run_and_no_sizing(tmp_path):
    index = prs.build_run_index(tmp_path)
    assert index.status == "ok" and not index.has_run(SIZING)
    assert prs.run_state(tmp_path, index, SIZING) == {"state": "no_run_record"}
    assert prs.run_state(tmp_path, index, None) == {"state": "no_run_record"}


@pytest.mark.parametrize("run_id", [f"warp-{STEM}-20261202T000000-000002", NEW])
def test_evidence_only_run(tmp_path, run_id):
    _evidence(tmp_path, run_id, state="abandoned", sizing_rel=SIZING, halt_kind="abandoned")
    assert _state(tmp_path) == {
        "state": "ended", "run_id": run_id, "record": "state/run-evidence", "status": "abandoned",
        "halt_kind": "abandoned", "halted_at": None, "halted_at_source": "not_recorded",
    }


def test_unmapped_ask_run_with_only_a_marker(tmp_path):
    _run(tmp_path, NEW, run_json=False, marker={"status": "halted", "halted": "commit"})
    assert _state(tmp_path)["run_id"] == NEW


def test_unparseable_run_json_counts_unread(tmp_path):
    _write(tmp_path, f"state/warp/{NEW}/run.json", "{not json")
    index = prs.build_run_index(tmp_path)
    assert (index.unread_runs, index.status) == (1, "partial")
    assert not index.has_run(SIZING)
    assert prs.run_state(tmp_path, index, SIZING)["state"] == "unknown"


def test_map_binds_without_opening_and_a_rebound_run_is_skipped(tmp_path):
    _run(tmp_path, OLD, marker={"status": "halted", "halted": "commit"})
    _run(tmp_path, NEW, sizing="state/sizings/2026-12/other.yaml")
    _write(tmp_path, ".coordinator-local/halt-sizing-runs/sizing-runs.json", {OLD: SIZING, NEW: SIZING})
    index = prs.build_run_index(tmp_path)
    assert index.runs_by_stem == {STEM: [NEW, OLD]}
    assert prs.run_state(tmp_path, index, SIZING)["run_id"] == OLD


def test_flat_recorded_sizing_matches_month_folder_plan(tmp_path):
    _run(tmp_path, NEW, sizing=FLAT)
    assert _state(tmp_path, SIZING)["run_id"] == NEW


def test_names_without_a_mint_stamp_are_skipped(tmp_path):
    _run(tmp_path, f"{NEW}-tripwires")
    assert prs.build_run_index(tmp_path).runs_by_stem == {}


def test_cap_gives_partial_and_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(prs, "UNMAPPED_READ_CAP", 1)
    _run(tmp_path, OLD)
    _run(tmp_path, NEW, sizing="state/sizings/2026-12/other.yaml")
    index = prs.build_run_index(tmp_path)
    assert (index.status, index.unread_runs) == ("partial", 1)
    assert prs.run_state(tmp_path, index, SIZING)["state"] == "unknown"
    assert prs.run_state(tmp_path, index, None)["state"] == "unknown"


def test_failed_listing_is_partial(tmp_path):
    _write(tmp_path, "state/run-evidence", "a file, not a directory")
    index = prs.build_run_index(tmp_path)
    assert index.status == "partial" and index.error
    assert prs.run_state(tmp_path, index, SIZING)["state"] == "unknown"


def test_live_pass_raising_gives_failed(tmp_path, monkeypatch):
    def boom(root, exclude_run_id):
        raise RuntimeError("no process table")

    monkeypatch.setattr(live_run_writes, "live_footprints", boom)
    _run(tmp_path, NEW)
    index = prs.build_run_index(tmp_path)
    assert index.status == "failed" and "no process table" in index.error
    assert prs.run_state(tmp_path, index, SIZING)["state"] == "unknown"
    assert prs.run_state(tmp_path, index, "state/sizings/absent.yaml")["state"] == "unknown"

    _run(tmp_path, NEW, marker={"status": "landed", "halted": "commit"})
    assert prs.run_state(tmp_path, prs.build_run_index(tmp_path), SIZING)["state"] == "ended"


def _snapshot(root: Path) -> dict:
    return {
        str(p.relative_to(root)): (p.read_bytes() if p.is_file() else None, p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
    }


def test_the_tree_is_unchanged(tmp_path):
    _run(tmp_path, OLD, marker={"status": "halted", "halted": "commit"})
    _run(tmp_path, NEW, stage={"stage": "executing"})
    _evidence(tmp_path, "ask-20261130T000000-000003", state="landed", sizing_rel=SIZING)
    before = _snapshot(tmp_path)
    _state(tmp_path)
    assert _snapshot(tmp_path) == before
