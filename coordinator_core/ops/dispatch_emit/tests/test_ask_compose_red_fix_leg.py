"""The commit stage answers a red refusal with a Sonnet fix leg and an in-place retry, then continues to commit;
a refused `ledger-unmet` a refire reproduces closes in-run instead of handing the EM a hand-commit."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.self_correction import HALT_FIX_LABEL
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "inv-t1-p1-land.workflow"

_HARNESS = """
let _halted = null, _runId = 'r', _closeable = true, _RUN_TOKEN = 't';
let _manifest = { review_declared_paths: ['a.py'], rows: [] };
let _nextAction = { kind: 'terminal_commit', params: { script_path: 'x' } };
let _consumedReturns = {}, _incompleteChunks = [], _blockedChunks = [], _planRel = 'p.md', _sizingRel = 's.yaml';
let _testResult = null, _docs = null, _ledger = null, _reopenPass = null, _reopenVerify = null;
const _replies = %(replies)s;
const _labels = [];
const _prompts = [];
const _samples = %(samples)s;
const _ops = [];
const engineOp = async (op) => { _ops.push(op); return _samples.length > 1 ? _samples.shift() : _samples[0]; };
const _terminalCommitParamsLine = (p) => JSON.stringify(p);
const _commitLedgerDetail = (c) => (c && c.refused === 'ledger-unmet') ? 'R1 \\"req\\": acceptance exit 1' : '';
const _haltOnUsageLimit = (e) => { throw e; };
const _recoverStructuredReply = async () => null;
const _cap = (s) => s;
const phase = () => {};
const _agentHead = () => '';
const agent = async (prompt, opts) => {
  _labels.push(opts.label); _prompts.push(String(prompt));
  const q = _replies[opts.label] || [];
  return q.length > 1 ? q.shift() : q[0];
};
let _commit = null;
(async () => {
%(body)s
  console.log(JSON.stringify({ labels: _labels, commit: _commit, halted: _halted, prompts: _prompts, ops: _ops }));
})().catch((e) => { console.log(JSON.stringify({ error: String((e && e.stack) || e) })); });
"""


def _stage_lines() -> list[str]:
    lines: list[str] = []
    ask_compose._append_docs_and_commit(
        lines, head="h", anchor="a", repo_root="/r", run_id=RUN, manifest_rel="m.json"
    )
    return lines


def _drive(replies: dict, samples: list | None = None) -> dict:
    body = "\n".join(_stage_lines())
    program = _HARNESS % {
        "replies": json.dumps(replies), "body": body, "samples": json.dumps(samples or [{"written": {}}]),
    }
    out = subprocess.run(
        ["node", "-"], input=program, capture_output=True, text=True, check=True, timeout=60, **no_console_creationflags()
    ).stdout
    got = json.loads(out.strip().splitlines()[-1])
    assert "error" not in got, got["error"]
    return got


_RED = {
    "committed": False, "refused": "targeted-tests-failed", "error": "landing refused targeted-tests-failed",
    "remedy_step": {"kind": "targeted-tests-failed", "nodes": ["t/test_a.py::test_x"], "attempt": 2,
                    "max_attempts": 2, "exhausted": True},
}
_LANDED = {"committed": True, "sha": "a" * 40, "refused": None, "close": {"run_id": RUN}}
_node = pytest.mark.skipif(shutil.which("node") is None, reason="node absent")


def test_the_commit_stage_composes_a_halt_fix_leg_before_the_halt_branch() -> None:
    text = "\n".join(_stage_lines())

    assert f"label: {json.dumps(HALT_FIX_LABEL)}" in text or f"label: '{HALT_FIX_LABEL}'" in text
    assert "_redRefusal()" in text
    assert text.index(HALT_FIX_LABEL) < text.index("_ownCloseKey && _commit")


@_node
def test_an_exhausted_targeted_red_gets_a_fix_leg_then_a_retry_that_commits() -> None:
    got = _drive({"commit": [_RED, _LANDED], "halt-fix": [{"status": "DONE", "paths": ["a.py"]}]})

    assert got["labels"].count(HALT_FIX_LABEL) == 1
    assert got["labels"].index(HALT_FIX_LABEL) < len(got["labels"]) - 1 and got["labels"][-1] == "commit"
    assert got["commit"]["committed"] is True and got["halted"] is None
    fix_prompt = got["prompts"][got["labels"].index(HALT_FIX_LABEL)]
    assert "t/test_a.py::test_x" in fix_prompt and "a.py" in fix_prompt


@_node
def test_a_red_that_stays_red_identically_is_held_after_one_fix_leg_and_never_loops_on() -> None:
    got = _drive({"commit": [_RED], HALT_FIX_LABEL: [{"status": "DONE", "paths": []}]})

    assert got["labels"].count(HALT_FIX_LABEL) == 1
    assert got["commit"]["refused"] == "targeted-tests-failed"


@_node
def test_a_red_with_retests_left_runs_no_fix_leg() -> None:
    open_step = {**_RED, "remedy_step": {**_RED["remedy_step"], "exhausted": False, "attempt": 1}}
    got = _drive({"commit": [open_step, _LANDED], "retest-invariant": [{"status": "pass"}]})

    assert HALT_FIX_LABEL not in got["labels"] and "retest-invariant" in got["labels"]
    assert got["commit"]["committed"] is True


@_node
def test_an_acceptance_red_ledger_unmet_gets_a_fix_leg_and_commits_on_retry() -> None:
    unmet = {"committed": False, "refused": "ledger-unmet", "error": "R1: acceptance exit 1: pytest x"}
    got = _drive({"commit": [unmet, _LANDED], "halt-fix": [{"status": "DONE", "paths": ["a.py"]}]})

    assert got["labels"].count(HALT_FIX_LABEL) == 1 and got["commit"]["committed"] is True
    assert "acceptance exit 1" in got["prompts"][got["labels"].index(HALT_FIX_LABEL)]


@_node
def test_a_ledger_unmet_that_is_not_an_acceptance_red_gets_no_fix_leg() -> None:
    unmet = {"committed": False, "refused": "ledger-unmet", "error": "R1: row not met"}
    got = _drive({"commit": [unmet]})

    assert HALT_FIX_LABEL not in got["labels"] and got["commit"]["refused"] == "ledger-unmet"


@_node
def test_a_futile_ledger_unmet_closes_in_run_when_the_landed_record_is_accepted() -> None:
    futile = {"committed": False, "refused": "ledger-unmet", "refire_futile": True, "error": "x"}
    got = _drive({"commit": [futile], "already-delivered-close": [{"ok": True, "sha": "b" * 40, "close": None}]})

    assert got["commit"]["committed"] is True and got["commit"]["sha"] == "b" * 40
    assert HALT_FIX_LABEL not in got["labels"]


@_node
def test_a_futile_ledger_unmet_the_close_refuses_stays_refused_with_no_hand_commit() -> None:
    futile = {"committed": False, "refused": "ledger-unmet", "refire_futile": True, "error": "x"}
    got = _drive({"commit": [futile], "already-delivered-close": [{"ok": False, "error": "dirty"}]})

    assert got["commit"]["refused"] == "ledger-unmet"
    assert "by hand" not in "\n".join(_stage_lines())


@_node
def test_a_foreign_red_fix_that_writes_outside_the_declared_writes_halts_naming_the_path() -> None:
    foreign = {**_RED, "remedy_step": {**_RED["remedy_step"], "nodes": ["other/test_peer.py::test_half_landed"]}}
    got = _drive({"commit": [foreign, _LANDED], HALT_FIX_LABEL: [{"status": "DONE", "paths": ["other/test_peer.py"]}]})

    assert got["labels"].count(HALT_FIX_LABEL) == 1 and got["labels"][-1] == HALT_FIX_LABEL
    assert got["commit"]["committed"] is False
    assert got["halted"]["halted"] == "fix-leg-out-of-scope"
    assert got["halted"]["reason"] == "fix-leg-out-of-scope: other/test_peer.py"
    assert "other/test_peer.py::test_half_landed" in got["prompts"][got["labels"].index(HALT_FIX_LABEL)]


@_node
def test_a_foreign_red_fix_that_stays_inside_the_declared_writes_still_commits() -> None:
    foreign = {**_RED, "remedy_step": {**_RED["remedy_step"], "nodes": ["other/test_peer.py::test_half_landed"]}}
    got = _drive({"commit": [foreign, _LANDED], HALT_FIX_LABEL: [{"status": "DONE", "paths": ["a.py"]}]})

    assert got["labels"].count(HALT_FIX_LABEL) == 1 and got["labels"][-1] == "commit"
    assert got["commit"]["committed"] is True and got["halted"] is None
    assert got["ops"].count("review.reverify.sample") == 2


@_node
def test_a_foreign_red_a_peer_is_still_editing_is_held_after_one_fix_leg_with_no_loop() -> None:
    peer = {"status": "BLOCKED", "paths": [], "reason": "peer-editing: other/test_peer.py", "needs_paths": []}
    got = _drive({"commit": [_RED], HALT_FIX_LABEL: [peer]})

    assert got["labels"].count(HALT_FIX_LABEL) == 1
    assert got["commit"]["refused"] == "targeted-tests-failed" and got["commit"]["committed"] is False
