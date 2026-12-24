"""ask_compose size stage: a scout reply flagged `transcript_unreadable` is a flag, never an abort; a residual blank sizing-assemble exit halt names one resubmit."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.ask_contract import OP_SIZING_ASSEMBLE_SCOUTED
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_engine_assemble import _FULL, _OK_ENGINE, _drive

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence, pytest.mark.usefixtures("readable_compose")]

_UNREADABLE = {"error": "transcript_unreadable", "reason": "session dir not located"}
_BLANK_EXIT_1 = {"exec_status": "ran", "exit_code": 1, "stdout": "", "stderr": ""}
_BLANK_ENGINE = (
    "return { exit_code: 1, stdout: '', stderr: '', sizing_present: false, decision: null };"
)


@pytest.fixture(autouse=True)
def _literal_script_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The harness slices the composed script by literal text, so it must not be minified past the size ceiling."""
    from coordinator_core.ops.dispatch_emit import ask_compose, emit

    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)


def _labels(out: dict) -> list[str]:
    return [c["label"] for c in out["calls"]]


def test_a_values_bearing_reply_flagged_unreadable_is_assembled_by_the_engine_op(tmp_path: Path) -> None:
    out = _drive({**_FULL, **_UNREADABLE}, _OK_ENGINE, [], tmp_path)
    assert [o["op"] for o in out["ops"]] == [OP_SIZING_ASSEMBLE_SCOUTED]
    assert out["ops"][0]["params"]["fields"]["name"] == "my-thing"
    assert _labels(out) == ["size"]
    assert not out["halted"]


def test_a_value_less_unreadable_reply_gets_exactly_one_size_retry_then_assembles(tmp_path: Path) -> None:
    out = _drive(dict(_UNREADABLE), _OK_ENGINE, [dict(_FULL)], tmp_path)
    assert _labels(out) == ["size", "size-retry"]
    assert [o["op"] for o in out["ops"]] == [OP_SIZING_ASSEMBLE_SCOUTED]
    assert out["ops"][0]["params"]["fields"]["name"] == "my-thing"
    assert not out["halted"]


def test_an_unreadable_retry_reply_never_overwrites_the_first_replys_values(tmp_path: Path) -> None:
    # b5e78e incident order: sizing M first, then the unreadable response. The engine op is absent so the first
    # reply is not assembled before the retry, which is the path that reaches the retry reply.
    out = _drive(dict(_FULL), None, [dict(_UNREADABLE)], tmp_path)
    assert _labels(out) == ["size", "size-retry"]
    halted = out["halted"]
    assert halted is not None
    assert "transcript_unreadable" not in str(halted.get("reason"))
    assert "no exit_code returned after one re-dispatch" in halted["reason"]
    assert out["ops"] == []


def test_a_blank_exit_1_halt_names_one_resubmit(tmp_path: Path) -> None:
    out = _drive({**_FULL, **_BLANK_EXIT_1}, _BLANK_ENGINE, [], tmp_path)
    assert "sizing-assemble failed (exit 1)" in out["halted"]["reason"]
    next_action = out["halted"].get("next_action")
    assert isinstance(next_action, str) and next_action
    assert next_action.lower().count("resubmit") == 1


def test_a_scout_exec_failing_blank_beside_an_unreadable_flag_is_never_a_bare_exit_1_halt(tmp_path: Path) -> None:
    first = {**_FULL, **_BLANK_EXIT_1, "error": "transcript_unreadable"}
    out = _drive(first, _BLANK_ENGINE, [], tmp_path)
    halted = out["halted"]
    assert halted is not None
    assert "sizing-assemble failed (exit 1)" in halted["reason"]
    assert isinstance(halted.get("next_action"), str) and halted["next_action"]
    assert halted["next_action"].lower().count("resubmit") == 1
