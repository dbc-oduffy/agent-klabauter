"""A wave checkpoint's pre-commit gates judge HEAD plus the checkpointing run's own hunks.

Two runs share `pkg/shared.py`; the halted run leaves an uncommitted import of an uncommitted definer in
it. The checkpoint of the other run lands without a leak_gate refusal and leaves that hunk in the
worktree, while an import hunk the checkpointing run itself recorded still refuses.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import checkpoint_hunks
from coordinator_core.testing import git_setup
from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.ops.dispatch_emit import peer_hunk_gate, run_hunk_claims, run_write_prints
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.run_hunk_claims import HunkSplit
from coordinator_core.session import core as session_core
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SELF = "ckh-self"
PLAN = "state/mise-inventory/run.spine.md"
RUN_A = "ask-20261114T100000-aaaaaa"
RUN_B = "ask-20261114T100001-bbbbbb"
LINES = 200
TARGET = "pkg/shared.py"
IMPORT = "from pkg.definer import new_fn"


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout


def _body(**edits: str) -> str:
    rows = [f"x_{i} = {i}" for i in range(1, LINES + 1)]
    for line, text in edits.items():
        rows[int(line[1:]) - 1] = text
    return "\n".join(rows) + "\n"


def _record(root: Path, run_id: str, text: str) -> None:
    sha = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=str(root), input=text.encode(), capture_output=True,
        check=True, **no_console_creationflags(),
    ).stdout.decode().strip()
    rdir = root / RECORD_DIR_ROOT / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "kept.json").write_text(json.dumps({"chunks": {"C1": {"paths": {TARGET: sha}}}}), encoding="utf-8")


def _call(root: Path) -> dict:
    base = _git(["rev-parse", "HEAD"], root).strip()
    return commit_v2._handler(
        {
            "paths": [TARGET], "skip_missing": True, "gone_tracked_as_deleted": True,
            "message": f"checkpoint(wave 1): 1 rows — r1\n\nCheckpoint-Plan: {PLAN}\nCheckpoint-Base: {base}\n",
        },
        repo_root=root / ".git",
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    _git(["config", "core.autocrlf", "false"], root)
    (root / "pkg").mkdir()
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg" / "definer.py").write_text("def old_fn():\n    pass\n", encoding="utf-8")
    (root / TARGET).write_bytes(_body().encode())
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    (root / "pkg" / "definer.py").write_text("def old_fn():\n    pass\n\n\ndef new_fn():\n    pass\n", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SELF)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    session_core.init(SELF, cwd=str(root))
    monkeypatch.setattr(checkpoint_hunks, "checkpoint_run_id", lambda r, message, sid: RUN_A)
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [])
    monkeypatch.setattr(run_write_prints, "read", lambda r, run: {TARGET: "recorded"})
    monkeypatch.setattr(
        run_hunk_claims, "own_hunks", lambda r, run, path, hunks, holders: HunkSplit(own=list(hunks)),
    )
    return root


def test_a_foreign_halted_runs_uncommitted_import_does_not_refuse_the_checkpoint(repo):
    own = _body(l10="x_10 = 'A'")
    _record(repo, RUN_A, own)
    _record(repo, RUN_B, _body(l150=IMPORT))
    (repo / TARGET).write_bytes(_body(l10="x_10 = 'A'", l150=IMPORT).encode())

    result = _call(repo)

    assert result["committed"] is True, result
    assert _git(["show", f"HEAD:{TARGET}"], repo) == own
    assert (repo / TARGET).read_text() == _body(l10="x_10 = 'A'", l150=IMPORT)


def test_an_import_hunk_the_checkpointing_run_recorded_still_refuses(repo):
    _record(repo, RUN_A, _body(l150=IMPORT))
    _record(repo, RUN_B, _body(l10="x_10 = 'B'"))
    (repo / TARGET).write_bytes(_body(l10="x_10 = 'B'", l150=IMPORT).encode())
    head = _git(["rev-parse", "HEAD"], repo).strip()

    result = _call(repo)

    assert result["committed"] is False, result
    assert result["error"].startswith("leak_gate: "), result
    assert "import_closure" in result["error"]
    assert _git(["rev-parse", "HEAD"], repo).strip() == head
