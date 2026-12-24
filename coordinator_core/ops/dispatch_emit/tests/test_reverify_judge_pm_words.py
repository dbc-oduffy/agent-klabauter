"""The reverify and rejudge judges carry the computed coverage report and the recorded PM verbatims, and a `met`
over a red coverage is recorded as `not_met` by both record paths."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, reverify_delivery as rd
from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs
from coordinator_core.ops.review_mint.roster import EMIT_ROUTE_PLAN
from coordinator_core.verify_coverage import coverage

_PM_WORDS = "pfft, I outrank the APM.  we publish."
_PLAN = (
    "---\nplan_id: pln-x\nstatus: executing\nsizing_object: state/sizings/s.yaml\n"
    "prime_exit_criterion:\n  statement: every site covered\n  falsifier:\n    how: python falsify.py\n"
    "    baseline_output: red\n    expected_when_true: green\n    requirement_scope:\n"
    "      sites_command: git ls-files tools\n      roots: [tools]\n---\n# plan\n"
)
_PLAN_REL = "docs/plans/p.md"
_UNDECLARED = (
    "---\nplan_id: pln-x\nstatus: executing\nprime_exit_criterion:\n  statement: s\n  falsifier:\n"
    "    how: python falsify.py\n    baseline_output: red\n    expected_when_true: green\n---\n# plan\n"
)


def _repo(tmp_path: Path, roots: list, plan: str = _PLAN) -> Path:
    for sub in ("a", "b"):
        (tmp_path / "tools" / sub).mkdir(parents=True, exist_ok=True)
        (tmp_path / "tools" / sub / "m.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "falsify.py").write_text(f"ROOTS = {roots!r}\n", encoding="utf-8")
    (tmp_path / "docs" / "plans").mkdir(parents=True, exist_ok=True)
    (tmp_path / _PLAN_REL).write_text(plan, encoding="utf-8")
    return tmp_path


@pytest.fixture(autouse=True)
def _sites(monkeypatch):
    monkeypatch.setattr(coverage, "_run_sites", lambda command, root: ("tools/a/m.py\ntools/b/m.py\n", ""))
    register = {
        "rows": [
            {"id": "R1", "anchor": "pm_verbatims", "source_text": _PM_WORDS},
            {"id": "R2", "anchor": "plan-row:C1", "source_text": "a lever the plan wrote"},
        ]
    }
    monkeypatch.setattr(ask_compose, "load_sizing_effective", lambda *_: {"requirement_register": register})


def _frontmatter(rel: str, root: Path) -> dict:
    return yaml.safe_load((root / rel).read_text(encoding="utf-8").split("---\n")[1])


def _roster():
    try:
        return _load_review_inputs(EMIT_ROUTE_PLAN)
    except Exception as exc:  # DoE roster not installed on this box
        pytest.skip(f"shipped roster unloadable: {exc}")


def _judge_kwargs(root: Path) -> dict:
    return rd._rejudge_judge_kwargs(_roster()[1], _PLAN_REL, "a" * 40, "b" * 40, root, False, None)


def test_rejudge_kwargs_carry_the_computed_coverage_report_and_the_recorded_pm_verbatims(tmp_path):
    kwargs = _judge_kwargs(_repo(tmp_path, ["tools/a"]))
    assert kwargs["coverage_report"]["verdict"] == "SCOPE_SMALLER_THAN_REQUIREMENT"
    assert kwargs["coverage_report"]["missed_sites"] == ["tools/b/m.py"]
    assert kwargs["pm_verbatims"] == [("R1", _PM_WORDS)]


def test_rejudge_script_and_brief_prompts_name_the_missed_site_and_the_verbatim(tmp_path):
    root = _repo(tmp_path, ["tools/a"])
    fragment, schemas = _roster()
    script = rd.compose_rejudge_script(
        fragment=fragment, stage_schemas=schemas, plan_path=_PLAN_REL, plan_id="pln-x",
        run_base_sha="a" * 40, head_sha="b" * 40, repo_root=root,
    )
    assert "SCOPE_SMALLER_THAN_REQUIREMENT" in script and "tools/b/m.py" in script
    assert f"PM verbatim (R1):\\n{_PM_WORDS}" in script
    assert "a lever the plan wrote" not in script
    assert "coverage: _judge.coverage ?? null" in script


def test_reverify_script_judge_prompt_carries_the_report_and_the_verbatim(tmp_path):
    root = _repo(tmp_path, ["tools/a"])
    fragment, schemas = _roster()
    script = rd.compose_reverify_script(
        fragment=fragment, stage_schemas=schemas, plan_path=_PLAN_REL, run_record_rel="r.md", plan_id="pln-x",
        run_base_sha="a" * 40, head_sha="b" * 40, claims=[], rerun_tests=False, repo_root=root,
    )
    assert "tools/b/m.py" in script and f"PM verbatim (R1):\\n{_PM_WORDS}" in script
    assert "coverage: _judge.coverage ?? null" in script


def test_a_judge_handed_no_report_is_told_not_to_return_requirement_scope_undeclared(tmp_path):
    root = _repo(tmp_path, ["tools"], plan=_UNDECLARED)
    kwargs = _judge_kwargs(root)
    assert kwargs["coverage_report"] is None
    fragment, schemas = _roster()
    script = rd.compose_rejudge_script(
        fragment=fragment, stage_schemas=schemas, plan_path=_PLAN_REL, plan_id="pln-x",
        run_base_sha="a" * 40, head_sha="b" * 40, repo_root=root,
    )
    assert "coverage_report: none handed in" in script
    assert "never return REQUIREMENT_SCOPE_UNDECLARED" in script


@pytest.mark.parametrize("red", ["SCOPE_SMALLER_THAN_REQUIREMENT", "REQUIREMENT_SCOPE_UNDECLARED"])
def test_a_met_over_a_red_judge_coverage_is_recorded_not_met_by_both_record_paths(tmp_path, red):
    root = _repo(tmp_path, ["tools"])
    criterion = {"status": "met", "observation": "ok", "coverage": {"verdict": red}}
    rejudge = rd.record_criterion_rejudge(
        repo_root=root, plan_id="pln-x", head_sha="b" * 40, criterion=criterion, plan_path=_PLAN_REL,
    )
    delivery = rd.record_delivery_verdict(
        repo_root=root, supersedes="docs/runs/x.md", plan_id="pln-x", head_sha="b" * 40, verdict="PASS",
        unbacked=[], criterion=criterion, plan_path=_PLAN_REL,
    )
    for rel in (rejudge, delivery):
        recorded = _frontmatter(rel, root)["criterion"]
        assert recorded["status"] == "not_met"
        assert red in recorded["observation"]


def test_a_met_over_an_uncheckable_judge_coverage_is_recorded_met_by_both_record_paths(tmp_path):
    root = _repo(tmp_path, ["tools"])
    criterion = {"status": "met", "observation": "ok", "coverage": {"verdict": "UNCHECKABLE"}}
    rejudge = rd.record_criterion_rejudge(
        repo_root=root, plan_id="pln-x", head_sha="b" * 40, criterion=criterion, plan_path=_PLAN_REL,
    )
    delivery = rd.record_delivery_verdict(
        repo_root=root, supersedes="docs/runs/x.md", plan_id="pln-x", head_sha="b" * 40, verdict="PASS",
        unbacked=[], criterion=criterion, plan_path=_PLAN_REL,
    )
    for rel in (rejudge, delivery):
        assert _frontmatter(rel, root)["criterion"]["status"] == "met"


def test_a_met_with_no_coverage_field_is_still_not_met_when_the_recomputed_report_is_red(tmp_path):
    root = _repo(tmp_path, ["tools/a"])
    rel = rd.record_criterion_rejudge(
        repo_root=root, plan_id="pln-x", head_sha="b" * 40,
        criterion={"status": "met", "observation": "ok"}, plan_path=_PLAN_REL,
    )
    recorded = _frontmatter(rel, root)["criterion"]
    assert recorded["status"] == "not_met" and "SCOPE_SMALLER_THAN_REQUIREMENT" in recorded["observation"]


def test_a_met_over_a_covering_instrument_is_still_recorded_met(tmp_path):
    root = _repo(tmp_path, ["tools"])
    for criterion in ({"status": "met", "observation": "ok", "coverage": {"verdict": "COVERED"}},
                      {"status": "met", "observation": "ok"}):
        rel = rd.record_criterion_rejudge(
            repo_root=root, plan_id="pln-x", head_sha="b" * 40, criterion=criterion, plan_path=_PLAN_REL,
        )
        assert _frontmatter(rel, root)["criterion"]["status"] == "met"


@pytest.mark.parametrize("status", ["met", "not_met", "indeterminate"])
def test_manual_rejudge_requires_a_verdict_and_keeps_open_evidence(tmp_path, status):
    root = _repo(tmp_path, ["tools/a"])
    rows = [{"id": "R1", "status": "not_met", "evidence": "a second platform is pending"}]
    rel = rd.record_criterion_rejudge(
        repo_root=root, plan_id="pln-x", head_sha="b" * 40, plan_path=_PLAN_REL,
        criterion={
            "status": status, "observation": "partial evidence",
            "register_rows": rows, "differs_from_baseline": False,
            "reason": "missing platform", "coverage": {"verdict": "UNCHECKABLE"},
        },
    )
    criterion = _frontmatter(rel, root)["criterion"]
    assert criterion["status"] == ("not_met" if status == "met" else status)
    assert criterion["judge_status"] == status
    assert "partial evidence" in criterion["observation"]
    assert criterion["register_rows"] == rows
    if status == "indeterminate":
        assert criterion["differs_from_baseline"] is False
        assert criterion["reason"] == "missing platform"
        assert criterion["coverage"] == {"verdict": "UNCHECKABLE"}


@pytest.mark.parametrize("status", [None, "not_run", "unknown"])
def test_manual_rejudge_refuses_an_unrecognized_status(tmp_path, status):
    root = _repo(tmp_path, ["tools"])
    with pytest.raises(rd.ReverifyRefused, match="needs a plan_id and a criterion status"):
        rd.record_criterion_rejudge(
            repo_root=root, plan_id="pln-x", head_sha="b" * 40, plan_path=_PLAN_REL,
            criterion={"status": status, "differs_from_baseline": True},
        )
    assert not (root / rd.VERDICT_DIR).exists()


def test_a_not_met_is_never_promoted_by_the_coverage_check(tmp_path):
    root = _repo(tmp_path, ["tools"])
    rel = rd.record_criterion_rejudge(
        repo_root=root, plan_id="pln-x", head_sha="b" * 40,
        criterion={"status": "not_met", "observation": "o", "coverage": {"verdict": "COVERED"}},
        plan_path=_PLAN_REL,
    )
    assert _frontmatter(rel, root)["criterion"]["status"] == "not_met"
