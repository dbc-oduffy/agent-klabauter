"""A PARTIAL reply reporting zero changed files and passing named tests releases its dependents; without passing tests it still holds them."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.ops.dispatch_emit import emit
from coordinator_core.ops.dispatch_emit.tests.test_revise_accept_partial_releases_dependents import _FAN, _HARNESS
from coordinator_core.win_portability import no_console_creationflags

_NOOP_PASS = "PARTIAL: already in tree, changed 0 files. test_x.py::test_a passed (3 passed)."


def _go(x_reply, w_reply="PARTIAL: other"):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    helper = emit._run_row_helper_js(accepted_seed={})
    rows = _FAN % (json.dumps(x_reply), json.dumps(w_reply))
    proc = subprocess.run(
        [node, "-"], input=_HARNESS % {"helper": helper, "rows": rows},
        capture_output=True, text=True, encoding="utf-8", timeout=60, **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_zero_change_partial_with_passing_tests_releases_its_dependent():
    out = _go(_NOOP_PASS)
    assert "Y" in out["calls"] and "Y" not in out["heldBy"]


def test_zero_change_partial_with_passing_tests_halts_no_dependents():
    out = _go(_NOOP_PASS)
    assert "X" not in out["heldBy"].values()
    assert "held by X" not in out["reason"] and "X: already in tree" not in out["reason"]


def test_zero_change_partial_with_failing_tests_still_holds_its_dependent():
    out = _go("PARTIAL: already in tree, changed 0 files. 2 failed, 1 passed.")
    assert "Y" not in out["calls"] and out["heldBy"]["Y"] == "X"


def test_zero_change_partial_naming_no_tests_still_holds_its_dependent():
    out = _go("PARTIAL: already in tree, changed 0 files.")
    assert "Y" not in out["calls"] and out["heldBy"]["Y"] == "X"


def test_partial_with_changed_files_and_passing_tests_still_holds_its_dependent():
    out = _go("PARTIAL: changed 2 files, tests passed, half done.")
    assert "Y" not in out["calls"] and out["heldBy"]["Y"] == "X"


def test_a_blocked_zero_change_reply_still_holds_its_dependent():
    out = _go("BLOCKED: already in tree, changed 0 files, tests passed.")
    assert "Y" not in out["calls"] and out["heldBy"]["Y"] == "X"


def test_partial_with_changed_files_then_a_zero_count_and_passing_tests_still_holds_its_dependent():
    out = _go("PARTIAL: changed 2 files, 0 conflicts, tests passed, half done.")
    assert "Y" not in out["calls"] and out["heldBy"]["Y"] == "X"
