"""The roster's exit-criterion judge rides inside the one warp-ask Verify agent on every arm."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs
from coordinator_core.ops.dispatch_emit.run_truth_contract import ARM_ROADMAP, ARMS
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _JUDGE_KW, _compose
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import stage_root  # noqa: F401
from coordinator_core.ops.review_mint.roster import EMIT_ROUTE_PLAN
from coordinator_core.win_portability import no_console_creationflags


#: The roadmap arm composes no Verify leg (it halts at a roadmap), so it rosters no judge.
VERIFY_ARMS = tuple(a for a in ARMS if a != ARM_ROADMAP)


def _real_roster_kw() -> dict:
    fragment, schemas = _load_review_inputs(EMIT_ROUTE_PLAN)
    return {"review_roster_fragment": fragment, "review_stage_schemas": schemas}


def _verify_leg(script: str) -> str:
    assert script.count("label: 'verify'") == 1
    return script[script.index("label: 'verify'") :]


def _assert_judge_in_verify(script: str) -> None:
    _verify_leg(script)
    assert "(3) VERDICT." in script
    assert "`judge`" in script
    assert "_falsifierResult = (_verify && _verify.judge) ? " in script
    assert "unjudged: verify leg returned no verdict" in script
    assert "_reconcileJudged();" in script


def test_split_carries_the_judge_flag_and_redeclares_the_verify_call(monkeypatch):
    from coordinator_core.ops.dispatch_emit import ask_compose_split, prompt_fragments

    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    staged = {}
    script = _compose(
        prompt=None, sizing_rel="state/sizings/x.yaml", in_run_commit=True, xs_minimal=False,
        staged_out=staged, **_JUDGE_KW,
    )
    # Fill the parent so verify and the retry land in different children.
    split = ask_compose_split.split_over_cap(
        "void '" + "x" * 230_000 + "';\n" + script, staged, "state/warp/run-1", repo_root="REPO", cap=364_000,
    )
    first, second = split.children.values()
    manifest, _ = json.JSONDecoder().raw_decode(split.parent.split("const _PHASE_MANIFEST = ", 1)[1])
    before, after = manifest["children"]
    flag = re.search(r"([\w$]+)=!![\w$]+\?\.judge;", first)
    call = re.search(r"rv=await ([\w$]+)\(\)", second)
    assert flag and call
    assert flag[1] in before["carried_out"] and flag[1] in after["carried_in"]
    assert f"if({flag[1]})" in second
    for child in (first, second):
        assert f"const {call[1]}=()=>agent(" in child
    for phase in manifest["children"]:
        assert call[1] not in phase["carried_out"] + phase["carried_in"]


def test_staging_keeps_doc_authority_and_exact_test_id_instructions(monkeypatch):
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    staged = {}
    script = _compose(
        prompt=None, sizing_rel="state/sizings/x.yaml", in_run_commit=True, xs_minimal=False,
        staged_out=staged, **_JUDGE_KW,
    )
    assert "_manifest.doc_writes" in script and "goes in stale_docs, unedited." in script
    for instruction in ("(a) Update every path", "For a test-only gap, put the exact failing pytest node ID"):
        parts = [name for name, body in staged.items() if instruction in body]
        assert parts and any(name in script for name in parts)


@pytest.mark.parametrize("arm", VERIFY_ARMS)
def test_a_judge_rostered_run_judges_inside_the_verify_agent_on_every_arm(monkeypatch, arm):
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    script = _compose(prompt=None, sizing_rel="state/sizings/x.yaml", xs_minimal=False, **_JUDGE_KW)
    _assert_judge_in_verify(script)
    assert "agentType: 'coordinator:criterion-judge'" not in script


@pytest.mark.parametrize("arm", VERIFY_ARMS)
def test_the_unjudged_side_stays_unjudged_on_every_arm(monkeypatch, arm):
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    script = _compose(prompt=None, sizing_rel="state/sizings/x.yaml")
    assert "_falsifierResult" not in script
    assert "_reconcileJudged();" not in script


@pytest.mark.parametrize("arm", VERIFY_ARMS)
def test_the_shipped_roster_judge_rides_the_verify_agent_on_every_arm(monkeypatch, arm):
    try:
        kw = _real_roster_kw()
    except Exception as exc:  # DoE roster not installed on this box
        pytest.skip(f"shipped roster unloadable: {exc}")
    judge_stages = [s for s in kw["review_roster_fragment"]["execute_review"]["stages"] if s.get("kind") == "judge"]
    assert len(judge_stages) == 1 and judge_stages[0]["agents"], "shipped roster declares no judge"
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    script = _compose(prompt=None, sizing_rel="state/sizings/x.yaml", xs_minimal=False, **kw)
    _assert_judge_in_verify(script)


_PM_WORDS = "pfft, I outrank the APM.  we publish."


def _register_with_pm_verbatim(monkeypatch):
    register = {
        "rows": [
            {"id": "R1", "anchor": "pm_verbatims", "source_text": _PM_WORDS},
            {"id": "R2", "anchor": "plan-row:C1", "source_text": "a lever the plan wrote"},
        ]
    }
    monkeypatch.setattr(ask_compose, "load_sizing_effective", lambda *_: {"requirement_register": register})


@pytest.mark.parametrize("arm", VERIFY_ARMS)
@pytest.mark.parametrize("prior_run_ids", [(), ("halted-predecessor",)], ids=["fresh", "refire"])
def test_every_judge_dispatch_carries_the_recorded_pm_verbatim_not_the_lever_text(monkeypatch, arm, prior_run_ids):
    _register_with_pm_verbatim(monkeypatch)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    script = _compose(prompt=None, sizing_rel="state/sizings/x.yaml", prior_run_ids=prior_run_ids, xs_minimal=False, **_JUDGE_KW)
    verify = _verify_leg(script)
    assert f"PM verbatim (R1):\\n{_PM_WORDS}" in script
    assert "a lever the plan wrote" not in verify
    assert "pm-intent.md" in script and "relayed-ask.md" in script and "requirements.md" in script


def test_the_judge_carries_no_pm_verbatim_block_when_the_sizing_holds_none(monkeypatch):
    monkeypatch.setattr(ask_compose, "load_sizing_effective", lambda *_: {"requirement_register": {"rows": []}})
    script = _compose(prompt=None, sizing_rel="state/sizings/x.yaml", **_JUDGE_KW)
    assert "PM verbatim (" not in script


def _fold(falsifier: dict, test_result: dict) -> dict:
    """Run the composed verdict fold in node: the verdict that reaches `_criterionOpen`."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    source = (
        f"let _falsifierResult = {json.dumps(falsifier)};\n"
        f"let _testResult = {json.dumps(test_result)};\n"
        + ask_compose._criterion_latest_test_reconcile_js()
        + "\nconst _criterionOpen = !!(_falsifierResult && _falsifierResult.status === 'not_met');\n"
        "console.log(JSON.stringify({ falsifier: _falsifierResult, criterionOpen: _criterionOpen }));\n"
    )
    proc = subprocess.run(
        [node, "-"], input=source, capture_output=True, text=True, timeout=30, **no_console_creationflags()
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_a_staged_new_run_file_is_overlaid_so_review_never_halts_on_tests_green_on_disk(monkeypatch, tmp_path):
    """A staged-new run test is overlaid onto the clean tree; a path HEAD holds is never overlaid."""
    from coordinator_core.git import git_state
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    for rel in ("t/test_new.py", "t/test_held.py"):
        (tmp_path / rel).parent.mkdir(exist_ok=True)
        (tmp_path / rel).write_text("")
    monkeypatch.setattr(cov, "_own_write_set", lambda *_: frozenset({"t/test_new.py", "t/test_held.py"}))
    monkeypatch.setattr(cov, "_printed_writes", lambda *_: [])
    monkeypatch.setattr(cov, "_ls_tree", lambda *_: [])
    monkeypatch.setattr(git_state, "head_blobs", lambda _r, paths: {p: (0o100644, "x") for p in paths if p == "t/test_held.py"})
    assert cov.own_untracked_writes(tmp_path, "run", "sha") == ["t/test_new.py"]


_GREEN = {"status": "pass"}
_MET = {"status": "met", "reason": "all clauses observed"}
_NODE_ID = "coordinator_core/tests/test_x.py::test_probe"


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("red", ["SCOPE_SMALLER_THAN_REQUIREMENT", "REQUIREMENT_SCOPE_UNDECLARED"])
def test_a_met_over_a_red_coverage_leaves_the_criterion_open_for_refire_or_halt(red):
    out = _fold({**_MET, "coverage": {"verdict": red, "missed_sites": ["a/b.py"]}}, _GREEN)
    assert out["falsifier"]["status"] == "not_met" and out["criterionOpen"] is True
    assert red in out["falsifier"]["reason"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_met_over_an_uncheckable_coverage_stands():
    out = _fold({**_MET, "coverage": {"verdict": "UNCHECKABLE"}}, _GREEN)
    assert out["falsifier"]["status"] == "met" and out["criterionOpen"] is False


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_met_over_a_covered_instrument_still_closes():
    out = _fold({**_MET, "coverage": {"verdict": "COVERED"}}, _GREEN)
    assert out["falsifier"]["status"] == "met" and out["criterionOpen"] is False
    assert _fold(_MET, _GREEN)["criterionOpen"] is False


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize(
    "falsifier",
    [
        {"status": "not_met", "failing": [_NODE_ID], "reason": "SCOPE_SMALLER_THAN_REQUIREMENT: misses a/b.py"},
        {"status": "not_met", "failing": [_NODE_ID], "reason": "x", "coverage": {"verdict": "UNCHECKABLE"}},
    ],
    ids=["reason-names-it", "coverage-names-it"],
)
def test_an_uncovered_not_met_is_never_reconciled_to_met_by_a_later_green_test(falsifier):
    out = _fold(falsifier, _GREEN)
    assert out["falsifier"]["status"] == "not_met" and out["criterionOpen"] is True


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_an_ordinary_not_met_with_failing_tests_is_still_reconciled_by_a_later_green_test():
    out = _fold({
        "status": "not_met", "failing": [_NODE_ID], "reason": "76 scoped tests still fail",
        "clauses": [{"status": "not_met", "observed_ref": _NODE_ID}],
    }, _GREEN)
    assert out["falsifier"]["status"] == "met" and out["criterionOpen"] is False


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("falsifier", [None, {"verdict": "pass", "output_anchor": "ok"}])
@pytest.mark.parametrize("pm_words", [True, False, "live"])
def test_composed_judge_rules_keep_pm_clauses_open(monkeypatch, pm_words, falsifier):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    monkeypatch.setattr(ask_compose, "_pm_verbatim_row_ids", lambda *_: ["R1"] if pm_words is True else [])
    script = _compose(**_JUDGE_KW)
    pm = next(line for line in script.splitlines() if "const _pmVerbatimIds =" in line)
    wrapper = "\n".join(line for line in script.splitlines() if line.strip().startswith(
        ("const _rawJR =", "const _judgeRules =", "const _rememberPM =")
    ))
    judge = {
        "status": "not_met", "observed": ["observed"], "reason": "waiting on callers",
        "clauses": [{"status": "met"}],
        "withheld_clauses": [{"clause": "callers switched", "rows": ["C12"], "register_rows": ["R1"]}],
    }
    if falsifier is not None:
        judge["falsifier"] = falsifier
    live = {"items": [{"id": "R1", "anchor": "pm_verbatims turn 2#method-step:x/y"}]} if pm_words == "live" else {}
    source = (
        "const log = () => {};\n" + pm + "\n" + wrapper
        + f"\nconsole.log(JSON.stringify(_judgeRules({json.dumps(judge)}, ['C12'], {json.dumps(live)})));"
    )
    proc = subprocess.run(
        [node, "-"], input=source, capture_output=True, text=True, timeout=30, **no_console_creationflags()
    )
    assert proc.returncode == 0, proc.stderr
    verdict = json.loads(proc.stdout)
    assert verdict["status"] == ("not_met" if pm_words else "met")
    assert verdict["judge_status"] == "not_met"
    assert verdict["withheld_clauses"] == judge["withheld_clauses"]


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize(
    "reconciled, clauses, falsifier, status",
    [
        (["R1"], [{"status": "met"}], {"verdict": "pass"}, "met"),
        (["PM"], [{"status": "met"}], {"verdict": "pass"}, "not_met"),
        (["R2"], [{"status": "met"}], {"verdict": "pass"}, "not_met"),
        ([], [{"status": "met"}], {"verdict": "pass"}, "not_met"),
        (["R1"], [], {"verdict": "pass"}, "not_met"),
        (["R1"], None, {"verdict": "pass"}, "not_met"),
        (["R1"], [None], {"verdict": "pass"}, "not_met"),
        (["R1"], [{"status": "met"}], None, "met"),
        (["R1"], [{"status": "met"}], {"verdict": "fail"}, "not_met"),
    ],
)
def test_composed_ledger_reconcile_requires_delivery_and_met_clauses(reconciled, clauses, falsifier, status):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    script = _compose(**_JUDGE_KW)
    fragment = script.split("    const _reconcileJudged = ", 1)[1].split("    _reconcileJudged();", 1)[0]
    verdict = {"status": "not_met", "reason": "initial gap", "clauses": clauses, "falsifier": falsifier}
    if reconciled == ["R2"]:
        verdict["withheld_clauses"] = [{"rows": ["C12"], "register_rows": ["PM"]}]
    source = (
        f"let _falsifierResult = {json.dumps(verdict)};"
        f"const _reconciled = {json.dumps(reconciled)}, _pmVerbatimIds = ['PM'], "
        "_ledger = {items: [{id: _reconciled[0] || 'R1', status: 'met'}]};"
        "const _reconcileJudged = " + fragment
        + "_reconcileJudged(); console.log(JSON.stringify(_falsifierResult));"
    )
    proc = subprocess.run(
        [node, "-"], input=source, capture_output=True, text=True, timeout=30, **no_console_creationflags()
    )
    assert proc.returncode == 0, proc.stderr
    settled = json.loads(proc.stdout)
    assert settled["status"] == status
    if status == "not_met":
        assert settled == verdict
    else:
        assert settled["original_reason"] == verdict["reason"]


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("case,retry,closed", [
    ("mixed", False, False),
    ("exact", True, True),
    ("variant", True, True),
    ("silent", True, False),
    ("unchanged", True, False),
    ("withheld", False, False),
    ("unreachable", False, False),
])
def test_composed_refire_rejudges_only_test_failures(monkeypatch, stage_root, tmp_path, case, retry, closed):
    from coordinator_core.ops.dispatch_emit.ask_contract import write_run_outcome
    from coordinator_core.ops.dispatch_emit.terminal_commit_params_channel import prompt_params
    from coordinator_core.ops.dispatch_emit.tests._node_support import payload_file
    from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_all_landed_ledger import (
        _BLITZ_FN, _DISK, _LANDED, _MET as met_ledger, _NODE_PROGRAM, _RESUME, _SIZING, _TOKEN,
        _gate_reply, readers_cfg, stage_reply,
    )

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    resume = {**_RESUME, "inline_review": {"criterion": {"status": "not_met", "reason": "stale result"}}}
    gate = {
        **_gate_reply(resume),
        "stage_reply": stage_reply({**_DISK, "test_targets": ["test_x.py"]}),
    }
    script = ask_compose.compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel=_SIZING, run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub",
        script_path="scratch/warp/x.mjs", in_run_commit=True, gate_reply=gate, **_JUDGE_KW,
    )
    prior = {
        "status": "not_met", "failing": [_NODE_ID], "reason": "initial failure",
        "clauses": [{"clause": "test passes", "status": "not_met", "observed_ref": _NODE_ID}],
    }
    if case not in {"mixed", "exact"}:
        prior["clauses"][0]["observed_ref"] = "pytest " + _NODE_ID
    if case == "withheld":
        prior["withheld_clauses"] = [{"rows": ["C12"], "clause": "await sibling"}]
    if case == "unreachable":
        prior["reachability"] = {"unreachable": ["run.py"]}
    if case == "mixed":
        prior["clauses"].append({"clause": "outside dependency", "status": "not_met"})
    fresh = {
        "status": "met", "reason": "fresh judge", "observed": ["test passed"],
        "clauses": [{"clause": "test passes", "status": "met", "observed_ref": _NODE_ID}],
        "falsifier": {"verdict": "not_present", "output_anchor": ""},
    }
    test_result = {
        "status": "pass", "tests_run": 1, "tests_failed": 0, "summary": "1 passed", "sidecar_path": "test.md",
    }
    cfg = {
        "token": _TOKEN, "verify": {**met_ledger, "judge": prior}, "fresh": {**met_ledger, "judge": fresh},
        "commit": _LANDED, **readers_cfg(),
        "replies": {
            "gate": gate, "gate-stage": gate, "late-rows-read": {"late_rows": []},
            "verify-tests": test_result, "overlay-verify": {"exit_code": 0},
        },
    }
    if case == "silent":
        cfg["fresh"] = None
    elif case == "unchanged":
        cfg["fresh"] = cfg["verify"]
    program = _NODE_PROGRAM.replace(
        "if (label === 'verify') return cfg.verify;",
        "if (label === 'verify') return String(prompt).includes('Judge the criterion again') ? cfg.fresh : cfg.verify;",
    ).replace("'phase', 'workflow', src", "'phase', 'workflow', 'log', src").replace(
        "() => {}, workflow)", "() => {}, workflow, () => {})"
    )
    proc = subprocess.run(
        [node, "-"], input=program, capture_output=True, text=True, encoding="utf-8", timeout=30,
        env={**os.environ, "SRC_FILE": payload_file(script), "CFG": json.dumps(cfg)}, **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    rejudges = [c for c in out["calls"] if c["label"] == "verify" and "Judge the criterion again" in c["prompt"]]
    assert len(rejudges) == int(retry)
    assert (out["result"]["halted_by"] or {}).get("halted") == (
        None if closed else "criterion_not_met"
    ), (out["result"]["halted_by"], [c["label"] for c in out["calls"]])
    landing = next(c for c in out["calls"] if c["label"] == ("commit" if closed else "halt-commit"))
    params = prompt_params(landing["prompt"])
    assert params is not None
    outcome = params["run_outcome"] if not closed else {"inline_review": params["inline_review"]}
    path = write_run_outcome(tmp_path, "run-1", outcome)
    criterion = json.loads(path.read_text(encoding="utf-8"))["inline_review"]["criterion"]
    recorded = criterion["judge_at_verification"]
    if not closed:
        assert criterion["status"] == "not_met" and criterion["reason"] == prior["reason"]
        assert recorded["judge_status"] == prior["status"]
    else:
        assert criterion["status"] == "met" and criterion["reason"] == fresh["reason"]
        assert recorded["judge_status"] == fresh["status"]
        assert recorded["test_reconciliation"]["original_status"] == prior["status"]
        assert recorded["test_reconciliation"]["original_reason"] == prior["reason"]
        evidence = recorded["test_reconciliation"]
        if case == "exact":
            assert evidence["reason"].startswith("later test result pass")
            assert evidence["clauses"][0]["reconciled_from"] == "not_met"
        else:
            assert evidence["clauses"] == prior["clauses"]
            assert "rejudge" in evidence["reason"]


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("remaining", [[], ["README.md"]])
def test_normalise_ledger_keeps_a_pm_verbatim_row_not_met(monkeypatch, remaining):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    monkeypatch.setattr(ask_compose, "_pm_verbatim_row_ids", lambda *_: ["R1"])
    script = _compose(in_run_commit=True, **_JUDGE_KW)
    pm = next(line for line in script.splitlines() if "const _pmVerbatimIds =" in line)
    remember = next((line for line in script.splitlines() if "const _rememberPM =" in line), "")
    start = script.index("const _reconciled = [];")
    end = script.index("_normaliseLedger();", start) + len("_normaliseLedger();")
    items = [
        {"id": rid, "status": "not_met", "remaining": remaining, "evidence": "observed"}
        for rid in ("R1", "R2")
    ]
    source = (
        pm + "\n" + remember + "\nconst _resumeNoDelta = false, _preHaltCredit = false, _testResult = {status: 'pass'};\n"
        "const _manifest = {doc_writes: ['README.md']}, _docs = {doc_paths: ['README.md']};\n"
        f"const _ledger = {{items: {json.dumps(items)}}};\n" + script[start:end]
        + "\nconst first = JSON.stringify([_pmVerbatimIds, _ledger.items, _reconciled]);"
        "\n_normaliseLedger(); console.log(JSON.stringify([JSON.parse(first), _reconciled]));"
    )
    proc = subprocess.run(
        [node, "-"], input=source, capture_output=True, text=True, timeout=30, **no_console_creationflags()
    )
    assert proc.returncode == 0, proc.stderr
    (pm_ids, rows, reconciled), rechecked = json.loads(proc.stdout)
    assert pm_ids == ["R1"]
    assert rows[0] == items[0]
    assert rows[1]["status"] == "met"
    assert reconciled == (["R2"] if remaining else [])
    assert rechecked == []
