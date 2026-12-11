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
