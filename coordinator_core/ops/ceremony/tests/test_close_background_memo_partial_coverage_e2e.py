"""The spawned close job leaves a partly covered memo open and actions it once later runs cover the rest.

Real git is load-bearing: coverage and the resolve are both committed by the job.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import run_close
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

ENGINE = Path(__file__).resolve().parents[4]
SCRIPT = ENGINE / "coordinator_core" / "ops" / "ceremony" / "close_background.py"
MEMO_REL = "state/cross-repo/inbox/2026-12-22-five-items.md"
PLAN_REL = "docs/plans/pin.md"
ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "t@t",
    "PYTHONPATH": str(ENGINE),
    "COORDINATOR_SESSION_ID": "s-memo-e2e",
}
MEMO = """\
---
kind: fyi
status: open
from: sender-session
summary: Five asks.
created: 2026-06-01
---

| id | ask |
|---|---|
| F28 | a |
| F33 | b |
| F46 | c |
| F51 | d |
| F52 | e |
"""


def _git(repo: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, env=ENV, **no_console_creationflags()
    )


def _close(repo: Path, run_id: str, covered: str) -> dict:
    """Land a plan covering ``covered``, then spawn the close job; return its memo-lifecycle entry."""
    (repo / PLAN_REL).write_text(
        f"---\ntitle: p\nsource_memo_items: {{covered: [{covered}], open: []}}\n---\nbody\n", encoding="utf-8"
    )
    _git(repo, "add", PLAN_REL)
    _git(repo, "commit", "-m", run_id)
    run_close.write_close_job(
        repo, run_id, ("memo-lifecycle",), datetime.now().astimezone() + timedelta(minutes=10),
        plan_rel=PLAN_REL, source_memo=MEMO_REL,
    )
    done = subprocess.run(
        [sys.executable, str(SCRIPT), run_id, "--root", str(repo),
         "--params", json.dumps({"claimed_batons": [], "source_memo": MEMO_REL})],
        capture_output=True, text=True, env=ENV, timeout=60, **no_console_creationflags(),
    )
    assert done.returncode == 0, done.stderr
    record = json.loads((repo / run_close.close_job_path(run_id)).read_text(encoding="utf-8"))
    return record["legs"]["memo-lifecycle"]


def _memo_front(repo: Path) -> dict:
    name = Path(MEMO_REL).name
    path = repo / MEMO_REL
    if not path.is_file():
        path = repo / "state" / "cross-repo" / "archive" / name
    return yaml.safe_load(path.read_text(encoding="utf-8").split("---\n")[1])


def test_two_runs_cover_a_five_item_memo_between_them(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "state" / "cross-repo" / "inbox").mkdir(parents=True)
    (repo / "docs" / "plans").mkdir(parents=True)
    git_setup.run(
        ["git", "init", "-b", "work/test", str(repo)], check=True, capture_output=True, **no_console_creationflags()
    )
    (repo / MEMO_REL).write_text(MEMO, encoding="utf-8", newline="\n")
    _git(repo, "add", MEMO_REL)
    _git(repo, "commit", "-m", "memo")

    first = _close(repo, "run-one", "F33, F52")

    assert first["status"] == "ran", first
    assert "outstanding F28, F46, F51" in first["detail"]
    front = _memo_front(repo)
    assert (repo / MEMO_REL).is_file()
    assert front["status"] == "open"
    assert front["covered_items"] == ["F33", "F52"]
    assert front["outstanding_items"] == ["F28", "F46", "F51"]

    second = _close(repo, "run-two", "F28, F46, F51")

    assert second["status"] == "ran", second
    assert _memo_front(repo)["status"] == "actioned"
