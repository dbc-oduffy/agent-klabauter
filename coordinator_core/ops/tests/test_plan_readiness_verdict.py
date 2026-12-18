"""plan.readiness_verdict: reply shape against the pinned schema, verdict classes, no skip param,
zero spawns and the process-time bar on a representative plan; corrects-list cover, stale
baseline_ref rows and the `blocking` key.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.benchmarks.spawn_counter import _count_spawns_attributed
from coordinator_core.ops import plan_readiness_verdict as op

pytestmark = pytest.mark.complete

_WIKI = "docs" + "/wiki/"
_PERF = _WIKI + "perf.md"

REL = "docs/plans/2026-10-15-fixture.md"
SCHEMA = Path(op.__file__).resolve().parents[1] / "contract" / "readiness-verdict.schema.json"

_SPINE = """- id: C1
  title: Ship it
  body: Do the named work and pin it with a test.
  change_kind: code-edit
  surface: coordinator_core/ops/plan_prep_gate.py
  writes: [coordinator_core/ops/plan_prep_gate.py]
  queue_scope: project
  disposition: open
"""


_WIRED_STATEMENT = (
    '"`coordinator-invoke plan.readiness_verdict` reports per class; '
    '`python -m pytest coordinator_core/ops/tests/test_plan_readiness_verdict.py` passes"'
)


def _plan(root: Path, statement: str = _WIRED_STATEMENT) -> Path:
    (root / "docs" / "plans").mkdir(parents=True)
    (root / REL).write_text(
        "---\ntitle: fixture\nauthor: fixture\nstatus: draft\ncreated: 2026-10-15\n"
        "census:\n  - question: q\n    command: echo a\n    result: '1'\n"
        "capabilities: []\nanchor_premises: []\n"
        f"prime_exit_criterion:\n  statement: {statement}\n"
        "  derived_from: state/sizings/2026-10-15-fixture.yaml\n"
        "---\n\n# Fixture\n\n## Tasks\n\n```yaml plan-tasks\n" + _SPINE + "```\n",
        encoding="utf-8",
    )
    return root / ".git"


def _validate(reply: dict) -> None:
    import jsonschema

    jsonschema.validate(reply, json.loads(SCHEMA.read_text(encoding="utf-8")))


def _gate(*classes: dict, verdict: str = "NOT-PREPPED") -> dict:
    return {
        "plan": REL,
        "verdict": verdict,
        "withheld_rows": [],
        "classes": {f"C{i}": c for i, c in enumerate(classes)},
        "message": "",
    }


PASS = {"status": "PASS", "kind": None, "mechanical": False, "repair": None}
MECH = {"status": "DEFECT", "kind": "prime-exit-suite-tier", "mechanical": True, "repair": "edit it"}
JUDG = {"status": "DEFECT", "kind": "census-incomplete", "mechanical": False, "repair": None}


def test_prepped_plan_without_findings_is_ready():
    out = op.readiness_verdict(_gate(PASS, verdict="PREPPED"), None, [])
    assert (out["verdict"], out["pull_class"], out["mechanical_repairs"]) == ("ready", "none", [])


def test_mechanical_prep_failure_pulls_with_repairs():
    out = op.readiness_verdict(_gate(PASS, MECH), None, [])
    assert (out["verdict"], out["pull_class"]) == ("pulled", "mechanical")
    assert out["mechanical_repairs"] == [
        {"kind": "prime-exit-suite-tier", "target": "C1", "instruction": "edit it"}
    ]


def test_no_writes_executor_heavy_gate_result_reads_mechanical(tmp_path):
    from coordinator_core.roadmap import prep_gate as pg
    from coordinator_core.roadmap.tests.test_prep_gate_four_legs import _CLEAN_FM, _write_plan

    spine = (
        "- id: C1\n  title: Baseline\n  change_kind: code-edit\n  surface: src/a.py\n"
        "  writes: []\n  disposition: open\n  body: |\n    Run `pnpm vitest run`.\n"
    )
    cls = pg.gate_plan(tmp_path, _write_plan(tmp_path, frontmatter=_CLEAN_FM, spine=spine))["classes"]["EXECUTOR_HEAVY"]
    out = op.readiness_verdict(_gate(cls), None, [])
    assert (out["verdict"], out["pull_class"]) == ("pulled", "mechanical")
    assert out["mechanical_repairs"][0]["kind"] == "executor-heavy-command-row"


@pytest.mark.parametrize(
    "writes,command",
    [("[src/a.py]", "pnpm vitest run"), ("[]", "pnpm build"), ("[src/a.py]", "pnpm build")],
    ids=["writes-bearing", "build-class", "writes-bearing-build"],
)
def test_writes_bearing_and_build_class_executor_heavy_read_mechanical(tmp_path, writes, command):
    from coordinator_core.roadmap import prep_gate as pg
    from coordinator_core.roadmap.tests.test_prep_gate_four_legs import _CLEAN_FM, _write_plan

    spine = (
        "- id: C1\n  title: Baseline\n  change_kind: code-edit\n  surface: src/a.py\n"
        f"  writes: {writes}\n  disposition: open\n  body: |\n    Run `{command}`.\n"
    )
    cls = pg.gate_plan(tmp_path, _write_plan(tmp_path, frontmatter=_CLEAN_FM, spine=spine))["classes"]["EXECUTOR_HEAVY"]
    assert cls["status"] == "DEFECT"
    out = op.readiness_verdict(_gate(cls), None, [])
    assert (out["verdict"], out["pull_class"]) == ("pulled", "mechanical")
    assert out["mechanical_repairs"][0]["kind"] == "executor-heavy-command-row"


def test_non_mechanical_prep_failure_is_substantive_and_drops_repairs():
    out = op.readiness_verdict(_gate(MECH, JUDG), None, [])
    assert (out["verdict"], out["pull_class"], out["mechanical_repairs"]) == ("pulled", "substantive", [])


def test_coverage_mechanical_findings_become_repairs():
    cov = {"verdict": "pull", "mechanicalFindings": ["add dlv id"], "judgmentFindings": []}
    out = op.readiness_verdict(_gate(PASS, verdict="PREPPED"), cov, [])
    assert (out["verdict"], out["pull_class"]) == ("pulled", "mechanical")
    assert "add dlv id" in out["mechanical_repairs"][0]["instruction"]


def test_coverage_counts_are_accepted():
    cov = {"verdict": "pull", "mechanicalFindings": 2, "judgmentFindings": 0}
    out = op.readiness_verdict(_gate(PASS, verdict="PREPPED"), cov, [])
    assert len(out["mechanical_repairs"]) == 2


def test_judgment_finding_needs_an_agent():
    cov = {"verdict": "pull", "mechanicalFindings": [], "judgmentFindings": ["scope unclear"]}
    out = op.readiness_verdict(_gate(PASS, verdict="PREPPED"), cov, [])
    assert (out["verdict"], out["pull_class"], out["mechanical_repairs"]) == ("judgment", "none", [])


def test_blocking_or_unknown_reviewer_verdict_fails_closed_to_judgment():
    for verdict in ("reject", "something-new"):
        out = op.readiness_verdict(
            _gate(PASS, verdict="PREPPED"), None, [{"reviewer": "patrik", "verdict": verdict}]
        )
        assert out["verdict"] == "judgment"


def test_approving_reviewers_keep_a_clean_plan_ready():
    out = op.readiness_verdict(
        _gate(PASS, verdict="PREPPED"),
        {"verdict": "approved", "mechanicalFindings": [], "judgmentFindings": []},
        [{"reviewer": "patrik", "verdict": "approved"}],
    )
    assert out["verdict"] == "ready"


def test_refused_prep_gate_is_substantive():
    out = op.readiness_verdict(_gate(PASS, verdict="REFUSED"), None, [])
    assert out["pull_class"] == "substantive"


@pytest.mark.parametrize("bad", [{"force": True}, {"skip": True}, {"skip_prep": True}])
def test_no_skip_or_force_param_is_accepted(tmp_path, bad):
    common = _plan(tmp_path)
    with pytest.raises(ValueError, match="unknown param"):
        op._handler({"plan": REL, **bad}, common)


def test_coverage_must_be_an_object(tmp_path):
    common = _plan(tmp_path)
    with pytest.raises(ValueError, match="coverage"):
        op._handler({"plan": REL, "coverage": "pull"}, common)


def test_zero_dispatchable_rows_fail_spine_and_name_the_em_owned_rows(tmp_path):
    common = _plan(tmp_path)
    plan = tmp_path / REL
    # A code-writing row routes to an executor even when it declares performer: em, so the
    # EM-owned row writes a doc.
    plan.write_text(
        plan.read_text(encoding="utf-8")
        .replace("  disposition: open\n", "  disposition: open\n  performer: em\n")
        .replace("writes: [coordinator_core/ops/plan_prep_gate.py]", "writes: [docs/note.md]"),
        encoding="utf-8",
    )
    reply = op._handler({"plan": REL}, common)
    spine = reply["prep_gate"]["classes"]["SPINE"]
    assert spine["status"] == "DEFECT" and spine["kind"] == "zero-dispatchable-rows"
    assert "owed by the EM: C1" in spine["detail"]
    assert reply["verdict"] == "pulled" and reply["pull_class"] == "substantive"
    assert "owed by the EM: C1" in reply["reason"]
    _validate(reply)


def test_a_plan_moved_mid_blitz_is_judged_and_spine_read_on_its_new_path(tmp_path):
    common = _plan(tmp_path)
    moved = tmp_path / "docs" / "plans" / "2026-10" / Path(REL).name
    moved.parent.mkdir()
    (tmp_path / REL).rename(moved)
    reply = op._handler({"plan": REL}, common)
    new_rel = "docs/plans/2026-10/" + Path(REL).name
    assert reply["plan"] == new_rel
    assert reply["prep_gate"]["plan"] == new_rel
    assert reply["verdict"] != "REFUSED"
    assert reply["prep_gate"]["classes"]["SPINE"]["status"] != "DEFECT"
    _validate(reply)


def test_handler_reply_validates_and_spawns_nothing_under_the_bar(tmp_path, monkeypatch):
    common = _plan(tmp_path)
    with _count_spawns_attributed(monkeypatch) as spawns:
        start = time.process_time()
        reply = op._handler({"plan": REL}, common)
        elapsed_ms = (time.process_time() - start) * 1000
    assert spawns == [], [s.argv for s in spawns]
    assert elapsed_ms < 500, elapsed_ms
    assert reply["plan"] == REL
    assert reply["prep_gate"]["plan"] == REL
    _validate(reply)


def test_oversized_reply_carries_verdict_fields_in_its_first_3000_bytes(tmp_path):
    common = _plan(tmp_path)
    plan = tmp_path / REL
    text = plan.read_text(encoding="utf-8").replace("  disposition: open\n", "  disposition: open\n  performer: em\n")
    extra = "".join(
        _SPINE.replace("id: C1", f"id: X{i}").replace("Ship it", "long " * 40) + "  performer: em\n"
        for i in range(30)
    )
    plan.write_text(text.replace("\n```\n", "\n" + extra + "```\n", 1), encoding="utf-8")
    reply = op._handler({"plan": REL}, common)
    raw = json.dumps(reply)
    assert len(raw.encode("utf-8")) > 3000
    head = raw.encode("utf-8")[:3000].decode("utf-8", errors="ignore")
    for key in ("verdict", "pull_class", "reason", "blocking"):
        assert f'"{key}": {json.dumps(reply[key])}' in head, key
    assert list(reply)[:5] == ["plan", "verdict", "pull_class", "reason", "blocking"]
    assert {"rulings", "mechanical_repairs", "prep_gate"} <= set(reply)
    _validate(reply)


def _ledger(root: Path, rows: list, *, stamped: bool = True, name: str = "rev.md") -> str:
    stamp = "findings_ledger: {rows: 1}\n" if stamped else ""
    (root / name).write_text(
        f"---\nagent_type: coordinator:code-reviewer\n{stamp}---\n# R\n\n## Findings Ledger\n\n"
        f"```json\n{json.dumps(rows)}\n```\n",
        encoding="utf-8",
    )
    return name


def _review(verdict: str, ledger=None, **extra) -> list:
    entry = {"reviewer": "patrik", "verdict": verdict, **extra}
    if ledger is not None:
        entry["ledger"] = ledger
    return [entry]


def _verdict_for(root: Path, reviews: list) -> str:
    return op.readiness_verdict(_gate(PASS, verdict="PREPPED"), None, reviews, root)["verdict"]


def test_complete_coverage_without_findings_is_ready():
    cov = {"verdict": "COMPLETE", "mechanicalFindings": [], "judgmentFindings": []}
    assert op.readiness_verdict(_gate(PASS, verdict="PREPPED"), cov, [])["verdict"] == "ready"


@pytest.mark.parametrize("word", ["INCOMPLETE", "SCOPE-MISMATCH"])
def test_non_clear_coverage_without_findings_never_pulls(word):
    cov = {"verdict": word, "mechanicalFindings": [], "judgmentFindings": []}
    out = op.readiness_verdict(_gate(PASS, verdict="PREPPED"), cov, [])
    assert (out["verdict"], out["pull_class"]) == ("ready", "none")
    assert "carries no findings" in out["reason"]


def _rows(*verdicts, citation="c"):
    return [{"verdict": v, "citation": f"{citation}-{i}"} for i, v in enumerate(verdicts)]


def _premise(rows, reviews=None):
    return op.readiness_verdict(_gate(PASS, verdict="PREPPED"), None, reviews or [], None, rows)


def test_premise_uncheckable_only_ledger_is_ready_with_note():
    rows = _rows("UNCHECKABLE", "UNCHECKABLE", "UNCHECKABLE")
    rows[0]["questionClass"] = 5
    rows[2]["questionClass"] = 4
    out = _premise(rows)
    assert (out["verdict"], out["pull_class"]) == ("ready", "none")
    assert "3 UNCHECKABLE premise row(s) left to reviewer judgment" in out["reason"]
    _validate({"plan": REL, **out, "prep_gate": _gate(PASS, verdict="PREPPED")})


def test_premise_uncheckable_citing_a_ruling_never_pulls_on_repeat_passes():
    rows = [{"verdict": "UNCHECKABLE", "citation": "Settled premises: ruling X", "evidence": "state/apm-rulings/x.md"}]
    outs = [_premise(rows) for _ in range(3)]
    assert [(o["verdict"], o["pull_class"]) for o in outs] == [("ready", "none")] * 3


def test_premise_blocking_citation_is_capped_at_200_characters():
    out = _premise([{"verdict": "UNRESOLVED", "citation": "y" * 300}])
    assert "y" * 200 in out["reason"]
    assert "y" * 201 not in out["reason"]


def test_premise_uncheckable_plus_resolves_is_ready():
    assert _premise(_rows("UNCHECKABLE", "RESOLVES"))["verdict"] == "ready"


@pytest.mark.parametrize("word", ["UNRESOLVED", "CONTRADICTED"])
def test_premise_unresolved_or_contradicted_row_blocks_and_names_citation(word):
    out = _premise(_rows("UNCHECKABLE", word, citation="wiki/path.md"))
    assert (out["verdict"], out["pull_class"]) == ("judgment", "none")
    assert f"premise-check: {word} wiki/path.md-1" in out["reason"]
    _validate({"plan": REL, **out, "prep_gate": _gate(PASS, verdict="PREPPED")})


def test_premise_unknown_row_verdict_is_refused(tmp_path):
    common = _plan(tmp_path)
    with pytest.raises(ValueError, match=r"premise\.rows\[0\]"):
        op._handler({"plan": REL, "premise": {"rows": _rows("MAYBE")}}, common)


def test_premise_with_premise_check_review_drops_the_review_entry(tmp_path):
    common = _plan(tmp_path)
    reviews = [{"reviewer": "premise-check", "verdict": "BLOCKED"}]
    reply = op._handler({"plan": REL, "premise": {"rows": _rows("RESOLVES")}, "reviews": reviews}, common)
    assert "premise-check" not in reply["reason"]


def test_c5bf35_inputs_return_a_usable_reply_not_an_error(tmp_path):
    """Run c5bf35 passed premise-check=OK among reviews plus UNCHECKABLE premise rows."""
    common = _plan(tmp_path)
    reviews = [
        {"reviewer": "premise-check", "verdict": "OK"},
        {"reviewer": "coordinator:staff-eng", "verdict": "WARN"},
        {"reviewer": "coordinator:apm", "verdict": "WARN"},
    ]
    reply = op._handler(
        {"plan": REL, "premise": {"rows": _rows("UNCHECKABLE", "UNCHECKABLE")}, "reviews": reviews}, common
    )
    assert reply["verdict"] == "judgment"
    assert "premise-check" not in reply["reason"]


def test_premise_reaches_the_op_through_the_handler(tmp_path):
    common = _plan(tmp_path)
    reply = op._handler({"plan": REL, "premise": {"rows": _rows("CONTRADICTED", citation="zz")}}, common)
    assert "premise-check: CONTRADICTED zz-0" in reply["reason"]
    _validate(reply)


def test_premise_empty_rows_behave_as_absent(tmp_path):
    common = _plan(tmp_path)
    a = op._handler({"plan": REL}, common)
    b = op._handler({"plan": REL, "premise": {"rows": []}}, common)
    assert a == b


def test_premise_overflowing_citations_end_with_more_tail():
    out = _premise(_rows(*["UNRESOLVED"] * 10, citation="x" * 190))
    assert out["verdict"] == "judgment"
    assert out["reason"].endswith("more premise row(s)")
    assert len(out["reason"]) <= 1000


@pytest.mark.parametrize("verdict", ["WARN", "BLOCKED"])
def test_verified_ledger_makes_warn_and_blocked_ready(tmp_path, verdict):
    ledger = _ledger(tmp_path, [{"id": "F1", "verified": True}])
    assert _verdict_for(tmp_path, _review(verdict, ledger)) == "ready"


def test_warn_without_ledger_unstamped_or_unverified_stays_judgment(tmp_path):
    assert _verdict_for(tmp_path, _review("WARN")) == "judgment"
    assert _verdict_for(tmp_path, _review("WARN", "missing.md")) == "judgment"
    unstamped = _ledger(tmp_path, [{"id": "F1", "verified": True}], stamped=False, name="u.md")
    assert _verdict_for(tmp_path, _review("WARN", unstamped)) == "judgment"
    mixed = _ledger(
        tmp_path, [{"id": "F1", "verified": True}, {"id": "F2"}], name="m.md"
    )
    assert _verdict_for(tmp_path, _review("WARN", mixed)) == "judgment"


def test_stamped_ledger_with_no_rows_leaves_review_at_judgment(tmp_path):
    ledger = _ledger(tmp_path, [])
    assert _verdict_for(tmp_path, _review("BLOCKED", ledger)) == "judgment"


@pytest.mark.parametrize("status", ["em-rejected", "suspended"])
def test_non_applied_row_leaves_review_at_judgment(tmp_path, status):
    ledger = _ledger(tmp_path, [{"id": "F1", "verified": True, "status": status}])
    assert _verdict_for(tmp_path, _review("BLOCKED", ledger)) == "judgment"


def test_applied_status_row_is_clear(tmp_path):
    ledger = _ledger(tmp_path, [{"id": "F1", "verified": True, "status": "applied"}])
    assert _verdict_for(tmp_path, _review("WARN", ledger)) == "ready"


@pytest.mark.parametrize("verdict", ["PIVOT", "REJECTED", "FAILED", "mystery"])
def test_ledger_never_clears_other_verdicts(tmp_path, verdict):
    ledger = _ledger(tmp_path, [{"id": "F1", "verified": True}])
    assert _verdict_for(tmp_path, _review(verdict, ledger)) == "judgment"


def test_unknown_key_in_a_review_entry_changes_nothing(tmp_path):
    ledger = _ledger(tmp_path, [{"id": "F1", "verified": True}])
    assert _verdict_for(tmp_path, _review("WARN", ledger, extra_key="x")) == "ready"
    assert _verdict_for(tmp_path, _review("WARN", extra_key="x")) == "judgment"


def test_handler_reads_the_ledger_and_never_writes_it(tmp_path):
    common = _plan(tmp_path)
    ledger = _ledger(tmp_path, [{"id": "F1", "verified": True}])
    absolute = str(tmp_path / ledger)
    before = (tmp_path / ledger).read_bytes()
    reply = op._handler({"plan": REL, "reviews": _review("WARN", absolute)}, common)
    assert (tmp_path / ledger).read_bytes() == before
    assert "needs an agent" not in reply["reason"]


def test_handler_reply_for_a_suite_tier_statement_validates(tmp_path):
    common = _plan(tmp_path, statement="the fast tier is green")
    reply = op._handler({"plan": REL}, common)
    _validate(reply)
    assert reply["verdict"] in {"pulled", "judgment", "ready"}


def _corrects_plan(root: Path, corrects: str, fixer_disposition: str = "open", ref: str = "aaa111") -> Path:
    (root / "docs" / "plans").mkdir(parents=True)
    (root / "coordinator_core" / "ops").mkdir(parents=True)
    spine = _SPINE + _SPINE.replace("id: C1", "id: C2").replace(
        "disposition: open", f"disposition: {fixer_disposition}"
    )
    (root / REL).write_text(
        "---\ntitle: fixture\nauthor: fixture\nstatus: draft\ncreated: 2026-10-15\n"
        "census:\n  - question: q\n    command: grep -c a b\n    result: '1'\n"
        "capabilities: []\nanchor_premises: []\n"
        f"{corrects}"
        f"prime_exit_criterion:\n  statement: {_WIRED_STATEMENT}\n"
        "  derived_from: state/sizings/2026-10-15-fixture.yaml\n"
        f"  falsifier:\n    how: run it\n    baseline_output: out\n    baseline_ref: {ref}\n"
        "    expected_when_true: ok\n"
        "---\n\n# Fixture\n\n## Tasks\n\n```yaml plan-tasks\n" + spine + "```\n",
        encoding="utf-8",
    )
    return root / ".git"


_CORRECTS = "corrects:\n  - citation: tree claim X\n    fixed_by: C2\n"


def _op_reply(root: Path, rows: list) -> dict:
    reply = op._handler({"plan": REL, "premise": {"rows": rows}}, root)
    _validate(reply)
    return reply


def _row(verdict="CONTRADICTED", citation="see tree claim X here", **extra) -> dict:
    return {"verdict": verdict, "citation": citation, **extra}


def test_contradicted_row_on_corrects_list_with_spine_fix_is_a_note(tmp_path):
    common = _corrects_plan(tmp_path, _CORRECTS)
    reply = _op_reply(common, [_row()])
    assert "premise-check: CONTRADICTED" not in reply["reason"]
    assert reply["blocking"] == []
    assert "tree claim X -> C2" in reply["reason"]


def test_plan_whose_only_blockers_are_corrected_reads_ready(tmp_path):
    corrects = _CORRECTS + "  - citation: tree claim Y\n    fixed_by: C1\n"
    common = _corrects_plan(tmp_path, corrects)
    rows = [_row(), _row(citation="tree claim Y"), _row("RESOLVES", citation="other")]
    reply = _op_reply(common, rows)
    assert reply["verdict"] == "ready"
    assert reply["blocking"] == []
    assert "2 CONTRADICTED premise row(s) the plan corrects" in reply["reason"]


def test_corrects_entry_fixed_by_commit_shas_covers_the_row(tmp_path):
    # Shape from a live halt: `fixed_by` names landed commits, as the premise checker cites them.
    corrects = 'corrects:\n  - citation: tree claim X\n    fixed_by: "6b07cc0fa, 8fdeaddba, 0044cec8b"\n'
    common = _corrects_plan(tmp_path, corrects)
    reply = _op_reply(common, [_row(citation="corrects: 'tree claim X'", evidence="on corrects: -> 0044cec8b")])
    assert reply["verdict"] == "ready"
    assert reply["blocking"] == []


_TWO = (
    "corrects:\n  - citation: tree claim X\n    fixed_by: C2\n"
    "  - citation: tree claim Y\n    fixed_by: C1\n"
)
_COMPOSITE = "tree claim X holds; tree claim Y is designed (...)"


def test_composite_citation_with_every_sentence_corrected_is_a_note(tmp_path):
    reply = _op_reply(_corrects_plan(tmp_path, _TWO), [_row(citation=_COMPOSITE)])
    assert reply["blocking"] == []
    assert "tree claim X + tree claim Y -> C2, C1" in reply["reason"]


def test_composite_citation_with_an_uncited_sentence_still_blocks(tmp_path):
    reply = _op_reply(_corrects_plan(tmp_path, _TWO), [_row(citation=_COMPOSITE + ". unrelated claim Z")])
    assert reply["blocking"] != []


def test_composite_cover_ignores_entries_without_a_live_fixer(tmp_path):
    corrects = _TWO.replace("fixed_by: C1", "fixed_by: C9")
    reply = _op_reply(_corrects_plan(tmp_path, corrects), [_row(citation=_COMPOSITE)])
    assert reply["blocking"] != []


@pytest.mark.parametrize(
    "corrects, disposition",
    [
        ("corrects:\n  - citation: tree claim X\n    fixed_by: C9\n", "open"),
        (_CORRECTS, "backlogged"),
        (_CORRECTS, "spun_off"),
    ],
)
def test_corrects_entry_without_a_live_fixing_row_still_blocks(tmp_path, corrects, disposition):
    common = _corrects_plan(tmp_path, corrects, disposition)
    reply = _op_reply(common, [_row()])
    assert reply["verdict"] == "judgment"
    assert reply["blocking"] == ["premise-check: CONTRADICTED see tree claim X here"]


# Plan schema 2.39.0 types `corrects`, so a malformed entry fails the prep gate before the
# premise rows are read; it must never reach the note path.
@pytest.mark.parametrize(
    "corrects", ["corrects:\n  - citation: tree claim X\n", "corrects: nonsense\n"]
)
def test_malformed_corrects_is_pulled_as_schema_invalid(tmp_path, corrects):
    reply = _op_reply(_corrects_plan(tmp_path, corrects), [_row()])
    assert reply["verdict"] == "pulled"
    assert "SCHEMA:schema-invalid" in reply["reason"]


def test_unresolved_row_on_corrects_list_still_blocks(tmp_path):
    common = _corrects_plan(tmp_path, _CORRECTS)
    reply = _op_reply(common, [_row("UNRESOLVED")])
    assert reply["verdict"] == "judgment"
    assert reply["blocking"] == ["premise-check: UNRESOLVED see tree claim X here"]


def test_corrects_citation_is_whitespace_normalised_and_case_sensitive(tmp_path):
    common = _corrects_plan(tmp_path, _CORRECTS)
    assert _op_reply(common, [_row(citation="tree   claim\nX")])["verdict"] == "ready"
    assert _op_reply(common, [_row(citation="TREE CLAIM X")])["verdict"] == "judgment"


_P4 = "store-contract wiki line 58"
_P4_CORRECTS = f"corrects:\n  - citation: {_P4}\n    fixed_by: C2\n"
_P4_ROW = "There is no live p4 call from a route (store-contract wiki line 58)"


def test_row_sharing_a_declared_anchor_with_a_live_corrects_entry_is_an_intended_correction(tmp_path):
    reply = _op_reply(_corrects_plan(tmp_path, _P4_CORRECTS), [_row(citation=_P4_ROW)])
    assert reply["blocking"] == []
    assert reply["verdict"] == "ready"
    assert f"{_P4} -> C2" in reply["reason"]
    assert "intended corrections the resolver may take" in reply["reason"]


def test_file_line_anchor_covers_a_reworded_row(tmp_path):
    page = "docs/wiki" + "/store.md"
    corrects = f"corrects:\n  - citation: {page}:58\n    fixed_by: C2\n"
    row = _row(citation=f"routes never call p4 ({page}:58)")
    assert _op_reply(_corrects_plan(tmp_path, corrects), [row])["blocking"] == []


def test_anchor_of_an_entry_without_a_live_fixer_still_blocks(tmp_path):
    for fixer, disposition in (("C2", "backlogged"), ("C9", "open")):
        corrects = f"corrects:\n  - citation: {_P4}\n    fixed_by: {fixer}\n"
        reply = _op_reply(_corrects_plan(tmp_path / fixer, corrects, disposition), [_row(citation=_P4_ROW)])
        assert reply["blocking"] == [f"premise-check: CONTRADICTED {_P4_ROW}"]


def test_row_with_a_different_or_no_anchor_still_blocks(tmp_path):
    common = _corrects_plan(tmp_path, _P4_CORRECTS)
    for cite in ("describe (only with -s)", "There is no live p4 call from a cron job (queue doc line 9)"):
        assert _op_reply(common, [_row(citation=cite)])["blocking"] != []


def test_the_fuzzy_paraphrase_matcher_is_gone():
    assert not hasattr(op, "_paraphrase_cover") and not hasattr(op, "_PARAPHRASE_MIN_OVERLAP")


def test_stale_class4_row_is_a_note_and_matching_baseline_ref_still_blocks(tmp_path):
    common = _corrects_plan(tmp_path, "", ref="new222")
    stale = _op_reply(common, [_row(citation="falsifier", baseline_ref="old111")])
    assert stale["verdict"] == "ready"
    assert "superseded baseline old111" in stale["reason"]
    assert stale["blocking"] == []
    fresh = _op_reply(common, [_row(citation="falsifier", baseline_ref="new222")])
    assert fresh["verdict"] == "judgment"
    assert fresh["blocking"] == ["premise-check: CONTRADICTED falsifier"]


def test_ref_stamped_drift_contradiction_is_a_note_and_other_contradictions_still_block(tmp_path):
    common = _corrects_plan(tmp_path, "")
    drift = _row(
        citation="440 halted (read at 6e394b67ba)",
        evidence="census now 447 in working tree; census is Stated at the ref so drift, not load-bearing",
    )
    only = _op_reply(common, [drift])
    assert only["verdict"] == "ready"
    assert only["blocking"] == []
    assert "ref-stamped drift" in only["reason"]
    mixed = _op_reply(common, [drift, _row(citation="real break", evidence="file missing")])
    assert mixed["verdict"] == "judgment"
    assert mixed["blocking"] == ["premise-check: CONTRADICTED real break"]
    unflagged = _op_reply(common, [_row(citation="440 halted", evidence="now 447")])
    assert unflagged["blocking"] == ["premise-check: CONTRADICTED 440 halted"]


def test_non_string_baseline_ref_is_refused(tmp_path):
    common = _corrects_plan(tmp_path, "")
    with pytest.raises(ValueError, match="baseline_ref"):
        op._handler({"plan": REL, "premise": {"rows": [_row(baseline_ref=3)]}}, common)


def test_blocking_is_sorted_deduplicated_and_empty_on_ready():
    rows = [_row("UNRESOLVED", "b"), _row("CONTRADICTED", "a"), _row("UNRESOLVED", "b")]
    out = _premise(rows, [{"reviewer": "a-reviewer", "verdict": "reject"}])
    assert out["blocking"] == [
        "a-reviewer: 'reject'",
        "premise-check: CONTRADICTED a",
        "premise-check: UNRESOLVED b",
    ]
    assert _premise([])["blocking"] == []
    assert op.readiness_verdict(_gate(PASS, verdict="PREPPED"), None, [])["blocking"] == []


def _absent_plan(root: Path, tracked_by: str, open_questions: str = "") -> Path:
    block = f'declared_absent:\n  - citation: bin/verify-routing-table.sh\n    tracked_by: "{tracked_by}"\n'
    common = _corrects_plan(root, block)
    if open_questions:
        plan = root / REL
        plan.write_text(
            plan.read_text(encoding="utf-8") + f"\n## Open questions\n\n{open_questions}\n\n## Later\n",
            encoding="utf-8",
        )
    return common


def _absent_row(verdict="UNRESOLVED") -> dict:
    return _row(verdict, citation="`bin/verify-routing-table.sh` exists")


def test_declared_absent_unresolved_row_with_filed_ask_is_a_note(tmp_path):
    ask = tmp_path / "state" / "asks" / "routing-table.md"
    ask.parent.mkdir(parents=True)
    ask.write_text("ask\n", encoding="utf-8")
    common = _absent_plan(tmp_path, "state/asks/routing-table.md")
    reply = _op_reply(common, [_absent_row()])
    assert reply["verdict"] == "ready"
    assert reply["blocking"] == []
    assert (
        "1 UNRESOLVED premise row(s) the plan declares absent: "
        "bin/verify-routing-table.sh -> state/asks/routing-table.md"
    ) in reply["reason"]


def test_declared_absent_covers_through_an_open_question_or_an_https_url(tmp_path):
    common = _absent_plan(tmp_path, "routing table script not yet built", "- routing table script not yet built?")
    assert _op_reply(common, [_absent_row()])["verdict"] == "ready"
    url = tmp_path / "other"
    url.mkdir()
    common = _absent_plan(url, "https://example.invalid/issues/7")
    assert _op_reply(common, [_absent_row()])["blocking"] == []


def test_declared_absent_with_unresolvable_tracked_by_still_blocks(tmp_path):
    common = _absent_plan(tmp_path, "state/asks/never-filed.md", "- something else entirely")
    reply = _op_reply(common, [_absent_row()])
    assert reply["verdict"] == "judgment"
    assert reply["blocking"] == ["premise-check: UNRESOLVED `bin/verify-routing-table.sh` exists"]


def test_declared_absent_tracked_by_outside_the_repo_does_not_cover(tmp_path):
    (tmp_path / "outside.md").write_text("x", encoding="utf-8")
    root = tmp_path / "repo"
    assert _op_reply(_absent_plan(root, "../outside.md"), [_absent_row()])["verdict"] == "judgment"


def test_declared_absent_never_covers_a_contradicted_row(tmp_path):
    common = _absent_plan(tmp_path, "https://example.invalid/issues/7")
    reply = _op_reply(common, [_absent_row("CONTRADICTED")])
    assert reply["verdict"] == "judgment"
    assert reply["blocking"] == ["premise-check: CONTRADICTED `bin/verify-routing-table.sh` exists"]


def test_plan_whose_only_blocker_is_declared_absent_reads_ready_beside_other_rows(tmp_path):
    common = _absent_plan(tmp_path, "https://example.invalid/issues/7")
    reply = _op_reply(common, [_absent_row(), _row("RESOLVES", citation="other")])
    assert reply["verdict"] == "ready"
    assert reply["blocking"] == []


def test_blocking_is_not_truncated_by_the_reason_tail():
    out = _premise(_rows(*["UNRESOLVED"] * 10, citation="x" * 190))
    assert len(out["blocking"]) == 10
    assert out["reason"].endswith("more premise row(s)")


def _counts(out: dict) -> tuple:
    return out["blocking_findings"], out["advisory_findings"]


def _with_gate(coverage, reviews, root=None, rows=None) -> dict:
    return op.readiness_verdict(_gate(PASS, verdict="PREPPED"), coverage, reviews, root, rows)


def test_warn_review_with_two_uncleared_rows_plus_coverage_findings_reads_0_blocking_19_advisory(tmp_path):
    ledger = _ledger(tmp_path, [{"id": "F1"}, {"id": "F2", "verified": True}, {"id": "F3", "verified": False}])
    cov = {"verdict": "pull", "mechanicalFindings": [], "judgmentFindings": 17}
    out = _with_gate(cov, _review("WARN", ledger), tmp_path)
    assert _counts(out) == (0, 19)
    assert out["reason"].startswith("needs an agent: 0 blocking, 19 advisory: ")
    assert len(out["reason"]) <= 1000
    assert out["blocking_findings"] != len(out["blocking"])
    _validate(out | {"plan": REL, "prep_gate": _gate(PASS, verdict="PREPPED")})


def test_blocked_review_with_unverified_ledger_counts_blocking(tmp_path):
    ledger = _ledger(tmp_path, [{"id": "F1"}])
    assert _counts(_with_gate(None, _review("BLOCKED", ledger), tmp_path)) == (1, 0)
    assert _counts(_with_gate(None, _review("BLOCKED"), tmp_path)) == (1, 0)
    assert _counts(_with_gate(None, _review("reject", "missing.md"), tmp_path)) == (1, 0)


def test_blocked_review_with_verified_ledger_beside_uncleared_warn_is_0_blocking(tmp_path):
    ok = _ledger(tmp_path, [{"id": "F1", "verified": True}], name="a.md")
    bad = _ledger(tmp_path, [{"id": "F1"}], name="b.md")
    reviews = [
        {"reviewer": "a", "verdict": "BLOCKED", "ledger": ok},
        {"reviewer": "b", "verdict": "WARN", "ledger": bad},
    ]
    assert _counts(_with_gate(None, reviews, tmp_path)) == (0, 1)


def test_stamped_all_verified_ledger_on_unrecognised_verdict_still_adds_one(tmp_path):
    ledger = _ledger(tmp_path, [{"id": "F1", "verified": True}])
    assert _counts(_with_gate(None, _review("mystery", ledger), tmp_path)) == (1, 0)


def test_blocked_surface_to_pm_coverage_counts_judgment_findings_as_blocking():
    cov = {"verdict": "BLOCKED-SURFACE-TO-PM", "mechanicalFindings": [], "judgmentFindings": ["a", "b", "c"]}
    assert _counts(_with_gate(cov, [])) == (3, 0)


def test_premise_contradicted_row_is_one_blocking_and_a_covered_row_is_zero(tmp_path):
    assert _counts(_premise([_row("CONTRADICTED")])) == (1, 0)
    common = _corrects_plan(tmp_path, _CORRECTS)
    reply = _op_reply(common, [_row()])
    assert _counts(reply) == (0, 0)
    assert reply["verdict"] == "ready"


def test_ready_reply_carries_zero_counts():
    out = _with_gate(None, [])
    assert out["verdict"] == "ready"
    assert _counts(out) == (0, 0)


def test_substantive_prep_gate_failure_yields_one_prep_gate_ruling():
    out = op.readiness_verdict(_gate(MECH, JUDG), None, [])
    assert [(r["id"], r["source"]) for r in out["rulings"]] == [("J1", "prep-gate")]
    assert "census-incomplete" in out["rulings"][0]["subject"]
    assert out["split_recommended"] is False
    _validate({"plan": REL, **out, "prep_gate": _gate(MECH, JUDG)})


def test_warn_review_and_unresolved_premise_yield_review_and_premise_rulings():
    out = op.readiness_verdict(
        _gate(PASS, verdict="PREPPED"), None,
        [{"reviewer": "patrik", "verdict": "WARN"}], None, _rows("UNRESOLVED", citation="x"),
    )
    assert [(r["id"], r["source"]) for r in out["rulings"]] == [("J1", "review"), ("J2", "premise")]
    assert "declared_absent" in out["rulings"][1]["ask"]


def test_ready_and_mechanical_verdicts_have_no_rulings_and_no_split():
    ready = op.readiness_verdict(_gate(PASS, verdict="PREPPED"), None, [])
    assert (ready["rulings"], ready["split_recommended"]) == ([], False)
    mech = op.readiness_verdict(_gate(PASS, MECH), None, [])
    assert (mech["rulings"], mech["split_recommended"]) == ([], False)


@pytest.mark.parametrize("count,split", [(op.SPLIT_BLOCKING_THRESHOLD - 1, False), (op.SPLIT_BLOCKING_THRESHOLD, True)])
def test_split_recommended_flips_at_the_threshold(count, split):
    cov = {"verdict": "BLOCKED-SURFACE-TO-PM", "mechanicalFindings": [], "judgmentFindings": count}
    out = op.readiness_verdict(_gate(PASS, verdict="PREPPED"), cov, [])
    assert out["blocking_findings"] == count
    assert out["split_recommended"] is split


_R32 = "ctx.data_dir is where graph.db lives"
_AP1 = (
    "anchor_premises:\n  - id: AP1\n    claim: " + _R32 + "\n    check:\n"
    "      command: git grep -l init_graph_db | wc -l\n      expect: '1'\n"
)


def _anchor_plan(root: Path, block: str) -> Path:
    common = _corrects_plan(root, "")
    plan = root / REL
    plan.write_text(plan.read_text(encoding="utf-8").replace("anchor_premises: []\n", block), encoding="utf-8")
    return common


def _anchor_rulings(reply: dict) -> list:
    _validate(reply)
    return [r["subject"] for r in reply["rulings"] if r["source"] == "premise"]


def test_anchor_premises_key_absent_pulls_as_undeclared(tmp_path):
    common = _anchor_plan(tmp_path, "")
    reply = op._handler({"plan": REL}, common)
    assert reply["verdict"] == "judgment"
    assert _anchor_rulings(reply)[0].startswith("anchor-premises-undeclared")


@pytest.mark.parametrize(
    "block",
    [
        "anchor_premises:\n  - id: AP1\n    claim: c\n",
        "anchor_premises:\n  - id: AP1\n    claim: c\n    check: {command: 'git grep -l x | wc -l', expect: ''}\n",
        "anchor_premises:\n  - id: AP1\n    claim: c\n    check: {command: 'python -c 1', expect: '1'}\n",
    ],
)
def test_anchor_without_a_screenable_check_is_a_note_naming_it_not_a_pull(tmp_path, block):
    reply = op._handler({"plan": REL}, _anchor_plan(tmp_path, block))
    assert reply["verdict"] == "ready" and reply["pull_class"] == "none"
    assert reply["blocking"] == [] and reply["mechanical_repairs"] == []
    assert "AP1" in reply["reason"] and "unchecked" in reply["reason"]


def test_r32_anchor_with_an_unevaluable_check_does_not_block_in_the_checker_lane(tmp_path):
    reply = op._handler({"plan": REL, "premise": {"rows": []}}, _anchor_plan(tmp_path, _AP1))
    assert _anchor_rulings(reply) == []
    assert reply["blocking"] == [] and reply["anchor_verdicts"][0]["verdict"] is None


def test_contradicted_anchor_row_is_exactly_one_blocking_finding(tmp_path):
    common = _anchor_plan(tmp_path, _AP1)
    reply = _op_reply(common, [_row(citation=_R32, anchor="AP1")])
    assert reply["blocking_findings"] == 1
    assert _anchor_rulings(reply) == [f"anchor-premise-CONTRADICTED: AP1 -- {_R32}"]


def test_anchor_verdict_ignores_corrects_and_declared_absent(tmp_path):
    corrects = f"corrects:\n  - citation: {_R32}\n    fixed_by: C1\n"
    common = _anchor_plan(tmp_path, corrects + _AP1)
    for verdict in ("CONTRADICTED", "UNRESOLVED"):
        reply = _op_reply(common, [_row(verdict, citation=_R32, anchor="AP1")])
        assert reply["verdict"] == "judgment"
        assert _anchor_rulings(reply)[0].startswith(f"anchor-premise-{verdict}: AP1")
    reply = _op_reply(common, [_row("UNCHECKABLE", citation=_R32, anchor="AP1")])
    assert (reply["verdict"], reply["pull_class"]) == ("pulled", "mechanical")
    assert reply["blocking"] == []
    (repair,) = reply["mechanical_repairs"]
    assert (repair["kind"], repair["target"]) == ("uncheckable-to-falsifier-row", "AP1")


def test_non_anchor_uncheckable_row_still_only_a_note(tmp_path):
    reply = _op_reply(_anchor_plan(tmp_path, "anchor_premises: []\n"), [_row("UNCHECKABLE")])
    assert reply["verdict"] == "ready"


def test_passed_resolves_row_with_the_anchor_id_makes_the_plan_ready(tmp_path):
    reply = _op_reply(_anchor_plan(tmp_path, _AP1), [_row("RESOLVES", citation=_R32, anchor="AP1")])
    assert reply["verdict"] == "ready"


def test_resolves_row_citing_anchor_id_makes_the_plan_ready(tmp_path):
    reply = _op_reply(_anchor_plan(tmp_path, _AP1), [_row("RESOLVES", citation="anchor AP1 -- " + _R32)])
    assert reply["verdict"] == "ready"


def _carry(root: Path, line_hash) -> None:
    from coordinator_core.session.machinery_paths import plan_sidecars_dir

    path = Path(plan_sidecars_dir(str(root))) / f"{Path(REL).stem}.premise-carry.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({
            "schema": "premise-carry/1", "plan": REL, "brief_version": "v", "basis": [],
            "rows": [{"verdict": "RESOLVES", "citation": _R32, "anchor": "AP1", "line_hash": line_hash}],
        }),
        encoding="utf-8",
    )


def test_carry_row_resolves_an_anchor_only_while_its_line_is_unedited(tmp_path):
    from coordinator_core.ops._research_grounding import line_hashes

    common = _anchor_plan(tmp_path, _AP1)
    lines = (tmp_path / REL).read_text(encoding="utf-8").splitlines()
    live = line_hashes("\n".join(lines))[next(i for i, ln in enumerate(lines) if "command: git grep" in ln)]
    _carry(tmp_path, live)
    assert op._handler({"plan": REL}, common)["verdict"] == "ready"
    _carry(tmp_path, "0" * 64)
    reply = op._handler({"plan": REL, "premise": {"rows": []}}, common)  # checker lane
    assert reply["anchor_verdicts"][0]["verdict"] is None and _anchor_rulings(reply) == []


def test_empty_anchor_premises_adds_no_finding(tmp_path):
    assert op._handler({"plan": REL}, _anchor_plan(tmp_path, "anchor_premises: []\n"))["verdict"] == "ready"


def test_non_string_row_anchor_is_refused_naming_the_row(tmp_path):
    common = _anchor_plan(tmp_path, _AP1)
    with pytest.raises(ValueError, match=r"premise\.rows\[0\]\.anchor"):
        op._handler({"plan": REL, "premise": {"rows": [_row(anchor=3)]}}, common)


def test_pure_verdict_without_anchor_findings_is_unchanged():
    out = op.readiness_verdict(_gate(PASS, verdict="PREPPED"), None, [])
    assert out["verdict"] == "ready"


def _plan_reads(monkeypatch, plan: Path, *, fail: bool = False) -> list:
    real = Path.read_text
    seen: list = []

    def read_text(self, *args, **kwargs):
        if self == plan:
            seen.append(self)
            if fail:
                raise PermissionError("denied")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    return seen


@pytest.mark.parametrize("with_rows", [False, True])
def test_unreadable_plan_pulls_with_anchors_unjudged(tmp_path, monkeypatch, with_rows):
    common = _plan(tmp_path)
    _plan_reads(monkeypatch, tmp_path / REL, fail=True)
    params = {"plan": REL}
    if with_rows:
        params["premise"] = {"rows": _rows("RESOLVES")}
    reply = op._handler(params, common)
    assert reply["verdict"] == "pulled"
    assert "anchor-premises-unjudged: plan unreadable (PermissionError)" in reply["blocking"]
    assert reply["prep_gate"]["verdict"] == "REFUSED"
    _validate(reply)


def test_handler_reads_the_plan_once(tmp_path, monkeypatch):
    common = _plan(tmp_path)
    seen = _plan_reads(monkeypatch, tmp_path / REL)
    op._handler({"plan": REL}, common)
    assert len(seen) == 1


def test_missing_plan_stays_an_error_reply(tmp_path):
    common = _plan(tmp_path)
    with pytest.raises(ValueError):
        op._handler({"plan": "docs/plans/absent.md"}, common)


_FILED = "https://example.invalid/issues/1"


def _prose_absent_plan(root: Path, citation: str, tracked_by: str) -> Path:
    block = f'declared_absent:\n  - citation: "{citation}"\n    tracked_by: "{tracked_by}"\n'
    return _corrects_plan(root, block)


def test_declared_absent_entry_with_trailing_parenthetical_covers_the_bare_path_row(tmp_path):
    common = _prose_absent_plan(
        tmp_path, ".next/BUILD_ID (the production build the brief says is on disk)", _FILED
    )
    reply = _op_reply(common, [_row("UNRESOLVED", citation=".next/BUILD_ID")])
    assert reply["verdict"] == "ready"
    assert reply["blocking"] == []
    assert ".next/BUILD_ID" in reply["reason"]


def test_declared_absent_leading_token_matches_whole_tokens_only(tmp_path):
    common = _prose_absent_plan(tmp_path, _PERF + " (note)", _FILED)
    for cited in (_PERF + ".bak", "other/" + _PERF):
        reply = _op_reply(common, [_row("UNRESOLVED", citation=cited)])
        assert reply["verdict"] == "judgment", cited


def test_declared_absent_with_junk_tracked_by_prose_still_blocks(tmp_path):
    common = _prose_absent_plan(tmp_path, _PERF, "n/a ok")
    reply = _op_reply(common, [_row("UNRESOLVED", citation=_PERF)])
    assert reply["blocking"] == ["premise-check: UNRESOLVED " + _PERF]


_WRITES_PATH = "coordinator_core/ops/plan_prep_gate.py"


def test_unresolved_row_on_a_path_a_spine_row_writes_is_expected_absent(tmp_path):
    common = _corrects_plan(tmp_path, "")
    reply = _op_reply(common, [_row("UNRESOLVED", citation=_WRITES_PATH)])
    assert reply["verdict"] == "ready"
    assert reply["blocking"] == []
    assert f"{_WRITES_PATH} -> expected absent" in reply["reason"]


def test_unresolved_citation_naming_a_written_path_and_another_missing_path_blocks(tmp_path):
    common = _corrects_plan(tmp_path, "")
    cited = f"{_WRITES_PATH} and {_WIKI}never-declared.md"
    reply = _op_reply(common, [_row("UNRESOLVED", citation=cited)])
    assert reply["blocking"] == [f"premise-check: UNRESOLVED {cited}"]


def test_written_path_match_is_whole_path_not_a_substring(tmp_path):
    common = _corrects_plan(tmp_path, "")
    for cited in (_WRITES_PATH + ".bak", "other/" + _WRITES_PATH):
        reply = _op_reply(common, [_row("UNRESOLVED", citation=cited)])
        assert reply["blocking"] == [f"premise-check: UNRESOLVED {cited}"], cited


def test_contradicted_row_on_a_written_path_still_blocks(tmp_path):
    common = _corrects_plan(tmp_path, "")
    reply = _op_reply(common, [_row("CONTRADICTED", citation=_WRITES_PATH)])
    assert reply["blocking"] == [f"premise-check: CONTRADICTED {_WRITES_PATH}"]


def test_unresolved_row_matching_no_declared_absent_entry_still_blocks(tmp_path):
    common = _prose_absent_plan(tmp_path, _PERF, _FILED)
    reply = _op_reply(common, [_row("UNRESOLVED", citation="bin/unrelated.py")])
    assert reply["verdict"] == "judgment"
    assert reply["blocking"] == ["premise-check: UNRESOLVED bin/unrelated.py"]


def test_declared_absent_tracked_by_prose_never_resolves(tmp_path):
    common = _prose_absent_plan(tmp_path, _PERF, "Distill pass item 1, absent at head")
    reply = _op_reply(common, [_row("UNRESOLVED", citation=_PERF)])
    assert reply["blocking"] == ["premise-check: UNRESOLVED " + _PERF]


def _declared_verdict(citation, declared):
    rows = [{"verdict": "UNRESOLVED", "citation": citation}]
    return op.readiness_verdict(
        _gate(PASS, verdict="PREPPED"), None, [], None, rows, declared=declared
    )


def test_unresolved_row_on_a_declared_absent_path_is_a_visible_non_blocking_note():
    from coordinator_core.ops.readiness_declared_absent import DeclaredAbsent

    reply = _declared_verdict("docs/new/file.md", DeclaredAbsent(absent=frozenset({"docs/new/file.md"})))
    assert reply["verdict"] == "ready"
    assert "expected absent" in reply["reason"]


def test_unresolved_row_matching_no_declared_absent_path_still_blocks():
    from coordinator_core.ops.readiness_declared_absent import DeclaredAbsent

    reply = _declared_verdict("docs/other.md", DeclaredAbsent(absent=frozenset({"docs/new/file.md"})))
    assert reply["verdict"] == "judgment"
    assert reply["blocking"] == ["premise-check: UNRESOLVED docs/other.md"]


def test_declared_absent_path_present_at_head_blocks_with_its_own_repair_text():
    from coordinator_core.ops.readiness_declared_absent import DeclaredAbsent

    reply = _declared_verdict("docs/old.md", DeclaredAbsent(present_at_head=frozenset({"docs/old.md"})))
    assert reply["verdict"] == "judgment"
    assert reply["blocking"] == ["premise-check: DECLARED-ABSENT-PRESENT docs/old.md"]
    assert "exists at the base sha" in reply["rulings"][0]["ask"]


_CLAIM = "two files carry the marker"
_CENSUS_OLD = "census:\n  - question: q\n    command: grep -c a b\n    result: '1'\n"
_CENSUS_MATCH = (
    "census:\n  - question: 'two files carry the marker'\n    command: grep -c marker docs/m.md\n"
    "    result: '2 at HEAD'\n"
)


def _unmapped_plan(root: Path, anchors: str, census: str = _CENSUS_MATCH) -> Path:
    common = _anchor_plan(root, anchors)
    plan = root / REL
    plan.write_text(plan.read_text(encoding="utf-8").replace(_CENSUS_OLD, census), encoding="utf-8")
    return common


def test_unmapped_anchor_with_a_census_check_is_a_mechanical_repair(tmp_path):
    common = _unmapped_plan(tmp_path, f"anchor_premises:\n  - {_CLAIM}\n")
    reply = op._handler({"plan": REL}, common)
    _validate(reply)
    assert reply["verdict"] == "pulled" and reply["pull_class"] == "mechanical"
    assert reply["rulings"] == [] and reply["blocking_findings"] == 0
    assert _CLAIM not in reply["reason"]
    [repair] = [r for r in reply["mechanical_repairs"] if r["kind"] == "anchor-premise-unchecked"]
    assert repair["target"] == "#0"
    mapping = json.loads(repair["instruction"].split("mapping ", 1)[1])
    assert mapping == {
        "id": "A1", "claim": _CLAIM, "check": {"command": "grep -c marker docs/m.md", "expect": "2"},
    }


def test_unmapped_anchor_without_a_derivable_check_still_rules(tmp_path):
    common = _unmapped_plan(tmp_path, "anchor_premises:\n  - an unrelated claim\n")
    reply = op._handler({"plan": REL}, common)
    assert reply["verdict"] == "judgment" and reply["mechanical_repairs"] == []
    assert _anchor_rulings(reply) == ["anchor-premise-unchecked: #0 (not a mapping)"]


def test_unmapped_anchor_whose_census_command_is_not_grammar_still_rules(tmp_path):
    census = "census:\n  - question: 'two files carry the marker'\n    command: echo a\n    result: '2'\n"
    reply = op._handler({"plan": REL}, _unmapped_plan(tmp_path, f"anchor_premises:\n  - {_CLAIM}\n", census))
    assert reply["verdict"] == "judgment"
    assert _anchor_rulings(reply) == ["anchor-premise-unchecked: #0 (not a mapping)"]


def test_malformed_carried_anchor_row_still_rules_beside_a_repairable_one(tmp_path):
    block = f"anchor_premises:\n  - {_CLAIM}\n  - id: AP2\n    claim: ''\n"
    reply = op._handler({"plan": REL}, _unmapped_plan(tmp_path, block))
    assert reply["verdict"] == "judgment"
    assert _anchor_rulings(reply) == ["anchor-premise-unchecked: AP2 (id and claim must be non-blank strings)"]


def test_failed_anchor_still_rules_and_the_unmapped_one_is_split_out_of_the_rulings():
    out = op.readiness_verdict(
        _gate(PASS, verdict="PREPPED"), None, [],
        anchor_findings=["anchor-premise-unchecked: #0 (not a mapping)", "anchor-premise-CONTRADICTED: A9 -- x"],
        anchor_entries=[_CLAIM], census=[{"question": _CLAIM, "command": "grep -c a b", "result": "1"}],
    )
    assert out["verdict"] == "judgment"
    assert out["blocking"] == ["anchor-premise-CONTRADICTED: A9 -- x"]
    assert out["blocking_findings"] == 1


_R34_ROW = {"id": "F1", "verified": True, "status": "applied", "severity": "major", "scope": "default-path"}


def _r34(root: Path, answered_by, verdict: str = "WARN", spine=None, **row_extra) -> dict:
    row = {**_R34_ROW, **row_extra}
    if answered_by is not None:
        row["answered_by"] = answered_by
    ledger = _ledger(root, [row])
    return op.readiness_verdict(
        _gate(PASS, verdict="PREPPED"), None, _review(verdict, ledger), root, spine_rows=spine
    )


def test_r34_disclosure_only_major_default_path_finding_pulls(tmp_path):
    out = _r34(tmp_path, {"kind": "disclosure"})
    assert out["verdict"] == "pulled"
    assert out["pull_class"] == "mechanical"
    assert [r["kind"] for r in out["mechanical_repairs"]] == ["major-finding-needs-fix-row"]
    assert out["mechanical_repairs"][0]["target"] == "F1"


@pytest.mark.parametrize("answer", [None, {"kind": "pm-waiver"}, {"kind": "fix-row", "row": "NOPE"}])
def test_r34_other_answers_still_pull(tmp_path, answer):
    spine = [{"id": "C9", "disposition": "open"}]
    assert _r34(tmp_path, answer, spine=spine)["verdict"] == "pulled"


def test_r34_pulls_under_an_ok_review_verdict(tmp_path):
    out = _r34(tmp_path, {"kind": "disclosure"}, verdict="OK")
    assert out["verdict"] == "pulled"
    assert out["mechanical_repairs"][0]["kind"] == "major-finding-needs-fix-row"


def test_r34_fix_row_answer_stays_ready(tmp_path):
    spine = [{"id": "C9", "disposition": "open"}]
    assert _r34(tmp_path, {"kind": "fix-row", "row": "C9"}, spine=spine)["verdict"] == "ready"


def test_r34_gem_scope_ruling_answer_no_longer_clears(tmp_path):
    (tmp_path / "ruling.md").write_text("ruling", encoding="utf-8")
    out = _r34(tmp_path, {"kind": "gem-scope-ruling", "ref": "ruling.md"})
    assert out["verdict"] == "pulled"
    instruction = out["mechanical_repairs"][0]["instruction"]
    assert "kind: fix-row" in instruction
    assert "kind: gem-scope-ruling" not in instruction and "G-EM" not in instruction


def test_r34_untagged_row_is_not_judged(tmp_path):
    assert _r34(tmp_path, {"kind": "disclosure"}, severity="minor")["verdict"] == "ready"


def _major_row(**extra) -> dict:
    return {"id": "F1", "severity": "major", "scope": "default-path", **extra}


def _major_verdict(monkeypatch, rows, spine_rows=None, verdict="clear"):
    monkeypatch.setattr(op, "_ledger_read", lambda review, repo_root: (True, rows))
    return op.readiness_verdict(
        _gate(PASS, verdict="PREPPED"), None, [{"reviewer": "r", "verdict": verdict, "ledger": "l.md"}],
        None, None, spine_rows=spine_rows,
    )


def test_unanswered_major_finding_pulls_under_a_clear_review(monkeypatch):
    out = _major_verdict(monkeypatch, [_major_row()])
    assert out["verdict"] != "ready"
    assert any(r["kind"] == op.MAJOR_FINDING_KIND and r["target"] == "F1" for r in out["mechanical_repairs"])


def test_major_finding_answered_by_a_live_fix_row_stays_ready(monkeypatch):
    row = _major_row(answered_by={"kind": "fix-row", "row": "R1"})
    out = _major_verdict(monkeypatch, [row], [{"id": "R1", "disposition": "open"}])
    assert out["verdict"] == "ready"


_LIBCLANG06_ROWS = [
    {"verdict": "RESOLVES", "citation": "state/sizings/x.yaml", "questionClass": 1, "evidence": "file exists"},
    {
        "verdict": "UNCHECKABLE", "citation": "python -m pytest tests/staged_extraction_raw/ -q",
        "questionClass": 4, "evidence": "tests/staged_extraction_raw is plan-created, absent at the ref",
    },
    {
        "verdict": "CONTRADICTED", "citation": "ops/runpod-bands/launch.py ~687-748, archive_argv",
        "questionClass": 2,
        "evidence": "grep -c = 0. corrected: ops/runpod-bands/band_job.py (L1_ARCHIVE, archive_argv)",
    },
    {
        "verdict": "UNCHECKABLE", "citation": "APM two-drive storage ruling", "questionClass": 5,
        "evidence": "no ruling found. convertible: execution-time falsifier row",
    },
]
_INCOMPLETE_REVIEW = [{"reviewer": "premise-check", "verdict": "INCOMPLETE"}]


def test_incomplete_premise_check_with_only_repair_class_rows_repairs_not_pulls():
    out = op.readiness_verdict(
        _gate(PASS, verdict="PREPPED"), None, _INCOMPLETE_REVIEW, None, _LIBCLANG06_ROWS,
    )
    assert out["pull_class"] == "mechanical"
    assert out["blocking"] == [] and out["rulings"] == []
    assert [r["kind"] for r in out["mechanical_repairs"]] == ["premise-citation-corrected"]


def test_incomplete_premise_check_with_a_scope_row_still_pulls():
    rows = _LIBCLANG06_ROWS + [{"verdict": "CONTRADICTED", "citation": "the scope claim", "questionClass": 1}]
    out = op.readiness_verdict(_gate(PASS, verdict="PREPPED"), None, _INCOMPLETE_REVIEW, None, rows)
    assert out["verdict"] == "judgment"
    assert out["blocking"] == ["premise-check: CONTRADICTED the scope claim"]


def test_incomplete_premise_check_review_without_rows_still_pulls():
    out = op.readiness_verdict(_gate(PASS, verdict="PREPPED"), None, _INCOMPLETE_REVIEW, None, None)
    assert out["verdict"] == "judgment"
    assert out["pull_class"] == "none"


def _anchor_class(kind: str) -> dict:
    return {"status": "DEFECT", "kind": kind, "mechanical": False, "repair": None}


def test_not_prepped_gate_with_only_an_anchor_defect_and_no_finding_is_judgment():
    gate = {**_gate(), "classes": {"ANCHOR": _anchor_class("anchor-check-mismatch")}}
    out = op.readiness_verdict(gate, None, [])
    assert out["verdict"] == "judgment"
    assert out["pull_class"] == "none"


def test_not_prepped_gate_with_only_an_unevaluable_anchor_stays_ready():
    gate = {**_gate(), "classes": {"ANCHOR": _anchor_class("anchor-check-unevaluable")}}
    out = op.readiness_verdict(gate, None, [])
    assert out["verdict"] == "ready"


def _pin_rows(root: Path) -> list:
    path = root / ".coordinator-local" / "plan-review-pins.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _prepped_gate(monkeypatch) -> None:
    """Make the prep gate a PREPPED pass so the reply's verdict is ``ready``; pins are written only then."""
    real = op.prep_gate_with_text

    def _prepped(raw_plan, repo_root):
        gate, text = real(raw_plan, repo_root)
        return {**gate, "verdict": "PREPPED", "withheld_rows": [], "classes": {}, "message": ""}, text

    monkeypatch.setattr(op, "prep_gate_with_text", _prepped)


