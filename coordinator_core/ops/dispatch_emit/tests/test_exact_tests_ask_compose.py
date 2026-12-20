"""The ask-route composer obeys the run's exact test list: wave gate, drift halt, late union, receipt skips."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, halt_remedy_class, phase_ledger
from coordinator_core.win_portability import no_console_creationflags


def _nows(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _wave_js() -> str:
    return ask_compose._wave_tests_green_js("claude", repo_root="/repo", run_id="run-1")


def test_the_drift_halt_kind_is_registered_decision_and_test_phase() -> None:
    kind = ask_compose.HALT_EXACT_TESTS_DRIFT
    assert kind == "exact_tests_drift"
    assert halt_remedy_class.HALT_REMEDY[kind] == (halt_remedy_class.DECISION, None)
    assert phase_ledger.HALT_PHASE[kind] == "test"


def test_the_manifest_schema_carries_both_exact_keys() -> None:
    props = ask_compose._MANIFEST_SCHEMA["properties"]
    assert props["exact_tests"]["type"] == props["exact_tests_not_run"]["type"] == "array"


def test_the_wave_gate_names_the_leg_command_and_filters_added_tests_by_the_list() -> None:
    js = _nows(_wave_js())
    assert _nows("const _exactList = (_manifest && _manifest.exact_tests) ?? [];") in js
    assert "coordinator_core.ops.test_leg_run--repo-root" in js and "--run-id" in js
    assert _nows("_exactList.some((e) => String(e).split('::')[0] === p)") in js
    assert "zero_run_cause:{type:'string'}" in js


def test_a_wave_drift_verdict_halts_before_the_red_path() -> None:
    js = _wave_js()
    drift = js.index('r.zero_run_cause === "exact-list-drift"')
    assert js.index("const status = (r && r.status) || null;") < drift < js.index("_checkpointWithheld.push")
    assert ask_compose.HALT_EXACT_TESTS_DRIFT in js[drift: drift + 400]
    assert "return false" in js[drift: drift + 600]


def test_the_shared_exact_js_halts_on_any_leg_and_adds_skips_to_the_receipt_block() -> None:
    js = ask_compose._EXACT_TESTS_JS
    assert js.startswith("  if (_manifest && Array.isArray(_manifest.exact_tests) && _manifest.exact_tests.length)")
    assert "_testResult" in js and "_reviewReverify" in js
    assert ask_compose.HALT_EXACT_TESTS_DRIFT in js and "exact-list-drift" in js
    assert "exact_tests_not_run" in js and "_testResult.skipped" in js
    assert "not in the run's exact test list" in js


def test_the_late_manifest_union_never_widens_a_listed_run() -> None:
    src = open(ask_compose.__file__, encoding="utf-8").read()
    assert "test_targets: (_manifest.exact_tests ?? []).length ? _manifest.exact_tests : _u(" in src


@pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")
def test_the_exact_block_is_valid_js_and_halts_only_for_a_listed_run(tmp_path) -> None:
    program = (
        "async function run(m, t) {\n  let _halted = null; const _manifest = m; const _runId = 'r'; "
        "let _testResult = t; let _reviewReverify = null;\n"
        + ask_compose._EXACT_TESTS_JS
        + "  return { _halted, skipped: _testResult && _testResult.skipped }; }\n"
        "(async () => {\n"
        "const a = await run({ exact_tests: ['a/test_x.py'], exact_tests_not_run: ['a/test_y.py'] }, { status: 'pass', zero_run_cause: 'exact-list-drift' });\n"
        "const b = await run({ exact_tests: [] }, { status: 'pass', zero_run_cause: 'exact-list-drift' });\n"
        "const c = await run({ exact_tests: ['a/test_x.py'], exact_tests_not_run: ['a/test_y.py'] }, { status: 'pass', not_run: ['a/test_z.py'] });\n"
        "console.log(JSON.stringify([a, b, c]));\n})();\n"
    )
    path = tmp_path / "p.js"
    path.write_text(program, encoding="utf-8")
    out = subprocess.run(
        [shutil.which("node"), str(path)], capture_output=True, text=True, timeout=60,
        **({"creationflags": no_console_creationflags()} if sys.platform == "win32" else {}),
    )
    assert out.returncode == 0, out.stderr
    import json

    a, b, c = json.loads(out.stdout)
    assert a["_halted"]["halted"] == "exact_tests_drift"
    assert [s["test"] for s in a["skipped"]] == ["a/test_y.py"]
    assert b["_halted"] is None and b.get("skipped") is None
    assert c["_halted"] is None
    assert [s["test"] for s in c["skipped"]] == ["a/test_y.py", "a/test_z.py"]
