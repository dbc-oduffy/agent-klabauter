"""A gitignored untracked path a run printed (a rotated dispatch report) never counts as an own delta; a missing non-ignored own path still does."""
from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import run_write_prints
from coordinator_core.ops.dispatch_emit import test_count_citation as tcc
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _write
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import _git, _isolated_system_temp, _repo  # noqa: F401

pytestmark = [pytest.mark.spawns_process]

RUN = "runRotated"
REPORT = ".coordinator-local/subagent-share/dispatch-reports/p/C0.md"
ROTATED = ".coordinator-local/subagent-share/dispatch-reports/p/C0.prior.md"
GONE = "t/own_gone_module.py"


def _ignoring_repo(tmp_path):
    root, head = _repo(tmp_path)
    _write(root, ".gitignore", ".coordinator-local/\n")
    _git(root, "add", ".gitignore")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "ignore")
    return root, _git(root, "rev-parse", "HEAD").strip()


def _print_then_rotate(root):
    _write(root, REPORT, "report\n")
    run_write_prints.record(root, RUN, [REPORT])
    (root / REPORT).rename(root / ROTATED)


def test_a_rotated_gitignored_dispatch_report_is_not_an_own_delta(tmp_path):
    root, _head = _ignoring_repo(tmp_path)
    _print_then_rotate(root)

    assert cov._printed_writes(root, RUN) == []
    assert cov.own_paths_missing(root, root / "dest", RUN) == []


def test_verify_of_a_run_with_a_rotated_report_is_conclusive(tmp_path):
    root, head = _ignoring_repo(tmp_path)
    _print_then_rotate(root)
    _write(root, "t/test_ok.py", "def test_ok():\n    assert True\n")

    out = cov.verify(root, RUN, head, ["t/test_ok.py"])

    assert out.verdict != "inconclusive" and out.cause != tcc.CAUSE_OWN_DELTA_MISSING, out


def test_a_missing_non_ignored_own_path_still_fails_closed(tmp_path):
    root, head = _ignoring_repo(tmp_path)
    _print_then_rotate(root)
    manifest = cov.measured_rev_record_path(root, RUN).with_name("manifest.json")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"review_declared_paths": [GONE]}), encoding="utf-8")
    _write(root, "t/test_ok.py", "def test_ok():\n    assert True\n")

    out = cov.verify(root, RUN, head, ["t/test_ok.py"])

    assert out.verdict == "inconclusive" and out.cause == tcc.CAUSE_OWN_DELTA_MISSING, out
    assert GONE in out.detail and REPORT not in out.detail and ROTATED not in out.detail


def test_a_tracked_path_the_gitignore_also_matches_stays_an_own_write(tmp_path):
    root, _head = _ignoring_repo(tmp_path)
    _write(root, REPORT, "tracked report\n")
    _git(root, "add", "-f", REPORT)
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "track")
    run_write_prints.record(root, RUN, [REPORT])

    assert REPORT in cov._printed_writes(root, RUN)
