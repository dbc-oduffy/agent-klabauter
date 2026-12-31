"""The verify brief resolves a sidecar-pointer tests-leg result into non-null evidence.

A tests-leg result that is a sidecar pointer (`sidecar_path`, no `status`) is resolved before the
verify prompt is built: the pointed file is read at prompt-assembly time -- its result JSON embedded
verbatim (and promoted to the test result the halt machinery rules on), its findings text embedded
otherwise. An unreadable or missing pointed file, and an absent result, compose a typed remediable
refusal: the verify agent never receives a literal null test result beside the run-nothing
instruction (the test_infra_failure burn of ask-20261203T013332-e56a57).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path, PurePath

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW, literal_pool_decls, needed_decls
from coordinator_core.session.record_homes import record_path
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence, pytest.mark.usefixtures("readable_bodies")]

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_RESOLVER_DECL = "const _resolveVerifyEvidence"
_NODE = shutil.which("node")


def _script(monkeypatch) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    return compose_ask_script(
        repo_root="REPO",
        prompt=None,
        sizing_rel=PurePath(record_path("", "sizings", "x.yaml")).as_posix(),
        run_id="run-1",
        session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub",
        **REVIEW_KW,
    )


def test_the_null_beside_run_nothing_expression_is_gone_from_the_composition(monkeypatch):
    script = _script(monkeypatch)
    assert "JSON.stringify(_verifyTest ?? null)" not in script
    # The acceptance grep on the composer source reads 0 once the row lands.
    source = Path(ask_compose.__file__).read_text(encoding="utf-8")
    assert "JSON.stringify({test_result_var} ?? null)" not in source


def test_the_verify_prompt_embeds_the_resolved_evidence_with_a_refusal_fallback(monkeypatch):
    script = _script(monkeypatch)
    at = script.index("const _vAsk")
    vask = script[at : script.index("\n", at)]
    assert "_testWanted ? ('The scoped tests already ran in a separate test-runner leg" in vask
    assert "(_verifyEvidence ?? " in vask
    assert "await _resolveVerifyEvidence();" in script


def test_the_resolver_runs_after_the_late_fold_and_the_read_leg_is_declared(monkeypatch):
    script = _script(monkeypatch)
    run_tests_at = script.index("const _runTests")
    run_tests = script[run_tests_at : script.index("\n", run_tests_at)]
    assert "_lateFoldTake(_verifyTest); await _resolveVerifyEvidence();" in run_tests
    assert "label: 'verify-tests-sidecar'" in script
    assert "Read the repo-relative file at '" in script


def _resolver(script: str) -> str:
    start = script.index(_RESOLVER_DECL)
    end = script.index("\n    };", start) + len("\n    };")
    return script[start:end]


def _run_resolver(monkeypatch, input_js: str, agent_js: str) -> dict:
    script = _script(monkeypatch)
    harness = f"const agent = {agent_js};\nlet _verifyTest = {input_js}; let _verifyEvidence = 'UNSET';\n"
    carved = literal_pool_decls(script) + "\n" + _resolver(script)
    program = (
        harness + needed_decls(script, carved, harness) + "\n" + carved + "\n"
        + "(async () => { await _resolveVerifyEvidence(); "
        "console.log(JSON.stringify({ e: _verifyEvidence, t: _verifyTest })); })()"
        ".catch(e => { console.error(e); process.exitCode = 1; });"
    )
    done = subprocess.run(
        [_NODE, "-"], input=program, capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    )
    return json.loads(done.stdout)


@pytest.mark.skipif(_NODE is None, reason="node absent")
@pytest.mark.parametrize("leg", ["result", "findings", "missing", "throw"], ids=str)
def test_a_sidecar_pointer_resolves_to_non_null_evidence(monkeypatch, leg):
    result_json = json.dumps(
        {"status": "error", "tests_run": 0, "sidecar_path": "rec/test-leg.json",
         "zero_run_cause": "collection-failure"}
    )
    findings = (
        "---\nkind: review-findings\nverdict: APPROVED_WITH_NOTES\n---\n"
        "diff tests unmeasured: no recorded test verdict newer than the run base\n"
    )
    pointer = json.dumps({"sidecar_path": "sc/x.md", "verdict": "APPROVED_WITH_NOTES", "findings": 1})
    reply = {
        "result": f"async () => ({{ text: {json.dumps(result_json)} }})",
        "findings": f"async () => ({{ text: {json.dumps(findings)} }})",
        "missing": 'async () => ({ text: "", error: "no such file" })',
        "throw": 'async () => { throw new Error("agent denied"); }',
    }[leg]
    out = _run_resolver(monkeypatch, pointer, reply)
    evidence, promoted = out["e"], out["t"]
    assert evidence and evidence != "UNSET", "the brief still embeds a null beside run-nothing"
    if leg == "result":
        assert json.loads(evidence) == json.loads(result_json)
        assert promoted == json.loads(result_json), "the pointed receipt's verdict must reach the machinery"
    elif leg == "findings":
        assert findings in evidence and evidence.startswith(
            "The tests leg returned a sidecar pointer rather than a test-result JSON"
        )
        assert promoted == json.loads(pointer)
    else:
        assert "sidecar pointer \"sc/x.md\"" in evidence and "missing or unreadable" in evidence
        assert "Remediable:" in evidence


@pytest.mark.skipif(_NODE is None, reason="node absent")
def test_an_absent_result_composes_a_remediable_refusal_never_a_silent_null(monkeypatch):
    out = _run_resolver(monkeypatch, "null", 'async () => ({ text: "unused" })')
    assert out["e"].startswith("The tests leg returned no test result")
    assert "Remediable:" in out["e"] and out["t"] is None


@pytest.mark.skipif(_NODE is None, reason="node absent")
def test_a_real_result_json_embeds_verbatim_without_a_read_leg(monkeypatch):
    result = {"status": "pass", "tests_run": 2, "sidecar_path": "r.json"}
    reply = "async (prompt, options) => { throw new Error('no leg is owed'); }"
    out = _run_resolver(monkeypatch, json.dumps(result), reply)
    assert json.loads(out["e"]) == result and out["t"] == result
