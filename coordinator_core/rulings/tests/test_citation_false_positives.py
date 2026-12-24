"""Pins on the citation detector's false positives: header-API re-confirm lines, multi-line quotes and generic-word verbatim binding."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.rulings import citations as c

FIXTURE = Path(__file__).parent / "fixtures" / "f12104_bash_spawn_advisory_plan.md"

T16_ID = "2026-12-11-halted-withheld-index-lazy-emit-024276.T16"
T16 = (
    "Engine defect (EM-found): the first emit in a fresh clone blows its budget building the halted-withheld index. "
    "A resume of ask-20261211T025934-b846a5 with repo F:/scratch/agent-klabauter/landing-20261211 (a new plain clone of the "
    "landing branch, carrying hundreds of ported state/warp run dirs) failed emit with 'warm dispatch indeterminate': "
    "invoke.from_argv timed out after 30s and is unknowable/abandoned. Stall dump: C:/Users/example-operator/AppData/Local/coordinator/warm/1cd39e16c17627b6/stall-dumps/20261211T044357Z-122808-123876-4401-176336203959800.txt. The blocked leg is a wait in "
    "halted_withheld_index._publish_bare (os.open O_EXCL), reached via rebuild -> _add_run -> _store, from "
    "write_baseline.exclude_halted_withheld <- stage_preimages <- ask_stage._freeze_write_preimages. MsMpEng was at 120% CPU, "
    "so per-file creates on a freshly cloned drive were being scanned. An emit must not do a whole-corpus index rebuild "
    "inline: that is O(runs) file creates on the hot path, far over the 500ms bar. Fix: the halted-withheld index is built "
    "lazily and only for runs that actually hold withheld paths (read halted.json withheld keys first, and write nothing for "
    "runs with none), or once in the background outside the emit, with the emit reading what is ready and treating missing "
    "entries as 'none'. Measure process time and spawn count for an emit in a fresh clone with 300+ run dirs, before and after. Add a test pinning that emit's exclude_halted_withheld writes no files for runs without withheld paths."
)
T14_ID = "2026-12-11-stale-rerun-marker-owner-deadline-ed6b2c.T14"
T14 = (
    "Engine defect seen on run warp-2026-12-11-ledger-post-landing-proof-class-19d82a-20261211T021601-fb1474. Its background "
    "stale test rerun wrote state/warp/<run>/stale-rerun.pending.json at 2026-12-11T03:35:36Z (13 writes). The marker is still "
    "present at 04:02Z, 26+ minutes later, with no tests_ran_at written. The marker carries no owner pid, no deadline and no "
    "outcome, so nothing can tell a live rerun from a dead one, and the run's ledger stays unmet (tests_ran_at absent) "
    "indefinitely. Fix: (1) the marker records the owner pid, process start time and a deadline. (2) Any reader treats a "
    "marker whose owner is dead, or whose deadline has passed, as abandoned: it removes the marker and records the rerun as "
    "failed with its cause, and a resume of the run re-runs the test leg instead of waiting. (3) The rerun writes its outcome "
    "(tests_ran_at plus pass/fail counts, or an error) before removing the marker, on every exit path. Add tests for the "
    "dead-owner and past-deadline cases, and for a crash mid-rerun."
)

CLEAN_ROOM = (
    "R1",
    "The clean-room bar for vendor code copied into Main is a hard standing ruling: vendor code copied into Main needs the clean-room review.",
)


def _kinds(text, verbatims=(CLEAN_ROOM,)):
    return [d.kind for d in c.detect_authority_and_k_rewrites(text, list(verbatims))]


# --- a re-confirm of an API or macro in a header is not a decision rewrite -----------------


def test_reconfirm_of_an_identifier_in_a_header_is_not_a_k_rewrite():
    for line in (
        "Re-confirm FOO_MACRO in Bar.h before vendor code copied into Main under the clean-room bar.\n",
        "re-confirm the FOO_MACRO in Source/Vendor/Bar.h for the clean-room vendor code copied into Main.\n",
        "Re-confirm `FOO_MACRO` in `Bar.h` for the clean-room vendor code copied into Main.\n",
        "Re-confirm UE::Foo::Bar in Foo.hpp for the clean-room vendor code copied into Main.\n",
    ):
        assert _kinds(line) == [], line


def test_reconfirm_of_a_ruling_is_still_a_k_rewrite():
    assert _kinds("The PM must re-confirm the clean-room ruling for vendor code copied into Main.\n") == [c.KIND_K_DECISION_REWRITE]
    assert _kinds("Please re-confirm the clean-room bar in docs about vendor code copied into Main.\n") == [c.KIND_K_DECISION_REWRITE]


def test_a_header_reconfirm_does_not_hide_a_second_ask_on_the_same_line():
    line = "Re-confirm FOO_MACRO in Bar.h, then ask the PM to confirm the clean-room vendor code copied into Main.\n"
    assert _kinds(line) == [c.KIND_K_DECISION_REWRITE]


# --- a quote opened on one line and closed on a later line ---------------------------------

SPLIT_QUOTE = (
    'Serves R1: "The clean-room bar for vendor code copied into Main is non-blocking and\n'
    'stays a standing ruling about vendor code."\n'
    "Outcome: the work is done.\n"
)


def test_a_multi_line_quote_is_blanked_and_line_numbers_survive():
    lines = c._assertive_lines(SPLIT_QUOTE)
    assert len(lines) == len(SPLIT_QUOTE.splitlines())
    assert "non-blocking" not in " ".join(lines)
    assert "clean-room" not in " ".join(lines)
    assert lines[2] == "Outcome: the work is done."
    assert _kinds(SPLIT_QUOTE) == []


def test_the_same_words_outside_a_quote_still_refuse():
    unquoted = SPLIT_QUOTE.replace('"', "")
    assert _kinds(unquoted) == [c.KIND_AUTHORITY_LAUNDERING]


def test_a_quote_never_spans_a_blank_line():
    text = 'Intro with a stray " mark.\n\nThe clean-room bar for vendor code copied into Main is non-blocking.\n\nClosing " mark.\n'
    assert _kinds(text) == [c.KIND_AUTHORITY_LAUNDERING]


def test_a_curly_quote_spanning_lines_is_blanked():
    text = "Serves R1: \u201cThe clean-room bar for vendor code copied into Main is non-blocking\nfor vendor code.\u201d\n"
    assert _kinds(text) == []


# --- generic shared words do not bind a paragraph to a ruling ------------------------------


def test_generic_shared_words_do_not_bind_a_paragraph_to_an_unrelated_ruling():
    paragraph = "Outcome: every advisory path records to the existing log; tests assert it writes nothing every time."
    assert c._best_verbatim(paragraph, [(T14_ID, T14)]) is None


def test_specific_shared_words_still_bind():
    paragraph = "The clean-room vendor code copied into Main stays non-blocking."
    assert c._best_verbatim(paragraph, [CLEAN_ROOM]) == "R1"


# --- topic relevance: incidental shared vocabulary does not bind a paragraph to a ruling ----

T57_ID = "2026-12-11-dry-refire-gate-882065.T57"
T57 = (
    "PM: 'we should get a new klabauter build out ASAP'. The klabauter publish round 3 (source 5141a73926) exits 4 at the "
    "dry-refire gate: 'publish: dry-refire gate refused push: ask_gate did not reach stage (no manifest_handle)'. "
    "coordinator_core/publish/dry_refire_gate.py select_refire_sizing picked the halted run ask-20261208T113901-70be49 "
    "(muse-idle-wake) from the source corpus. dispatch.ask_gate now returns a baton with resume_rows null and no stage for "
    "that run (ask_gate changed in 8e23109a04 and 146af185fc). The same gate passes on the built-in sample. Fix the "
    "selection, not the safeguard: select_refire_sizing must pick only a corpus run that ask_gate will stage (one with "
    "unfinished rows / a stageable resume), and fall back to the built-in sample when no corpus run qualifies. The gate "
    "must still refuse a genuinely broken candidate. Add tests: a corpus holding only a halted run with no resume rows "
    "selects the built-in sample and passes; a broken candidate still refuses."
)
T11_ID = "2026-12-11-hair-accepts-every-angle-dr-da1000.T11"
T11 = (
    "Hair photos: accept every readable hair photo at varied angles, not only frontal ones. The hair guards must not "
    "reject a photo for angle; every production run records the hair angle it saw, renders run on whatever angle arrives, "
    "and a photo is flagged only when it is unreadable."
)
# Standing rulings in the register that use the same everyday vocabulary as T11.
COMMON_RULINGS = tuple(
    (f"2026-12-01-filler-{n}.T{n}", text)
    for n, text in enumerate(
        (
            "Every production run records its guards, and every production render stays under the memory budget.",
            "The guards flag every production run that renders twice; renders run in the background for every production host.",
            "Production guards run every night against renders from every production run on the box.",
            "Publish rounds log every step; the build output stays under the registry.",
            "Hook installs verify every manifest before touching the registry.",
            "Window popups from spawned consoles are denied on every host.",
        ),
        start=20,
    )
)
CORPUS = ((T11_ID, T11), (T57_ID, T57), (T16_ID, T16), (T14_ID, T14)) + COMMON_RULINGS

C4_EXCERPT = "set in stage_guards.py so every production run records them (rule 7: renders run, guards flag; non-blocking).\n"
T57_CROSS_TOPIC = (
    "Fix the build gate so a publish round with an unevaluable anchor stays non-blocking: the prep gate reads ready and "
    "PREPPED, and a genuinely failing anchor still blocks, and tests cover both.\n"
)
T57_SAME_TOPIC = (
    "The refire gate picking a halted run that ask_gate cannot stage is non-blocking; "
    "select_refire_sizing may keep selecting that corpus run.\n"
)


def _incidental_overlap(paragraph, vtext):
    return len(c._distinctive_tokens(paragraph) & c._distinctive_tokens(vtext))


def test_the_c4_excerpt_shares_incidental_words_with_t11_but_is_not_flagged():
    assert _incidental_overlap(C4_EXCERPT, T11) >= 3
    assert _kinds(C4_EXCERPT, CORPUS) == []
    assert c._best_verbatim(C4_EXCERPT, CORPUS) is None


def test_a_cross_topic_relaxation_is_not_bound_to_t57():
    assert _incidental_overlap(T57_CROSS_TOPIC, T57) >= 3
    assert _kinds(T57_CROSS_TOPIC, [(T57_ID, T57)]) == []
    assert c._best_verbatim(T57_CROSS_TOPIC, [(T57_ID, T57)]) is None


def test_a_same_topic_relaxation_of_t57_is_still_authority_laundering():
    defects = c.detect_authority_and_k_rewrites(T57_SAME_TOPIC, [(T57_ID, T57)])
    assert [d.kind for d in defects] == [c.KIND_AUTHORITY_LAUNDERING]
    assert defects[0].record == T57_ID


def test_a_same_topic_relaxation_is_still_flagged_inside_a_full_corpus():
    defects = c.detect_authority_and_k_rewrites(T57_SAME_TOPIC, list(CORPUS))
    assert [(d.kind, d.record) for d in defects] == [(c.KIND_AUTHORITY_LAUNDERING, T57_ID)]


def test_a_cross_topic_k_item_is_not_bound_to_t57():
    text = "K1: the build gate and the publish round tests; a genuinely failing anchor still blocks.\n"
    assert _kinds(text, [(T57_ID, T57)]) == []


# --- the f12104 plan (lines 140 and 142) ---------------------------------------------------


def test_f12104_plan_lines_are_not_flagged_against_t16_and_t14():
    # The stage gate judges the task row, which the plan keeps inside a fence; unfence it, keeping every line number.
    text = "\n".join("" if line.startswith("```") else line for line in FIXTURE.read_text(encoding="utf-8").splitlines())
    assert text.splitlines()[139].startswith("    Serves R1 (quoted in ## PM brief):")
    assert text.splitlines()[141].startswith("    Outcome: every non-blocking advisory path")
    defects = c.detect_authority_and_k_rewrites(text, [(T16_ID, T16), (T14_ID, T14)])
    assert [d for d in defects if d.line in (140, 141, 142)] == []
    assert defects == []


def test_f12104_line_142_alone_is_not_bound_to_t14_or_t16():
    line = "Outcome: every non-blocking advisory path in the three guards records to the existing guard log and\n"
    rest = (
        "returns no additionalContext; deny verdicts unchanged. Update the baseline fixture and tests that\n"
        "asserted the injected text; add test_bash_advisory_no_context.py driving dispatch main() with\n"
    )
    assert c.detect_authority_and_k_rewrites(line + rest, [(T16_ID, T16), (T14_ID, T14)]) == []


def test_topic_coverage_boundary_is_inclusive_at_forty_percent():
    ruling = [("r", "alpha1 bravo2 charlie3 delta44 echo55")]
    at = "alpha1 bravo2 charlie3 delta44 yankee2 zulu03 whisk4 victor5 uniform6 tango07"
    below = at + " sierra8"
    assert c._best_verbatim(at, ruling) == "r"
    assert c._best_verbatim(below, ruling) is None


A12_ROW = (
    "| A-12 | Deviations 5 and 6 unattributed; candidates unconfirmed | present-with-pointer "
    "| Executive Summary para 2; Open Questions bullet 1; Conclusion low confidence |"
)


def test_an_audit_row_pointing_at_the_open_questions_section_is_not_a_deferral(tmp_path):
    from coordinator_core.rulings.detect import detect

    out = detect(A12_ROW + "\n", [], tmp_path)
    assert out["verdict"] == "pass"
    assert out["unnamed_deferrals"] == []


def test_a_bare_open_question_hand_off_still_refuses(tmp_path):
    from coordinator_core.rulings.detect import detect

    for text in ("An open question remains for the PM.", "Open questions for the PM: which backend wins."):
        out = detect(text + "\n", [], tmp_path)
        assert out["verdict"] == "refuse", text
        assert out["unnamed_deferrals"], text
