"""The XS lane composes its own minimal script: one executor agent() site from the lane helper, one code-reviewer site, no other leg, under the runner cap."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, xs_scout_values
from coordinator_core.ops.dispatch_emit.op import _dispatch_emit
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.fanout_cost import AGENT_CALL_RE, read_fanout
from coordinator_core.ops.dispatch_emit.lane_agent_opts import HEAVY_AGENT_TYPES, lane_agent_opts, lane_agent_opts_js
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_ask_xs_route_bound_regression import _FIXTURE, xs_bound_violations

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_RUNNER_CAP = 524288
#: invariant: the xs script's agent( sites: the executor, one code-reviewer, the stage read (two sites), the ledger replan and the halt commit.
_XS_SITES = 6
#: the same script composed without an in-run commit tail (a native fire): it carries no halt-commit site.
_XS_SITES_NO_COMMIT_TAIL = _XS_SITES - 1
#: a native fire with writes keeps verify-tests and commit as agents on top of the headless sites.
_XS_SITES_NATIVE = _XS_SITES + 2
#: sites the agent estimate leaves out: only a halt or a refire dispatches the ledger replan and the halt commit.
_XS_OFF_PATH = 2
#: legs whose only route is the headless runner's engineOp; a native XS script refuses none of them.
_ENGINE_OP_GATED_LEGS = {"size", "size-retry", "size-reword", "footprint", "verify-tests", "commit", "halt-commit"}
_DISPATCHED_TYPE_RE = re.compile(r"""agentType:\s*(['"])([^'"]+)\1""")


def _compose(monkeypatch: pytest.MonkeyPatch, arm: str, **over) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    kw = dict(
        repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", script_path="x.mjs",
        in_run_commit=True, writes=["pkg/foo.py"], **REVIEW_KW,
    )
    kw.update(over)
    return compose_ask_script(**kw)


def _agent_sites(script: str) -> int:
    return len(AGENT_CALL_RE.findall(script))


def test_the_xs_script_has_its_executor_and_one_reviewer_site_and_reports_them(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _compose(monkeypatch, "xs")
    assert _agent_sites(script) == _XS_SITES
    fanout = read_fanout(script)
    assert fanout["expectedAgents"] == _XS_SITES - _XS_OFF_PATH


def test_the_xs_script_carries_the_ledger_replan_leg_and_its_claim_and_no_other_refused_leg_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _compose(monkeypatch, "xs")
    assert "Revise the plan at" in script
    assert "claim_register_rows: true" in script
    live_labels = {m for ln in script.splitlines() if AGENT_CALL_RE.search(ln) for m in re.findall(r"label:\s*'([^']+)'", ln)}
    assert "ledger-replan" in live_labels
    assert not {"ledger-late", "writes-replan", "blitz-review", "plan"} & live_labels


def test_the_xs_script_fits_under_the_runner_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    assert len(_compose(monkeypatch, "xs").encode("utf-8")) < _RUNNER_CAP


def test_a_full_arm_script_keeps_its_legs(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _compose(monkeypatch, "m_plus")
    assert _agent_sites(script) > _XS_SITES
    assert "_xsNoAgent" not in script
    assert read_fanout(script)["expectedAgents"] > _XS_SITES


def test_the_executor_opts_come_from_the_lane_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _compose(monkeypatch, "xs")
    assert lane_agent_opts_js("xs", "executor") in script
    opts = lane_agent_opts("xs", "executor")
    assert (opts["agentType"], opts["model"], opts["mcpServers"]) == ("coordinator:lean-editor", "sonnet", [])
    assert opts["tools"][:3] == ["Read", "Edit", "Bash"]


def test_a_guarded_surface_lifts_the_executor_to_opus(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _compose(monkeypatch, "xs", writes=["coordinator_core/hooks/guard_x.py"])
    assert lane_agent_opts_js("xs", "executor", guarded_surface=True) in script
    assert lane_agent_opts_js("xs", "executor") not in script


def test_the_only_heavy_agent_type_dispatched_is_the_one_code_reviewer(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _compose(monkeypatch, "xs")
    dispatched = [m.group(2) for m in _DISPATCHED_TYPE_RE.finditer(script)]
    assert "coordinator:lean-editor" in dispatched
    assert [t for t in dispatched if t in HEAVY_AGENT_TYPES] == ["coordinator:code-reviewer"]
    full = _compose(monkeypatch, "m_plus")
    assert {m.group(2) for m in _DISPATCHED_TYPE_RE.finditer(full)} & HEAVY_AGENT_TYPES


def test_every_other_leg_is_refused_by_name_and_the_commit_tail_and_ledger_check_stay(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _compose(monkeypatch, "xs")
    assert "_xsNoAgent(" in script
    assert "the XS minimal route dispatches only its executor" in script
    assert "dispatch.host_land_run" in script
    assert "_ledgerBlocking" in script
    assert "verify.host_test_leg" in script


def test_a_resume_script_keeps_the_full_legs(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _agent_sites(_compose(monkeypatch, "xs", resume_script=True)) > 1


def test_a_raw_ask_with_xs_scout_values_composes_the_minimal_script(monkeypatch: pytest.MonkeyPatch) -> None:
    values = {"tshirt": "XS", "intent": "x", "name": "x", "premise_provenance": "read", "premise_evidence": "e",
              "exit_criterion": "c", "writes": ["pkg/foo.py"]}
    monkeypatch.setattr(xs_scout_values, "xs_scout_values", lambda *_: values)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: None)
    script = compose_ask_script(
        repo_root="REPO", prompt="fix foo", sizing_rel=None, run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", script_path="x.mjs", **REVIEW_KW,
    )
    assert _agent_sites(script) == _XS_SITES_NO_COMMIT_TAIL
    assert "label: 'size'" not in script
    monkeypatch.setattr(xs_scout_values, "xs_scout_values", lambda *_: None)
    assert _agent_sites(compose_ask_script(
        repo_root="REPO", prompt="fix foo", sizing_rel=None, run_id="run-2", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", script_path="x.mjs", **REVIEW_KW,
    )) > _XS_SITES_NO_COMMIT_TAIL


def test_the_xs_ask_with_a_one_path_write_set_emits_one_agent(tmp_path, monkeypatch, capsys) -> None:
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n")
    values = {"tshirt": "XS", "intent": "add --model", "name": "ladder", "premise_provenance": "read", "premise_evidence": "e",
              "exit_criterion": "c", "writes": ["ladder/launcher.py"]}
    monkeypatch.setattr(xs_scout_values, "xs_scout_values", lambda *_: values)
    reply = _dispatch_emit({"ask": _FIXTURE["ask_text"], "repo_root": str(tmp_path), "headless_runner": True}, repo_root=tmp_path)
    assert xs_bound_violations(reply["fanout"]) == []
    assert reply["fanout"]["expectedAgents"] == _XS_SITES - _XS_OFF_PATH


def test_a_three_file_config_ask_replayed_with_xs_scout_values_stays_in_the_xs_bound(tmp_path, monkeypatch, capsys) -> None:
    # Synthetic stand-in for ask-20261210T174939-712ef6 (one new JSON settings file plus two tests), which the emit sized M at 76 agents / 4.1M tokens.
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n")
    values = {"tshirt": "XS", "intent": "add a settings file", "name": "settings", "premise_provenance": "read", "premise_evidence": "e",
              "exit_criterion": "c", "writes": ["config/new_settings.json", "tests/test_new_settings.py", "tests/test_new_settings_schema.py"]}
    monkeypatch.setattr(xs_scout_values, "xs_scout_values", lambda *_: values)
    ask = "Add one new JSON settings file config/new_settings.json plus two tests, tests/test_new_settings.py and tests/test_new_settings_schema.py."
    fanout = _dispatch_emit({"ask": ask, "repo_root": str(tmp_path), "headless_runner": True}, repo_root=tmp_path)["fanout"]
    assert xs_bound_violations(fanout) == []
    assert fanout["expectedAgents"] < 76


@pytest.mark.parametrize("headless", [True, False])
def test_dispatch_emit_composes_the_minimal_script_for_a_headless_and_a_native_fire(tmp_path, monkeypatch, headless) -> None:
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n")
    values = {"tshirt": "XS", "intent": "add --model", "name": "ladder", "premise_provenance": "read", "premise_evidence": "e",
              "exit_criterion": "c", "writes": ["ladder/launcher.py"]}
    monkeypatch.setattr(xs_scout_values, "xs_scout_values", lambda *_: values)
    params = {"ask": _FIXTURE["ask_text"], "repo_root": str(tmp_path), **({"headless_runner": True} if headless else {})}
    fanout = _dispatch_emit(params, repo_root=tmp_path)["fanout"]
    assert fanout["expectedAgents"] == (_XS_SITES if headless else _XS_SITES_NATIVE) - _XS_OFF_PATH
    assert xs_bound_violations(fanout) == []


def _raw_xs_compose(monkeypatch: pytest.MonkeyPatch, **over) -> str:
    values = {"tshirt": "XS", "intent": "x", "name": "x", "premise_provenance": "read", "premise_evidence": "e",
              "exit_criterion": "c", "writes": ["pkg/foo.py"]}
    monkeypatch.setattr(xs_scout_values, "xs_scout_values", lambda *_: values)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: None)
    return compose_ask_script(
        repo_root="REPO", prompt="fix foo", sizing_rel=None, run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", script_path="x.mjs",
        **REVIEW_KW, **over,
    )


def test_a_native_raw_xs_ask_holds_the_minimal_script_sites_and_no_refused_leg_call(monkeypatch: pytest.MonkeyPatch) -> None:
    native = _raw_xs_compose(monkeypatch, xs_minimal=True)
    assert _agent_sites(native) == _XS_SITES_NO_COMMIT_TAIL
    refused = set(re.findall(r"_xsNoLeg\('([^']+)'", native))
    assert not refused & {"blitz-stage-read", "ledger-replan", "halt-commit"}


def test_the_xs_script_halt_path_dispatches_a_real_halt_commit_and_never_refuses_it(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _compose(monkeypatch, "xs")
    assert "_xsNoLeg('halt-commit')" not in script
    assert "async function _commitHaltRecord()" in script
    live = [ln for ln in script.splitlines() if AGENT_CALL_RE.search(ln) and "label: 'halt-commit'" in ln]
    assert len(live) == 1 and "_commitHaltRecord" in live[0]
    other = _compose(monkeypatch, "xs", resume_script=True)
    assert "_xsNoLeg('halt-commit')" not in other and "label: 'halt-commit'" in other


def test_a_native_xs_emit_composes_no_engine_op_gated_leg_refusal(tmp_path, monkeypatch) -> None:
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n")
    values = {"tshirt": "XS", "intent": "add --model", "name": "ladder", "premise_provenance": "read", "premise_evidence": "e",
              "exit_criterion": "c", "writes": ["ladder/launcher.py"]}
    monkeypatch.setattr(xs_scout_values, "xs_scout_values", lambda *_: values)
    reply = _dispatch_emit({"ask": _FIXTURE["ask_text"], "repo_root": str(tmp_path)}, repo_root=tmp_path)
    script = Path(reply["path"]).read_text(encoding="utf-8")
    assert not set(re.findall(r"_xsNoLeg\('([^']+)'", script)) & _ENGINE_OP_GATED_LEGS
    assert any((tmp_path / "state" / "sizings").rglob("*.yaml"))


def test_a_non_xs_route_preference_or_em_size_never_takes_the_xs_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import route_preference as rp

    assert _agent_sites(_raw_xs_compose(monkeypatch, em_size="XS")) == _XS_SITES_NO_COMMIT_TAIL
    for over in (
        {"route_preference": rp.RoutePreference("plan", "why")},
        {"em_size": "M"},
    ):
        script = _raw_xs_compose(monkeypatch, **over)
        assert _agent_sites(script) > _XS_SITES_NO_COMMIT_TAIL, over
        assert "_xsNoLeg" not in script, over


def test_a_native_preassembled_xs_script_nulls_the_verify_tests_agent_and_resolves_the_absent_result(monkeypatch: pytest.MonkeyPatch) -> None:
    native = _compose(monkeypatch, "xs", preassembled_xs=True)
    plain = _compose(monkeypatch, "xs")
    assert "Promise.resolve(null)" in native
    assert native.count("Promise.resolve(null)") > plain.count("Promise.resolve(null)")
    assert ask_compose._VERIFY_EVIDENCE_RESOLVE_FN in native
    assert "returned no test result" in native
    assert "verify.host_test_leg" in native


_BASE_CTX = {
    "sizing_rel": None, "prompt": "fix foo", "root": "REPO", "run_id": "run-1", "ask_source": "typed",
    "route_preference": type("RP", (), {"route_preference": None})(),
}


@pytest.mark.parametrize(
    "ctx_over, params",
    [
        ({"prompt": ""}, {}),
        ({}, {"headless_runner": True}),
        ({}, {"review_only": True}),
        ({}, {"objective": {"x": 1}}),
        ({"stop_after": "plan"}, {}),
        ({"chain_parent": "p"}, {}),
        ({"reserved_parent": "p"}, {}),
        ({"rebound": True}, {}),
        ({"resumes_ask": "a"}, {}),
        ({"resumed_from": "a"}, {}),
        ({"route_preference": type("RP", (), {"route_preference": "plan"})()}, {}),
        ({"em_size": "M"}, {}),
    ],
)
def test_each_native_xs_exclusion_keeps_the_full_script(monkeypatch: pytest.MonkeyPatch, ctx_over: dict, params: dict) -> None:
    from coordinator_core.ops.dispatch_emit import op

    called: list = []
    monkeypatch.setattr(ask_compose, "preassemble_native_xs", lambda *a, **k: called.append(1) or "settled")
    assert op._native_xs_preassembly({**_BASE_CTX, **ctx_over}, params) is None
    assert called == []
    monkeypatch.setattr(ask_compose, "preassemble_native_xs", lambda *a, **k: "settled")
    assert op._native_xs_preassembly({**_BASE_CTX, "baton": None}, {}) == "settled"
    assert op._native_xs_preassembly({**_BASE_CTX, "baton": None}, {"launcher_child": True}) == "settled"


def test_a_failed_preassembly_restores_an_intake_sizing_and_never_deletes_it(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import sizing_assemble_scouted_op

    sizing = tmp_path / "s.yaml"
    sizing.write_bytes(b"intent: fix foo\nstatus: draft\n")
    monkeypatch.setattr(xs_scout_values, "xs_scout_values", lambda *_: {"name": "x", "writes": ["pkg/foo.py"]})
    monkeypatch.setattr(ask_compose, "_intake_sizing", lambda *_: {"intent": "fix foo"})

    def _spoil(*_a, **_k):
        sizing.write_bytes(b"half")
        raise RuntimeError("boom")

    monkeypatch.setattr(sizing_assemble_scouted_op, "_handler", _spoil)
    assert ask_compose.preassemble_native_xs(str(tmp_path), None, "run-1", intake_rel="s.yaml") is None
    assert sizing.read_bytes() == b"intent: fix foo\nstatus: draft\n"


@pytest.mark.parametrize("launcher_child", [True, False])
def test_a_native_known_xs_compose_keeps_the_legs_a_run_with_no_engine_op_needs(monkeypatch: pytest.MonkeyPatch, launcher_child) -> None:
    script = _compose(monkeypatch, "xs", xs_native=True, launcher_child=launcher_child, writes=["pkg/foo.py"])
    live = {m for ln in script.splitlines() if AGENT_CALL_RE.search(ln) for m in re.findall(r"label:\s*'([^']+)'", ln)}
    assert {"verify-tests", "commit", "halt-commit"} <= live
    assert not set(re.findall(r"_xsNoLeg\('([^']+)'", script)) & {"footprint", "verify-tests", "commit", "halt-commit"}
    assert "footprint" not in live
    assert "label: 'footprint'" in _compose(monkeypatch, "xs", xs_native=True, launcher_child=launcher_child, writes=[])


def test_an_ask_of_unknown_size_marks_what_an_xs_run_cannot_reach_and_an_unsettled_native_one_stays_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.ops.dispatch_emit import xs_prompt_scope

    monkeypatch.setattr(xs_scout_values, "xs_scout_values", lambda *_: None)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: None)
    kw = dict(prompt="do the thing", sizing_rel=None, launcher_child=True)
    script = _compose(monkeypatch, None, **kw)
    lines = [ln.strip() for ln in script.splitlines()]
    opens = lines.count(xs_prompt_scope.XS_UNREACHABLE_OPEN)
    assert opens and opens == lines.count(xs_prompt_scope.XS_UNREACHABLE_CLOSE)
    assert xs_prompt_scope._drop_regions(script) != script
    values = {"tshirt": "XS", "intent": "x", "name": "x", "premise_provenance": "read", "premise_evidence": "e",
              "exit_criterion": "c", "writes": ["pkg/foo.py"]}
    monkeypatch.setattr(xs_scout_values, "xs_scout_values", lambda *_: values)
    native: list = []
    _compose(monkeypatch, None, xs_native=True, composed_xs=native, **kw)
    headless: list = []
    _compose(monkeypatch, None, composed_xs=headless, **kw)
    assert not native and headless
    assert xs_prompt_scope.XS_UNREACHABLE_OPEN not in _compose(monkeypatch, "xs")


def test_preassembly_leaves_a_settled_sizing_alone(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(ask_compose, "_intake_sizing", lambda *_: None)
    assert ask_compose.preassemble_native_xs(str(tmp_path), None, "run-1", intake_rel="s.yaml") is None
    assert not list(tmp_path.iterdir())


def test_a_failed_native_xs_assemble_is_logged_and_falls_back(tmp_path, monkeypatch, capsys) -> None:
    from coordinator_core.ops.dispatch_emit import sizing_assemble_scouted_op

    values = {"tshirt": "XS", "intent": "x", "name": "x", "premise_provenance": "read", "premise_evidence": "e",
              "exit_criterion": "c", "writes": ["pkg/foo.py"]}
    monkeypatch.setattr(xs_scout_values, "xs_scout_values", lambda *_: values)
    monkeypatch.setattr(sizing_assemble_scouted_op, "_handler", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert ask_compose.preassemble_native_xs(str(tmp_path), "fix foo", "run-1") is None
    assert "boom" in capsys.readouterr().err
