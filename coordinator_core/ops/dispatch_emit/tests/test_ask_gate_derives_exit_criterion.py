"""ask_gate derives a missing exit criterion from the bound plan instead of halting to the EM."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit.ask_gate import gate
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put

pytestmark = pytest.mark.complete

PLAN_REL = "docs/plans/2026-12/2026-12-01-gate-fixture.md"


@pytest.fixture(autouse=True)
def _mechanical_gate_kinds(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_remedy_class as hrc

    monkeypatch.setitem(hrc.HALT_REMEDY, "refusal", (hrc.MECHANICAL, "wait-out-transient-refusal"))


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / "docs" / "plans" / "2026-12").mkdir(parents=True)
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    return tmp_path


def _plan(repo: Path, frontmatter: str = "", body: str = "## Goal\n\nx\n") -> None:
    (repo / PLAN_REL).write_text(f"---\ntitle: fixture\n{frontmatter}---\n\n{body}", encoding="utf-8", newline="\n")


def _recorded(repo: Path) -> object:
    return (yaml.safe_load((repo / REL).read_text(encoding="utf-8")).get("exit_criterion") or {}).get("statement")


def _sizing_without_statement(repo: Path, **over) -> None:
    _put(repo, tshirt="S", route="spec-dispatch", exit_criterion={"statement": None, "accepted": None}, plan=PLAN_REL, **over)


def test_prime_exit_criterion_is_derived_and_recorded(repo) -> None:
    _plan(repo, "prime_exit_criterion:\n  statement: >-\n    `coordinator-invoke dispatch.ask_gate` passes\n    with the plan statement; `python -m pytest pkg/test_a.py` passes.\n", "## Exit criteria\n\nignored\n")
    _sizing_without_statement(repo)
    v = gate(repo, REL, writes=["a.py"])
    assert v.halt is None or v.halt["kind"] != "touchpoint"
    assert _recorded(repo) == "`coordinator-invoke dispatch.ask_gate` passes with the plan statement; `python -m pytest pkg/test_a.py` passes."


def test_exit_criteria_section_is_derived_when_no_prime_exit(repo) -> None:
    _plan(repo, "", "## Goal\n\nx\n\n## Exit criteria\n\n1. `python -m pytest pkg/test_a.py` is green\n2. `coordinator-invoke dispatch.ask_gate` holds\n\n## Later\n\nnot this\n")
    _sizing_without_statement(repo)
    v = gate(repo, REL, writes=["a.py"])
    assert v.halt is None or v.halt["kind"] != "touchpoint"
    assert _recorded(repo) == "1. `python -m pytest pkg/test_a.py` is green 2. `coordinator-invoke dispatch.ask_gate` holds"


def test_plan_without_a_criterion_refuses_naming_the_field_and_never_touchpoints(repo) -> None:
    _plan(repo)
    _sizing_without_statement(repo)
    v = gate(repo, REL, writes=["a.py"])
    assert v.halt["kind"] == "refusal"
    assert "prime_exit_criterion.statement" in v.halt["reason"] and PLAN_REL in v.halt["reason"]
    assert _recorded(repo) is None


def test_no_bound_plan_still_halts_as_touchpoint(repo) -> None:
    _put(repo, tshirt="S", route="spec-dispatch", exit_criterion={"statement": None, "accepted": None})
    v = gate(repo, REL, writes=["a.py"])
    assert v.halt["kind"] == "touchpoint" and "sizing.accept_exit_criterion" in v.halt["touchpoint"]


def test_route_that_asks_a_human_keeps_the_touchpoint_and_writes_nothing(repo) -> None:
    _plan(repo, "prime_exit_criterion:\n  statement: A statement\n")
    _put(repo, tshirt="M", route="pm-decision", exit_criterion={"statement": None, "accepted": None}, plan=PLAN_REL)
    v = gate(repo, REL)
    assert v.halt["kind"] != "refusal" or "prime_exit_criterion" not in v.halt["reason"]
    assert _recorded(repo) is None
