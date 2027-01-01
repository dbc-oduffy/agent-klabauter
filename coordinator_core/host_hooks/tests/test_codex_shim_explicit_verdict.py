"""The Codex shim delivers the verdict the server computed; every neutral-unknown or degraded result is a logged fail-open."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from coordinator_core.bash_guards import block_push_pr_non_owned_remote as push_guard
from coordinator_core.host_hooks import shim
from coordinator_core.warm import telemetry

LS = {"hook_event_name": "PreToolUse", "session_id": "sess-9", "cwd": "/nonexistent-shim-cwd",
      "tool_name": "exec_command", "tool_input": {"command": "ls"}}
RM = {**LS, "tool_input": {"command": "git stash drop"}}
PUSH = {**LS, "tool_input": {"command": "git push https://github.com/stranger/r.git main"}}
DENY = {"result": {"permissionDecision": "deny", "permissionDecisionReason": "server says no"}}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    monkeypatch.setattr(telemetry, "record_degrade", lambda **kw: None)
    monkeypatch.setattr(push_guard, "_configured_prefixes", lambda: ["github.com/stranger/"])


def _log(tmp_path: Path) -> list:
    path = tmp_path / "state" / "door-fail-open.log"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def _permission(answer: dict) -> str:
    return answer.get("hookSpecificOutput", {}).get("permissionDecision", "allow")


def test_server_allow_and_deny_are_delivered_explicitly(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(shim, "_dial", lambda request: {"result": {}})
    assert _permission(shim.decide("codex", LS)) == "allow"
    monkeypatch.setattr(shim, "_dial", lambda request: DENY)
    assert _permission(shim.decide("codex", LS)) == "deny"
    assert _log(tmp_path) == []


def test_irreversible_class_payload_the_server_answered_never_returns_neutral(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(shim, "_dial", lambda request: DENY)
    for payload in (RM, PUSH):
        assert _permission(shim.decide("codex", payload)) == "deny"
    assert _log(tmp_path) == []


@pytest.mark.deliberate_wall_clock(reason="a verdict that outruns the first dial wall; the sleep burns no CPU")
def test_verdict_past_the_first_wall_but_inside_the_late_wall_is_delivered(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(shim, "DIAL_BUDGET_SECS", 0.02)
    monkeypatch.setattr(shim, "LATE_VERDICT_WALL_SECS", 1.0)
    monkeypatch.setattr(shim, "_dial", lambda request: time.sleep(0.15) or DENY)
    assert _permission(shim.decide("codex", LS)) == "deny"
    assert _log(tmp_path) == []


@pytest.mark.deliberate_wall_clock(reason="a verdict that never lands inside the late wall; the sleep burns no CPU")
def test_dial_past_both_walls_is_neutral_and_logs_one_recoverable_row(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(shim, "DIAL_BUDGET_SECS", 0.02)
    monkeypatch.setattr(shim, "LATE_VERDICT_WALL_SECS", 0.05)
    monkeypatch.setattr(shim, "_dial", lambda request: time.sleep(1.0) or DENY)
    assert shim.decide("codex", LS) == {}
    (row,) = _log(tmp_path)
    assert "class=recoverable" in row and "session=sess-9" in row and "op=PreToolUse:" in row
    assert "kind=hook_timeout" in row and "answer=neutral" in row and "leg=shim" in row


def test_no_engine_verdict_on_an_irreversible_shape_logs_the_irreversible_class(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    shim.decide("codex", RM)
    (row,) = _log(tmp_path)
    assert "class=irreversible" in row


def test_neutral_answer_on_an_irreversible_shape_warns_loudly(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    event = shim._adapter("codex").adapt_event(RM)
    shim._log_fail_open("codex", event, "cold_run", "no engine verdict", "neutral", time.monotonic())
    assert "class=irreversible" in _log(tmp_path)[0]
    assert "allowed loudly" in capsys.readouterr().err


def test_backstop_and_cold_answers_without_an_engine_verdict_are_logged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    assert _permission(shim.decide("codex", PUSH)) == "deny"
    (row,) = _log(tmp_path)
    assert "answer=backstop" in row and "kind=cold_run" in row and "class=irreversible" in row


def test_dial_walls_stay_inside_the_codex_host_wall() -> None:
    assert shim.DIAL_BUDGET_SECS <= shim.LATE_VERDICT_WALL_SECS < 0.5


@pytest.mark.deliberate_wall_clock(reason="a hung dial held to the late wall; the sleep burns no CPU")
@pytest.mark.parametrize("dial", [lambda request: (_ for _ in ()).throw(OSError("pipe")), lambda request: time.sleep(1.0) or DENY])
def test_run_answers_neutral_never_raises_when_the_dial_raises_or_hangs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, dial) -> None:
    import json

    monkeypatch.setattr(shim, "DIAL_BUDGET_SECS", 0.02)
    monkeypatch.setattr(shim, "LATE_VERDICT_WALL_SECS", 0.05)
    monkeypatch.setattr(shim, "_dial", dial)
    assert shim.run("codex", json.dumps(LS)) == {}
    (row,) = _log(tmp_path)
    assert "answer=neutral" in row and "class=recoverable" in row


def test_log_failure_never_changes_the_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    monkeypatch.setattr("coordinator_core.atomic_append.append_line", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    assert shim.decide("codex", LS) == {}


@pytest.mark.deliberate_wall_clock(reason="a dial that outruns its first wall; the sleep burns no CPU")
@pytest.mark.parametrize("engine_after,said", [(0.4, "server says no"), (5.0, "cold says no")])
def test_the_cold_chain_judges_while_the_late_answer_is_waited_for(
    monkeypatch: pytest.MonkeyPatch, engine_after: float, said: str,
) -> None:
    """Dial, wait, then chain ran past the host's half second in one question of ten."""
    from coordinator_core.host_hooks import cold_chain

    began: list = []
    waited: list = []
    real = shim._late_response
    monkeypatch.setattr(shim, "DIAL_BUDGET_SECS", 0.02)
    monkeypatch.setattr(shim, "LATE_VERDICT_WALL_SECS", 1.5)
    monkeypatch.setattr(shim, "_dial", lambda request: time.sleep(engine_after) or DENY)
    monkeypatch.setattr(cold_chain, "evaluate", lambda event: began.append(len(waited)) or {
        "permissionDecision": "deny", "permissionDecisionReason": "cold says no"})
    monkeypatch.setattr(shim, "_late_response", lambda: waited.append(1) or real())
    answer = shim.decide("codex", LS)
    assert began == [0] and waited == [1]
    assert _permission(answer) == "deny" and said in str(answer)
