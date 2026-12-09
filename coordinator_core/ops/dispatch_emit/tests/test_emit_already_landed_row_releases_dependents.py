"""A row replying DONE with its work already at HEAD and a passing acceptance verdict counts complete and releases its dependents."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import emit
from coordinator_core.ops.dispatch_emit.tests.test_family_row_dependents_start import _HARNESS
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_AT_HEAD = "DONE (work already at HEAD, nothing changed this dispatch)"


def _go(c1_reply):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = _HARNESS % {
        "helper": emit._run_row_helper_js(),
        "replies": json.dumps({"C1": c1_reply, "C2": "DONE: C2 landed"}),
    }
    proc = subprocess.run(
        [node, "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=60,
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.parametrize(
    "reply",
    [
        _AT_HEAD + "\ntest_verdict: pass",
        _AT_HEAD + "\nScoped tests pass: 12 passed.",
        "DONE: work already at HEAD, nothing changed this dispatch; scoped tests pass",
    ],
    ids=["verdict-pass", "tests-passed-prose", "colon-form"],
)
def test_an_already_landed_row_with_green_acceptance_releases_its_dependents(reply):
    out = _go(reply)

    assert "C1" not in out["incomplete"]
    assert out["dispatched"] == ["C2"]
    assert out["halted"] is None and out["notStarted"] == []


@pytest.mark.parametrize(
    "reply",
    [
        _AT_HEAD + "\ntest_verdict: fail",
        _AT_HEAD + "\n15 failed, 12 passed",
        _AT_HEAD + "\n0 passed",
        _AT_HEAD + "\nthe scoped tests didn't pass",
        _AT_HEAD + "\nthe scoped tests cannot pass",
        _AT_HEAD + "\nthe scoped tests do not pass",
    ],
    ids=["verdict-fail", "failed-count", "zero-passed", "didnt-pass", "cannot-pass", "not-pass"],
)
def test_an_already_landed_row_with_red_acceptance_still_holds_its_dependents(reply):
    out = _go(reply)

    assert "C1" in out["incomplete"], out
    assert out["dispatched"] == []
    assert out["notStarted"] == ["C2"]
