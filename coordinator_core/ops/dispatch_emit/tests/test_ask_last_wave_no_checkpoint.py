"""The ask execute loop checkpoints a wave before the next only for XL and XXL runs; the terminal commit lands the rest."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import CHECKPOINT_TSHIRTS
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_wave_barrier import _loop, _script
from coordinator_core.win_portability import no_console_creationflags

GUARD = "if (_checkpointWaves && w !== _waves[_waves.length - 1]) await _commitWave(w, _waveIds);"


def test_checkpoint_call_is_guarded_by_size_and_not_last_wave():
    loop = _loop(_script())
    assert loop.count("_commitWave(") == 1
    assert GUARD in loop


def test_commit_leg_label_is_emitted_once_per_wave_template():
    script = _script()
    assert script.count("label: 'commit:wave-' + n") == 1


def test_checkpoint_sizes_are_xl_and_xxl_only():
    assert CHECKPOINT_TSHIRTS == ("XL", "XXL")


def _gate_expr(script: str) -> str:
    return re.search(r"  const _checkpointWaves = (.*);\n", script).group(1)


def _eval_gate(expr: str, gate: dict | None) -> bool:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    program = f"const _gate = {json.dumps(gate)}; console.log(JSON.stringify({expr}));"
    proc = subprocess.run(
        [node, "-e", program], capture_output=True, text=True, timeout=30, env=os.environ, **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip())


@pytest.mark.parametrize("tshirt,expected", [
    ("XS", False), ("S", False), ("M", False), ("L", False), ("l", False), ("XL", True), ("XXL", True), ("xl", True),
])
def test_gate_tshirt_decides_whether_the_wave_checkpoint_runs(tshirt, expected):
    assert _eval_gate(_gate_expr(_script()), {"tshirt": tshirt}) is expected


def test_an_absent_gate_tshirt_falls_back_to_the_static_baton_size(monkeypatch):
    for static, expected in (("XL", True), ("L", False), (None, False)):
        monkeypatch.setattr(
            ask_compose, "_static_baton_fields",
            lambda *_a, _s=static: {"title": None, "exitCriterion": None, "tshirt": _s, "route": None},
        )
        expr = _gate_expr(_script())
        assert _eval_gate(expr, {}) is expected
        assert _eval_gate(expr, {"tshirt": "L" if static == "XL" else "XL"}) is (not expected)


def test_three_wave_run_reaches_no_wave_commit_at_l_and_two_at_xl():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    loop = _loop(_script())
    gate = _gate_expr(_script())
    program = (
        "const calls = [];\n"
        "const _commitWave = async (w) => { calls.push(w); };\n"
        "const _waves = [0, 1, 2];\n"
        "const _waveIds = [];\n"
        f"const _checkpointWaves = {gate};\n"
        "(async () => {\n"
        "  for (const w of _waves) {\n"
        f"    {GUARD}\n"
        "  }\n"
        "  console.log(JSON.stringify(calls));\n"
        "})();\n"
    )
    assert GUARD in loop
    for tshirt, expected in (("L", []), ("XL", [0, 1])):
        proc = subprocess.run(
            [node, "-e", f"const _gate = {json.dumps({'tshirt': tshirt})};\n" + program],
            capture_output=True, text=True, timeout=30, env=os.environ, **no_console_creationflags(),
        )
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout.strip()) == expected
