"""r52 replay: a pre-sizing coordinator EM working in an unregistered git checkout (the ladder-sandbox
shape) is judged by the Edit/Write door's real exemption chain; only the
environment (temp dir, guard level, post-fire hook) is pinned. The first code write draws one nag,
later ones stay silent until the tenth, prose is never counted, and nothing is ever denied, in the
XS lane or beyond it.
Entry point: nudge_em_code_dispatch.op."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

import pytest

import coordinator_core.machine_profile as mp
from coordinator_core.hooks import _em_post_fire
from coordinator_core.hooks import _em_write_budget as leaf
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


def _run(payload: dict):
    """One door call, with the answer delivered the way the live dispatcher delivers it."""
    result = door.op(payload)
    leaf.mark_code_nag_delivered(payload, result or {})
    return result


_R52 = [("pkg/audit.py", "line1\n"), ("pkg/audit.py", "line2\n"), ("tests/test_audit.py", "line3\n")]


@pytest.mark.parametrize("new", [_BODY, "changed = compute(a)\n"], ids=["over-budget", "in-lane"])
def test_r52_replay_nags_once_then_again_on_the_tenth_code_edit_and_never_denies(sandbox: Path, new: str) -> None:
    results = [_run(_edit(sandbox, rel, old, new)) for rel, old in _R52]
    results += [_run(_edit(sandbox, "DELIVERY.md", "", "# delivery\n", "Write")),
                _run(_edit(sandbox, "DELIVERY.md", "# delivery", "# Delivery"))]
    results += [_run(_edit(sandbox, "pkg/audit.py", f"line{i}\n", new)) for i in range(4, 11)]
    assert [_kind(r) for r in results] == ["nag"] + ["none"] * 10 + ["nag"]
    for nag in (results[0], results[-1]):
        text = nag["hookSpecificOutput"]["additionalContext"]
        assert 'Workflow({name: "coordinator:engine-ask"' in text and "Denied" not in text
    assert "10 code edits without an engine submission" in results[-1]["hookSpecificOutput"]["additionalContext"]


def test_a_target_outside_any_git_tree_stays_exempt(sandbox: Path, tmp_path: Path) -> None:
    loose = tmp_path / "no-git" / "scratch_module.py"
    loose.parent.mkdir()
    payload = {"tool_name": "Write", "session_id": SID, "cwd": str(sandbox),
               "tool_input": {"file_path": str(loose), "content": _BODY}}
    assert [_kind(door.op(payload)) for _ in range(5)] == ["none"] * 5
