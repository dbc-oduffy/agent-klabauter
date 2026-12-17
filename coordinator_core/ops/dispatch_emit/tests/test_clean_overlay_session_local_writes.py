"""A reviewer's session-local sidecar written after the measurement does not stale the overlay verdict."""
from __future__ import annotations

import os
from datetime import datetime, timezone

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "ask-20261217T173757-10c1c8"
SIDECAR = ".coordinator-local/subagent-share/sess/coordinator-code-reviewer.a9cf.md"
PRODUCT = "tools/x/face_coverage.py"


def _journal(root, rel):
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text("x\n", encoding="utf-8")
    own_edit_journal.append(record_dir(root, RUN), rel, "write", "", "x\n", run_id=RUN, agent_id="a")


def test_a_sidecar_written_after_measured_at_is_not_stale(tmp_path):
    _journal(tmp_path, SIDECAR)
    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat()
    assert cov._newer_than_measured(tmp_path, RUN, stamp) == ""


def test_a_product_file_written_after_measured_at_still_is(tmp_path):
    _journal(tmp_path, PRODUCT)
    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat()
    assert cov._newer_than_measured(tmp_path, RUN, stamp) == f"{PRODUCT} written after measured_at"
