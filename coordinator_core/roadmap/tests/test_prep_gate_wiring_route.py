"""PRIME_EXIT carries advisory wiring-route warnings (undeclared consumer, unwired inherited criterion) without changing a verdict."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from coordinator_core.roadmap import prep_gate as pg
from coordinator_core.roadmap.tests.test_prep_gate_four_legs import _write_plan

_WIRED_STATEMENT = (
    "`coordinator-invoke plan.prep_gate` reports per class; "
    "`python -m pytest coordinator_core/ops/tests/test_plan_prep_gate.py` passes"
)

_SIZING_TEMPLATE = """exit_criterion:
  statement: "{statement}"
  accepted:
    pm_quote: "yes"
    on: "2026-11-30"
    mode: pm
"""


def _fm(statement: str = _WIRED_STATEMENT, derived: str = "state/sizings/2026-11-30-fx.yaml", extra: str = "") -> str:
    return (
        "census: []\ncapabilities: []\nprime_exit_criterion:\n"
        f'  statement: "{statement}"\n  derived_from: {derived}\n{extra}'
    )


def _row(rid: str, writes: str, extra: str = "") -> str:
    return (
        f"- id: {rid}\n  title: row {rid}\n  body: Edit the module.\n  change_kind: code-edit\n"
        f"  surface: {writes.strip('[]').split(',')[0]}\n  writes: {writes}\n"
        f"  queue_scope: project\n  disposition: open\n{extra}"
    )


def _gate(tmp_path: Path, spine: str, fm: str, slug: str = "2026-11-30-wr.md") -> dict:
    (tmp_path / "coordinator_core").mkdir(exist_ok=True)
    plan = _write_plan(tmp_path, slug, frontmatter=fm, spine=spine)
    return pg.gate_plan(tmp_path, plan)


def _warnings(report: dict) -> list:
    return report["classes"]["PRIME_EXIT"]["wiring_warnings"]


def test_runtime_rows_without_wiring_warn_with_a_pasteable_stub(tmp_path: Path) -> None:
    report = _gate(tmp_path, _row("C1", "[coordinator_core/a.py]") + _row("C2", "[bin/b.py]"), _fm())
    (warning,) = _warnings(report)
    assert "- id: C1\n    status: not_built\n    built_path: coordinator_core/a.py" in warning
    assert "- id: C2\n    status: not_built\n    built_path: bin/b.py" in warning
    assert report["classes"]["PRIME_EXIT"]["status"] == "PASS"
    assert "advisory: plan rows write runtime code" in report["message"]


def test_empty_wiring_claim_never_warns(tmp_path: Path) -> None:
    report = _gate(tmp_path, _row("C1", "[coordinator_core/a.py]"), _fm(extra="wiring: []\n"))
    assert _warnings(report) == []


def test_docs_and_tests_only_plan_never_warns(tmp_path: Path) -> None:
    spine = _row("C1", "[docs/a.md]") + _row("C2", "[coordinator_core/tests/test_x.py]")
    assert _warnings(_gate(tmp_path, spine, _fm())) == []


def test_part_producing_what_nothing_consumes_warns_and_a_named_consumer_does_not(tmp_path: Path) -> None:
    parts = (
        "wiring:\n  - id: P1\n    status: not_built\n    built_path: coordinator_core/a.py\n"
        "    produces: [feed]\n  - id: P2\n    status: not_built\n    built_path: coordinator_core/b.py\n"
        "    consumes: [other]\n"
    )
    report = _gate(tmp_path, _row("C1", "[coordinator_core/a.py]"), _fm(extra=parts))
    (warning,) = _warnings(report)
    assert "P1 (feed)" in warning

    fed = parts.replace("consumes: [other]", "consumes: [feed]")
    assert _warnings(_gate(tmp_path, _row("C1", "[coordinator_core/a.py]"), _fm(extra=fed), "2026-11-30-wr2.md")) == []
    named = parts.replace("produces: [feed]", "produces: [feed]\n    consumer: P2")
    assert _warnings(_gate(tmp_path, _row("C1", "[coordinator_core/a.py]"), _fm(extra=named), "2026-11-30-wr3.md")) == []


def test_inherited_accepted_statement_failing_the_wiring_clause_warns_with_its_refusal(tmp_path: Path) -> None:
    unwired = "the four fields land and validate"
    sizing = tmp_path / "state" / "sizings" / "2026-11-30-fx.yaml"
    sizing.parent.mkdir(parents=True)
    sizing.write_text(_SIZING_TEMPLATE.format(statement=unwired), encoding="utf-8")
    report = _gate(tmp_path, _row("C1", "[docs/a.md]"), _fm(statement=unwired, extra="wiring: []\n"))
    assert report["classes"]["PRIME_EXIT"]["status"] == "PASS"
    (warning,) = _warnings(report)
    assert pg.wiring_clause_refusal(unwired) in warning

    sizing.write_text(_SIZING_TEMPLATE.format(statement=_WIRED_STATEMENT), encoding="utf-8")
    assert _warnings(_gate(tmp_path, _row("C1", "[docs/a.md]"), _fm(extra="wiring: []\n"), "2026-11-30-wr2.md")) == []


def test_unwired_defect_gains_a_suggested_statement_only_when_rows_name_wiring(tmp_path: Path) -> None:
    unwired = "the four fields land and validate"
    named = _row(
        "C1",
        "[docs/a.md]",
        "  acceptance: |\n    `python -m pytest coordinator_core/ops/tests/test_plan_prep_gate.py` passes\n",
    ).replace("Edit the module.", "Wire `coordinator-invoke plan.prep_gate` to it.")
    prime = _gate(tmp_path, named, _fm(statement=unwired, derived="state/sizings/none.yaml"))["classes"]["PRIME_EXIT"]
    assert prime["kind"] == "prime-exit-unwired"
    assert "suggested statement: `coordinator-invoke plan.prep_gate` is the entry point" in prime["detail"]

    bare = _gate(tmp_path, _row("C1", "[docs/a.md]"), _fm(statement=unwired, derived="state/sizings/none.yaml"), "2026-11-30-wr2.md")
    assert bare["classes"]["PRIME_EXIT"]["kind"] == "prime-exit-unwired"
    assert "suggested statement" not in bare["classes"]["PRIME_EXIT"]["detail"]


def test_live_invoke_prints_the_advisory_in_the_message(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / "coordinator_core").mkdir()
    plan = _write_plan(tmp_path, "2026-11-30-live.md", frontmatter=_fm(), spine=_row("C1", "[coordinator_core/a.py]"))
    repo_root = Path(__file__).resolve().parents[3]
    proc = subprocess.run(
        [sys.executable, "-m", "coordinator_core.invoke", "plan.prep_gate",
         json.dumps({"plan": plan.relative_to(tmp_path).as_posix()}), "--repo", str(tmp_path)],
        cwd=repo_root, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    reply = json.loads(proc.stdout)
    reply = reply.get("result", reply)
    assert "advisory: plan rows write runtime code" in reply["message"]
    assert "status: not_built" in reply["message"]
