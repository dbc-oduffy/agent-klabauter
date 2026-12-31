"""Ask route: Review re-verify phase on, returned, and targeted_tests carried into both commit params blocks."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path


@pytest.fixture(autouse=True)
def _readable_script(monkeypatch):
    """These tests read the composed script by its source spelling, so the identifier rename and the minify stay off."""
    from coordinator_core.ops.dispatch_emit import script_minify, script_rename

    monkeypatch.setattr(script_rename, "shorten_identifiers", lambda script, _reserved: script)
    monkeypatch.setattr(script_minify, "minify_code", lambda script, _protected: script)

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"

_TARGETED_TESTS = ask_compose._TARGETED_TESTS_GUARDED_JS


def _compose(**over) -> str:
    kw = dict(
        repo_root="REPO",
        prompt="add a thing",
        sizing_rel=None,
        run_id="run-1",
        session_id=None,
        wrap_stage=lambda text: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub",
        **REVIEW_KW,
    )
    kw.update(over)
    return compose_ask_script(**kw)


def _titles(script):
    import re

    block = script.split("phases: [", 1)[1].split("]", 1)[0]
    return re.findall(r"'([^']*)'", block)


def test_reverify_phase_sits_after_the_review_wave_and_before_verify() -> None:
    titles = _titles(_compose())
    assert "Review re-verify" in titles
    assert titles.index("Review wave") < titles.index("Review re-verify") < titles.index("Verify")
    if "Review integration" in titles:
        assert titles.index("Review integration") < titles.index("Review re-verify")


def test_review_recover_and_blocker_js_exclude_renamed_nodes() -> None:
    assert "?.renamed_node ?? []" in ask_compose._test_blockers_js("_r", "_t")
    assert "rv?.renamed_node ?? []" in ask_compose._REVIEW_RECOVER_JS


def test_reverify_phase_names_the_op_and_the_test_runner() -> None:
    script = _compose()
    assert "review.reverify" in script
    assert "coordinator:test-runner" in script
    assert "const _reviewReverify" not in script  # pre-declared, const stripped
    assert "let _reviewReverify = null;" in script


def test_composed_reverify_prompt_selects_node_tests_and_never_passes_on_nothing_run() -> None:
    script = _compose()
    assert "node --test <that file>" in script
    assert 'status_before \\"not_run\\"' in script or 'status_before "not_run"' in script
    assert "Never report pass when no test ran" in script
    assert "status_before pass" not in script


def test_return_carries_reverify_under_review() -> None:
    assert "reverify: _reviewReverify, receipt:" in _compose()


def test_staged_review_reverify_body_leaves_the_script_and_lands_in_the_sink() -> None:
    sink: dict[str, str] = {}
    script = _compose(staged_out=sink)
    assert "prompts/review-reverify.md in full" in script
    assert "review.reverify" in "".join(v for k, v in sink.items() if k.startswith("review-reverify"))
    assert "Re-verify the edits this run" not in script
    assert "Re-verify the edits this run" in _compose()


def test_every_commit_params_block_carries_targeted_tests_verbatim() -> None:
    script = _compose(in_run_commit=True, script_path="scratch/warp/a.workflow.mjs", staged_out={})
    # both arms of the one `_commitStage` call site (the commit and both re-commits), and the halt record: all read the one
    # shared `_targetedTests` arrow, which spells the expression once
    assert script.count("targeted_tests: _targetedTests()") == 3
    assert script.count(f"const _targetedTests = () => {_TARGETED_TESTS.removeprefix('targeted_tests: ').removesuffix(',')};") == 1


def test_halt_block_carries_targeted_tests_outside_the_terminal_commit_conditional() -> None:
    script = _compose(in_run_commit=True, script_path="scratch/warp/a.workflow.mjs", staged_out={})
    halt = re.split(r"_terminalCommitParams(?:Line|Block)\(", script.split("async function _commitHaltRecord()", 1)[1], maxsplit=1)[1]
    assert halt.index("targeted_tests:") < halt.index("_nextAction.kind === 'terminal_commit'")


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_composed_script_parses_as_an_async_function_body(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    # `node --check` rejects the body's top-level return; the AsyncFunction constructor parses it
    # the way the Workflow runner does.
    path = tmp_path / "s.js"
    path.write_text(_compose(), encoding="utf-8")
    program = (
        "const src = require('fs').readFileSync(process.argv[2], 'utf8')"
        ".replace(/^export const meta/m, 'const meta');"
        "new (Object.getPrototypeOf(async function () {}).constructor)("
        "'args', 'agent', 'parallel', 'pipeline', 'phase', src);"
    )
    out = subprocess.run([node, "-", str(path)], input=program, capture_output=True, text=True, **no_console_creationflags())
    assert out.returncode == 0, out.stderr


def test_reverify_joins_before_self_correction_reads_it() -> None:
    # Halted-run self-correction reads the re-verify result, so its join precedes the review-blocked
    # halt; the verify phase's join then resolves the same settled promise.
    script = _compose()
    assert "_reviewReverifyP = " in script and "const _reviewReverifyP" not in script
    join = script.index("[_verify, _reviewReverify] = await Promise.all(")
    assert script.index("const _runVerify = ") < join
    early = script.index("if (!_reverifyJoined)")
    assert early < join
    assert script.index("_halted.halted === \"review_blocked\")") > join


_SIZING = "state/sizings/x.yaml"
_OWN = "coordinator_core/tests/test_own.py"
_OWN_NODE = f"{_OWN}::test_mine"
_FOREIGN_NODE = "coordinator_core/tests/test_sibling.py::test_theirs"


def _run_halt(reverify, declared) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    manifest = {"ledger_item_ids": ["R1"]}
    if declared is not None:
        manifest["review_declared_paths"] = declared
    source = (
        f"let _halted = null; const _runId = 'r1'; const _sizingRel = {_SIZING!r}; const _planRel = 'docs/plans/p.md';\n"
        f"const _manifest = {json.dumps(manifest)}; const _reviewWave = [];\n"
        f"const _reviewReverify = {json.dumps(reverify)};\n"
        + ask_compose._refire_next_action_helper_js(_SIZING)
        + "\n"
        + ask_compose._review_blocked_halt_js(_SIZING)
        + "\nconsole.log(JSON.stringify({ halted: _halted, reverify: _reviewReverify }));\n"
    )
    proc = subprocess.run(
        [node, "-"], input=source, capture_output=True, text=True, timeout=30, **no_console_creationflags()
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_foreign_only_red_does_not_halt_and_lands_out_of_ask() -> None:
    out = _run_halt({"failing": [_FOREIGN_NODE]}, [_OWN])

    assert out["halted"] is None
    assert out["reverify"]["out_of_ask"] == [_FOREIGN_NODE]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_own_red_still_halts_and_foreign_red_rides_out_of_ask() -> None:
    out = _run_halt({"failing": [_OWN_NODE, _FOREIGN_NODE]}, [_OWN])

    assert out["halted"]["halted"] == ask_compose.HALT_REVIEW_BLOCKED
    assert [f["node_id"] for f in out["halted"]["failing"]] == [_OWN_NODE]
    assert out["reverify"]["out_of_ask"] == [_FOREIGN_NODE]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_base_green_red_outside_the_footprint_halts_as_owned_red() -> None:
    out = _run_halt(
        {"failing": [_FOREIGN_NODE, _OWN_NODE], "passed_at_base": [_FOREIGN_NODE], "pre_existing": []}, [_OWN]
    )

    assert out["halted"]["halted"] == ask_compose.HALT_REVIEW_BLOCKED
    assert [f["node_id"] for f in out["halted"]["failing"]] == sorted([_FOREIGN_NODE, _OWN_NODE])
    assert "out_of_ask" not in out["reverify"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_base_green_red_that_is_pre_existing_stays_foreign() -> None:
    out = _run_halt(
        {"failing": [_FOREIGN_NODE], "passed_at_base": [_FOREIGN_NODE], "pre_existing": [_FOREIGN_NODE]}, [_OWN]
    )

    assert out["halted"] is None


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_no_declared_footprint_keeps_every_red_a_blocker() -> None:
    out = _run_halt({"failing": [_FOREIGN_NODE]}, None)

    assert out["halted"]["halted"] == ask_compose.HALT_REVIEW_BLOCKED
    assert "out_of_ask" not in out["reverify"]


def _reconcile(wave, reverify, reused: bool = False) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    source = (
        f"let _reviewReused = {json.dumps(reused)}; let _reviewWave = {json.dumps(wave)}; "
        f"let _reviewReverify = {json.dumps(reverify)};\n"
        + ask_compose._WAVE_DIFF_RECONCILE_JS
        + "\nconsole.log(JSON.stringify(_reviewWave));\n"
    )
    proc = subprocess.run(
        [node, "-"], input=source, capture_output=True, text=True, timeout=30, **no_console_creationflags()
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


_CLAIMED = {"slice_id": "s1", "verdict": "BLOCKED", "findings": 2, "applied": 2, "sidecar_path": "rev/s1.md"}


def test_reconcile_runs_between_the_reverify_join_and_self_correction() -> None:
    script = _compose()
    join = script.index("if (!_reverifyJoined) { _reviewReverify = await")
    assert join < script.index(ask_compose._WAVE_DIFF_RECONCILE_JS) < script.index("const _reviewRecover = async")


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_claimed_applied_with_an_empty_run_diff_reports_applied_below_findings() -> None:
    wave = _reconcile([_CLAIMED], {"edited": [], "created": []})

    assert wave[0]["applied"] == 0 and wave[0]["applied_claimed"] == 2
    assert wave[0]["unapplied_reason"] == "not in run diff"
    assert wave[0]["findings"] > wave[0]["applied"]


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize(
    "reverify, reused",
    [
        ({"edited": ["a.py"]}, False),
        ({"edited": [], "created": ["n.py"]}, False),
        ({"failing": []}, False),
        (None, False),
        ({"edited": [], "created": []}, True),
    ],
)
def test_recorded_edits_an_absent_diff_or_a_reused_wave_leave_applied_standing(reverify, reused) -> None:
    assert _reconcile([_CLAIMED], reverify, reused)[0]["applied"] == 2


def test_unapplied_reverify_reruns_verify_once() -> None:
    script = _compose()
    assert "_reviewReverify.unapplied.length) || (Array.isArray(_reviewReverify.failing) && _reviewReverify.failing.length))) { _verify = await _runVerify(); }" in script


_R1_IDS = [
    "coordinator_core/tests/test_pool_worker_console_suppression.py::test_worker_init_calls_the_binder_before_anything_else",
    "coordinator_core/tests/test_pool_worker_low_priority.py::test_worker_init_lowers_priority_before_registry_preload",
]


def _recover_drive(rv: dict) -> dict:
    from .test_ask_compose_halt_self_correction import _drive

    return _drive(reverify=rv, replies={}, own=("pkg/mod.py",))


def _r1_red(**kw) -> dict:
    rec = {
        "status_after": "fail", "failing": list(_R1_IDS), "pre_existing": [], "passed_at_base": [],
        "failing_detail": [{"node_id": i, "message": "AssertionError: binder not called"} for i in _R1_IDS],
    }
    rec.update(kw)
    return rec


def test_halt_reverify_prompt_asks_for_diff_named() -> None:
    js = ask_compose._review_recover_js(
        head="H", anchor="A", session_tail="", record_dir="state/warp/r1", run_id="r1"
    )
    assert "passed_at_base, diff_named)" in js and "`diff_named` each failing id" in js


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_diff_named_reds_are_owned_and_not_foreign_unverified() -> None:
    out = _recover_drive(_r1_red(diff_named=list(_R1_IDS)))

    assert "foreign_unverified" not in out["reverify"]
    assert out["foreign"] == []
    fix = [c for c in out["calls"] if c["label"] == ask_compose.HALT_FIX_LABEL]
    assert fix and all(i in fix[0]["prompt"] for i in _R1_IDS)


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_without_diff_named_the_same_reds_stay_foreign_unverified() -> None:
    out = _recover_drive(_r1_red())

    assert sorted(out["reverify"]["foreign_unverified"]) == sorted(_R1_IDS)
    own = [c for c in out["calls"] if c["label"] == ask_compose.HALT_FIX_LABEL
           and "Halt-fix leg (review, foreign red)" not in c["prompt"]]
    assert not own


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_diff_named_id_that_is_pre_existing_stays_foreign() -> None:
    out = _recover_drive(_r1_red(diff_named=list(_R1_IDS), pre_existing=list(_R1_IDS)))

    assert "foreign_unverified" not in out["reverify"]
    assert not [c for c in out["calls"] if c["label"] == ask_compose.HALT_FIX_LABEL]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_fix_outside_declared_writes_keeps_the_wave_entry_applied():
    wave = _reconcile(
        [{**_CLAIMED, "slice_id": "s1"}],
        {"edited": [], "created": [], "outside_declared": ["test/contracts.test.ts"]},
    )

    assert wave[0]["applied"] == 2 and "unapplied_reason" not in wave[0]


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("files", ["a.py", 7, {"0": "a.py"}, None])
def test_a_non_array_slice_files_leaves_applied_standing(files) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    source = (
        f"let _reviewReused = false; let _reviewWave = {json.dumps([_CLAIMED])}; "
        f"let _reviewReverify = {json.dumps({'edited': ['other.py'], 'created': []})}; "
        f"const _reviewPrep = {json.dumps({'slices': [{'id': 's1', 'files': files}]})};\n"
        + ask_compose._WAVE_DIFF_RECONCILE_JS
        + "\nconsole.log(JSON.stringify(_reviewWave));\n"
    )
    proc = subprocess.run(
        [node, "-"], input=source, capture_output=True, text=True, timeout=30, **no_console_creationflags()
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)[0]["applied"] == 2


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_an_array_slice_files_outside_the_run_diff_still_demotes() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    source = (
        f"let _reviewReused = false; let _reviewWave = {json.dumps([_CLAIMED])}; "
        f"let _reviewReverify = {json.dumps({'edited': ['other.py'], 'created': []})}; "
        f"const _reviewPrep = {json.dumps({'slices': [{'id': 's1', 'files': ['a.py']}]})};\n"
        + ask_compose._WAVE_DIFF_RECONCILE_JS
        + "\nconsole.log(JSON.stringify(_reviewWave));\n"
    )
    proc = subprocess.run(
        [node, "-"], input=source, capture_output=True, text=True, timeout=30, **no_console_creationflags()
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)[0]["applied"] == 0


def _tests_not_run(reverify, manifest, code_owed=True, reused=False) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    source = (
        f"let _halted = null; let _testRelayFailure = null; const _runId = 'r'; let _reviewReused = {json.dumps(reused)}; "
        f"const _codeReviewOwed = {json.dumps(code_owed)}; const _manifest = {json.dumps(manifest)}; "
        f"let _reviewReverify = {json.dumps(reverify)};\n"
        + ask_compose._TESTS_NOT_RUN_JS
        + "\nconsole.log(JSON.stringify({ halted: _halted, rv: _reviewReverify }));\n"
    )
    proc = subprocess.run(
        [node, "-"], input=source, capture_output=True, text=True, timeout=30, **no_console_creationflags()
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_empty_test_selection_on_a_code_run_halts_tests_not_run():
    out = _tests_not_run({"edited": ["src/x.ts"], "status_after": None}, {"test_targets": []})

    assert out["halted"]["halted"] == ask_compose.HALT_TESTS_NOT_RUN
    assert out["rv"]["tests_not_run"] is True


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize(
    "status_after, halts",
    [(None, True), ("indeterminate", False), ("pass", False), ("fail", False)],
)
def test_indeterminate_reverify_with_empty_selection_is_not_tests_not_run(status_after, halts):
    out = _tests_not_run({"edited": ["src/x.ts"], "status_after": status_after}, {"test_targets": []})

    assert (out["halted"] is not None) is halts
    assert out["rv"].get("tests_not_run", False) is halts


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize(
    "status_before, halts",
    [("pass", False), ("not_run", True), (None, True), ("fail", False)],
)
def test_green_non_pytest_reverify_with_empty_selection_is_credited(status_before, halts):
    reverify = {"edited": ["a.test.js", "doc.md"], "status_before": status_before, "status_after": None}
    out = _tests_not_run(reverify, {"test_targets": []})

    assert (out["halted"] is not None) is halts
    assert out["rv"].get("tests_not_run", False) is halts


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize(
    "tests_run, status_before, halts",
    [(820, "fail", False), (820, None, False), (3, "not_run", False), (0, None, True), (0, "not_run", True), (None, None, True)],
)
def test_a_reverify_that_ran_tests_is_not_tests_not_run_with_null_status_after(tests_run, status_before, halts):
    reverify = {"edited": ["src/x.py"], "status_before": status_before, "status_after": None, "tests_run": tests_run}
    out = _tests_not_run(reverify, {"test_targets": []})

    assert (out["halted"] is not None) is halts
    assert out["rv"].get("tests_not_run", False) is halts


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize(
    "reverify, manifest, code_owed",
    [
        ({"status_after": "pass"}, {"test_targets": []}, True),
        ({"status_after": None}, {"test_targets": ["test/x.test.ts"]}, True),
        ({"status_after": None}, {"test_targets": [], "no_test_target": {"reason": "r"}}, True),
        ({"status_after": None}, {"test_targets": []}, False),
    ],
)
def test_a_selected_or_explained_or_non_code_run_is_not_halted(reverify, manifest, code_owed):
    assert _tests_not_run(reverify, manifest, code_owed)["halted"] is None


def _node_json(source: str):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    proc = subprocess.run([node, "-"], input=source, capture_output=True, text=True, timeout=30, **no_console_creationflags())
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


_FD_ERR = {"symbol": "decode_literal", "source_path": "pkg/lit.py"}


def _review_zero_halt(cause: str, import_error: dict | None) -> dict:
    reverify = {"tests_run": 0, "status_before": "indeterminate", "zero_run_cause": cause}
    if import_error is not None:
        reverify["import_error"] = import_error
    return _node_json(
        f"let _halted = null; const _runId = 'r'; const _sizingRel = null; let _reviewReverify = {json.dumps(reverify)};\n"
        + ask_compose._review_test_infra_halt_js(None)
        + "\nconsole.log(JSON.stringify(_halted));\n"
    )


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_review_zero_run_foreign_dependency_halts_by_name_and_says_a_refire_repeats_it():
    halted = _review_zero_halt(ask_compose.ZERO_RUN_FOREIGN_DEPENDENCY, _FD_ERR)

    assert halted["halted"] == ask_compose.FOREIGN_DEPENDENCY_HALT != "test_infra_failure"
    assert halted["next_action"].startswith("Land the uncommitted pkg/lit.py first, then resume: ")
    assert "decode_literal" in halted["detail"] and "a resume repeats this halt" in halted["detail"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_review_zero_run_foreign_dependency_without_source_path_still_halts_by_name():
    halted = _review_zero_halt(ask_compose.ZERO_RUN_FOREIGN_DEPENDENCY, None)

    assert halted["halted"] == ask_compose.FOREIGN_DEPENDENCY_HALT


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("cause", ["engine-root-unset", "import-error", "collection-failure"])
def test_review_zero_run_with_any_other_cause_still_halts_test_infra_failure(cause):
    assert _review_zero_halt(cause, _FD_ERR)["halted"] == "test_infra_failure"


def _review_halt_for(reverify: dict):
    return _node_json(
        f"let _halted = null; const _runId = 'r'; const _sizingRel = null; let _reviewReverify = {json.dumps(reverify)};\n"
        + ask_compose._review_test_infra_halt_js(None)
        + "\nconsole.log(JSON.stringify(_halted));\n"
    )


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_review_zero_run_import_error_halt_detail_carries_the_first_line_of_the_import_error_text():
    text = "ModuleNotFoundError: No module named x\n" + "Traceback tail " * 40
    halted = _review_halt_for({"tests_run": 0, "status_before": "indeterminate", "zero_run_cause": "import-error",
                               "import_error_text": text})

    assert halted["halted"] == "test_infra_failure"
    assert halted["detail"] == "review reverify ran zero tests (import-error): ModuleNotFoundError: No module named x"


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_review_zero_run_import_error_text_is_capped_and_absent_text_leaves_detail_unchanged():
    long = _review_halt_for({"tests_run": 0, "status_before": "indeterminate", "zero_run_cause": "import-error",
                             "import_error_text": "E" * 900})
    assert len(long["detail"]) == len("review reverify ran zero tests (import-error): ") + 300

    for extra in ({}, {"import_error_text": ""}, {"import_error_text": "   "}):
        halted = _review_halt_for({"tests_run": 0, "status_before": "indeterminate", "zero_run_cause": "import-error", **extra})
        assert halted["detail"] == "review reverify ran zero tests (import-error)"


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_review_green_in_place_rerun_with_leg_retried_does_not_halt():
    halted = _review_halt_for({"tests_run": 12, "status_before": "indeterminate", "zero_run_cause": "import-error",
                               "leg_retried": {"first_cause": "import-error"},
                               "import_error_text": "ModuleNotFoundError: No module named x"})

    assert halted is None


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize(
    "cause, kind",
    [(ask_compose.ZERO_RUN_FOREIGN_DEPENDENCY, ask_compose.FOREIGN_DEPENDENCY_HALT), ("collection-failure", "test_infra_failure")],
)
def test_verify_zero_run_routes_the_foreign_dependency_cause_only(cause, kind):
    snippet = ask_compose._test_verdict_empty_halt_js(None).replace("TEST_GUARD", "true")
    test_result = {"status": "error", "sidecar_path": "a.md", "tests_run": 0, "zero_run_cause": cause, "import_error": _FD_ERR}
    halted = _node_json(
        f"const _testRan = () => {ask_compose._TEST_RAN_JS};\n"
        f"let _halted = null; const _runId = 'r'; const _sizingRel = null; let _testResult = {json.dumps(test_result)};\n"
        + snippet + "\nconsole.log(JSON.stringify(_halted));\n"
    )

    assert halted["halted"] == kind
    if kind == ask_compose.FOREIGN_DEPENDENCY_HALT:
        assert halted["next_action"].startswith("Land the uncommitted pkg/lit.py first, then resume: ")
        assert "a resume repeats this halt until pkg/lit.py lands" in halted["detail"]


_RO_LEAD = "run-owned collection failure: tests/test_new.py; test collection failed: boom"


def test_run_owned_collection_halt_constants_mirror_the_overlay_cause():
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    assert ask_compose.RUN_OWNED_COLLECTION_CAUSE == cov.ZERO_RUN_OWNED_COLLECTION
    assert ask_compose.RUN_OWNED_COLLECTION_HALT != "test_infra_failure"


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_review_zero_run_run_owned_collection_failure_halts_by_name_and_says_fix_the_file():
    reverify = {"tests_run": 0, "status_before": "indeterminate", "zero_run_cause": ask_compose.RUN_OWNED_COLLECTION_CAUSE,
                "reverify_error": _RO_LEAD}
    halted = _node_json(
        f"let _halted = null; const _runId = 'r'; const _sizingRel = null; let _reviewReverify = {json.dumps(reverify)};\n"
        + ask_compose._review_test_infra_halt_js(None) + "\nconsole.log(JSON.stringify(_halted));\n"
    )

    assert halted["halted"] == ask_compose.RUN_OWNED_COLLECTION_HALT != "test_infra_failure"
    assert "tests/test_new.py" in halted["detail"]
    assert halted["next_action"].startswith("Fix tests/test_new.py so it collects; the engine re-runs the leg and resumes this paused run itself (")


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_review_zero_run_run_owned_collection_failure_without_a_named_path_still_halts_by_kind():
    halted = _review_zero_halt(ask_compose.RUN_OWNED_COLLECTION_CAUSE, None)

    assert halted["halted"] == ask_compose.RUN_OWNED_COLLECTION_HALT
    assert "the run-owned file named in detail" in halted["next_action"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_verify_zero_run_run_owned_collection_failure_routes_to_its_own_halt():
    snippet = ask_compose._test_verdict_empty_halt_js(None).replace("TEST_GUARD", "true")
    test_result = {"status": "error", "sidecar_path": "a.md", "tests_run": 0,
                   "zero_run_cause": ask_compose.RUN_OWNED_COLLECTION_CAUSE, "first_setup_error": _RO_LEAD}
    halted = _node_json(
        f"const _testRan = () => {ask_compose._TEST_RAN_JS};\n"
        f"let _halted = null; const _runId = 'r'; const _sizingRel = null; let _testResult = {json.dumps(test_result)};\n"
        + snippet + "\nconsole.log(JSON.stringify(_halted));\n"
    )

    assert halted["halted"] == ask_compose.RUN_OWNED_COLLECTION_HALT
    assert "tests/test_new.py" in halted["detail"] and halted["next_action"].startswith("Fix tests/test_new.py")


def test_composed_reverify_block_records_both_relay_catches_after_the_recorder_is_defined():
    script = _compose()
    assert script.index("function _testRelayRecord(") < script.index("_testRelayRecord('review.reverify.host_test_leg', error)")
    assert "_testRelayRecord('review:coordinator:test-runner', e)" in script


def test_base_measure_keeps_remeasuring_past_the_old_single_retry_while_the_error_changes(monkeypatch):
    from coordinator_core.ops import review_reverify as rr
    from coordinator_core.ops import reverify_base_measure as rbm

    answers = [(set(), set(), "export timeout"), (set(), set(), "worktree busy"),
               (set(), set(), "disk full"), ({"a"}, {"b"}, None)]
    calls: list = []
    monkeypatch.setattr(rr.time, "sleep", lambda _s: None)
    monkeypatch.setattr(rbm, "measure_ids", lambda *a, **k: calls.append(a) or answers[len(calls) - 1])

    assert rr._measure_retrying("c" * 40, ["a", "b"], Path(".")) == ({"a"}, {"b"}, None)
    assert len(calls) == 4


def test_base_measure_holds_on_an_identical_repeated_error_instead_of_looping(monkeypatch):
    from coordinator_core.ops import review_reverify as rr
    from coordinator_core.ops import reverify_base_measure as rbm

    calls: list = []
    monkeypatch.setattr(rr.time, "sleep", lambda _s: None)
    monkeypatch.setattr(rbm, "measure_ids", lambda *a, **k: calls.append(a) or (set(), set(), "still down"))

    assert rr._measure_retrying("c" * 40, ["a"], Path("."))[2] == "still down"
    assert len(calls) == 2


def test_tests_not_run_check_follows_the_reconcile_in_the_script():
    script = _compose()
    assert script.index(ask_compose._WAVE_DIFF_RECONCILE_JS) < script.index(ask_compose._TESTS_NOT_RUN_JS)


_UNDECLARED_REVERIFY = {
    "tests_run": 0,
    "status_before": "indeterminate",
    "status_after": "error",
    "zero_run_cause": "test-runner-undeclared",
    "failing_detail": [{"node_id": "test_leg_run", "message": ask_compose.MISSING_DECLARATION}],
}


def test_the_undeclared_halt_kind_and_cause_are_the_runner_module_values():
    assert ask_compose.HALT_TEST_RUNNER_UNDECLARED == "test_runner_undeclared"
    assert ask_compose.ZERO_RUN_UNDECLARED == "test-runner-undeclared"


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_undeclared_runner_halts_test_runner_undeclared_with_the_missing_declaration_not_test_infra_failure():
    halted = _review_halt_for(_UNDECLARED_REVERIFY)

    assert halted["halted"] == ask_compose.HALT_TEST_RUNNER_UNDECLARED
    assert "fast_test_cmd" in halted["reason"] and "package.json" in halted["reason"]
    assert halted["run_id"] == "r"


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_undeclared_runner_halts_before_tests_not_run_on_an_empty_selection():
    out = _tests_not_run(_UNDECLARED_REVERIFY, {"test_targets": []})

    assert out["halted"]["halted"] == ask_compose.HALT_TEST_RUNNER_UNDECLARED
    assert "tests_not_run" not in out["rv"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_js_runner_reverify_that_ran_tests_halts_neither_undeclared_nor_tests_not_run():
    rv = {"status_before": "pass", "status_after": "pass", "tests_run": 9, "failing": []}

    assert _tests_not_run(rv, {"test_targets": []})["halted"] is None
    assert _review_halt_for(rv) is None


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_python_zero_run_still_halts_test_infra_failure():
    assert _review_zero_halt("import-error", None)["halted"] == "test_infra_failure"


def test_the_undeclared_branch_precedes_every_infra_halt_in_the_review_block():
    js = ask_compose._review_test_infra_halt_js(None)
    assert js.index(ask_compose.HALT_TEST_RUNNER_UNDECLARED) < js.index("'test_infra_failure'")
    assert js.index(ask_compose.HALT_TEST_RUNNER_UNDECLARED) < js.index(ask_compose.HALT_REVIEW_SCOPE_EMPTY)
    assert ask_compose._TESTS_NOT_RUN_JS.index(ask_compose.HALT_TEST_RUNNER_UNDECLARED) < ask_compose._TESTS_NOT_RUN_JS.index(
        ask_compose.HALT_TESTS_NOT_RUN
    )


def test_every_join_and_the_halt_re_measure_the_reverify_sample() -> None:
    script = _compose()
    assert "const _joinReverify = async () => _remeasureReverify(await " in script
    assert script.count("engineOp('review.reverify.changed_since'") == 1
    assert script.index("const _remeasureReverify") < script.index("const _joinReverify")
    halt = ask_compose._review_blocked_halt_js(None)
    assert halt.index("_reviewReverify = await _remeasureReverify(_reviewReverify)") < halt.index("_rvFailing")
    assert "if (!_halted) await _reviewBlockedHalt();" in halt
    assert "_r.test.sample = _smp" in ask_compose._REVIEW_RECOVER_JS
    assert "sample: rv.sample" not in ask_compose._REVIEW_RECOVER_JS


def _run_remeasure(changed_rounds, reverify_results) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    source = (
        "const logs = []; const log = (m) => logs.push(m); const _runId = 'r1';\n"
        "const _errLimitText = () => null; const _USAGE_LIMIT_RE = /^$/; const _haltOnUsageLimit = () => {}; const _testRelayRecord = () => {};\n"
        f"const rounds = {json.dumps(changed_rounds)}; const results = {json.dumps(reverify_results)};\n"
        "let calls = 0; let runs = 0;\n"
        "const engineOp = async (op, p) => { if (op !== 'review.reverify.changed_since') throw new Error(op); return { changed: rounds[Math.min(calls++, rounds.length - 1)] }; };\n"
        "const _runReverify = async () => results[Math.min(runs++, results.length - 1)];\n"
        + ask_compose._REMEASURE_REVERIFY_JS
        + "\n(async () => { const out = await _remeasureReverify({ failing: ['a'], sample: { 'p.py': 'h0' }, foreign_attributed: [{ node_id: 'x' }] });\n"
        "console.log(JSON.stringify({ out, logs, calls, runs })); })();\n"
    )
    proc = subprocess.run(
        [node, "-"], input=source, capture_output=True, text=True, timeout=30, **no_console_creationflags()
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.spawns_process
def test_an_unchanged_sample_keeps_the_reverify_and_runs_nothing() -> None:
    got = _run_remeasure([[]], [{"failing": [], "sample": {"p.py": "h1"}}])
    assert got["runs"] == 0 and got["out"]["failing"] == ["a"] and "stale_sample" not in got["out"]


@pytest.mark.spawns_process
def test_a_changed_own_path_re_runs_the_reverify_and_carries_foreign_fields() -> None:
    got = _run_remeasure([["p.py"], []], [{"failing": [], "sample": {"p.py": "h1"}}])
    assert got["runs"] == 1 and got["out"]["failing"] == [] and got["out"]["sample"] == {"p.py": "h1"}
    assert got["out"]["foreign_attributed"] == [{"node_id": "x"}]
    assert got["logs"] == ["review reverify re-measured after own write: p.py"]


@pytest.mark.spawns_process
def test_a_tree_still_changing_after_two_re_runs_is_marked_stale_never_green() -> None:
    got = _run_remeasure([["p.py"]], [{"failing": [], "sample": {"p.py": "h1"}}])
    assert got["runs"] == 2 and got["out"]["stale_sample"] == ["p.py"]
