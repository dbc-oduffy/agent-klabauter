"""Executor-error halt helpers: agent index, provider-refusal scan, other-row paths, next_action."""
from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import executor_error_halt as eeh
from coordinator_core.ops.dispatch_emit import halt_refire
from coordinator_core.ops.dispatch_emit.halt_remedy_class import DECISION, HALT_REMEDY, MECHANICAL

REASON = "executor error on row C9: AgentFailed: codex agent exited 1; see /run/artifacts/agents/11/stderr.txt"


@pytest.mark.parametrize(
    "text,expected",
    [
        (REASON, 11),
        (r"see C:\run\agents\7\stderr.txt", 7),
        ("see agents/0/stderr.txt", 0),
        ("no agent dir here", None),
        (None, None),
    ],
)
def test_agent_index_of_accepts_both_separators(text, expected) -> None:
    assert eeh.agent_index_of(text) == expected


def test_agent_output_paths_resolves_relative_against_artifact_dir(tmp_path) -> None:
    stderr, stdout = eeh.agent_output_paths("failed; see agents/3/stderr.txt", tmp_path)
    assert stderr == tmp_path / "agents/3/stderr.txt"
    assert stdout == tmp_path / "agents/3/stdout.jsonl"
    assert eeh.agent_output_paths("nothing", tmp_path) is None


def _write_jsonl(path, events) -> None:
    path.write_text("\n".join(e if isinstance(e, str) else json.dumps(e) for e in events) + "\n", encoding="utf-8")


def test_provider_refusal_event_finds_the_filter_line(tmp_path) -> None:
    out = tmp_path / "stdout.jsonl"
    _write_jsonl(
        out,
        [
            {"type": "item.completed", "item": {"text": "the safety review is done"}},
            "not json",
            {"type": "turn.failed", "error": {"message": "This request was flagged by a cybersecurity risk filter"}},
        ],
    )
    hit = eeh.provider_refusal_event(out)
    assert hit is not None and hit["line_no"] == 3 and hit["path"] == str(out)
    assert "cybersecurity" in hit["line"]


def test_a_sandbox_policy_turn_failed_stays_executor_error(tmp_path) -> None:
    out = tmp_path / "stdout.jsonl"
    _write_jsonl(out, [{"type": "turn.failed", "error": {"message": "command blocked by sandbox policy"}}])
    assert eeh.provider_refusal_event(out) is None


def test_refusal_wording_in_agent_output_is_not_an_error_event(tmp_path) -> None:
    out = tmp_path / "stdout.jsonl"
    _write_jsonl(out, [{"type": "item.completed", "item": {"text": "content filter refusal discussed"}}])
    assert eeh.provider_refusal_event(out) is None


def test_unreadable_stdout_fails_closed(tmp_path) -> None:
    assert eeh.provider_refusal_event(tmp_path / "missing.jsonl") is None


def test_touched_row_paths_lists_other_rows_only(tmp_path) -> None:
    err = tmp_path / "stderr.txt"
    err.write_text("apply_patch failed for scratch\\c13\\probe_test.py\nalso own/file.py", encoding="utf-8")
    out = tmp_path / "stdout.jsonl"
    out.write_text("see scratch/c13/probe_test.py and xscratch/c14/other.py", encoding="utf-8")
    writes = {
        "C9": ["own/file.py"],
        "C13": ["scratch/c13/probe_test.py"],
        "C14": ["scratch/c14/other.py"],
    }
    assert eeh.touched_row_paths(err, out, writes, "C9") == [{"row": "C13", "path": "scratch/c13/probe_test.py"}]
    assert eeh.touched_row_paths(None, tmp_path / "gone", writes, "C9") == []


def test_executor_error_next_action_is_a_refire() -> None:
    na = eeh.next_action_for(eeh.HALT_EXECUTOR_ERROR, "run-1", "state/sizings/x.yaml", REASON)
    assert na["kind"] != halt_refire.EXIT_KIND
    assert "run-1" in na["call"] and "state/sizings/x.yaml" in na["call"]
    assert na["resume"]["halted"] == "executor_error"


def test_provider_refusal_next_action_is_a_pm_review_exit_never_a_refire() -> None:
    reason = eeh.provider_refusal_reason("C9", {"path": "p/stdout.jsonl", "line_no": 3})
    na = eeh.next_action_for(eeh.HALT_PROVIDER_REFUSAL, "run-1", "s.yaml", reason, row="C9")
    assert halt_refire.is_exit_next_action(na)
    assert na["route"] == halt_refire.ROUTE_REVISE
    assert "park_rows" in na["call"] and "C9" in na["call"]
    assert "PM review" in na["reason"] and "line 3" in na["reason"]


def test_unknown_kind_is_refused() -> None:
    with pytest.raises(ValueError):
        eeh.next_action_for("stop_rule", "r", "s", "x")


def test_kinds_are_registered_in_the_remedy_class_table() -> None:
    assert HALT_REMEDY[eeh.HALT_EXECUTOR_ERROR][0] == MECHANICAL
    assert HALT_REMEDY[eeh.HALT_PROVIDER_REFUSAL] == (DECISION, None)


@pytest.mark.parametrize("reason,kind", [
    ("stop rule fired on C1: returned nothing", "executor_null_reply"),
    ("stop rule fired on C1: returned nothing [rule_id=R; threshold=1; observed=2]", "stop_rule"),
    ("stop rule fired on C1: STOP-RULE-FIRED: the leg returned nothing twice", "stop_rule"),
    ("stop rule fired on C1: BLOCKED: the plan names a file that is gone", "stop_rule"),
])
def test_a_row_that_returned_nothing_is_no_fired_stop_rule(reason, kind) -> None:
    assert eeh.true_stop_kind("stop_rule", reason) == kind
