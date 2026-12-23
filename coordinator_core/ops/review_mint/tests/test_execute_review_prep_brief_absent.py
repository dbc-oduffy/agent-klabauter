"""A staged brief the review legs are pointed at that is not on disk halts the wave before any agent runs.

The presence check rides the read-only `review.reverify.sample` engine op, stubbed here as `engineOp`."""

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import halt_refire
from coordinator_core.ops.dispatch_emit.phase_ledger import (
    BRIEF_ABSENT_HALT_PREFIX,
    HALT_PHASE,
    REVIEW_BRIEF_ABSENT_HALT,
    halt_kind_of,
    invalidated,
)
from coordinator_core.ops.review_mint.execute_review import (
    NO_SLICES_HALT,
    PREP_BRIEF_ABSENT_HALT,
    PREP_NO_VERDICT_CAUSE,
    _BRIEF_GUARD_JS,
)
from coordinator_core.ops.review_mint.tests.test_execute_review import _FULL, _in_wave, _ratio_review
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_ROOT = "/repo"
_RUN = "ask-20261211T000000-abcdef"
_BRIEF_REL = f"state/warp/{_RUN}/prompts/p-0123456789abcdef.md"
_POINTER = f"Read {_ROOT}/{_BRIEF_REL} in full and follow it as the rest of this brief."
_ENGINE_OP = (
    "const _present = new Set();\n"
    "const engineOp = async (op, params) => { _opCalls.push([op, params]); "
    "return { sample: Object.fromEntries(params.paths.map(p => [p, _present.has(p) ? 'sha' : null])) }; };\n"
)


def _node(script: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    out = subprocess.run(
        [node, "-"], input=script, capture_output=True, text=True, check=True, **no_console_creationflags()
    )
    return json.loads(out.stdout)


def _run(prelude: str, *, pointer: str = _POINTER, patch: str = "(r, n) => r") -> dict:
    phases = _in_wave(_ratio_review(), executor_rows=4, prompt_head=pointer, run_key=_RUN)
    wave = dict(phases)["Review wave"]
    body = "\n".join(ln for ln in wave.splitlines() if not ln.lstrip().startswith("phase("))
    script = (
        f"const _full = {json.dumps(_FULL)};\n"
        "const _spawned = [];\n"
        "const agent = async (p, o) => { _spawned.push(1); "
        f"return ({patch})({{ prep: _full, review: {{ v: o.agentType }} }}, _spawned.length - 1); }};\n"
        "const parallel = (fns) => Promise.all(fns.map(f => f()));\n"
        "let _waveNotRun = null; const _opCalls = [];\n"
        "(async () => { try { const _out = await (async () => {\n"
        + prelude
        + body
        + "\n return { prep: _reviewPrep, wave: _reviewWave }; })();\n"
        "console.log(JSON.stringify({ ..._out, spawned: _spawned.length, opCalls: _opCalls }));\n"
        "} catch (e) { console.log(JSON.stringify({error: e.message})); } })();"
    )
    return _node(script)


_IDS = f"const REPO_ROOT = '{_ROOT}'; const _runId = '{_RUN}';\n"


def test_a_brief_removed_after_emit_halts_naming_the_path_and_dispatches_no_agent() -> None:
    result = _run(_IDS + _ENGINE_OP)
    assert result["halted"].startswith(PREP_BRIEF_ABSENT_HALT)
    assert _BRIEF_REL in result["halted"]
    assert result["spawned"] == 0
    assert result["opCalls"][0][0] == "review.reverify.sample"
    assert result["opCalls"][0][1]["paths"] == [_BRIEF_REL]


def test_a_brief_on_disk_does_not_halt_and_the_wave_runs() -> None:
    result = _run(_IDS + _ENGINE_OP + f"_present.add('{_BRIEF_REL}');\n")
    assert "halted" not in result and "error" not in result
    assert result["spawned"] > 0


def test_a_present_brief_checked_later_does_not_clear_an_absent_one() -> None:
    other = "state/warp/other/prompts/p-fedcba9876543210.md"
    probe = (
        f"_present.add('{other}');\n"
        f"await Promise.allSettled([_briefOk({json.dumps(_POINTER)}), "
        f"_briefOk('Read {_ROOT}/{other} in full')]);\n"
        "return { seen: _briefAbsent };\n"
    )
    guard = _BRIEF_GUARD_JS
    script = _IDS + "const _opCalls = [];\n" + _ENGINE_OP + "(async () => {\n" + guard + probe + "})().then(r => console.log(JSON.stringify(r)));\n"
    assert _node(script)["seen"] == _BRIEF_REL


def test_a_runner_without_engine_op_leaves_the_prompt_unchecked() -> None:
    result = _run(_IDS)
    assert "halted" not in result and result["spawned"] > 0


def test_a_refused_presence_op_leaves_the_prompt_unchecked() -> None:
    refused = "const engineOp = async () => ({ error: 'refused', refused: 'reverify-sample' });\n"
    result = _run(_IDS + refused)
    assert "halted" not in result and result["spawned"] > 0


def test_a_pointer_outside_the_repo_root_is_not_checked() -> None:
    outside = f"Read /elsewhere/{_BRIEF_REL} in full and follow it as the rest of this brief."
    result = _run(_IDS + _ENGINE_OP, pointer=outside)
    assert "halted" not in result and result["spawned"] > 0
    assert result["opCalls"] == []


def test_a_reply_with_neither_verdict_nor_error_names_that_cause() -> None:
    empty = {"slices": [], "verdict": None, "error": None, "foreign_claims": [], "product_files": None}
    patch = "(r, n) => ({ prep: " + json.dumps(empty) + ", review: { v: 'x' } })"
    result = _run(_IDS + "const _landed = { C1: { paths: ['a.py'], declared: ['a.py'] } };\n", patch=patch)
    assert result["halted"].startswith(NO_SLICES_HALT + " (" + PREP_NO_VERDICT_CAUSE)


def test_the_absent_brief_halt_classifies_as_a_review_halt_for_refire_routing() -> None:
    halted = f"{PREP_BRIEF_ABSENT_HALT} ({_BRIEF_REL})"
    assert PREP_BRIEF_ABSENT_HALT == BRIEF_ABSENT_HALT_PREFIX
    assert halt_kind_of(halted) == REVIEW_BRIEF_ABSENT_HALT
    assert HALT_PHASE[REVIEW_BRIEF_ABSENT_HALT] == "review"
    assert "review" in invalidated(halted)
    assert not NO_SLICES_HALT.startswith(PREP_BRIEF_ABSENT_HALT)
    assert halt_kind_of(NO_SLICES_HALT) != REVIEW_BRIEF_ABSENT_HALT
    assert halt_refire.BRIEF_ABSENT_HALT_PREFIX == BRIEF_ABSENT_HALT_PREFIX


def test_brief_absent_halt_twin_constants_equal() -> None:
    assert PREP_BRIEF_ABSENT_HALT == BRIEF_ABSENT_HALT_PREFIX
