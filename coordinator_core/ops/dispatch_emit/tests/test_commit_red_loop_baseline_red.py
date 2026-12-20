"""The composed commit stage records a refused node that was already red at the run base and never sends it to the fix leg;
a node the verdict lists as `caused`, a node outside the base reds, and a refusal that names no node still get the leg."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.baseline_reds import MANIFEST_NAME
from coordinator_core.ops.dispatch_emit.self_correction import HALT_FIX_LABEL
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence, pytest.mark.skipif(shutil.which("node") is None, reason="node absent")]

RUN = "inv-t1-p1-land.workflow"
BASE = "t/test_base.py::test_old"
OWN = "t/test_own.py::test_new"

_HARNESS = """
let _halted = null, _runId = 'r', _closeable = true, _RUN_TOKEN = 't';
let _manifest = { review_declared_paths: ['a.py'], rows: [] };
let _nextAction = { kind: 'terminal_commit', params: { script_path: 'x' } };
let _consumedReturns = {}, _incompleteChunks = [], _blockedChunks = [], _planRel = 'p.md', _sizingRel = 's.yaml';
let _testResult = %(test_result)s, _docs = null, _ledger = null, _reopenPass = null, _reopenVerify = null;
const _replies = %(replies)s;
const _labels = [];
const _prompts = [];
const _terminalCommitParamsLine = (p) => 'PARAMS=' + JSON.stringify(p);
const _commitLedgerDetail = () => '';
const _haltOnUsageLimit = (e) => { throw e; };
const _recoverStructuredReply = async () => null;
const _cap = (s) => s;
const phase = () => {};
const _agentHead = () => '';
const engineOp = async () => ({ written: {} });
const agent = async (prompt, opts) => {
  _labels.push(opts.label); _prompts.push(String(prompt));
  const q = _replies[opts.label] || [];
  return q.length > 1 ? q.shift() : q[0];
};
let _commit = null;
(async () => {
%(body)s
  console.log(JSON.stringify({ labels: _labels, commit: _commit, halted: _halted, prompts: _prompts }));
})().catch((e) => { console.log(JSON.stringify({ error: String((e && e.stack) || e) })); });
"""


def _drive(tmp_path: Path, replies: dict, *, manifest_ids: list[str], test_result: dict | None = None) -> dict:
    (tmp_path / MANIFEST_NAME).write_text(json.dumps({"test_ids": manifest_ids, "errors": []}), encoding="utf-8")
    lines: list[str] = []
    ask_compose._append_docs_and_commit(
        lines, head="h", anchor="a", repo_root=str(tmp_path), run_id=RUN, manifest_rel="m.json"
    )
    program = _HARNESS % {
        "replies": json.dumps(replies), "body": "\n".join(lines), "test_result": json.dumps(test_result),
    }
    out = subprocess.run(
        ["node", "-"], input=program, capture_output=True, text=True, check=True, timeout=60, **no_console_creationflags()
    ).stdout
    got = json.loads(out.strip().splitlines()[-1])
    assert "error" not in got, got["error"]
    return got


def _red(*nodes: str) -> dict:
    return {
        "committed": False, "refused": "targeted-tests-failed", "error": "landing refused targeted-tests-failed",
        "remedy_step": {"kind": "targeted-tests-failed", "nodes": list(nodes), "attempt": 2, "max_attempts": 2,
                        "exhausted": True},
    }


_LANDED = {"committed": True, "sha": "a" * 40, "refused": None, "close": {"run_id": RUN}}
_FIX = {"status": "DONE", "paths": ["a.py"]}


def _commit_params(got: dict, nth: int) -> dict:
    prompts = [p for label, p in zip(got["labels"], got["prompts"]) if label == "commit"]
    line = next(x for x in prompts[nth].splitlines() if x.startswith("PARAMS="))
    return json.loads(line.removeprefix("PARAMS="))


def test_a_refusal_naming_only_baseline_red_nodes_runs_no_fix_leg_records_them_and_retries(tmp_path: Path) -> None:
    got = _drive(tmp_path, {"commit": [_red(BASE), _LANDED], HALT_FIX_LABEL: [_FIX]}, manifest_ids=[BASE])

    assert HALT_FIX_LABEL not in got["labels"]
    assert got["labels"].count("commit") == 2 and got["commit"]["committed"] is True and got["halted"] is None
    assert _commit_params(got, 1)["targeted_tests"] == {"baseline_red": [BASE]}


def test_the_recorded_nodes_ride_the_verdict_when_the_test_leg_measured_one(tmp_path: Path) -> None:
    verdict = {"status": "fail", "tests_run": 3, "tests_failed": 1, "baseline": {"pre_existing": [BASE], "caused": []}}
    got = _drive(tmp_path, {"commit": [_red(BASE), _LANDED]}, manifest_ids=[], test_result=verdict)

    assert HALT_FIX_LABEL not in got["labels"] and got["commit"]["committed"] is True
    carried = _commit_params(got, 1)["targeted_tests"]
    assert carried["status"] == "fail" and carried["baseline_red"] == [BASE]


def test_a_mixed_refusal_sends_only_the_remaining_nodes_to_the_fix_leg(tmp_path: Path) -> None:
    got = _drive(tmp_path, {"commit": [_red(BASE, OWN), _LANDED], HALT_FIX_LABEL: [_FIX]}, manifest_ids=[BASE])

    assert got["labels"].count(HALT_FIX_LABEL) == 1
    prompt = got["prompts"][got["labels"].index(HALT_FIX_LABEL)]
    assert OWN in prompt and BASE not in prompt
    assert _commit_params(got, 1)["targeted_tests"] == {"baseline_red": [BASE]}


def test_a_refusal_naming_no_node_still_gets_its_fix_leg(tmp_path: Path) -> None:
    unmet = {"committed": False, "refused": "ledger-unmet", "error": "R1: acceptance exit 1: pytest x"}
    got = _drive(tmp_path, {"commit": [unmet, _LANDED], HALT_FIX_LABEL: [_FIX]}, manifest_ids=[BASE])

    assert got["labels"].count(HALT_FIX_LABEL) == 1 and got["commit"]["committed"] is True


def test_a_node_the_verdict_lists_as_caused_is_never_baseline_red_even_when_the_manifest_lists_it(tmp_path: Path) -> None:
    verdict = {"status": "fail", "tests_run": 3, "tests_failed": 1, "baseline": {"pre_existing": [], "caused": [BASE]}}
    got = _drive(tmp_path, {"commit": [_red(BASE), _LANDED], HALT_FIX_LABEL: [_FIX]}, manifest_ids=[BASE], test_result=verdict)

    assert got["labels"].count(HALT_FIX_LABEL) == 1
    assert BASE in got["prompts"][got["labels"].index(HALT_FIX_LABEL)]
    assert _commit_params(got, 1)["targeted_tests"]["baseline_red"] == []


def test_a_baseline_red_the_landing_refuses_again_ends_the_loop_with_one_retry_and_no_fix_leg(tmp_path: Path) -> None:
    got = _drive(tmp_path, {"commit": [_red(BASE)], HALT_FIX_LABEL: [_FIX]}, manifest_ids=[BASE])

    assert HALT_FIX_LABEL not in got["labels"]
    assert got["labels"].count("commit") == 2 and got["commit"]["committed"] is False


def test_a_node_absent_from_every_base_record_gets_the_fix_leg(tmp_path: Path) -> None:
    got = _drive(tmp_path, {"commit": [_red(OWN), _LANDED], HALT_FIX_LABEL: [_FIX]}, manifest_ids=[BASE])

    assert got["labels"].count(HALT_FIX_LABEL) == 1 and got["commit"]["committed"] is True
