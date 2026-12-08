"""PRIME_EXIT accepts wiring named in the falsifier or `## Exit criteria` section beside an unwired statement, and still refuses a plan naming it nowhere."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.roadmap import prep_gate as pg

_STATEMENT = "the four fields land and validate"
_SPINE = """- id: C1
  title: Ship the thing
  body: Add the predicate.
  change_kind: code-edit
  surface: coordinator_core/roadmap/prep_gate.py
  writes: [coordinator_core/roadmap/prep_gate.py]
  queue_scope: project
  disposition: open
"""
_WIRED = "`coordinator-invoke plan.prep_gate` shows no defect and `python -m pytest coordinator_core/roadmap/tests/test_x.py` passes"


def _plan(
    root: Path, *, falsifier: str = "", verification: str = "", spine: str = _SPINE
) -> Path:
    fm = [
        "title: fixture",
        "status: draft",
        "created: 2026-12-02",
        "author: fixture-session",
        "census: []",
        "capabilities: []",
        "prime_exit_criterion:",
        f"  statement: {_STATEMENT}",
        "  derived_from: state/sizings/missing.yaml",
    ]
    if falsifier:
        fm += ["  falsifier:", f"    how: {falsifier!r}"]
    body = ["", "# Fixture", "", "Prose that names nothing.", ""]
    if verification:
        body += ["## Exit criteria — verification", "", verification, ""]
    body += ["## Tasks", "", "```yaml plan-tasks", spine.strip(), "```", ""]
    plans = root / "docs" / "plans"
    plans.mkdir(parents=True, exist_ok=True)
    path = plans / "2026-12-02-fixture.md"
    path.write_text("---\n" + "\n".join(fm) + "\n---\n" + "\n".join(body), encoding="utf-8")
    (root / "coordinator_core").mkdir(parents=True, exist_ok=True)
    return path


def _kind(root: Path, path: Path):
    cls = pg.gate_plan(root, path)["classes"]["PRIME_EXIT"]
    return cls.get("kind"), cls["status"]


def test_wired_falsifier_is_accepted(tmp_path):
    path = _plan(tmp_path, falsifier=_WIRED)
    assert _kind(tmp_path, path)[0] != "prime-exit-unwired"


def test_wired_verification_section_is_accepted(tmp_path):
    path = _plan(tmp_path, verification=f"1. {_WIRED}.")
    assert _kind(tmp_path, path)[0] != "prime-exit-unwired"


def test_plan_naming_neither_is_still_refused(tmp_path):
    path = _plan(tmp_path, falsifier="it works", verification="1. looks fine.")
    assert _kind(tmp_path, path) == ("prime-exit-unwired", "DEFECT")


def test_wiring_in_other_prose_is_still_refused(tmp_path):
    path = _plan(tmp_path)
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "Prose that names nothing.", f"Prose naming {_WIRED}."
        ),
        encoding="utf-8",
    )
    assert _kind(tmp_path, path) == ("prime-exit-unwired", "DEFECT")


def _spine(*, acceptance: str = "", body: str = "Add the predicate.") -> str:
    row = _SPINE.replace("body: Add the predicate.", "body: " + repr(body))
    if acceptance:
        row += "  acceptance: " + repr(acceptance) + "\n"
    return row


def test_wired_row_acceptance_is_accepted(tmp_path):
    path = _plan(tmp_path, spine=_spine(acceptance=f"Run {_WIRED}."))
    assert _kind(tmp_path, path)[0] != "prime-exit-unwired"


def test_wired_row_body_is_accepted(tmp_path):
    path = _plan(tmp_path, spine=_spine(body=f"Check: {_WIRED}."))
    assert _kind(tmp_path, path)[0] != "prime-exit-unwired"


def test_row_naming_only_the_entry_point_is_still_refused(tmp_path):
    path = _plan(tmp_path, spine=_spine(acceptance="The entry point is plan.prep_gate."))
    assert _kind(tmp_path, path) == ("prime-exit-unwired", "DEFECT")


def test_row_naming_only_the_check_is_still_refused(tmp_path):
    path = _plan(
        tmp_path,
        spine=_spine(acceptance="Run `python -m pytest coordinator_core/roadmap/tests/test_x.py`."),
    )
    assert _kind(tmp_path, path) == ("prime-exit-unwired", "DEFECT")


def test_unreadable_spine_adds_no_companion_text_and_is_refused(tmp_path):
    path = _plan(tmp_path, spine="- id: C1\n  body: [unclosed\n")
    assert _kind(tmp_path, path) == ("prime-exit-unwired", "DEFECT")


def test_entry_and_check_split_across_rows_are_accepted(tmp_path):
    two = _spine(acceptance="Run `coordinator-invoke plan.prep_gate`.") + (
        "- id: C2\n  body: 'Second.'\n  acceptance: 'Run `python -m pytest "
        "coordinator_core/roadmap/tests/test_x.py`.'\n"
    )
    path = _plan(tmp_path, spine=two)
    assert _kind(tmp_path, path)[0] != "prime-exit-unwired"