def test_handler_writes_only_the_pin_ledger_for_an_approving_review(tmp_path, monkeypatch):
    from coordinator_core.frontmatter.primitives import approval_body_sha

    _prepped_gate(monkeypatch)
    common = _plan(tmp_path)
    ledger = _ledger(tmp_path, [{"id": "F1", "verified": True}])
    plan_before = (tmp_path / REL).read_bytes()
    ledger_before = (tmp_path / ledger).read_bytes()
    op._handler({"plan": REL, "reviews": _review("APPROVED", ledger)}, common)
    assert (tmp_path / REL).read_bytes() == plan_before
    assert (tmp_path / ledger).read_bytes() == ledger_before
    pins = _pin_rows(tmp_path)
    assert len(pins) == 1
    assert pins[0]["body_sha"] == approval_body_sha(plan_before.decode("utf-8"))
    assert pins[0]["review_sidecar"] == ledger and pins[0]["plan"] == REL


def test_approving_review_on_a_not_ready_plan_appends_no_pin(tmp_path):
    common = _plan(tmp_path)
    ledger = _ledger(tmp_path, [{"id": "F1", "verified": True}])
    reply = op._handler({"plan": REL, "reviews": _review("APPROVED", ledger)}, common)
    assert reply["verdict"] != "ready"
    assert _pin_rows(tmp_path) == []


