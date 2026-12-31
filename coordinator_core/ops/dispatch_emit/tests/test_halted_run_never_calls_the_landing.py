"""Incident replay: a halt raised by the commit stage's final late read, or by one of its wait legs, stops the landing.

A row revised in after verify is executed, then its row-only verify hits the usage limit. The old verdict (R1 and the
exit criterion met) must not go to the landing; the halt record commits instead, and the resumed script, whose verify
answers this time, lands R1 and R2 together."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.tests.test_late_revise_row_judged_e2e import _between, _compose
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process, pytest.mark.cadence, pytest.mark.usefixtures("readable_compose"),
    pytest.mark.skipif(shutil.which("node") is None, reason="node absent"),
]

RUN = "inv-t1-p1-land.workflow"


@pytest.fixture(autouse=True)
def _literal_script(monkeypatch):
    from coordinator_core.ops.dispatch_emit.tests._node_support import literal_script_text

    literal_script_text(monkeypatch)


LIMIT = "You've hit your usage limit"
LANDED = {"committed": True, "sha": "a" * 40, "refused": None, "close": {"run_id": RUN}}

_HARNESS = """
const _case = %(case)s;
let _halted = null, _runId = 'r', _closeable = true, _RUN_TOKEN = 't', _commit = null, _haltCommit = null;
let _manifest = { review_declared_paths: ['a.py'], rows: [{ id: 'C1', register_rows: ['R1'] }] };
let _nextAction = { kind: 'terminal_commit', params: { script_path: 'x' } };
let _consumedReturns = {}, _incompleteChunks = [], _blockedChunks = [], _planRel = 'p.md', _sizingRel = 's.yaml';
let _testResult = null, _docs = null, _vOnly = null, _vMissing = '', _verifyLateIds = [], _reviseAndRefire = null;
let _reopenVerify = null, _reopenPass = null;
let _verify = { all_of_pm_ask: true, conflicts: [], items: [{ id: 'R1', status: 'met' }, { id: 'criterion', status: 'met' }] };
let _ledger = { all_of_pm_ask: true, conflicts: [], items: _verify.items };
const _verifications = [], _labels = [], _landings = [], _records = [], _late = _case.late.slice();
const _agentHead = () => '', _cap = (s) => s, phase = () => {}, log = () => {};
const _terminalCommitParamsLine = () => '', _commitLedgerDetail = () => '', _refireCmd = () => '';
%(helper)s
const _lateReadAfter = async () => {
  if (_case.read_limit) { _haltOnUsageLimit(new Error(_case.read_limit)); return { ids: [], rework: [] }; }
  return { ids: _late, rework: [] };
};
const _followUpLeg = async (ids) => { _manifest.rows.push({ id: 'C2', register_rows: ids }); return true; };
const _vEmptyRetry = async () => {};
const _carryOwed = (_previous, fresh) => fresh;  // no row of these cases is owed by another run
const _runVerify = async () => {
  if (_case.verify_limit) { _haltOnUsageLimit(new Error(_case.verify_limit)); return null; }
  return { items: _vOnly.map((id) => ({ id, status: 'met' })) };
};
const engineOp = async () => ({ written: {} });
const agent = async (prompt, opts) => {
  _labels.push(opts.label);
  if (opts.label === 'commit') {
    _landings.push(_ledger.items.map((i) => i.id));
    return _case.commit.length > 1 ? _case.commit.shift() : _case.commit[0];
  }
  if (_case.wait_limit) throw new Error(_case.wait_limit);
  return null;
};
const _commitHaltRecord = async () => { _records.push(_halted.halted); return { committed: true }; };
const _recordHaltNoToken = async () => ({ committed: true });
(async () => {
%(body)s
  console.log(JSON.stringify({ halted: _halted, commit: _commit, landings: _landings, records: _records, labels: _labels,
    rows: _manifest.rows.map((r) => r.id) }));
})().catch((e) => { console.log(JSON.stringify({ error: String((e && e.stack) || e) })); });
"""


def _reopen_defs() -> str:
    """The composed `_reopenVerify` and `_reopenPass`, without the post-verify call that follows them."""
    text = ask_compose._reopen_verify_js()
    return text[: text.index("    if (!_halted && _verify) { try { await _reopenPass(false)")]


def _drive(tmp_path, *, late=(), read_limit=None, verify_limit=None, wait_limit=None, commit=(LANDED,)) -> dict:
    carry = _between(_compose(), "function _carryOwed(previous, fresh) {", r"\n  \}")
    lines = [carry, _reopen_defs()]
    ask_compose._append_docs_and_commit(
        lines, head="h", anchor="a", repo_root=str(tmp_path), run_id=RUN, manifest_rel="m.json"
    )
    ask_compose._append_halt_record_commit(lines)
    case = {
        "late": list(late), "read_limit": read_limit, "verify_limit": verify_limit, "wait_limit": wait_limit,
        "commit": list(commit),
    }
    program = _HARNESS % {
        "case": json.dumps(case), "helper": ask_compose._usage_limit_helper_js(), "body": "\n".join(lines),
    }
    out = subprocess.run(
        ["node", "-"], input=program, capture_output=True, text=True, check=True, timeout=60, **no_console_creationflags()
    ).stdout
    got = json.loads(out.strip().splitlines()[-1])
    assert "error" not in got, got["error"]
    return got


def _assert_halted_and_recorded(got: dict) -> None:
    assert got["halted"]["halted"] == ask_compose.HALT_USAGE_LIMIT
    assert got["halted"]["detail"] == LIMIT
    assert got["records"] == [ask_compose.HALT_USAGE_LIMIT]


def test_a_late_row_whose_verify_hits_the_limit_is_not_landed_on_the_old_verdict(tmp_path) -> None:
    got = _drive(tmp_path, late=["R2"], verify_limit=LIMIT)

    assert got["rows"] == ["C1", "C2"]
    assert got["landings"] == [] and got["commit"] is None
    _assert_halted_and_recorded(got)


def test_a_final_late_read_that_hits_the_limit_lands_nothing_and_records_the_halt(tmp_path) -> None:
    got = _drive(tmp_path, read_limit=LIMIT)

    assert got["landings"] == []
    _assert_halted_and_recorded(got)


def test_the_resumed_script_judges_the_late_row_and_lands_all_of_the_work(tmp_path) -> None:
    got = _drive(tmp_path, late=["R2"])

    assert got["landings"] == [["R1", "criterion", "R2"]]
    assert got["halted"] is None and got["records"] == [] and got["commit"]["committed"] is True


@pytest.mark.parametrize(
    "refusal",
    [
        {"committed": False, "awaiting": True},
        {"committed": False, "refused": "ledger-unmet", "stale_rerun_pending": True},
        {"committed": False, "refused": "targeted-tests-failed", "remedy_step": {"kind": "x", "attempt": 1, "nodes": []}},
    ],
    ids=["retest-await", "stale-rerun-wait", "invariant-retest"],
)
def test_a_wait_leg_that_hits_the_limit_is_not_followed_by_another_landing_call(tmp_path, refusal) -> None:
    got = _drive(tmp_path, wait_limit=LIMIT, commit=[refusal, LANDED])

    assert len(got["landings"]) == 1
    _assert_halted_and_recorded(got)
