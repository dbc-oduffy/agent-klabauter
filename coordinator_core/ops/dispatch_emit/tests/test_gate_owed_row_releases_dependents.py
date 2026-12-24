"""A PARTIAL reply carrying a structured `gate-blocker:` line releases its dependents."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import emit, gate_owed
from coordinator_core.win_portability import no_console_creationflags

_HARNESS = r"""
(async () => {
  const _incompleteChunks = [], _blockedChunks = [], _unansweredBriefs = [], _stoppedBy = [],
    _notStarted = [], _verifications = [], _landed = {};
  const _gateOwed = {}, _chunkReason = {};
  let _halted = null;
  const _rowPlan = {};
  const _haltedPlans = new Set(), _haltedPlanReasons = new Map();
  const _ROW_VERIFY_SCHEMA = {};
  const agent = () => { throw new Error('no agent'); };
%(helper)s
  const calls = [];
  const run = (id, reply) => async () => { calls.push(id); return reply ?? ('DONE: ' + id); };
  const _rows = {};
  %(rows)s
  const results = {};
  for (const id of Object.keys(_rows)) results[id] = await _rows[id];
  console.log(JSON.stringify({ calls, owed: _gateOwed, incomplete: _incompleteChunks,
    reason: _heldDependentsReason(), heldBy: _heldBy }));
})();
"""

_CHAIN = (
    "_rows.A = _runRow('A', [], null, run('A', %s));"
    "_rows.B = _runRow('B', [_rows.A], null, run('B'));"
    "_rows.C = _runRow('C', [_rows.B], null, run('C'));"
)


def _go(reply, owners=None):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    helper = emit._run_row_helper_js(owner_rows=owners)
    proc = subprocess.run(
        [node, "-"], input=_HARNESS % {"helper": helper, "rows": _CHAIN % json.dumps(reply)},
        capture_output=True, text=True, encoding="utf-8", timeout=60,
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.parametrize("kind", ["guard-denied", "outside-footprint"])
def test_partial_with_gate_line_releases_transitive_dependents(kind):
    line = f"gate-blocker: {kind}: pnpm typecheck (guard-heavy-command-admission)"
    out = _go(f"PARTIAL: report.md\n{line}")
    assert out["calls"] == ["A", "B", "C"]
    assert out["owed"] == {"A": line}
    assert out["incomplete"] == [] and out["reason"] is None


def test_blocked_with_gate_line_is_still_held():
    out = _go("BLOCKED: report.md\ngate-blocker: guard-denied: pnpm typecheck")
    assert out["calls"] == ["A"]
    assert out["owed"] == {} and out["incomplete"] == ["A"]
    assert out["heldBy"] == {"B": "A", "C": "B"}


def test_gate_words_in_prose_do_not_release():
    out = _go("PARTIAL: report.md because the gate-blocker: guard-denied happened")
    assert out["calls"] == ["A"]
    assert out["owed"] == {} and out["incomplete"] == ["A"]
    assert out["reason"] == (
        "dependents unstarted: B, C (held by A, B); "
        "A: report.md because the gate-blocker: guard-denied happened"
    )


class _Row:
    def __init__(self, id, writes=(), body=""):
        self.id, self.writes, self.body = id, list(writes), body


def _owners(a_body="", b_body="", c_body=""):
    rows = [_Row("A", body=a_body), _Row("B", body=b_body), _Row("C", ["tests/test_late.py"], c_body)]
    return gate_owed.owner_seed(rows, {})


_NODE = "test_late.py::test_bare_weight_is_pinned"


def test_marker_naming_a_node_owned_by_a_later_row_books_it_owed_to_that_row():
    out = _go(f"PARTIAL: report.md\ngate-blocker: outside-footprint: {_NODE}", _owners(c_body=f"pin {_NODE}"))
    assert out["calls"] == ["A", "B", "C"]
    assert out["owed"] == {"A": f"gate-blocker: outside-footprint: owed to later row C: {_NODE}"}
    assert out["incomplete"] == [] and out["reason"] is None


def test_prose_red_naming_a_node_owned_by_a_later_row_releases_dependents():
    out = _go(f"PARTIAL: report.md\nAC met; {_NODE} fails and is C's to close.", _owners(c_body=_NODE))
    assert out["calls"] == ["A", "B", "C"]
    assert list(out["owed"]) == ["A"] and "owed to later row C" in out["owed"]["A"]
    assert out["incomplete"] == []


@pytest.mark.parametrize(
    "owners",
    [
        _owners(),
        _owners(a_body=_NODE, c_body=_NODE),
        _owners(a_body=_NODE),
    ],
    ids=["no-owner", "own-row-also-names-it", "own-row-only"],
)
def test_prose_red_not_owned_only_by_a_later_row_still_holds(owners):
    out = _go(f"PARTIAL: report.md\nAC met; {_NODE} fails.", owners)
    assert out["calls"] == ["A"]
    assert out["owed"] == {} and out["incomplete"] == ["A"]
    assert out["heldBy"] == {"B": "A", "C": "B"}


def test_marker_naming_an_unowned_node_keeps_the_plain_outside_footprint_line():
    line = f"gate-blocker: outside-footprint: {_NODE}"
    out = _go(f"PARTIAL: report.md\n{line}", _owners())
    assert out["calls"] == ["A", "B", "C"]
    assert out["owed"] == {"A": line}


def test_later_row_naming_only_a_longer_identifier_does_not_own_the_node():
    out = _go(f"PARTIAL: report.md\nAC met; {_NODE} fails.", _owners(c_body=f"pin {_NODE}_extra"))
    assert out["calls"] == ["A"]
    assert out["owed"] == {} and out["incomplete"] == ["A"]


def test_the_owner_table_carries_test_names_not_the_row_text():
    prose = "Read the module. " * 400
    seed = _owners(c_body=f"{prose}pin {_NODE}, my_test_other and Test_Upper_1")
    assert seed["C"]["t"] == "test_late test_bare_weight_is_pinned test_upper_1"
    assert seed["A"]["t"] == ""
