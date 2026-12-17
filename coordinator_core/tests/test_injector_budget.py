"""Tests for coordinator_core.injector_budget and the injector_census helpers."""

from __future__ import annotations

import json

import pytest

from coordinator_core import _hook_envelope as env
from coordinator_core import injector_census as census
from coordinator_core.injector_budget import INJECTOR_CAP_BYTES, measure, pastes_records, violation

pytestmark = pytest.mark.complete

POINTER = "Orientation: run `coordinator-invoke project.orientation` for the project brief."
TWO_ROWS = "DR-210 | agent-klabauter-native tooling ownership | 2026-07-01\nDR-211 | fleet op write boundary | 2026-07-02"


def test_cap_is_the_planned_ceiling():
    assert INJECTOR_CAP_BYTES == 300


def test_measure_excludes_the_provenance_marker():
    envelope = env.context_only("SessionStart", "x" * 40)
    assert envelope["hookSpecificOutput"]["additionalContext"].startswith("[coordinator] ")
    assert measure(envelope) == 40


def test_measure_counts_utf8_bytes():
    assert measure(env.context_only("SessionStart", "é" * 10)) == 20


def test_measure_counts_a_deny_reason_a_system_message_and_inject_steps():
    assert measure(env.deny("PreToolUse", "y" * 25)) == 25
    assert measure({"systemMessage": "z" * 500}) == 500
    steps = {"injectSteps": [{"systemMessage": {"systemMessage": "a" * 40}}, {"systemMessage": "b" * 2}]}
    assert measure(steps) == 40 + 1 + 2
    assert measure({"injectSteps": "not-a-list"}) == 0


def test_a_pointer_is_clean():
    assert not pastes_records(POINTER)
    assert violation(env.context_only("SessionStart", POINTER)) is None


def test_exactly_the_cap_passes_and_one_byte_over_fails():
    assert violation(env.context_only("SessionStart", "a" * INJECTOR_CAP_BYTES)) is None
    assert violation(env.context_only("SessionStart", "a" * (INJECTOR_CAP_BYTES + 1))) == "over-cap"


def test_a_301_byte_context_is_flagged():
    envelope = env.context_only("SessionStart", "word " * 60 + "z")
    assert measure(envelope) == 301
    assert violation(envelope) == "over-cap"


def test_a_two_row_pipe_paste_is_flagged_even_under_the_cap():
    assert len(TWO_ROWS.encode()) < INJECTOR_CAP_BYTES
    assert pastes_records(TWO_ROWS)
    assert violation(env.context_only("SessionStart", TWO_ROWS)) == "records"


def test_one_pipe_row_is_not_a_paste():
    assert not pastes_records("DR-210 | agent-klabauter-native tooling ownership | 2026-07-01")


def test_a_markdown_table_is_flagged():
    assert pastes_records("| id | title |\n|---|---|")


def test_an_and_n_more_tail_is_flagged():
    assert pastes_records("see rulings\n... and 14 more")


def test_two_record_ids_with_summaries_are_flagged():
    text = 'DR-210: agent-klabauter-native tooling ownership\nDR-211: "fleet op write boundary"'
    assert pastes_records(text)
    assert pastes_records("R1: do the thing, R2: do the other thing")
    assert pastes_records("2026-07-08-producer-emit-hold removal rules, 2026-07-21-coordinator-core boundary rules")


def test_one_record_id_or_a_bare_path_is_not_a_paste():
    assert not pastes_records("DR-469: memory is RAM")
    assert not pastes_records("read docs/decisions/2026-07-08-producer-emit-hold.md and docs/decisions/2026-07-21-boundary.md")


def test_check_envelope_ok_and_violations():
    assert census.check_envelope(json.dumps(env.context_only("SessionStart", POINTER))) == (0, "ok")
    assert census.check_envelope("") == (0, "ok")
    code, line = census.check_envelope(json.dumps(env.context_only("SessionStart", TWO_ROWS)))
    assert code == 1 and line.startswith("records")
    code, line = census.check_envelope(json.dumps(env.context_only("SessionStart", "a" * 400)))
    assert code == 1 and line == "over-cap 400"
    assert census.check_envelope("{")[0] == 2


def test_classify_scrubs_the_sandbox_path():
    envelope = env.context_only("SessionStart", "/tmp/sandbox/repo " + "a" * 290)
    assert census.classify(envelope, lambda t: t.replace("/tmp/sandbox/repo", "<repo>"))[1] == "ok"


def test_every_wired_op_has_a_fixture_payload():
    ops = census.op_names()
    assert len(ops) >= 40
    for op in ops:
        assert census.fixture_payloads(op), op


def test_session_start_is_fed_each_source():
    labels = [label for label, _ in census.fixture_payloads("hooks.sessionstart_dispatch")]
    assert labels == ["SessionStart/startup", "SessionStart/resume", "SessionStart/compact"]


def test_per_op_keeps_the_worst_fire():
    rows = [
        {"op": "a", "event": "e1", "bytes": 5, "verdict": "ok", "detail": ""},
        {"op": "a", "event": "e2", "bytes": 400, "verdict": "over-cap", "detail": ""},
    ]
    assert census.per_op(rows) == [rows[1]]


def test_the_session_start_op_runs_and_is_measured():
    rows = census.census_ops(["hooks.sessionstart_dispatch"])
    assert {r["event"] for r in rows} == {"SessionStart/startup", "SessionStart/resume", "SessionStart/compact"}
    assert all(r["verdict"] in ("ok", "over-cap", "records", "error") for r in rows)
