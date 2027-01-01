"""An executor-error halt record lands row, agent_index, other_row_paths and a next_action; a provider refusal halts distinctly."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import halt_refire, halted_record_commit, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.executor_error_halt import HALT_EXECUTOR_ERROR, HALT_PROVIDER_REFUSAL
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    RUN,
    _call,
    _write_record,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SIZING = "state/sizings/x.yaml"
FILTER_LINE = json.dumps(
    {"type": "turn.failed", "error": {"message": "This request was flagged by a cybersecurity risk safety filter."}}
)
SANDBOX_LINE = json.dumps({"type": "turn.failed", "error": {"message": "command blocked by sandbox policy"}})


def _agent(repo, index: int, stdout_lines: list[str], stderr: str = "apply_patch context mismatch\n") -> str:
    agent_dir = repo / "agents" / str(index)
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "stderr.txt").write_text(stderr, encoding="utf-8")
    (agent_dir / "stdout.jsonl").write_text("\n".join(stdout_lines) + "\n", encoding="utf-8")
    return f"AgentFailed: codex agent exited 1; see {(agent_dir / 'stderr.txt').as_posix()}"


def _halted(error: str, row: str = "C9", index: int | None = 11, kind: str = HALT_EXECUTOR_ERROR) -> dict:
    return {
        "halted": kind, "reason": f"executor error on row {row}: {error}", "row": row, "agent_index": index,
        "error": error, "stopped_rows": [row], "sizing": SIZING,
    }


def _marker(repo, halted: dict) -> dict:
    _write_record(repo, RUN)
    out = _call(repo, halted)
    assert out["committed"] is True, out
    return json.loads((repo / RECORD_DIR_ROOT / RUN / halted_run.HALTED_FILE).read_text(encoding="utf-8"))


def test_an_executor_error_halt_lands_row_agent_index_other_row_paths_and_a_refire(repo):
    error = _agent(repo, 11, ['{"type": "turn.started"}'], stderr="patch failed in scratch/c13_probe.py\n")
    marker = _marker(repo, _halted(error))

    assert marker["halted"] == HALT_EXECUTOR_ERROR
    assert marker["row"] == "C9" and marker["agent_index"] == 11
    assert marker["other_row_paths"] == []
    assert halt_refire.is_refire_next_action(marker["next_action"])
    assert "refusal_event" not in marker


def test_a_provider_refusal_line_switches_the_kind_and_names_pm_review_with_an_exit_next_action(repo):
    error = _agent(repo, 11, ['{"type": "turn.started"}', FILTER_LINE])
    marker = _marker(repo, _halted(error))

    assert marker["halted"] == HALT_PROVIDER_REFUSAL
    assert marker["refusal_event"]["line_no"] == 2
    assert marker["refusal_event"]["path"].replace("\\", "/").endswith("agents/11/stdout.jsonl")
    assert "cybersecurity" in marker["refusal_event"]["line"]
    assert "PM review" in marker["reason"]
    assert marker["row"] == "C9" and marker["agent_index"] == 11
    assert halt_refire.is_exit_next_action(marker["next_action"])
    assert not halt_refire.is_refire_next_action(marker["next_action"])
    assert "park_rows" in json.dumps(marker["next_action"])


def test_a_sandbox_policy_turn_failure_stays_an_executor_error_with_a_refire(repo):
    error = _agent(repo, 4, [SANDBOX_LINE])
    marker = _marker(repo, _halted(error, index=4))

    assert marker["halted"] == HALT_EXECUTOR_ERROR and "refusal_event" not in marker
    assert halt_refire.is_refire_next_action(marker["next_action"])


def test_an_unreadable_stdout_fails_closed_to_an_executor_error_that_still_writes_next_action(repo):
    error = _agent(repo, 5, [FILTER_LINE])
    (repo / "agents" / "5" / "stdout.jsonl").unlink()
    marker = _marker(repo, _halted(error, index=5))

    assert marker["halted"] == HALT_EXECUTOR_ERROR and marker["row"] == "C9" and marker["agent_index"] == 5
    assert halt_refire.is_refire_next_action(marker["next_action"])


def test_a_stop_rule_halt_carrying_row_and_agent_index_gets_the_structured_fields(repo):
    error = _agent(repo, 11, [FILTER_LINE])
    marker = _marker(repo, _halted(error, kind="stop_rule"))

    assert marker["halted"] == HALT_PROVIDER_REFUSAL and marker["row"] == "C9" and marker["agent_index"] == 11


def test_a_stop_rule_halt_without_row_and_agent_index_is_unchanged(repo):
    marker = _marker(repo, {"halted": "stop_rule", "reason": "stop rule fired on C1: x", "stopped_rows": ["C1"]})

    assert marker["halted"] == "stop_rule"
    assert "row" not in marker and "agent_index" not in marker and "other_row_paths" not in marker


def test_the_agent_number_is_not_the_row_and_other_row_paths_come_from_the_agent_output(tmp_path):
    chunk_c9 = type("Chunk", (), {"id": "C9", "paths": ("pkg/a.py",)})()
    chunk_c13 = type("Chunk", (), {"id": "C13", "paths": ("scratch/c13_probe.py",)})()
    request = type("Request", (), {"chunks": (chunk_c9, chunk_c13)})()
    agent_dir = tmp_path / "agents" / "11"
    agent_dir.mkdir(parents=True)
    (agent_dir / "stderr.txt").write_text("apply_patch mismatch in scratch/c13_probe.py\n", encoding="utf-8")
    (agent_dir / "stdout.jsonl").write_text('{"type": "turn.started"}\n', encoding="utf-8")
    error = f"AgentFailed: codex agent exited 1; see {(agent_dir / 'stderr.txt').as_posix()}"

    fields = halted_record_commit.executor_error_marker_fields(
        tmp_path, _halted(error), f"executor error on row C9: {error}", RUN, SIZING, (request, set())
    )

    assert fields["extra"]["row"] == "C9" and fields["extra"]["agent_index"] == 11
    assert fields["extra"]["other_row_paths"] == [{"row": "C13", "path": "scratch/c13_probe.py"}]


def test_a_halt_of_another_kind_yields_no_structured_fields(tmp_path):
    assert halted_record_commit.executor_error_marker_fields(
        tmp_path, {"halted": "refusal", "reason": "r", "row": "C1"}, "r", RUN, SIZING, None
    ) == {}


@pytest.mark.parametrize(
    "reason, kind",
    [
        ("executor error on row C9: AgentFailed: agent exited 1", HALT_EXECUTOR_ERROR),
        ("row C9 returned nothing", "executor_null_reply"),
        ("cancelled: the driver was stopped", HALT_EXECUTOR_ERROR),
        ("row C9 PARTIAL STOP-RULE-FIRED: rule_id=over-bar | observed=2", "stop_rule"),
    ],
)
def test_a_text_halt_filed_as_stop_rule_lands_its_true_kind(repo, reason, kind):
    marker = _marker(repo, {"halted": "stop_rule", "reason": reason, "stopped_rows": ["C9"]})

    assert marker["halted"] == kind


def test_a_provider_refusal_filed_as_a_text_stop_rule_still_goes_to_the_pm(repo):
    line = json.dumps({"type": "turn.failed", "error": {"message": "blocked by the cyber safety filter"}})
    error = "executor error on row C9: " + _agent(repo, 11, [line])
    marker = _marker(repo, {"halted": "stop_rule", "reason": error, "stopped_rows": ["C9"]})

    assert marker["halted"] == HALT_PROVIDER_REFUSAL and marker["row"] == "C9"
