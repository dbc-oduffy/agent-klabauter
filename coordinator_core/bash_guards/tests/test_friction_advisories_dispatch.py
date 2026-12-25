"""The Bash dispatcher warns on removal of its cwd or an ancestor."""

from __future__ import annotations

import json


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


def test_remove_from_inside_cwd_advisory_reaches_the_envelope(tmp_path: Path) -> None:
    root = tmp_path.as_posix()
    out = dispatch.evaluate_payload_json(
        _payload(f"rmdir {root}/a", f"{root}/a"), host_is_windows=True
    )
    reason = _reason(out)
    assert "remove" in reason
    assert out["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert f"{root}/a" in reason.replace("\\", "/")


def test_removal_outside_the_cwd_is_silent(tmp_path: Path) -> None:
    root = tmp_path.as_posix()
    out = dispatch.evaluate_payload_json(
        _payload(f"rmdir {root}/a", f"{root}/b"), host_is_windows=True
    )
    assert "remove" not in _reason(out)


def test_removal_warning_stays_in_the_advisory_band() -> None:
    chain = {e.name: e for e in dispatch._build_guard_chain("echo hi", "", "", {}, None, None)}
    assert chain["move-from-inside-cwd"].band is dispatch.GuardBand.ADVISORY_REWRITE
