"""The XS lane composes its own minimal script: one executor agent() site from the lane helper, no other leg, under the runner cap."""

from __future__ import annotations

import json
import re

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, cli, xs_scout_values
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.fanout_cost import AGENT_CALL_RE, read_fanout
from coordinator_core.ops.dispatch_emit.lane_agent_opts import HEAVY_AGENT_TYPES, lane_agent_opts, lane_agent_opts_js
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_ask_xs_route_bound_regression import _FIXTURE, xs_bound_violations

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_RUNNER_CAP = 524288
_DISPATCHED_TYPE_RE = re.compile(r"""agentType:\s*(['"])([^'"]+)\1""")


def _compose(monkeypatch: pytest.MonkeyPatch, arm: str, **over) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    kw = dict(
        repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", script_path="x.mjs",
        in_run_commit=True, **REVIEW_KW,
    )
    kw.update(over)
    return compose_ask_script(**kw)


def _agent_sites(script: str) -> int:
    return len(AGENT_CALL_RE.findall(script))


def test_the_xs_script_has_one_agent_site_and_reports_it(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _compose(monkeypatch, "xs")
    assert _agent_sites(script) == 1
    fanout = read_fanout(script)
    assert fanout["expectedAgents"] == 1
    assert fanout["expectedAgents"] <= 5


def test_the_xs_script_fits_under_the_runner_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    assert len(_compose(monkeypatch, "xs").encode("utf-8")) < _RUNNER_CAP


def test_a_full_arm_script_keeps_its_legs(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _compose(monkeypatch, "m_plus")
    assert _agent_sites(script) > 5
    assert "_xsNoAgent" not in script
    assert read_fanout(script)["expectedAgents"] > 5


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


def test_no_dispatched_agent_type_is_a_heavy_one(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _compose(monkeypatch, "xs")
    dispatched = {m.group(2) for m in _DISPATCHED_TYPE_RE.finditer(script)}
    assert "coordinator:lean-editor" in dispatched
    assert not dispatched & HEAVY_AGENT_TYPES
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
    assert _agent_sites(script) == 1
    assert "label: 'size'" not in script
    monkeypatch.setattr(xs_scout_values, "xs_scout_values", lambda *_: None)
    assert _agent_sites(compose_ask_script(
        repo_root="REPO", prompt="fix foo", sizing_rel=None, run_id="run-2", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", script_path="x.mjs", **REVIEW_KW,
    )) > 5


def test_the_xs_ask_with_a_one_path_write_set_emits_one_agent(tmp_path, monkeypatch, capsys) -> None:
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n")
    values = {"tshirt": "XS", "intent": "add --model", "name": "ladder", "premise_provenance": "read", "premise_evidence": "e",
              "exit_criterion": "c", "writes": ["ladder/launcher.py"]}
    monkeypatch.setattr(xs_scout_values, "xs_scout_values", lambda *_: values)
    assert cli.main(["--ask", _FIXTURE["ask_text"], "--repo-root", str(tmp_path)]) == 0
    reply = json.loads(capsys.readouterr().out)
    assert xs_bound_violations(reply["fanout"]) == []
    assert reply["fanout"]["expectedAgents"] == 1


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
    assert cli.main(["--ask", ask, "--repo-root", str(tmp_path)]) == 0
    fanout = json.loads(capsys.readouterr().out)["fanout"]
    assert xs_bound_violations(fanout) == []
    assert fanout["expectedAgents"] < 76
