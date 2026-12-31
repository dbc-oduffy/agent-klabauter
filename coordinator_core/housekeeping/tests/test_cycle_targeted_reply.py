"""The `housekeeping.cycle` reply for a targeted transition: `named_handoff`,
`sweep_ran` and the `sweep` param."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Tuple

import pytest

from coordinator_core.housekeeping import cycle
from coordinator_core.testing import git_setup
from coordinator_core.ops import handoff_archive_transition as transition_op
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SOURCE_ROOT = Path(cycle.__file__).resolve().parents[2]
_NAMED = "state/handoffs/2026-06-01_00001_named.md"
_OTHER = "state/handoffs/2026-06-01_00002_other.md"


def _git(repo: Path, *args: str) -> None:
    git_setup.run(
        ["git", *args], cwd=str(repo), check=True, capture_output=True,
        **no_console_creationflags(),
    )


def _repo(tmp_path: Path, named_state: str = "closed") -> Path:
    root = tmp_path / "repo"
    (root / "state" / "handoffs").mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "targeted-test@example.invalid")
    _git(root, "config", "user.name", "targeted-test")
    for rel, state, hid in ((_NAMED, named_state, "hnd-n"), (_OTHER, "closed", "hnd-o")):
        (root / rel).write_text(
            f"---\nhandoff_id: {hid}\ndeployment_state: {state}\n---\n\nBody.\n",
            encoding="utf-8",
        )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "fixture")
    return root


def _invoke_reply(root: Path, params: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(_SOURCE_ROOT), env.get("PYTHONPATH")) if p
    )
    proc = subprocess.run(
        [sys.executable, "-m", "coordinator_core.invoke", "housekeeping.cycle",
         json.dumps(params), "--repo", str(root)],
        cwd=str(_SOURCE_ROOT), env=env, capture_output=True, text=True,
        encoding="utf-8", timeout=120, **no_console_creationflags(),
    )
    return proc.returncode, json.loads(proc.stdout)


def _invoke(root: Path, params: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    code, reply = _invoke_reply(root, params)
    return code, reply["result"]


def _transition(path: str = _NAMED) -> Dict[str, str]:
    return {"handoff_path": path, "mode": "chain"}


def _call(root: Path, params: Dict[str, Any]) -> Dict[str, Any]:
    return cycle._handler(params, root / ".git")


def test_default_call_reports_named_apart_from_the_sweep(tmp_path):
    root = _repo(tmp_path)

    code, result = _invoke(root, {"transition": _transition()})

    assert code == 0
    assert result["named_handoff"] == {"path": _NAMED, "outcome": "archived", "reason": None}
    assert result["archived"] == [_OTHER]
    assert result["sweep_ran"] is True
    assert result["transition"]["moved"] is True


def test_sweep_false_runs_the_transition_alone(tmp_path):
    root = _repo(tmp_path)

    code, result = _invoke(root, {"sweep": False, "transition": _transition()})

    assert code == 0
    assert result["named_handoff"]["outcome"] == "archived"
    assert result["sweep_ran"] is False
    assert "archived" not in result
    assert not (root / _NAMED).exists()
    assert (root / _OTHER).is_file()


def test_missing_handoff_fails_and_exits_one(tmp_path):
    root = _repo(tmp_path)
    missing = "state/handoffs/no-such.md"

    code, result = _invoke(root, {"sweep": False, "transition": _transition(missing)})

    assert code == 1
    assert result["sweep_ran"] is False
    assert result["named_handoff"]["path"] == missing
    assert result["named_handoff"]["outcome"] == "failed"
    assert "handoff not found on disk" in result["named_handoff"]["reason"]


@pytest.mark.parametrize("extra", [{"dry_run": True}, {"dry_run": False}, {"mode": "chain"}])
def test_unknown_param_is_refused_before_anything_runs(tmp_path, extra):
    root = _repo(tmp_path)

    code, reply = _invoke_reply(root, {**extra, "transition": _transition()})

    assert code == 1
    assert "result" not in reply
    assert next(iter(extra)) in reply["error"]["message"]
    assert "nothing ran" in reply["error"]["message"].lower()
    assert (root / _NAMED).is_file()
    assert (root / _OTHER).is_file()


def test_sweep_false_runs_no_sweep_leg(tmp_path, monkeypatch):
    root = _repo(tmp_path)

    def _never(*args, **kwargs):
        raise AssertionError("run() was reached")

    monkeypatch.setattr(cycle, "run", _never)

    result = _call(root, {"sweep": False, "transition": _transition()})

    assert result["exit_code"] == 0


def test_absolute_named_path_is_reported_repo_relative(tmp_path):
    root = _repo(tmp_path)

    result = _call(root, {"sweep": False, "transition": _transition(str(root / _NAMED))})

    assert result["named_handoff"]["path"] == _NAMED


def test_successful_transition_that_does_not_move_is_not_moved(tmp_path, monkeypatch):
    root = _repo(tmp_path)

    async def _retained(params, repo_root=None):
        return {"exit_code": 0, "moved": False, "retained": True,
                "message": "predecessor retained", "warnings": []}

    monkeypatch.setattr(transition_op, "_handler", _retained)

    result = _call(root, {"sweep": False, "transition": _transition()})

    assert result["named_handoff"] == {
        "path": _NAMED, "outcome": "not_moved", "reason": "predecessor retained",
    }


def test_refused_move_is_not_moved_and_the_sweep_leaves_it(tmp_path, monkeypatch):
    root = _repo(tmp_path)

    async def _refuse(worktree_root, moves, subject):
        return [], [{"id": moves[0].candidate_id, "reason": "dst-exists"}]

    monkeypatch.setattr(transition_op, "archive_and_commit", _refuse)

    result = _call(root, {"transition": _transition()})

    assert result["exit_code"] == 0
    assert result["named_handoff"]["outcome"] == "not_moved"
    assert "dst-exists" in result["named_handoff"]["reason"]
    assert result["archived"] == [_OTHER]
    assert (root / _NAMED).is_file()


def test_refused_transition_is_failed(tmp_path):
    root = _repo(tmp_path, named_state="in_flight")

    result = _call(root, {"transition": _transition()})

    assert result["exit_code"] == 1
    assert result["named_handoff"]["outcome"] == "failed"
    assert "not terminal" in result["named_handoff"]["reason"]
    assert result["sweep_ran"] is False
    assert (root / _OTHER).is_file()


def test_raising_transition_is_failed(tmp_path, monkeypatch):
    root = _repo(tmp_path)

    async def _boom(params, repo_root=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(transition_op, "_handler", _boom)

    result = _call(root, {"transition": _transition()})

    assert result["named_handoff"]["outcome"] == "failed"
    assert "RuntimeError: boom" in result["named_handoff"]["reason"]
    assert result["sweep_ran"] is False


def test_non_string_handoff_path_still_gets_a_failed_reply(tmp_path):
    root = _repo(tmp_path)

    result = _call(root, {"sweep": False, "transition": {"handoff_path": 5, "mode": "chain"}})

    assert result["exit_code"] == 1
    assert result["named_handoff"]["path"] == 5
    assert result["named_handoff"]["outcome"] == "failed"


@pytest.mark.parametrize("sweep", ["false", 0, None])
def test_non_bool_sweep_is_refused_before_anything_moves(tmp_path, sweep):
    root = _repo(tmp_path)

    result = _call(root, {"sweep": sweep, "transition": _transition()})

    assert result["exit_code"] == 1
    assert "sweep must be a bool" in result["error"]
    assert result["named_handoff"]["outcome"] == "failed"
    assert result["sweep_ran"] is False
    assert (root / _NAMED).is_file() and (root / _OTHER).is_file()


def test_sweep_false_without_a_transition_is_refused(tmp_path):
    root = _repo(tmp_path)

    result = _call(root, {"sweep": False})

    assert result["exit_code"] == 1
    assert "needs a transition" in result["error"]
    assert result["sweep_ran"] is False
    assert "named_handoff" not in result
    assert (root / _NAMED).is_file() and (root / _OTHER).is_file()


def test_call_without_a_transition_sweeps_and_names_no_handoff(tmp_path):
    root = _repo(tmp_path)

    result = _call(root, {})

    assert result["exit_code"] == 0
    assert sorted(result["archived"]) == [_NAMED, _OTHER]
    assert result["sweep_ran"] is True
    assert "named_handoff" not in result
