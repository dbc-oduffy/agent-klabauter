"""The shared red-fix leg samples the run's undeclared hook-recorded writes before and after, and halts naming the first
path when the leg wrote outside the declared writes; a request for a path alone, an earlier leg's write and a leg
inside the declared writes do not."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.self_correction import (
    HALT_FIX_LABEL,
    HALT_FIX_LEG_OUT_OF_SCOPE,
    HALT_FIX_LEG_SCOPE_UNMEASURED,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence, pytest.mark.skipif(shutil.which("node") is None, reason="node absent")]

RUN = "inv-t1-p1-land.workflow"
NODE = "t/test_a.py::test_x"

_HARNESS = """
let _halted = null, _runId = 'r', _closeable = true, _RUN_TOKEN = 't';
let _manifest = { review_declared_paths: ['a.py', 'pkg/'], rows: [] };
let _nextAction = { kind: 'terminal_commit', params: { script_path: 'x' } };
let _consumedReturns = {}, _incompleteChunks = [], _blockedChunks = [], _planRel = 'p.md', _sizingRel = 's.yaml';
let _testResult = null, _docs = null, _ledger = null, _reopenPass = null, _reopenVerify = null;
const _legReplies = %(leg)s;
const _samples = %(samples)s;
const _ops = [];
const _terminalCommitParamsLine = (p) => JSON.stringify(p);
const _commitLedgerDetail = () => '';
const _haltOnUsageLimit = (e) => { throw e; };
const _recoverStructuredReply = async () => null;
const _cap = (s) => s;
const phase = () => {};
const _agentHead = () => '';
const log = (m) => _ops.push('log:' + m);
%(extra)s
const engineOp = async (op) => {
  _ops.push('sample');
  const r = _samples.length > 1 ? _samples.shift() : _samples[0];
  if (r && r.throw) throw new Error(r.throw);
  return r;
};
const _refusal = %(refusal)s;
const agent = async (prompt, opts) => {
  if (opts.label === 'commit') return _refusal;
  _ops.push('leg');
  const r = _legReplies[0];
  if (r.throw) throw new Error(r.throw);
  return r;
};
let _commit = null;
(async () => {
%(body)s
  console.log(JSON.stringify({ commit: _commit, halted: _halted, ops: _ops }));
})().catch((e) => { console.log(JSON.stringify({ error: String((e && e.message) || e), ops: _ops })); });
"""

_RED = {
    "committed": False, "refused": "targeted-tests-failed", "error": "landing refused targeted-tests-failed",
    "remedy_step": {"kind": "targeted-tests-failed", "nodes": [NODE], "attempt": 2, "max_attempts": 2, "exhausted": True},
}
_SAME = {"written": {}}


def _drive(leg: dict, samples: list, *, extra: str = "") -> dict:
    lines: list[str] = []
    ask_compose._append_docs_and_commit(
        lines, head="h", anchor="a", repo_root="/r", run_id=RUN, manifest_rel="m.json"
    )
    program = _HARNESS % {
        "leg": json.dumps([leg]), "samples": json.dumps(samples), "extra": extra, "refusal": json.dumps(_RED),
        "body": "\n".join(lines),
    }
    out = subprocess.run(
        ["node", "-"], input=program, capture_output=True, text=True, check=True, timeout=60, **no_console_creationflags()
    ).stdout
    return json.loads(out.strip().splitlines()[-1])  # the harness prints its result object last


def _scope_halt(got: dict):
    halted = got.get("halted") or {}
    return halted if halted.get("halted") in (HALT_FIX_LEG_OUT_OF_SCOPE, HALT_FIX_LEG_SCOPE_UNMEASURED) else None


def _done(*paths: str) -> dict:
    return {"status": "DONE", "paths": list(paths), "reason": "", "needs_paths": []}


def test_a_leg_that_lists_an_undeclared_path_halts_naming_it() -> None:
    got = _drive(_done("a.py", "other/test_peer.py"), [_SAME])

    assert got["halted"]["halted"] == HALT_FIX_LEG_OUT_OF_SCOPE
    assert got["halted"]["reason"] == f"{HALT_FIX_LEG_OUT_OF_SCOPE}: other/test_peer.py"
    assert got["halted"]["offending_paths"] == ["other/test_peer.py"]


def test_a_leg_that_writes_an_undeclared_path_it_never_lists_halts_naming_it() -> None:
    got = _drive(_done("a.py"), [_SAME, {"written": {"z/late.py": "b1", "other/x.py": "b2"}}])

    assert got["halted"]["reason"] == f"{HALT_FIX_LEG_OUT_OF_SCOPE}: other/x.py"
    assert got["halted"]["offending_paths"] == ["other/x.py", "z/late.py"]


def test_a_print_the_leg_dropped_by_editing_over_a_peers_bytes_counts_as_its_write() -> None:
    got = _drive(_done("a.py"), [{"written": {"other/x.py": "b1"}}, _SAME])

    assert got["halted"]["reason"] == f"{HALT_FIX_LEG_OUT_OF_SCOPE}: other/x.py"


def test_an_undeclared_path_an_earlier_leg_wrote_is_never_blamed_on_this_one() -> None:
    got = _drive(_done("a.py"), [{"written": {"other/x.py": "b1"}}])

    assert _scope_halt(got) is None


def test_a_leg_that_only_requests_a_path_is_logged_and_never_halts() -> None:
    leg = {"status": "SCOPE", "paths": [], "reason": "", "needs_paths": ["other/test_peer.py"]}
    got = _drive(leg, [_SAME])

    assert _scope_halt(got) is None
    assert any(o.startswith("log:fix leg asked for paths") and "other/test_peer.py" in o for o in got["ops"])


def test_a_leg_inside_the_declared_writes_and_a_declared_directory_does_not_halt() -> None:
    got = _drive(_done("a.py", "pkg/deep/mod.py", "./pkg/x.py"), [_SAME, {"written": {}}])

    assert _scope_halt(got) is None and got["ops"].count("sample") == 2


def test_the_run_record_dir_and_the_halt_fix_scratch_are_never_offences() -> None:
    written = {".coordinator-local/x.json": "b", "scratch/halt-fix/n.md": "b", f"state/warp/{RUN}/r.json": "b"}
    got = _drive(_done("a.py"), [_SAME, {"written": written}])

    assert _scope_halt(got) is None


def test_a_sample_that_fails_after_one_retry_halts_unmeasured() -> None:
    got = _drive(_done("a.py"), [{"error": "write_prints.json is unreadable", "refused": "reverify-sample"}])

    assert got["halted"]["halted"] == HALT_FIX_LEG_SCOPE_UNMEASURED
    assert got["halted"]["reason"].startswith(f"{HALT_FIX_LEG_SCOPE_UNMEASURED}: ")
    assert got["ops"].count("sample") == 4 and got["ops"].count("leg") == 1


def test_a_sample_that_recovers_on_its_retry_measures_normally() -> None:
    got = _drive(_done("a.py"), [{"throw": "relay hiccup"}, _SAME])

    assert _scope_halt(got) is None


def test_a_leg_that_throws_is_sampled_after_and_the_caller_sees_the_error() -> None:
    got = _drive({"throw": "leg exploded"}, [_SAME])

    assert got["error"] == "leg exploded" and got["ops"].count("sample") == 2


def test_the_review_reverify_join_is_awaited_before_the_first_sample() -> None:
    extra = (
        "let _reverifyJoined = false;\n"
        "const _reviewReverifyP = new Promise((r) => setTimeout(() => { _ops.push('joined'); r(null); }, 20));"
    )
    got = _drive(_done("a.py"), [_SAME], extra=extra)

    assert got["ops"][:4] == ["joined", "sample", "leg", "sample"]


def test_the_prompt_lists_only_the_declared_writes() -> None:
    lines: list[str] = []
    ask_compose._append_docs_and_commit(lines, head="h", anchor="a", repo_root="/r", run_id=RUN, manifest_rel="m.json")
    text = "\n".join(lines)

    assert "did not cause is yours" not in text and "deliberately alters" not in text
    assert "may edit are exactly the run" in text and HALT_FIX_LABEL in text
