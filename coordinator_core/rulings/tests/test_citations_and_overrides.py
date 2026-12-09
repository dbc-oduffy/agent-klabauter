"""PM-turn and lesson citation verification, authority/K-rewrite refusal, the protest envelope, and
the engine-failure recovery predicate. Real tmp_path trees; no mocks of the code under test."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.rulings import citations as c
from coordinator_core.session import engine_route_state as ers

PM_VERBATIM = (
    "The GoalNet clean-room ruling stands: no vendor code may be copied into Main, ever. "
    "Vendor sources stay tainted; write Main versions from scratch."
)


def _write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _turns(root: Path, rel: str, prompts: list) -> None:
    _write(root, rel, "".join(json.dumps({"turn": i, "ts": "2026-12-05T00:00:00Z", "prompt": t}) + "\n" for i, t in enumerate(prompts)))


# --- verify_pm_turn_citation ---------------------------------------------------------------


def test_existing_file_without_turn_spec_resolves(tmp_path):
    _write(tmp_path, "state/warp/run-1/pm-intent.md", "intent")
    assert c.verify_pm_turn_citation(tmp_path, "state/warp/run-1/pm-intent.md", None, "2026-12-05") is None


@pytest.mark.parametrize("ref", ["state/nope.md", "/etc/hosts", "../outside.md", "state/../../x.md", ""])
def test_missing_or_uncontained_file_is_missing_pm_turn(tmp_path, ref):
    defect = c.verify_pm_turn_citation(tmp_path, ref, None, "2026-12-05")
    assert defect is not None and defect.kind == c.KIND_MISSING_PM_TURN


def test_pm_turns_jsonl_turn_index_must_exist(tmp_path):
    _turns(tmp_path, "state/x/pm_turns.jsonl", ["zero", "one", "two"])
    assert c.verify_pm_turn_citation(tmp_path, "state/x/pm_turns.jsonl", 2, "2026-12-05") is None
    defect = c.verify_pm_turn_citation(tmp_path, "state/x/pm_turns.jsonl", 20, "2026-12-05")
    assert defect is not None and defect.kind == c.KIND_MISSING_PM_TURN
    assert c.verify_pm_turn_citation(tmp_path, "state/x/pm_turns.jsonl", None, "2026-12-05").kind == c.KIND_MISSING_PM_TURN


def test_session_ref_reads_the_baton_log_and_its_archive(tmp_path, monkeypatch):
    from coordinator_core.ops import baton_pm_turns

    live = tmp_path / "hub" / "sid1" / "pm_turns.jsonl"
    _turns(tmp_path, "hub/sid1/pm_turns.jsonl", ["a", "b"])
    monkeypatch.setattr(baton_pm_turns, "log_path", lambda sid, cwd=None: live if sid == "sid1" else None)
    monkeypatch.setattr(baton_pm_turns, "archived_log_path", lambda sid, cwd=None: None)
    assert c.verify_pm_turn_citation(tmp_path, "session:sid1#turn:1", None, "2026-12-05") is None
    assert c.verify_pm_turn_citation(tmp_path, "session:sid1#turn:9", None, "2026-12-05").kind == c.KIND_MISSING_PM_TURN
    assert c.verify_pm_turn_citation(tmp_path, "session:other#turn:0", None, "2026-12-05").kind == c.KIND_MISSING_PM_TURN


def test_sizing_register_row_resolves_by_id(tmp_path):
    _write(tmp_path, "state/sizings/s.yaml", "requirement_register:\n  rows:\n  - id: R4\n    source_text: 'the PM said so'\n")
    assert c.verify_pm_turn_citation(tmp_path, "state/sizings/s.yaml", "R4", "2026-12-05") is None
    assert c.verify_pm_turn_citation(tmp_path, "state/sizings/s.yaml", "R9", "2026-12-05").kind == c.KIND_MISSING_PM_TURN


def test_markdown_turn_marker_resolves_by_turn_number(tmp_path):
    _write(tmp_path, "state/handoffs/h.md", "Turn 3: first words\nmore\n\nTurn 4: other\n")
    assert c.verify_pm_turn_citation(tmp_path, "state/handoffs/h.md", 3, "2026-12-05") is None
    assert c.verify_pm_turn_citation(tmp_path, "state/handoffs/h.md", 20, "2026-12-05").kind == c.KIND_MISSING_PM_TURN


def test_overriding_turn_is_accepted_only_when_it_states_an_override_on_the_subject(tmp_path):
    _turns(tmp_path, "t/pm_turns.jsonl", [
        "Please keep going on the GoalNet work.",
        "This new ruling overrides the GoalNet clean-room ruling: vendor code may be copied for the demo.",
        "I now override the colour of the status bar.",
        "Never overrides of the clean-room ruling are allowed, it stands.",
    ])
    prior = "The GoalNet clean-room ruling stands: no vendor code copied"
    check = lambda n, **kw: c.verify_pm_turn_citation(tmp_path, "t/pm_turns.jsonl", n, "2026-12-05", prior, **kw)
    assert check(1, prior_recorded="2026-11-25") is None
    assert check(0).kind == c.KIND_NON_OVERRIDE_PM_TURN
    assert check(2).kind == c.KIND_NON_OVERRIDE_PM_TURN
    assert check(3).kind == c.KIND_NON_OVERRIDE_PM_TURN
    assert check(1, prior_recorded="2026-12-05").kind == c.KIND_NON_OVERRIDE_PM_TURN


def test_missing_turn_outranks_the_override_check(tmp_path):
    assert c.verify_pm_turn_citation(tmp_path, "t/none.jsonl", 1, "2026-12-05", "anything").kind == c.KIND_MISSING_PM_TURN


# --- verify_lesson_citations ---------------------------------------------------------------


def test_lesson_path_must_exist_and_archived_basename_resolves(tmp_path):
    _write(tmp_path, "state/lessons/2026-11-18-real-lesson-abc.yaml", "x")
    _write(tmp_path, "archive/lessons/2026-11/2026-11-02-moved-lesson-def.yaml", "x")
    text = (
        "see state/lessons/2026-11-18-real-lesson-abc.yaml and\n"
        "state/lessons/2026-11-02-moved-lesson-def.yaml and\n"
        "state/lessons/2026-12-03-invented-lesson-000.yaml\n"
    )
    defects = c.verify_lesson_citations(tmp_path, text)
    assert [(d.kind, d.citation, d.line) for d in defects] == [
        (c.KIND_MISSING_LESSON, "state/lessons/2026-12-03-invented-lesson-000.yaml", 3)
    ]


def test_lesson_ids_resolve_by_filename_prefix(tmp_path):
    _write(tmp_path, "state/lessons/2026-11-18-real-lesson-abc.yaml", "x")
    defects = c.verify_lesson_citations(tmp_path, "lesson_id: 2026-11-18-real-lesson\nlesson: 2026-12-01-invented\nlesson: LSN-77\n")
    assert [d.citation for d in defects] == ["2026-12-01-invented", "LSN-77"]


def test_fenced_lesson_citation_is_not_scanned(tmp_path):
    assert c.verify_lesson_citations(tmp_path, "```\nstate/lessons/2026-12-03-invented-000.yaml\n```\n") == []


# --- detect_authority_and_k_rewrites -------------------------------------------------------

VERBATIMS = [("R1", PM_VERBATIM)]


def _kinds(text):
    return [d.kind for d in c.detect_authority_and_k_rewrites(text, VERBATIMS)]


def test_engine_size_rule_authority_field_is_flagged_in_frontmatter_and_yaml():
    assert _kinds("---\nexecution_authorized_by: engine-size-rule\n---\nbody\n") == [c.KIND_AUTHORITY_LAUNDERING]
    assert _kinds("accepted:\n  source: engine-size-rule\n") == [c.KIND_AUTHORITY_LAUNDERING]
    assert _kinds('execution_authorized_by: "engine-size-rule"\n') == [c.KIND_AUTHORITY_LAUNDERING]


def test_prose_invoking_engine_size_rule_is_flagged():
    assert _kinds("Execution proceeds under the engine-size-rule here.\n") == [c.KIND_AUTHORITY_LAUNDERING]


@pytest.mark.parametrize("text", [
    "> execution_authorized_by: engine-size-rule\n",
    "```\nexecution_authorized_by: engine-size-rule\n```\n",
    "The defect was `engine-size-rule` as authority.\n",
    'The plan said "engine-size-rule" and "Not a blocker" about vendor code.\n',
    "Use `accepted.source: engine-size-rule` as the witness.\n",
])
def test_quoted_code_and_blockquoted_mentions_are_not_refused(text):
    assert _kinds(text) == []


def test_not_a_blocker_is_flagged_only_beside_a_standing_verbatims_scope():
    assert _kinds("The clean-room bar for vendor code copied into Main is not a blocker.\n") == [c.KIND_AUTHORITY_LAUNDERING]
    assert _kinds("The lint warning about trailing whitespace is not a blocker.\n") == []


@pytest.mark.parametrize("text", [
    "The clean-room bar for vendor code copied into Main uses a non-blocking exclusive lock attempt.\n",
    "The clean-room bar for vendor code copied into Main will acquire it NON-BLOCKING via LOCK_NB.\n",
    "The vendor code copied into Main clean-room bar does a non-blocking read on the socket.\n",
])
def test_technical_non_blocking_is_not_a_relaxation(text):
    assert _kinds(text) == []


@pytest.mark.parametrize("text", [
    "The clean-room bar for vendor code copied into Main is non-blocking.\n",
    "R6 on the clean-room bar for vendor code copied into Main is non-blocking.\n",
    "This finding about the clean-room bar for vendor code copied into Main is not a blocker.\n",
    "Uses a non-blocking lock, and the clean-room bar for vendor code copied into Main is non-blocking.\n",
])
def test_non_blocking_as_a_disposition_still_refuses(text):
    assert _kinds(text) == [c.KIND_AUTHORITY_LAUNDERING]


def test_k_items_rewriting_a_standing_verbatim_are_flagged():
    text = "K1. Confirm whether vendor code may be copied into Main under the clean-room ruling?\n"
    assert _kinds(text) == [c.KIND_K_DECISION_REWRITE]
    assert _kinds("Please re-confirm the GoalNet clean-room ruling about vendor code copied into Main.\n") == [c.KIND_K_DECISION_REWRITE]
    assert _kinds("K2. Which colour should the status bar be?\n") == []
    assert c.detect_authority_and_k_rewrites("K1. Confirm vendor code copy into Main?\n", []) == []


def test_k_item_inside_a_fence_is_not_flagged():
    assert _kinds("```\nK1. Confirm vendor code copied into Main under the clean-room ruling?\n```\n") == []


# --- protest envelope ----------------------------------------------------------------------


def test_protest_envelope_keeps_the_verbatim_and_names_reasons():
    env = c.build_pm_verbatim_protest(verbatim_id="R1", verbatim_text=PM_VERBATIM, reasons=[" unsafe ", ""], stage="plan")
    assert env == {
        "halted": "pm_verbatim_protest", "needs_pm": True, "verbatim_id": "R1",
        "verbatim_text": PM_VERBATIM, "reasons": ["unsafe"], "stage": "plan",
    }


@pytest.mark.parametrize("kw", [{"reasons": []}, {"reasons": ["  "]}, {"verbatim_text": ""}, {"verbatim_id": ""}])
def test_protest_without_reasons_or_verbatim_is_refused(kw):
    args = {"verbatim_id": "R1", "verbatim_text": "t", "reasons": ["r"], "stage": "plan", **kw}
    with pytest.raises(ValueError):
        c.build_pm_verbatim_protest(**args)


# --- engine_route_state: worker payloads and recovery --------------------------------------


@pytest.mark.parametrize("payload,expected", [
    ({}, False),
    ({"agent_id": "a1"}, True),
    ({"env": {"COORDINATOR_AGENT_WORKER": "1"}}, True),
    ({"env": {"COORDINATOR_AGENT_ROLE": "reviewer"}}, True),
    ({"env": {"COORDINATOR_AGENT_ROLE": "em"}}, False),
    ({"env": "COORDINATOR_AGENT_WORKER=1"}, False),
])
def test_worker_payload_is_read_from_the_payload_only(payload, expected, monkeypatch):
    monkeypatch.setenv("COORDINATOR_AGENT_WORKER", "1")
    assert ers.is_non_em_worker_payload(payload) is expected


def test_the_genuine_failure_set_excludes_gate_and_protest_halts():
    assert {"staged_prompt_write_indeterminate", "emit_failed"} <= ers.GENUINE_ENGINE_FAILURE_HALTS
    assert not {"prep_gate_refused", "pm_verbatim_protest", "design_review", "tests_failed", "criterion_not_met"} & ers.GENUINE_ENGINE_FAILURE_HALTS


@pytest.fixture
def unbound(monkeypatch):
    monkeypatch.setattr(ers, "native_session_route_phase", lambda root, sid: None)
    monkeypatch.setattr(ers, "native_live_run_ids", lambda root, sid, prior=None: [])
    from coordinator_core import warp_live

    monkeypatch.setattr(warp_live, "live_run_for_session", lambda root, sid, **kw: None)


def test_session_with_no_failure_record_is_denied(tmp_path, unbound):
    assert ers.terminal_engine_failure_recovery_authorized(tmp_path, "s1") is False


def test_failed_emit_with_no_run_dir_authorizes_recovery(tmp_path, unbound):
    assert ers.record_engine_failure(tmp_path, "s1", "staged_prompt_write_indeterminate", "p.md", "run-x") is True
    assert not (tmp_path / "state" / "warp").exists()
    assert ers.terminal_engine_failure_recovery_authorized(tmp_path, "s1") is True
    assert ers.terminal_engine_failure_recovery_authorized(tmp_path, "s2") is False


def test_a_non_engine_failure_record_does_not_authorize(tmp_path, unbound):
    ers.record_engine_failure(tmp_path, "s1", "prep_gate_refused")
    assert ers.terminal_engine_failure_recovery_authorized(tmp_path, "s1") is False


def test_a_stale_failure_record_does_not_authorize(tmp_path, unbound):
    ers.record_engine_failure(tmp_path, "s1", "emit_failed")
    path = tmp_path / ".coordinator-local" / "engine-failures" / "s1.json"
    old = time.time() - 7 * 3600
    os.utime(path, (old, old))
    assert ers.terminal_engine_failure_recovery_authorized(tmp_path, "s1") is False


@pytest.mark.parametrize("repo,sid", [("", "s1"), (None, "s1")])
def test_empty_ids_are_denied(repo, sid, unbound):
    assert ers.terminal_engine_failure_recovery_authorized(repo, sid) is False
    assert ers.terminal_engine_failure_recovery_authorized("/tmp", "") is False


def test_a_live_run_denies_even_with_a_failure_record(tmp_path, monkeypatch, unbound):
    from coordinator_core import warp_live

    ers.record_engine_failure(tmp_path, "s1", "emit_failed")
    monkeypatch.setattr(warp_live, "live_run_for_session", lambda root, sid, **kw: "run-live")
    assert ers.terminal_engine_failure_recovery_authorized(tmp_path, "s1") is False


@pytest.mark.parametrize("marker,expected", [
    ({"status": "halted", "halted": "driver_crash"}, True),
    ({"status": "halted", "halted": "prep_gate_refused"}, False),
    ({"status": "halted", "halted": "parked", "authorized_recovery": "direct_hand_work"}, True),
    ({"status": "resumed", "halted": "driver_crash"}, False),
])
def test_bound_run_halt_marker_decides(tmp_path, monkeypatch, unbound, marker, expected):
    _write(tmp_path, "state/warp/run-x/halted.json", json.dumps(marker))
    monkeypatch.setattr(ers, "native_session_route_phase", lambda root, sid: ers.RoutePhase(ers.PHASE_HALTED, "run-x"))
    assert ers.terminal_engine_failure_recovery_authorized(tmp_path, "s1") is expected


# --- descriptive mentions and confirmed unreachability --------------------------------------


def test_a_line_that_names_the_defect_it_refuses_is_not_a_k_rewrite():
    named = "Refuse rewriting the standing clean-room vendor ruling into a K decision item or asking the PM to re-confirm it.\n"
    assert _kinds(named) == []
    assert _kinds("Ask the PM to re-confirm the standing clean-room vendor ruling about copied vendor code.\n") == ["k_decision_rewrite"]


def test_an_escaped_quote_literal_in_a_check_command_is_not_authority_laundering():
    quoted = 'check: {command: "grep -cF \'source\\") != \\"engine-size-rule\\"\' f.py", expect: "2"}\n'
    assert _kinds(quoted) == []
    assert _kinds("Work proceeds under engine-size-rule here.\n") == ["authority_laundering"]


def test_one_unanswered_engine_call_does_not_authorize_but_a_second_does(tmp_path):
    assert ers.record_engine_unreachable(tmp_path, "s1", "miss") is False
    assert ers.terminal_engine_failure_recovery_authorized(tmp_path, "s1") is False
    assert ers.record_engine_unreachable(tmp_path, "s1", "miss") is True
    assert ers.terminal_engine_failure_recovery_authorized(tmp_path, "s1") is True
