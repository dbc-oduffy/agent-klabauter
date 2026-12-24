"""Composer: the plain halts_unless branch halts unless the stage returns an object whose field is exactly true."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit.tests.test_pipeline_compose_brief_and_halt import (
    GATE_SCHEMA,
    _compose,
    _segment,
    _stage,
)

NODE = shutil.which("node")


def _halt_block(tmp_path) -> str:
    script = _compose([_segment(tmp_path, "pre", [_stage("gate", halts_unless="ok", schema=GATE_SCHEMA)])])
    start = script.index("if (!pre['gate']")
    return script[start:script.index("\n}\n", start) + 2]


def _run(tmp_path, value_js: str) -> dict:
    """Evaluate the emitted halt block with `pre['gate']` bound to `value_js`; `{"continued": true}` when it did not halt."""
    program = (
        f"const pre = {{ gate: {value_js} }}; const results = [];\n"
        f"const out = (() => {{ {_halt_block(tmp_path)}\n return {{ continued: true }}; }})();\n"
        "console.log(JSON.stringify(out));"
    )
    proc = subprocess.run(
        [NODE, "-e", program], capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_emitted_condition_is_the_fail_closed_form(tmp_path):
    block = _halt_block(tmp_path)
    assert "!pre['gate'] || typeof pre['gate'] !== 'object' || pre['gate']['ok'] !== true" in block
    assert "pre['gate']['ok'] === false)" not in block.split("{")[0]


@pytest.mark.skipif(NODE is None, reason="node unavailable")
@pytest.mark.parametrize(
    ("value_js", "case"),
    [
        ("undefined", "returned no result"),
        ("null", "returned no result"),
        ("{ remedy: [] }", "returned no ok field"),
        ("{ ok: 'true' }", "non-boolean"),
        ("{ ok: 1 }", "non-boolean"),
        ("{ ok: false }", "reported ok: false"),
    ],
)
def test_non_true_return_halts_with_a_reason_naming_the_stage_and_case(tmp_path, value_js, case):
    out = _run(tmp_path, value_js)
    assert out["halted"] == "pre.gate"
    reason = " ".join(out["decision_required"])
    assert "stage gate" in reason
    assert case in reason


@pytest.mark.skipif(NODE is None, reason="node unavailable")
def test_a_non_empty_remedy_array_is_carried_through(tmp_path):
    out = _run(tmp_path, "{ ok: false, remedy: ['fix X'] }")
    assert out["decision_required"] == ["fix X"]


@pytest.mark.skipif(NODE is None, reason="node unavailable")
def test_ok_true_continues(tmp_path):
    assert _run(tmp_path, "{ ok: true, remedy: [] }") == {"continued": True}


@pytest.mark.skipif(NODE is None, reason="node unavailable")
def test_when_skipped_stage_with_halts_unless_does_not_halt(tmp_path):
    check_schema = {
        "type": "object",
        "required": ["overlay_applies"],
        "properties": {"overlay_applies": {"type": "boolean"}},
    }
    stages = [
        _stage("evidence-check", schema=check_schema),
        _stage(
            "tool-gate",
            depends_on=["evidence-check"],
            when={"return": "stage.evidence-check.return.overlay_applies", "equals": True},
            halts_unless="ok",
            schema=GATE_SCHEMA,
        ),
    ]
    script = _compose([_segment(tmp_path, "repo", stages)])
    start = script.index("if ((")
    block = script[start:script.index("\n}\n", start) + 2]

    def eval_block(applies_js: str, gate_js: str) -> dict:
        prog = (
            f"const pre = {{ 'evidence-check': {{ overlay_applies: {applies_js} }}, 'tool-gate': {gate_js} }}; "
            "const results = [];\n"
            f"const out = (() => {{ {block}\n return {{ continued: true }}; }})();\n"
            "console.log(JSON.stringify(out));"
        )
        proc = subprocess.run(
            [NODE, "-e", prog], capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)

    assert eval_block("false", "null") == {"continued": True}
    assert eval_block("true", "null")["halted"] == "repo.tool-gate"
    assert eval_block("true", "{ ok: true, remedy: [] }") == {"continued": True}
