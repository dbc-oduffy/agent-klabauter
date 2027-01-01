"""The Bash dispatcher carries the trailing-ampersand and move-from-inside-cwd advice to the envelope."""

from __future__ import annotations

import json

import pytest

from coordinator_core.bash_guards import dispatch
from pathlib import Path


def _reason(out) -> str:
    if not isinstance(out, dict):
        return ""
    hso = out.get("hookSpecificOutput", {})
    return str(hso.get("additionalContext", "")) + str(hso.get("permissionDecisionReason", ""))


def _payload(command: str, cwd: str, tool_name: str = "Bash", **tool_input) -> str:
    return json.dumps(
        {
            "tool_name": tool_name,
            "tool_input": {"command": command, **tool_input},
            "session_id": "",
            "cwd": cwd,
        }
    )


def test_trailing_ampersand_advisory_reaches_the_envelope(tmp_path: Path) -> None:
    out = dispatch.evaluate_payload_json(_payload("sleep 5 &", str(tmp_path)))
    assert "run_in_background" in _reason(out)


def test_trailing_ampersand_is_silent_when_run_in_background(tmp_path: Path) -> None:
    out = dispatch.evaluate_payload_json(
        _payload("sleep 5 &", str(tmp_path), run_in_background=True)
    )
    assert "run_in_background" not in _reason(out)


def test_move_from_inside_cwd_advisory_reaches_the_envelope(tmp_path: Path) -> None:
    root = tmp_path.as_posix()
    out = dispatch.evaluate_payload_json(
        _payload(f"mv {root}/a {root}/z", f"{root}/a"), host_is_windows=True
    )
    reason = _reason(out)
    assert "move" in reason
    assert out["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert f"{root}/a" in reason.replace("\\", "/")


def test_remove_from_inside_cwd_advisory_reaches_the_envelope(tmp_path: Path) -> None:
    root = tmp_path.as_posix()
    out = dispatch.evaluate_payload_json(
        _payload(f"rmdir {root}/a", f"{root}/a"), host_is_windows=True
    )
    reason = _reason(out)
    assert "remove" in reason
    assert out["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert f"{root}/a" in reason.replace("\\", "/")


def test_move_outside_the_cwd_is_silent(tmp_path: Path) -> None:
    root = tmp_path.as_posix()
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    out = dispatch.evaluate_payload_json(
        _payload(f"mv {root}/a {root}/z", f"{root}/b"), host_is_windows=True
    )
    assert "Windows cannot" not in _reason(out)


def test_removal_outside_the_cwd_is_silent(tmp_path: Path) -> None:
    root = tmp_path.as_posix()
    out = dispatch.evaluate_payload_json(
        _payload(f"rmdir {root}/a", f"{root}/b"), host_is_windows=True
    )
    assert "remove" not in _reason(out)


@pytest.mark.parametrize("name", ["trailing-background-ampersand", "move-from-inside-cwd"])
def test_both_guards_are_in_the_advisory_band(name) -> None:
    chain = {e.name: e for e in dispatch._build_guard_chain("echo hi", "", "", {}, None, None)}
    assert chain[name].band is dispatch.GuardBand.ADVISORY_REWRITE
