"""rerun_stale_tests treats a failing non-gating (designed_red) node as green and still fails on an unmarked red."""

from __future__ import annotations

import json

from coordinator_core.ops import test_leg_run
from coordinator_core.ops.dispatch_emit import landing_integrity, ledger_stale_rerun
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path
from coordinator_core.ops.dispatch_emit.ledger_test_freshness import STALE_RERUN_RECORD_NAME

RUN = "run-abc123"
MARKED = "pkg/test_marked.py::test_red_by_design"
UNMARKED = "pkg/test_plain.py::test_plain_red"
MISSING = "pkg/test_gone.py::test_unreadable"


def _tree(tmp_path):
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "mod.py").write_text("x = 1\n", encoding="utf-8")
    (pkg / "test_marked.py").write_text(
        "import pytest\n\n\n@pytest.mark.designed_red\ndef test_red_by_design():\n    assert False\n",
        encoding="utf-8",
    )
    (pkg / "test_plain.py").write_text("def test_plain_red():\n    assert False\n", encoding="utf-8")


def _red(failing):
    return {
        "status_after": "fail", "status": "fail", "tests_run": 5, "over_budget": False,
        "failing": list(failing),
        "failing_detail": [{"node_id": n, "message": "assert False"} for n in failing],
    }


def _rerun(tmp_path, monkeypatch, failing):
    _tree(tmp_path)
    monkeypatch.setattr(test_leg_run, "run", lambda targets, **kw: _red(failing))
    return ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py"])


def _leg(tmp_path):
    return measured_rev_record_path(tmp_path, RUN).parent / STALE_RERUN_RECORD_NAME


def test_only_designed_red_failing_is_green_and_stamps_the_leg(tmp_path, monkeypatch):
    out = _rerun(tmp_path, monkeypatch, [MARKED])
    assert out["green"] is True and out["failing"] == []
    assert out["designed_red"] == [MARKED]
    record = json.loads(_leg(tmp_path).read_text(encoding="utf-8"))
    assert record["failing"] == [] and record["failing_detail"] == []
    assert not _leg(tmp_path).with_name(landing_integrity.TEST_LEG_RECORD).exists()


def test_unmarked_red_alongside_designed_red_is_not_green(tmp_path, monkeypatch):
    out = _rerun(tmp_path, monkeypatch, [UNMARKED, MARKED])
    assert out["green"] is False
    assert out["failing"] == [UNMARKED]
    assert out["designed_red"] == [MARKED]
    assert not _leg(tmp_path).exists()


def test_unmarked_red_alone_is_not_green(tmp_path, monkeypatch):
    out = _rerun(tmp_path, monkeypatch, [UNMARKED])
    assert out["green"] is False and out["failing"] == [UNMARKED]
    assert "designed_red" not in out
    assert not _leg(tmp_path).exists()


def test_unreadable_node_file_fails_closed(tmp_path, monkeypatch):
    out = _rerun(tmp_path, monkeypatch, [MISSING])
    assert out["green"] is False and out["failing"] == [MISSING]
    assert not _leg(tmp_path).exists()