@pytest.mark.parametrize("verdict", ["WARN", "BLOCKED", "REJECT"])
def test_non_approving_review_appends_no_pin(tmp_path, verdict):
    common = _plan(tmp_path)
    ledger = _ledger(tmp_path, [{"id": "F1", "verified": True}])
    op._handler({"plan": REL, "reviews": _review(verdict, ledger)}, common)
    assert _pin_rows(tmp_path) == []


def test_approving_review_without_an_existing_ledger_appends_no_pin(tmp_path):
    common = _plan(tmp_path)
    op._handler({"plan": REL, "reviews": _review("APPROVED")}, common)
    op._handler({"plan": REL, "reviews": _review("APPROVED", "absent.md")}, common)
    assert _pin_rows(tmp_path) == []


def test_reply_is_identical_with_and_without_the_pin_write(tmp_path, monkeypatch):
    _prepped_gate(monkeypatch)
    common = _plan(tmp_path)
    ledger = _ledger(tmp_path, [{"id": "F1", "verified": True}])
    params = {"plan": REL, "reviews": _review("APPROVED", ledger)}
    with_pin = op._handler(params, common)
    assert len(_pin_rows(tmp_path)) == 1

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(op, "record_review_pins", boom)
    failed = op._handler(params, common)
    notes = failed.pop("notes")
    assert failed == with_pin
    assert notes and "pin not recorded" in notes[0]
    _validate({**failed, "notes": notes})
    assert len(_pin_rows(tmp_path)) == 1


_HOLDER = "coordinator:apm"


@pytest.mark.parametrize("key", ["heldBy", "held_by"])
@pytest.mark.parametrize("with_ledger", [False, True])
def test_blocked_review_held_by_a_holder_is_not_ready_and_names_the_holder(tmp_path, key, with_ledger):
    common = _plan(tmp_path)
    entry = {"reviewer": "coordinator:staff-eng", "verdict": "BLOCKED", key: _HOLDER}
    if with_ledger:
        entry["ledger"] = _ledger(tmp_path, [{"id": "F1", "verified": True}])
    reply = op._handler({"plan": REL, "reviews": [entry]}, common)
    assert reply["verdict"] != "ready"
    assert _HOLDER in reply["reason"]
    assert any(_HOLDER in item for item in reply["blocking"])


def test_ledger_cleared_blocked_review_without_a_holder_stays_ready(tmp_path):
    ledger = _ledger(tmp_path, [{"id": "F1", "verified": True}])
    assert _verdict_for(tmp_path, _review("BLOCKED", ledger)) == "ready"
    assert _verdict_for(tmp_path, _review("BLOCKED", ledger, heldBy="  ")) == "ready"
