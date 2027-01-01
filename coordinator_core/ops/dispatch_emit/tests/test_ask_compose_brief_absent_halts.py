"""A staged review brief that is gone from disk halts the composed M+ review without a reviewer, and the script goes on to its closing code."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_single_exit import _m_plus_script
from coordinator_core.ops.review_mint.execute_review import PREP_BRIEF_ABSENT_HALT
from coordinator_core.win_portability import no_console_creationflags

_BRIEF_REL = "state/warp/run-1/prompts/p-0123456789abcdef.md"
_PREP = {
    "slices": [{"id": "s1", "files": ["a.py"], "diff_path": "d", "sidecar_path": "r"}],
    "verdict": "sliced", "product_files": 1, "error": None,
}
_START = "  let _briefAbsent = null;"
_END = re.compile(r"  _reviewReverifyP = _verifyOnly \? Promise\.resolve\(null\) : _runReverify\(\);\n(?:  \}\n)+")


def _run_review(script: str, absent_from: int) -> dict:
    """Execute the review section of `script`, then a line standing for the closing code; the brief is gone from the
    `absent_from`-th presence check on (0: never)."""
    end = _END.search(script)
    assert end is not None
    review = script[script.index(_START) : end.end()]
    harness = (
        f"const REPO_ROOT = '/repo'; const _runId = 'run-1'; const _agentDefsClause = () => '';\n"
        f"const _agentHead = () => 'Read /repo/{_BRIEF_REL} in full. ';\n"
        "const _agentRead = () => ''; const log = () => {}; const phase = () => {};\n"
        "const parallel = (fns) => Promise.all(fns.map((f) => f()));\n"
        "let _halted = null, _alreadyDelivered = null, _alreadyDeliveredRefusal = '', _metBySkipped = null, _waveNotRun = null, _noProductLanded = () => false;\n"
        "const _reviewPaths = ['a.py'], _planRel = 'p', _sizingRel = 's', _SESSION_ID = 'x', _prepLeg = '', _noReviewPaths = false, _codeReviewOwed = true, _landed = {}, _finished = new Set();\n"
        "let _reviewPrep = null, _reviewWave = [], _reviewIntegration = null, _reviewReverifyP = null;\n"
        "let _deliveryVerdict = null, _deliveryNotRun = null, _integrationNotRun = null;\n"
        "const _spawned = []; let _checks = 0; let _reverifies = 0;\n"
        "const engineOp = async (op, p) => {\n"
        "  if (op !== 'review.reverify.sample' || !p.paths) { _reverifies += 1; return {}; }\n"
        "  _checks += 1;\n"
        f"  return {{ sample: Object.fromEntries(p.paths.map((f) => [f, {absent_from} && _checks >= {absent_from} ? null : 'sha'])) }};\n"
        "};\n"
        f"const agent = async (_p, o) => {{ _spawned.push(o.label); return {{ prep: {json.dumps(_PREP)}, review: {{ verdict: 'OK', slice_id: 's1' }} }}; }};\n"
        "(async () => { let _closed = false;\n"
        "await (async () => {\n"
        f"{review}"
        "_closed = true; })();\n"
        "console.log(JSON.stringify({ halted: _halted, closed: _closed, spawned: _spawned, reverifies: _reverifies }));\n"
        "})();\n"
    )
    out = subprocess.run(
        ["node", "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=20, **no_console_creationflags()
    )
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout)


@pytest.fixture
def script(monkeypatch: pytest.MonkeyPatch) -> str:
    return _m_plus_script(monkeypatch)


_node = pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")


@pytest.mark.spawns_process
@pytest.mark.cadence
@_node
def test_a_missing_brief_starts_no_reviewer_and_the_script_goes_on_to_its_closing_code(script: str) -> None:
    out = _run_review(script, absent_from=1)
    assert out["spawned"] == [] and out["reverifies"] == 0
    assert out["halted"]["halted"] == f"{PREP_BRIEF_ABSENT_HALT} ({_BRIEF_REL})"
    assert out["closed"] is True


@pytest.mark.spawns_process
@pytest.mark.cadence
@_node
def test_a_brief_gone_before_the_integration_leg_runs_no_reverify_and_still_closes(script: str) -> None:
    out = _run_review(script, absent_from=2)
    assert len(out["spawned"]) == 1 and out["reverifies"] == 0
    assert out["halted"]["halted"].startswith(PREP_BRIEF_ABSENT_HALT)
    assert out["closed"] is True


@pytest.mark.spawns_process
@pytest.mark.cadence
@_node
def test_a_present_brief_runs_every_leg(script: str) -> None:
    out = _run_review(script, absent_from=0)
    assert len(out["spawned"]) == 2 and out["reverifies"] > 0
    assert out["halted"] is None and out["closed"] is True


@pytest.mark.parametrize("at", [0, -1])
def test_a_halt_exit_no_rewrite_knows_is_refused(monkeypatch: pytest.MonkeyPatch, at: int) -> None:
    seen: list[list[str]] = []
    real = ask_compose._single_exit_review
    monkeypatch.setattr(ask_compose, "_single_exit_review", lambda blocks: (seen.append(list(blocks)), real(blocks))[1])
    _m_plus_script(monkeypatch)
    blocks = seen[0]
    assert real(blocks)
    blocks[at] += "\n  if (_new) return { halted: 'a new halt', prep: null };"
    with pytest.raises(ask_compose.AskComposeRefused, match="a new halt"):
        real(blocks)
