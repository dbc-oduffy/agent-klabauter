"""r52 replay: a pre-sizing coordinator EM working in an unregistered git checkout (the ladder-sandbox
shape) is judged by the Edit/Write door's real exemption chain; only the
environment (temp dir, guard level, post-fire hook) is pinned. Five writes in r52
order (audit.py x2, a test file, DELIVERY.md Write and Edit) draw nag, nag, nag, then prose is
uncounted, and the next counted code write is denied, in the XS lane or beyond it.
Entry point: nudge_em_code_dispatch.op."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

import pytest

import coordinator_core.machine_profile as mp
from coordinator_core.hooks import _em_post_fire
from coordinator_core.hooks import nudge_em_code_dispatch as door

SID = "sess-presizing-sandbox-replay"
_BODY = "".join(f"rewritten{i} = compute(a, b, c)\n" for i in range(40))
_SEED = "".join(f"line{i}\n" for i in range(60))


def _git_checkout(tmp_path: Path) -> Path:
    root = tmp_path / "ladder-sandboxes" / "w-0000000000aa"
    (root / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "pkg" / "audit.py").write_text(_SEED)
    (root / "tests" / "test_audit.py").write_text(_SEED)
    env = {**os.environ, "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@b",
           "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@b"}
    for argv in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "seed"]):
        subprocess.run(["git", *argv], cwd=root, check=True, env=env, capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return root


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    sys_tmp = tmp_path / "sys-tmp"
    sys_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(sys_tmp))
    monkeypatch.setattr(_em_post_fire, "pm_directed_hand_work", lambda sid, cwd=None: False)
    monkeypatch.setattr(mp, "guard_level", lambda name: "strict")
    return _git_checkout(tmp_path)


def _edit(root: Path, rel: str, old: str, new: str, tool: str = "Edit") -> dict:
    target = str(root / rel)
    body = {"file_path": target, "content": new} if tool == "Write" else {
        "file_path": target, "old_string": old, "new_string": new}
    return {"tool_name": tool, "session_id": SID, "cwd": str(root), "tool_input": body}


def _kind(result) -> str:
    if result is None:
        return "none"
    if not result:
        return "none"
    out = result["hookSpecificOutput"]
    return "deny" if out.get("permissionDecision") == "deny" else "nag" if out.get("additionalContext") else "none"


def test_r52_five_writes_nag_code_edits_leave_prose_uncounted_then_deny(sandbox: Path) -> None:
    run = lambda payload: _kind(door.op(payload))  # noqa: E731
    assert [
        run(_edit(sandbox, "pkg/audit.py", "line1\n", _BODY)),
        run(_edit(sandbox, "pkg/audit.py", "line2\n", _BODY)),
        run(_edit(sandbox, "tests/test_audit.py", "line3\n", _BODY)),
        run(_edit(sandbox, "DELIVERY.md", "", "# delivery\n", "Write")),
        run(_edit(sandbox, "DELIVERY.md", "# delivery", "# Delivery")),
    ] == ["nag", "none", "none", "none", "none"]
    fourth = door.op(_edit(sandbox, "pkg/audit.py", "line4\n", _BODY))
    assert _kind(fourth) == "deny"
    reason = fourth["hookSpecificOutput"]["permissionDecisionReason"]
    assert 'Workflow({name: "coordinator:engine-ask"' in reason and "do not ask the user" in reason


def test_in_lane_xs_edits_count_and_the_fourth_is_denied(sandbox: Path) -> None:
    results = [door.op(_edit(sandbox, "pkg/audit.py", f"line{i}\n", f"line{i} = compute(a, b)\n")) for i in range(1, 9)]
    assert [_kind(r) for r in results] == ["nag"] + ["none"] * 2 + ["deny"] * 5


def test_r52_in_lane_replay_reaches_a_deny_naming_the_engine_ask_call(sandbox: Path) -> None:
    run = lambda payload: _kind(door.op(payload))  # noqa: E731
    assert [
        run(_edit(sandbox, "pkg/audit.py", "line1\n", "line1 = compute(a)\n")),
        run(_edit(sandbox, "pkg/audit.py", "line2\n", "line2 = compute(a)\n")),
        run(_edit(sandbox, "tests/test_audit.py", "line3\n", "line3 = compute(a)\n")),
        run(_edit(sandbox, "DELIVERY.md", "", "# delivery\n", "Write")),
        run(_edit(sandbox, "DELIVERY.md", "# delivery", "# Delivery")),
    ] == ["nag", "none", "none", "none", "none"]
    fourth = door.op(_edit(sandbox, "pkg/audit.py", "line4\n", "line4 = compute(a)\n"))
    assert _kind(fourth) == "deny"
    reason = fourth["hookSpecificOutput"]["permissionDecisionReason"]
    assert 'Workflow({name: "coordinator:engine-ask"' in reason
    assert reason.count("Denied. Next call: ") == 1 and "do not ask the user" in reason


def test_a_target_outside_any_git_tree_stays_exempt(sandbox: Path, tmp_path: Path) -> None:
    loose = tmp_path / "no-git" / "scratch_module.py"
    loose.parent.mkdir()
    payload = {"tool_name": "Write", "session_id": SID, "cwd": str(sandbox),
               "tool_input": {"file_path": str(loose), "content": _BODY}}
    assert [_kind(door.op(payload)) for _ in range(5)] == ["none"] * 5
