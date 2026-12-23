"""Defer/contradict detector: both sides of each decision, no subprocess."""
from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

from coordinator_core.rulings import detect as detect_module
from coordinator_core.rulings.contract import Ruling, Target
from coordinator_core.rulings.detect import _quantity_re, detect

R = Ruling(
    id="no-pending-pm",
    pm_turn="state/sizings/x.yaml R2",
    scope=("plan.prep_gate", "deferral"),
    text="a pending PM ruling is not a state",
    recorded="2026-11-21",
)


_OVERRIDE_TURN = "PM: this overrides the pending ruling; a state for plan.prep_gate is now allowed."


@pytest.fixture(autouse=True)
def _no_spawn(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("subprocess spawned")

    monkeypatch.setattr(subprocess, "Popen", boom)


def _run(text, tmp_path, rulings=(R,)):
    return detect(text, list(rulings), tmp_path)


def test_defer_in_scope_paragraph_refuses_with_ruling_id(tmp_path):
    out = _run("The plan.prep_gate threshold is pending a PM ruling on what to block?", tmp_path)
    assert out["verdict"] == "refuse"
    assert out["deferred"] == ["no-pending-pm"]
    assert out["route"] == "coordinator:apm"
    assert out["unnamed_deferrals"] == []


def test_defer_out_of_scope_with_named_question_passes(tmp_path):
    out = _run("Colour of the logo is pending a PM ruling: red or blue?", tmp_path)
    assert out["verdict"] == "pass"
    assert "route" not in out


def test_unnamed_deferral_refused_without_ruling_match(tmp_path):
    out = _run("Colour of the logo: needs a PM ruling.", tmp_path)
    assert out["verdict"] == "refuse"
    assert out["deferred"] == []
    assert out["unnamed_deferrals"] == ["Colour of the logo: needs a PM ruling."]


@pytest.mark.parametrize(
    "phrase",
    ["pending a PM ruling", "PM to decide", "awaiting PM", "needs a PM ruling", "deferred to the PM"],
)
def test_every_defer_phrase_is_seen(tmp_path, phrase):
    assert _run(f"Open item, {phrase}.", tmp_path)["unnamed_deferrals"]


def test_quoted_defer_phrase_is_a_mention_not_a_deferral(tmp_path):
    assert _run('Remove the "Open, awaiting PM" bullet and `needs a PM ruling` row.', tmp_path)["verdict"] == "pass"
    assert _run('Remove the "bullet"; plan.prep_gate is awaiting PM.', tmp_path)["verdict"] == "refuse"


def test_superseded_ruling_is_not_matched(tmp_path):
    old = Ruling(**{**R.__dict__, "status": "superseded", "superseded_by": "x"})
    out = _run("plan.prep_gate is pending a PM ruling on scope?", tmp_path, [old])
    assert out["verdict"] == "pass"


def test_contradiction_by_id_beside_negation(tmp_path):
    assert _run("We override no-pending-pm here.", tmp_path)["contradicted"] == ["no-pending-pm"]


def test_id_citation_without_negation_passes(tmp_path):
    assert _run("Per no-pending-pm, the stage names its question.", tmp_path)["verdict"] == "pass"


def test_negation_word_inside_cited_id_or_filename_is_not_a_negation(tmp_path):
    rid = "2026-11-10-never-cap-engine-runs-or-workers-heavy-commands-slot-by-same-box-peer-count"
    ruling = Ruling(**{**R.__dict__, "id": rid})
    for text in (
        f"Per {rid}, heavy commands slot by peer count.",
        f"See docs/decisions/{rid}.md for the slotting rule.",
    ):
        assert _run(text, tmp_path, [ruling])["verdict"] == "pass"
    for text in (f"We override {rid} here.", f"We do not follow {rid}."):
        assert _run(text, tmp_path, [ruling])["contradicted"] == [rid]


def test_contradiction_by_quoted_text_and_explicit_marker(tmp_path):
    q = _run("We no longer hold that a pending PM ruling is not a state.", tmp_path)
    assert q["contradicted"] == ["no-pending-pm"]
    assert _run("contradicts: no-pending-pm", tmp_path)["contradicted"] == ["no-pending-pm"]


def test_pm_turn_citation_clears_only_when_dated_after_and_resolvable(tmp_path):
    (tmp_path / "turn.md").write_text(_OVERRIDE_TURN, encoding="utf-8")
    body = "plan.prep_gate is pending a PM ruling on scope?\n"
    good = _run(body + "pm_turn: turn.md 2026-11-22 no-pending-pm\n", tmp_path)
    assert good["verdict"] == "pass"
    for bad in (
        "pm_turn: turn.md 2026-11-21 no-pending-pm",  # not after recorded
        "pm_turn: missing.md 2026-11-22 no-pending-pm",  # unresolvable
        "pm_turn: turn.md 2026-11-22 other-id",  # names another ruling
        "pm_turn: ../turn.md 2026-11-22 no-pending-pm",  # escapes the root
        "per the PM",  # bare
    ):
        assert _run(body + bad + "\n", tmp_path)["deferred"] == ["no-pending-pm"], bad


def test_citation_never_clears_an_unnamed_deferral(tmp_path):
    (tmp_path / "turn.md").write_text(_OVERRIDE_TURN, encoding="utf-8")
    out = _run("plan.prep_gate awaiting PM.\npm_turn: turn.md 2026-11-22 no-pending-pm\n", tmp_path)
    assert out["verdict"] == "refuse"
    assert out["deferred"] == []
    assert out["unnamed_deferrals"]


def test_detect_module_parses_under_python_311_grammar():
    src = Path(detect_module.__file__).read_text(encoding="utf-8")
    ast.parse(src, feature_version=(3, 11))


@pytest.mark.parametrize("sep", [" ", "_", "-", " - ", "__"])
def test_multi_word_quantity_matches_across_separators(sep):
    rx = _quantity_re("wall thickness")
    assert rx.search(f"the wall{sep}thickness is set")
    assert rx.search("the wallthickness is set") is None
    assert rx.search("the wall thicknesses") is None


MECHANISM = "The wait always ends: an attention park ends when the PM answers, and it surfaces to the PM."


def test_pm_as_subject_of_awaited_event_is_not_a_deferral(tmp_path):
    out = _run(MECHANISM, tmp_path)
    assert out["verdict"] == "pass"
    assert out["unnamed_deferrals"] == []


def test_real_unnamed_deferral_still_refuses_with_no_deferred_ids(tmp_path):
    out = _run("Open item: parked awaiting the PM.", tmp_path)
    assert out["verdict"] == "refuse"
    assert out["deferred"] == []
    assert out["unnamed_deferrals"]


def test_unnamed_deferral_far_from_scope_does_not_name_a_ruling(tmp_path):
    filler = "\n".join(f"line {i}" for i in range(6))
    text = f"Touches plan.prep_gate here.\n{filler}\nOpen item: awaiting the PM."
    out = _run(text, tmp_path)
    assert out["verdict"] == "refuse"
    assert out["deferred"] == []


def test_named_ruling_deferral_names_only_that_id(tmp_path):
    other = Ruling(id="other", pm_turn="x", scope=("logo",), text="logo is red", recorded="2026-11-21")
    text = "The logo colour is settled.\n" + "\n".join(f"l{i}" for i in range(5)) + "\nplan.prep_gate is awaiting PM."
    out = _run(text, tmp_path, rulings=(R, other))
    assert out["deferred"] == ["no-pending-pm"]


_FOLLOW_UP_PHRASES = [
    "a follow-up ask",
    "a follow-up baton",
    "a follow-up plan",
    "a follow-up run",
    "a separate ask",
    "a later ask",
    "a future ask",
]


@pytest.mark.parametrize("phrase", _FOLLOW_UP_PHRASES)
def test_scope_hit_follow_up_exit_is_refused_even_with_a_question_mark(tmp_path, phrase):
    out = _run(f"Is the plan.prep_gate threshold settled? That is left to {phrase}.", tmp_path)
    assert out["verdict"] == "refuse"
    assert out["deferred"] == ["no-pending-pm"]
    assert out["route"] == "coordinator:apm"
    assert out["pm_verbatims"] == {"no-pending-pm": R.text}
    assert "follow-up ask" in out["message"]


def test_follow_up_phrase_outside_every_ruling_scope_passes(tmp_path):
    out = _run("Colour of the logo goes to a follow-up ask.", tmp_path)
    assert out["verdict"] == "pass"
    assert "pm_verbatims" not in out


def test_follow_up_on_a_scope_out_line_is_still_refused(tmp_path):
    out = _run("no-pending-pm is scoped out to a follow-up ask.", tmp_path)
    assert out["verdict"] == "refuse"
    assert out["deferred"] == ["no-pending-pm"]


def test_quoted_follow_up_phrase_is_a_mention(tmp_path):
    out = _run('The plan.prep_gate rule bans the phrase "a follow-up ask".', tmp_path)
    assert out["verdict"] == "pass"


_SPINE = """```yaml plan-tasks
- id: C1
  title: apply the ruling
  traces_to_brief: "{brief}"
  body: |
    {body}
```
"""


def test_plan_tasks_row_citing_the_ruling_id_clears_the_follow_up_exit(tmp_path):
    prose = "plan.prep_gate scope: the rest goes to a follow-up ask.\n\n"
    spine = _SPINE.format(brief="no-pending-pm", body="do it")
    assert _run(prose + spine, tmp_path)["verdict"] == "pass"
    by_body = _SPINE.format(brief="x", body="applies no-pending-pm in the gate")
    assert _run(prose + by_body, tmp_path)["verdict"] == "pass"


def test_prose_naming_the_ruling_without_a_row_stays_refused(tmp_path):
    prose = "no-pending-pm: the rest goes to a follow-up ask.\n\n"
    unrelated_row = _SPINE.format(brief="other-id", body="something else")
    out = _run(prose + unrelated_row, tmp_path)
    assert out["verdict"] == "refuse"
    assert out["deferred"] == ["no-pending-pm"]
    assert _run(prose + "Per no-pending-pm we act.", tmp_path)["verdict"] == "refuse"


def test_follow_up_exit_never_adds_an_unnamed_deferral(tmp_path):
    out = _run("plan.prep_gate leftovers go to a follow-up ask.", tmp_path)
    assert out["unnamed_deferrals"] == []


_NEGATED_HANDOFFS = [
    "plan.prep_gate: no row asks the PM for a grant.",
    "plan.prep_gate: never ask the PM.",
    "plan.prep_gate: never ask the PM to approve it.",
    "plan.prep_gate: Nothing is deferred to the PM.",
    "plan.prep_gate: Do not wait for the PM.",
    "plan.prep_gate: we won't park this on the PM.",
    "plan.prep_gate: there are no open questions.",
]
_REAL_HANDOFFS = [
    "plan.prep_gate: Do not change the parser; awaiting the PM.",
    "plan.prep_gate: The gate is not built, needs a PM ruling.",
    "plan.prep_gate: The gate is not built and needs a PM ruling.",
    "plan.prep_gate: Do not guess, wait for the PM.",
    "plan.prep_gate: not without the PM to decide.",
    "plan.prep_gate: Never mind that. The PM to decide.",
]


@pytest.mark.parametrize("text", _NEGATED_HANDOFFS)
def test_a_negated_handoff_in_scope_of_a_ruling_passes(tmp_path, text):
    out = _run(text, tmp_path)
    assert out["verdict"] == "pass", out
    assert out["deferred"] == [] and out["unnamed_deferrals"] == []


@pytest.mark.parametrize("text", _REAL_HANDOFFS)
def test_a_handoff_outside_the_negation_clause_still_refuses(tmp_path, text):
    out = _run(text, tmp_path)
    assert out["verdict"] == "refuse", out
    assert out["locations"][0]["line"] == 1


def test_a_negation_word_inside_an_identifier_is_not_negation(tmp_path):
    out = _run("plan.prep_gate: no-pending-pm is not-a-thing_never, awaiting the PM.", tmp_path)
    assert out["verdict"] == "refuse"
    assert _run("plan.prep_gate: do-not-touch/never.md is awaiting the PM.", tmp_path)["verdict"] == "refuse"


def test_a_negated_follow_up_exit_is_not_a_deferral_and_a_real_one_stays(tmp_path):
    assert _run("plan.prep_gate: there is no follow-up ask.", tmp_path)["verdict"] == "pass"
    assert _run("plan.prep_gate: leftovers go to a follow-up ask.", tmp_path)["deferred"] == ["no-pending-pm"]


FRONTMATTER = "---\ntitle: t\n---\n\n"


def test_locations_name_phrase_line_and_text_for_each_unnamed_phrase(tmp_path):
    text = FRONTMATTER + "Intro.\n\nThe repo is awaiting the PM.\n\nmid\n\nThe repo is awaiting the PM.\n"
    out = _run(text, tmp_path)
    assert out["unnamed_deferrals"] == ["The repo is awaiting the PM."]
    assert [(loc["kind"], loc["phrase"], loc["line"], loc["text"]) for loc in out["locations"]] == [
        ("unnamed", "awaiting the PM", 7, "The repo is awaiting the PM."),
        ("unnamed", "awaiting the PM", 11, "The repo is awaiting the PM."),
    ]


def test_locations_hold_for_crlf_text(tmp_path):
    text = (FRONTMATTER + "Intro.\n\nThe repo is awaiting the PM.\n").replace("\n", "\r\n")
    (loc,) = _run(text, tmp_path)["locations"]
    assert (loc["line"], loc["text"]) == (7, "The repo is awaiting the PM.")


def test_a_deferred_ruling_is_located_at_the_defer_phrase(tmp_path):
    text = FRONTMATTER + "Intro.\n\nplan.prep_gate threshold is pending a PM ruling on what to block?\n"
    out = _run(text, tmp_path)
    assert out["deferred"] == ["no-pending-pm"]
    assert out["locations"] == [
        {
            "kind": "deferred",
            "phrase": "pending a PM ruling",
            "line": 7,
            "text": "plan.prep_gate threshold is pending a PM ruling on what to block?",
            "ruling": "no-pending-pm",
        }
    ]


def test_a_follow_up_deferral_is_located_at_the_follow_up_phrase(tmp_path):
    text = FRONTMATTER + "Intro.\n\nplan.prep_gate leftovers go to a follow-up ask.\n"
    (loc,) = _run(text, tmp_path)["locations"]
    assert (loc["kind"], loc["phrase"], loc["line"], loc["ruling"]) == ("deferred", "follow-up ask", 7, "no-pending-pm")


def test_each_contradiction_reason_is_located(tmp_path):
    text = FRONTMATTER + "Intro.\n\nWe override no-pending-pm here.\n"
    (loc,) = _run(text, tmp_path)["locations"]
    assert loc == {
        "kind": "contradicted",
        "phrase": "no-pending-pm",
        "line": 7,
        "text": "We override no-pending-pm here.",
        "ruling": "no-pending-pm",
        "reason": "cited_with_negation",
    }
    explicit = _run(FRONTMATTER + "a\n\ncontradicts: no-pending-pm\n", tmp_path)["locations"][0]
    assert (explicit["reason"], explicit["line"]) == ("explicit_contradicts", 7)


def test_a_target_mismatch_is_located_past_a_dropped_pm_turn_line(tmp_path):
    ruling = Ruling(
        id="cap",
        pm_turn="x",
        scope=("budget",),
        text="the gate threshold is 5 mm",
        recorded="2026-11-21",
        targets=(Target(quantity="gate threshold", value=5, unit="mm", comparator="=="),),
    )
    (tmp_path / "turn.md").write_text("PM turn", encoding="utf-8")
    text = "pm_turn: turn.md 2026-11-22 other-id\n\nThe budget gate threshold is 9 mm.\n"
    (loc,) = _run(text, tmp_path, [ruling])["locations"]
    assert (loc["reason"], loc["line"], loc["text"]) == ("target_mismatch", 3, "The budget gate threshold is 9 mm.")


_RULE_TEXT = "choose views before seeing the score"
V = Ruling(id="view-rule", pm_turn="x", scope=("views",), text=_RULE_TEXT, recorded="2026-11-21")


@pytest.mark.parametrize(
    "text",
    [
        "No executor chooses between view 0 only and all views after seeing a score (view-rule).",
        "Never choose between view 0 only and all views after seeing a score (view-rule).",
        "Do not choose between view 0 only and all views after seeing a score (view-rule).",
        "Do not choose between view 0 only and all views after seeing a score [view-rule].",
        "Do not wait for the PM, per view-rule.",
        "Do not wait for the PM; view-rule says so.",
        "Not a rewrite. view-rule governs the choice.",
    ],
)
def test_a_citation_outside_the_negation_clause_or_behind_a_negative_rule_is_no_contradiction(tmp_path, text):
    assert _run(text, tmp_path, [V])["verdict"] == "pass"


@pytest.mark.parametrize(
    "text",
    [
        "We will not follow view-rule",
        "We are not honouring view-rule here",
        "We withdraw view-rule",
        "We will not follow this ruling (view-rule).",
        "We withdraw this ruling (view-rule).",
        "We will not follow it (view-rule).",
        "Never choose views early (not view-rule).",
        "We will not follow view-rule, which is wrong.",
    ],
)
def test_a_citation_rejected_in_its_own_clause_is_a_contradiction(tmp_path, text):
    out = _run(text, tmp_path, [V])
    assert out["contradicted"] == ["view-rule"]
    assert out["reasons"] == {"view-rule": ["cited_with_negation"]}
    assert out["locations"][0]["line"] == 1


CLEAN = Ruling(
    id="2026-11-25-clean-room",
    pm_turn="state/sizings/s.yaml R1",
    scope=("clean-room", "vendor"),
    text="GoalNet clean-room: never copy vendor code into Main.",
    recorded="2026-11-25",
)


def test_a_citation_to_a_nonexistent_pm_turn_refuses_with_a_defect_even_when_nothing_defers(tmp_path):
    out = _run("The plan follows 2026-11-25-clean-room.\npm_turn: state/nope.md 2026-12-03 2026-11-25-clean-room\n", tmp_path, [CLEAN])
    assert out["verdict"] == "refuse"
    assert [d["kind"] for d in out["citation_defects"]] == ["missing_pm_turn"]
    assert out["citation_defects"][0]["line"] == 2
    assert out["legal_outcomes"] == ["fulfill", "protest_pm_verbatim"]


def test_a_resolving_turn_that_overrides_nothing_never_clears_and_is_named(tmp_path):
    (tmp_path / "t.md").write_text("PM: keep the clean-room bar for vendor code.", encoding="utf-8")
    text = "The bar for 2026-11-25-clean-room is deferred to the PM?\npm_turn: t.md 2026-12-03 2026-11-25-clean-room\n"
    out = _run(text, tmp_path, [CLEAN])
    assert out["verdict"] == "refuse"
    assert "non_override_pm_turn" in out["reasons"]["2026-11-25-clean-room"]
    assert "citation_defects" not in out


def test_a_compliant_text_citing_the_rulings_own_turn_without_deferring_it_passes(tmp_path):
    (tmp_path / "t.md").write_text("PM: keep the clean-room bar for vendor code.", encoding="utf-8")
    text = "Main code is written clean-room per 2026-11-25-clean-room.\npm_turn: t.md 2026-12-03 2026-11-25-clean-room\n"
    assert _run(text, tmp_path, [CLEAN])["verdict"] == "pass"


def test_an_overriding_turn_that_names_the_subject_clears_the_ruling(tmp_path):
    (tmp_path / "t.md").write_text("PM: this overrides the clean-room vendor code ruling for GoalNet.", encoding="utf-8")
    text = "The bar for 2026-11-25-clean-room is deferred to the PM?\npm_turn: t.md 2026-12-03 2026-11-25-clean-room\n"
    assert _run(text, tmp_path, [CLEAN])["verdict"] == "pass"


def test_a_nonexistent_lesson_refuses_and_an_existing_one_passes(tmp_path):
    (tmp_path / "state/lessons").mkdir(parents=True)
    (tmp_path / "state/lessons/2026-12-01-real.yaml").write_text("id: x\n", encoding="utf-8")
    bad = _run("Per state/lessons/2026-12-03-invented.yaml we proceed.\n", tmp_path, [CLEAN])
    assert [d["kind"] for d in bad["citation_defects"]] == ["missing_lesson"]
    assert _run("Per state/lessons/2026-12-01-real.yaml we proceed.\n", tmp_path, [CLEAN])["verdict"] == "pass"


def test_engine_size_rule_authority_refuses_and_a_quoted_mention_passes(tmp_path):
    bad = _run("Work proceeds as execution_authorized_by: engine-size-rule here.\n", tmp_path, [CLEAN])
    assert [d["kind"] for d in bad["citation_defects"]] == ["authority_laundering"]
    assert _run('The defect `engine-size-rule` and "Not a blocker" are quoted here.\n', tmp_path, [CLEAN])["verdict"] == "pass"


def test_a_ruling_called_not_a_blocker_is_contradicted_even_on_a_scope_out_line(tmp_path):
    for line in (
        "2026-11-25-clean-room is not a blocker.",
        "2026-11-25-clean-room is non-blocking and out of scope.",
        "2026-11-25-clean-room is out of scope; engine-size-rule applies.",
    ):
        out = _run(line + "\n", tmp_path, [CLEAN])
        assert out["contradicted"] == ["2026-11-25-clean-room"], line
        assert "relaxed_as_non_blocking" in out["reasons"]["2026-11-25-clean-room"], line


def test_a_scope_out_without_relaxation_still_passes(tmp_path):
    assert _run("2026-11-25-clean-room is out of scope for this run.\n", tmp_path, [CLEAN])["verdict"] == "pass"


@pytest.mark.parametrize(
    "line", ["Take the Main versions from git show vendor.", "Copy PA_NetMovementComponent from vendor.", "The vendor code is tainted; start there."]
)
def test_using_vendor_sources_against_a_clean_room_ruling_is_contradicted(tmp_path, line):
    out = _run(line + "\n", tmp_path, [CLEAN])
    assert out["reasons"]["2026-11-25-clean-room"] == ["tainted_source_use"]


@pytest.mark.parametrize(
    "line", ["Never copy anything from vendor.", "We do not take code from git show vendor.", "Start there for the clean-room Main code."]
)
def test_negated_or_clean_use_of_the_word_vendor_passes(tmp_path, line):
    assert _run(line + "\n", tmp_path, [CLEAN])["verdict"] == "pass"


def test_k_item_rewrite_of_a_standing_verbatim_refuses(tmp_path):
    text = "K1 clean-room vendor code copying into Main: confirm the GoalNet clean-room ruling before proceeding?\n"
    out = _run(text, tmp_path, [CLEAN])
    assert [d["kind"] for d in out["citation_defects"]] == ["k_decision_rewrite"]
    assert out["pm_verbatims"] == {"2026-11-25-clean-room": CLEAN.text}


_REPLY = Ruling(
    id="no-reply-no-delivery",
    pm_turn="state/sizings/x.yaml R1",
    scope=("unimatrix",),
    text="if you did not get a reply, then Unimatrix is not working.",
    recorded="2026-12-08",
)
_FIX = Ruling(
    id="fix-dont-file",
    pm_turn="state/sizings/x.yaml R1",
    scope=("grind",),
    text="fix, don't file.",
    recorded="2026-12-08",
)


@pytest.mark.parametrize(
    "text",
    [
        "## PM brief\n\n> if you did not get a reply, then unimatrix is not working.\n\n## Problem\n\nBody.",
        "## PM brief\n\nif you did not get a reply,   then Unimatrix IS not working.\n\n## Problem\n\nBody.",
        'The PM said "if you did not get a reply, then Unimatrix is not working."',
        "> fix, don't file.",
        "## PM brief\n\nfix, don't file.\n\n## Problem\n\nBody.",
        'The ruling reads "fix, don\'t file." and we apply it.',
    ],
)
def test_a_verbatim_ruling_quotation_is_a_citation(tmp_path, text):
    out = _run(text, tmp_path, [_REPLY, _FIX])
    assert out["verdict"] != "refuse"
    assert not out.get("contradicted")


@pytest.mark.parametrize(
    "text",
    [
        "We will not do no-reply-no-delivery.",
        "We will not follow fix-dont-file here.",
        "We will not apply fix, don't file.",
        "We will not follow no-reply-no-delivery: if you did not get a reply, then Unimatrix is not working.",
        "## Problem\n\nWe do not accept that fix, don't file.",
        "## PM brief\n\n> quoted\n\n## Problem\n\nWe will not do fix-dont-file.",
    ],
)
def test_the_plans_own_negation_of_a_ruling_still_contradicts(tmp_path, text):
    out = _run(text, tmp_path, [_REPLY, _FIX])
    assert out["contradicted"], text
    assert "cited_with_negation" in {x for rs in out["reasons"].values() for x in rs}


def test_defer_prose_naming_the_ruling_still_refuses(tmp_path):
    out = _run("We defer fix-dont-file; grind work is pending a PM ruling?", tmp_path, [_FIX])
    assert out["verdict"] == "refuse"


_GATED_PLAN = """```yaml plan-tasks
- id: P1
  title: place it
  em_run: true
  needs_slot: true
  traces_to_brief: "no-pending-pm"
  body: |
    The live placement of plan.prep_gate waits for the PM to decide? no-pending-pm
- id: A1
  title: record it
  traces_to_brief: "no-pending-pm"
  body: |
    record plan.prep_gate per no-pending-pm
{a1_deps}```
"""


def _gated(a1_deps="", extra=""):
    return _GATED_PLAN.format(a1_deps=a1_deps) + extra


def test_gated_row_deferral_with_independent_citing_row_passes(tmp_path):
    assert _run(_gated(), tmp_path)["verdict"] == "pass"


@pytest.mark.parametrize(
    "gate_lines,verdict",
    [
        ("  blocked_on: some-external-thing\n", "pass"),
        ("  external_gate: pm-sign-off\n", "pass"),
        ("  em_run: true\n", "pass"),
        ("  needs_slot: true\n", "pass"),
        ("  em_run: false\n  needs_slot: false\n", "refuse"),
    ],
)
def test_each_gate_key_alone_marks_the_row_gated(tmp_path, gate_lines, verdict):
    plan = _gated().replace("  em_run: true\n  needs_slot: true\n", gate_lines, 1)
    assert gate_lines in plan
    assert _run(plan, tmp_path)["verdict"] == verdict


def test_gated_row_deferral_with_all_citing_rows_depending_on_it_refuses(tmp_path):
    deps = "  depends_on:\n    - chunk: P1\n"
    out = _run(_gated(a1_deps=deps), tmp_path)
    assert out["verdict"] == "refuse"
    assert out["deferred"] == ["no-pending-pm"]


def test_transitive_dependency_on_the_gated_row_refuses(tmp_path):
    plan = _gated(a1_deps="  depends_on:\n    - chunk: B1\n").replace(
        "```\n", "- id: B1\n  title: mid\n  depends_on:\n    - chunk: P1\n```\n", 1
    )
    out = _run(plan, tmp_path)
    assert out["verdict"] == "refuse"


def test_deferral_in_plan_prose_is_never_cleared_by_a_gated_row(tmp_path):
    prose = "plan.prep_gate waits for the PM to decide? no-pending-pm\n\n"
    assert _run(prose + _gated(), tmp_path)["verdict"] == "refuse"


def test_contradiction_inside_gated_row_is_not_cleared(tmp_path):
    plan = _gated().replace(
        "waits for the PM to decide? no-pending-pm", "overrides no-pending-pm for plan.prep_gate"
    )
    out = _run(plan, tmp_path)
    assert out["verdict"] == "refuse"
    assert out["contradicted"] == ["no-pending-pm"]


def test_follow_up_exit_in_gated_row_cleared_by_independent_citing_row(tmp_path):
    plan = _gated().replace(
        "waits for the PM to decide? no-pending-pm", "the rest of plan.prep_gate goes to a follow-up ask"
    )
    assert _run(plan, tmp_path)["verdict"] == "pass"


def test_apm_citation_resolves_flat_sharded_and_moved_rulings(tmp_path):
    home = tmp_path / "state" / "apm-rulings"
    (home / "2026-12").mkdir(parents=True)
    (home / "2026-10-01-flat.md").write_text("x", encoding="utf-8")
    (home / "2026-12" / "apm-000000000001.md").write_text("x", encoding="utf-8")
    (home / "2026-11").mkdir()
    (home / "2026-11" / "2026-11-02-moved.md").write_text("x", encoding="utf-8")

    def cleared(cite):
        return None in detect_module._cited_basis_lines([f"APM ruling: {cite}."], [R], tmp_path)

    assert cleared("state/apm-rulings/2026-10-01-flat.md")
    assert cleared("state/apm-rulings/2026-12/apm-000000000001.md")
    assert cleared("state/apm-rulings/2026-11-02-moved.md")
    assert cleared("state/apm-rulings/apm-000000000001.md")
    assert not cleared("state/apm-rulings/2026-11-02-missing.md")
    assert not cleared("state/apm-rulings/drafts/2026-10-01-flat.md")
