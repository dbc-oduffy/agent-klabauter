"""A green overlay verdict is not staled by the run's own record docs: Example-Game-Repo f71e47's landing rewrote its plan
doc on every attempt, so the verdict read "written after measured_at" forever and each re-send spawned an overlay."""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

RUN = "ask-20261218T073050-f71e47"
PLAN = "docs/plans/2026-12/2026-12-18-repair-importer-fixture-f71e47.md"
TEST = "tools/likeness-prototype/tests/test_wrap_repair_verification.py"


def _setup(tmp_path, monkeypatch):
    for rel in (PLAN, TEST):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x", encoding="utf-8")
    monkeypatch.setattr(cov, "_own_write_set", lambda root, run_id: [TEST, PLAN])
    monkeypatch.setattr(cov, "_printed_writes", lambda root, run_id: [])
    measured_at = datetime.fromtimestamp(time.time() - 60, timezone.utc).isoformat()
    return measured_at


def test_a_plan_doc_rewritten_after_the_verdict_does_not_stale_it(tmp_path, monkeypatch) -> None:
    measured_at = _setup(tmp_path, monkeypatch)
    old = time.time() - 120
    os.utime(tmp_path / TEST, (old, old))
    assert cov._newer_than_measured(tmp_path, RUN, measured_at) == ""


def test_a_product_file_rewritten_after_the_verdict_still_stales_it(tmp_path, monkeypatch) -> None:
    measured_at = _setup(tmp_path, monkeypatch)
    assert cov._newer_than_measured(tmp_path, RUN, measured_at) == f"{TEST} written after measured_at"


def test_a_footprint_file_rewritten_with_its_verified_bytes_does_not_stale_it(tmp_path, monkeypatch) -> None:
    measured_at = _setup(tmp_path, monkeypatch)
    verified = {TEST: "a" * 40}
    assert cov._newer_than_measured(tmp_path, RUN, measured_at, verified) == ""


def test_a_footprint_file_absent_from_the_verified_blobs_still_stales_it(tmp_path, monkeypatch) -> None:
    measured_at = _setup(tmp_path, monkeypatch)
    assert cov._newer_than_measured(tmp_path, RUN, measured_at, {"other.py": "b" * 40}) == f"{TEST} written after measured_at"


def test_a_file_nested_in_the_runs_record_dir_does_not_stale_it(tmp_path, monkeypatch) -> None:
    measured_at = _setup(tmp_path, monkeypatch)
    nested = f"state/warp/{RUN}/end-of-run/game-dev.md"
    (tmp_path / nested).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / nested).write_text("x", encoding="utf-8")
    old = time.time() - 120
    os.utime(tmp_path / TEST, (old, old))
    monkeypatch.setattr(cov, "_own_write_set", lambda root, run_id: [TEST, PLAN, nested])
    assert cov._newer_than_measured(tmp_path, RUN, measured_at) == ""
