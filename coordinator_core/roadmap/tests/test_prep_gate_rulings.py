"""RULINGS class of the mise-prep bar: a plan deferring or contradicting an accepted PM ruling."""

from __future__ import annotations

from pathlib import Path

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


def test_a_newer_pm_turn_citation_clears_the_finding(tmp_path):
    _repo(tmp_path)
    _seed(tmp_path)
    (tmp_path / "state").mkdir(exist_ok=True)
    (tmp_path / "state" / "turn.md").write_text("PM said so", encoding="utf-8")
    rel = _plan_with(
        tmp_path,
        "Whether the private repo needs a licence is pending a PM ruling?\n"
        f"pm_turn: state/turn.md 2026-11-22 {_RULING.id}",
    )
    assert pg.gate_plan(tmp_path, tmp_path / rel)["classes"]["RULINGS"]["status"] == "PASS"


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
