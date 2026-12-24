"""ask_compose: a non-zero sizing-assemble exit with no scout output is re-run by the host op, and the failed halt's detail is the op-captured stderr, never empty."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.ask_contract import OP_SIZING_ASSEMBLE_SCOUTED
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_engine_assemble import _FULL, _drive

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence, pytest.mark.usefixtures("readable_compose")]

_BLANK_EXIT_1 = {**_FULL, "exec_status": "ran", "exit_code": 1, "stdout": "", "stderr": ""}


@pytest.fixture(autouse=True)
def _literal_script_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The harness slices the composed script by literal text, so it must not be minified past the size ceiling."""
    from coordinator_core.ops.dispatch_emit import ask_compose, emit

    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)


def _engine(exit_code: int, stderr: str, stdout: str = "") -> str:
    return (
        f"return {{ exit_code: {exit_code}, stdout: {stdout!r}, stderr: {stderr!r}, "
        "sizing_present: false, decision: null };"
    )


def test_a_blank_non_zero_scout_exit_reaches_the_host_op_and_detail_is_its_stderr(tmp_path: Path) -> None:
    out = _drive(_BLANK_EXIT_1, _engine(1, "sizing_assemble: relayed ask file unreadable"), [], tmp_path)
    assert [o["op"] for o in out["ops"]] == [OP_SIZING_ASSEMBLE_SCOUTED]
    assert "sizing-assemble failed (exit 1)" in out["halted"]["reason"]
    assert out["halted"]["detail"] == "sizing_assemble: relayed ask file unreadable"
    next_action = out["halted"]["next_action"]
    assert isinstance(next_action, str) and next_action.lower().count("resubmit") == 1


def test_op_stderr_outranks_the_scout_model_halt_reason(tmp_path: Path) -> None:
    first = {**_FULL, "exec_status": "ran", "exit_code": 1, "stdout": "", "stderr": "", "halt": {"reason": "model guess"}}
    out = _drive(first, None, [], tmp_path)
    assert out["halted"]["detail"] == "model guess"
    out = _drive({**_BLANK_EXIT_1, "halt": {"reason": ""}}, _engine(1, "real stderr"), [], tmp_path)
    assert out["halted"]["detail"] == "real stderr"


def test_a_scout_exit_carrying_stderr_still_skips_the_op(tmp_path: Path) -> None:
    out = _drive({**_BLANK_EXIT_1, "stderr": "bad flag"}, _engine(1, "other"), [], tmp_path)
    assert out["ops"] == []
    assert out["halted"]["detail"] == "bad flag"


def test_empty_stderr_and_stdout_from_the_op_gives_a_typed_non_empty_detail(tmp_path: Path) -> None:
    out = _drive(_BLANK_EXIT_1, _engine(1, ""), [], tmp_path)
    detail = out["halted"]["detail"]
    assert detail and "exited 1" in detail and "assembler wrote no stderr" in detail
