"""A verification overlay reads a path the run edited after its last write-print as the run's current worktree
bytes whole when no peer holds it; a checkpoint (commit) still withholds that later edit."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import checkpoint_hunks
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import peer_hunk_gate, run_write_prints
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "runA"
PAD = "".join(f"PAD{i} = {i}\n" for i in range(12))
HEAD = f"import a\nimport b\nimport c\n\nVALUE = 1\n{PAD}\nRESULT = 0\n"
PRINTED = f"import a\nimport b\nimport c\n\nVALUE = 1\n{PAD}\nRESULT = f()\n"
FINAL = (
    f"import b\nimport c\nimport a\n\nVALUE = 1\n\n\ndef f():\n    return 5\n\n{PAD}\nRESULT = f()\n"
)


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    _git(["config", "core.autocrlf", "false"], root)
    (root / "m.py").write_text(HEAD, encoding="utf-8", newline="")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [])
    record = root / RECORD_DIR_ROOT / RUN
    record.mkdir(parents=True)
    head_blob = _git(["rev-parse", "HEAD:m.py"], root).strip()
    (record / "manifest.json").write_text(json.dumps({"write_baseline": {"m.py": head_blob}}), encoding="utf-8")
    (root / "m.py").write_text(PRINTED, encoding="utf-8", newline="")
    run_write_prints.record(root, RUN, ["m.py"])
    (root / "m.py").write_text(FINAL, encoding="utf-8", newline="")
    return root


def test_overlay_takes_the_current_worktree_bytes_whole_for_a_path_no_peer_holds(repo):
    blobs, withheld = checkpoint_hunks.checkpoint_own_blobs(repo, RUN, ["m.py"], later_own_edits=True)

    assert withheld == []
    assert blobs == {}, "wholly the run's own: no split blob, the worktree bytes stand"


def test_a_checkpoint_still_withholds_the_edit_after_the_last_print(repo):
    reasons: dict[str, str] = {}

    blobs, withheld = checkpoint_hunks.checkpoint_own_blobs(repo, RUN, ["m.py"], reasons=reasons)

    landed = _git(["cat-file", "blob", blobs["m.py"]], repo) if "m.py" in blobs else ""
    assert "m.py" in blobs or "m.py" in withheld, "a path with a later edit is never taken whole by a checkpoint"
    assert "def f():" not in landed, (blobs, withheld, reasons)
