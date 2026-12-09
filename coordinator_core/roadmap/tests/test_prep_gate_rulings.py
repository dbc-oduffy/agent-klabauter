"""RULINGS class of the mise-prep bar: a plan deferring or contradicting an accepted PM ruling."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.tests.test_plan_prep_gate import _gate, _plan, _repo
from coordinator_core.roadmap import prep_gate as pg
from coordinator_core.rulings import store
from coordinator_core.rulings.contract import Ruling

_RULING = Ruling(
    id="private-repo-no-relitigate",
    pm_turn="state/sizings/x.yaml R5",
    scope=("private",),
    text="This is a private repo; do not relitigate it.",
    recorded="2026-11-21",
)


def _seed(root: Path) -> None:
    assert store.append(root, _RULING).get("applied") == [_RULING.id]


_FM = """census: []
capabilities: []
prime_exit_criterion:
  statement: "`coordinator-invoke plan.prep_gate` reports per class; `python -m pytest coordinator_core/ops/tests/test_plan_prep_gate.py` passes"
  derived_from: state/sizings/2026-09-07-fixture.yaml
"""


def _wired_plan(root: Path) -> str:
    return _plan(root, frontmatter=_FM)


def _plan_with(root: Path, extra: str) -> str:
    rel = _wired_plan(root)
    p = root / rel
    p.write_text(p.read_text(encoding="utf-8") + "\n" + extra + "\n", encoding="utf-8")
    return rel


def test_rulings_sits_before_register_and_done_clause():
    assert pg.CLASS_ORDER[-3:] == ("RULINGS", "REGISTER", "DONE_CLAUSE")


def test_deferring_plan_through_the_op_gets_a_blocking_rulings_finding(tmp_path):
    common = _repo(tmp_path)
    _seed(tmp_path)
    rel = _plan_with(tmp_path, "Whether the private repo needs a licence is pending a PM ruling?")
    result = _gate({"plan": rel}, common)
    cls = result["classes"]["RULINGS"]
    assert result["verdict"] == pg.NOT_PREPPED
    assert cls["status"] == "DEFECT"
    assert cls["kind"] == pg.RULINGS_KIND
    assert _RULING.id in cls["detail"]
    assert "coordinator:apm" in cls["detail"]
    assert "mise-prep-upgrade" not in result["message"]


def test_unnamed_deferral_is_blocking_even_with_an_empty_register(tmp_path):
    common = _repo(tmp_path)
    rel = _plan_with(tmp_path, "This part is awaiting the PM.")
    cls = _gate({"plan": rel}, common)["classes"]["RULINGS"]
    assert cls["status"] == "DEFECT"
    assert "unnamed" in cls["detail"]


def test_clean_plan_passes_the_class(tmp_path):
    common = _repo(tmp_path)
    _seed(tmp_path)
    result = _gate({"plan": _wired_plan(tmp_path)}, common)
    assert result["classes"]["RULINGS"]["status"] == "PASS"
    assert result["verdict"] == pg.PREPPED


def test_contradiction_is_blocking(tmp_path):
    _repo(tmp_path)
    _seed(tmp_path)
    rel = _plan_with(tmp_path, f"We are not honouring {_RULING.id} here.")
    report = pg.gate_plan(tmp_path, tmp_path / rel)
    assert report["classes"]["RULINGS"]["status"] == "DEFECT"
    assert _RULING.id in report["classes"]["RULINGS"]["detail"]


_OVERRIDING_TURN = (
    "PM turn 2026-11-22: this overrides the earlier ruling that the private repo is not to be "
    "relitigated; the private repo may be relitigated now. This supersedes that ruling."
)


def _write_turn(root: Path, text: str) -> None:
    (root / "state").mkdir(exist_ok=True)
    (root / "state" / "turn.md").write_text(text, encoding="utf-8")


def test_a_newer_pm_turn_citation_clears_the_finding(tmp_path):
    _repo(tmp_path)
    _seed(tmp_path)
    _write_turn(tmp_path, _OVERRIDING_TURN)
    rel = _plan_with(
        tmp_path,
        "Whether the private repo needs a licence is pending a PM ruling?\n"
        f"pm_turn: state/turn.md 2026-11-22 {_RULING.id}",
    )
    assert pg.gate_plan(tmp_path, tmp_path / rel)["classes"]["RULINGS"]["status"] == "PASS"


def test_an_overriding_turn_dated_before_the_ruling_does_not_clear_the_finding(tmp_path):
    _repo(tmp_path)
    _seed(tmp_path)
    _write_turn(tmp_path, _OVERRIDING_TURN)
    rel = _plan_with(
        tmp_path,
        "Whether the private repo needs a licence is pending a PM ruling?\n"
        f"pm_turn: state/turn.md 2026-11-20 {_RULING.id}",
    )
    assert pg.gate_plan(tmp_path, tmp_path / rel)["classes"]["RULINGS"]["status"] == "DEFECT"


def test_a_cited_turn_that_overrides_nothing_does_not_clear_the_finding(tmp_path):
    _repo(tmp_path)
    _seed(tmp_path)
    (tmp_path / "state").mkdir(exist_ok=True)
    (tmp_path / "state" / "turn.md").write_text("PM said so", encoding="utf-8")
    rel = _plan_with(
        tmp_path,
        "Whether the private repo needs a licence is pending a PM ruling?\n"
        f"pm_turn: state/turn.md 2026-11-22 {_RULING.id}",
    )
    assert pg.gate_plan(tmp_path, tmp_path / rel)["classes"]["RULINGS"]["status"] == "DEFECT"


def test_a_nonexistent_lesson_citation_is_a_defect(tmp_path):
    _repo(tmp_path)
    rel = _plan_with(tmp_path, "Per state/lessons/2026-99-99-missing.yaml the bar holds.")
    cls = pg.gate_plan(tmp_path, tmp_path / rel)["classes"]["RULINGS"]
    assert cls["status"] == "DEFECT"
    assert "missing_lesson" in cls["detail"]


_SIZING_STATEMENT = "the gate refuses a relaxed ruling; UNWIRED: no entry point or runnable check named"
_WIRED = "`coordinator-invoke plan.prep_gate` reports per class; `python -m pytest coordinator_core/ops/tests/test_plan_prep_gate.py` passes"


def _engine_sizing(root: Path) -> dict:
    rel = "state/sizings/2026-12-05-fixture.yaml"
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "exit_criterion:\n"
        f"  statement: '{_SIZING_STATEMENT}'\n"
        "  accepted:\n    source: engine-size-rule\n    rule: engine-size-rule\n    route: plan\n"
        "    tshirt: L\n    mode: ceo\n",
        encoding="utf-8",
    )
    return {"prime_exit_criterion": {"derived_from": rel}}


def _prime(root: Path, statement: str) -> dict:
    fm = _engine_sizing(root)
    fm["prime_exit_criterion"]["statement"] = statement
    return pg._prime_exit(fm, root)


def test_engine_size_rule_sizing_refuses_a_relaxed_statement(tmp_path):
    got = _prime(tmp_path, f"the gate warns on a relaxed ruling; {_WIRED}")
    assert got["status"] == "DEFECT"
    assert got["kind"] == "prime-exit-diverges-from-sizing"


def test_engine_size_rule_sizing_still_refuses_an_unwired_statement(tmp_path):
    got = _prime(tmp_path, "the gate refuses a relaxed ruling; UNWIRED: no entry point or runnable check named")
    assert got["status"] == "DEFECT"
    assert got["kind"] == "prime-exit-unwired"


def test_engine_size_rule_sizing_admits_the_kept_prefix_with_wiring(tmp_path):
    got = _prime(tmp_path, f"the gate refuses a relaxed ruling; {_WIRED}")
    assert got["status"] == "PASS", got


def test_engine_stamp_alone_passes_the_rulings_class(tmp_path):
    _repo(tmp_path)
    fm = {"execution_authorized_by": "engine-size-rule"}
    text = (
        "---\ntitle: t\nexecution_authorized_by: engine-size-rule\n"
        "execution_authorized_note: authorized by engine-size-rule (mode=ceo)\n---\n\nBody.\n"
    )
    assert pg._rulings(text, tmp_path, fm)["status"] == "PASS"


@pytest.mark.parametrize(
    "extra",
    [
        {"deviation": "dropped R3"},
        {"pm_ruling": "waived"},
        {"grouping_approvals": {"defer": {"status": "approved"}}},
    ],
)
def test_engine_stamp_over_a_deviation_cut_or_ruling_override_is_refused(tmp_path, extra):
    _repo(tmp_path)
    fm = {"execution_authorized_by": "engine-size-rule", **extra}
    got = pg._rulings("---\ntitle: t\n---\n\nBody.\n", tmp_path, fm)
    assert got["status"] == "DEFECT"
    assert "engine-size-rule" in got["detail"]


def test_engine_stamp_over_pending_cuts_and_a_pm_stamp_over_a_deviation_pass(tmp_path):
    pending = {"grouping_approvals": {"defer": {"status": "pending"}, "do": {"status": "approved"}}}
    assert pg.engine_rule_override_defect({"execution_authorized_by": "engine-size-rule", **pending}) is None
    assert pg.engine_rule_override_defect({"execution_authorized_by": "PM", "deviation": "x"}) is None
    assert pg.engine_rule_override_defect({"deviation": "x"}, assume_engine=True) is not None


def test_the_gate_reads_the_text_it_was_handed_not_the_file(tmp_path):
    _repo(tmp_path)
    _seed(tmp_path)
    rel = _plan(tmp_path)
    deferring = (tmp_path / rel).read_text(encoding="utf-8") + "\nThe private repo is pending a PM ruling?\n"
    report = pg.gate_plan(tmp_path, tmp_path / rel, text=deferring)
    assert report["classes"]["RULINGS"]["status"] == "DEFECT"


_NEGATED_PROSE = (
    "No row asks the PM for a grant on the private repo.",
    "Never ask the PM. Never ask the PM to approve it.",
    "Nothing is deferred to the PM.",
    "Do not wait for the PM.",
    "Do not match negated phrasing, and name the matched phrase and line in the detail.",
    "No executor chooses between view 0 only and all views after seeing a score "
    f"({_RULING.id}).",
    f"Never choose between view 0 only and all views after seeing a score ({_RULING.id}).",
    f"Do not wait for the PM, per {_RULING.id}.",
)


def _lines_of(root: Path, rel: str, needle: str) -> list[int]:
    lines = (root / rel).read_text(encoding="utf-8").split("\n")
    return [i for i, ln in enumerate(lines, 1) if needle in ln]


def test_negated_handoff_and_obedient_citation_pass_the_class_through_the_op(tmp_path):
    common = _repo(tmp_path)
    _seed(tmp_path)
    rel = _plan_with(tmp_path, "\n\n".join(_NEGATED_PROSE))
    cls = _gate({"plan": rel}, common)["classes"]["RULINGS"]
    assert cls["status"] == "PASS", cls


def test_unnamed_phrase_detail_names_phrase_line_and_text_not_just_a_count(tmp_path):
    common = _repo(tmp_path)
    _seed(tmp_path)
    rel = _plan_with(
        tmp_path,
        "Do not wait for the PM.\n\nDo not change the parser; awaiting the PM.\n\n"
        "Do not change the parser; awaiting the PM.",
    )
    cls = _gate({"plan": rel}, common)["classes"]["RULINGS"]
    assert cls["status"] == "DEFECT"
    both = _lines_of(tmp_path, rel, "Do not change the parser")
    assert len(both) == 2
    assert "1 unnamed defer-to-PM phrase(s)" in cls["detail"]
    for n in both:
        assert f"line {n} 'awaiting the PM' [unnamed]: Do not change the parser; awaiting the PM." in cls["detail"]


def test_deferred_and_contradicted_rulings_are_located_in_the_detail(tmp_path):
    common = _repo(tmp_path)
    _seed(tmp_path)
    rel = _plan_with(
        tmp_path,
        "Whether the private repo needs a licence is pending a PM ruling?\n\n"
        f"We will not follow this ruling ({_RULING.id}).",
    )
    cls = _gate({"plan": rel}, common)["classes"]["RULINGS"]
    (deferred,) = _lines_of(tmp_path, rel, "pending a PM ruling")
    (contradicted,) = _lines_of(tmp_path, rel, "We will not follow this ruling")
    assert f"line {deferred} 'pending a PM ruling' [{_RULING.id}]" in cls["detail"]
    assert f"line {contradicted} '{_RULING.id}' [{_RULING.id}, cited_with_negation]: We will not follow" in cls["detail"]


def test_the_engine_stamp_refuses_a_plan_with_a_deviation_or_a_deferred_ruling(tmp_path):
    from coordinator_core.review_assemble.exec_auth_stamp import _engine_rule_refusal

    _repo(tmp_path)
    _seed(tmp_path)
    clean = "---\ntitle: t\n---\n\nBody.\n"
    deviating = "---\ntitle: t\ndeviation: dropped R3\n---\n\nBody.\n"
    deferring = clean + "\nWhether the private repo needs a licence is pending a PM ruling?\n"
    assert _engine_rule_refusal(clean, tmp_path, "state/sizings/x.yaml") is None
    assert "deviation" in _engine_rule_refusal(deviating, tmp_path, "state/sizings/x.yaml")
    assert _RULING.id in _engine_rule_refusal(deferring, tmp_path, "state/sizings/x.yaml")


_NEG_RULING = Ruling(
    id="fix-dont-file",
    pm_turn="state/sizings/x.yaml R1",
    scope=("grind",),
    text="fix, don't file.",
    recorded="2026-12-08",
)


def test_a_plan_quoting_a_negated_ruling_verbatim_passes_rulings(tmp_path):
    common = _repo(tmp_path)
    assert store.append(tmp_path, _NEG_RULING).get("applied") == [_NEG_RULING.id]
    rel = _plan_with(tmp_path, "## PM brief\n\n> Fix, don't file.\n\n> if you did not get a reply, then unimatrix is not working.")
    assert _gate({"plan": rel}, common)["classes"]["RULINGS"]["status"] == "PASS"


@pytest.mark.parametrize("prose", ["We will not do fix-dont-file.", "We defer fix-dont-file to the PM."])
def test_a_plan_negating_or_deferring_the_ruling_still_fails_rulings(tmp_path, prose):
    common = _repo(tmp_path)
    assert store.append(tmp_path, _NEG_RULING).get("applied") == [_NEG_RULING.id]
    rel = _plan_with(tmp_path, prose)
    assert _gate({"plan": rel}, common)["classes"]["RULINGS"]["status"] == "DEFECT"
