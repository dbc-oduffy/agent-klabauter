"""review.prep freezes a run's own pure working-tree deletion of a tracked file as its delta.

Drives ``rp._handler`` at default arguments on a repo where the run and a peer both declare a tracked file and
the run deleted it: the deletion freezes, with no "attribution inputs are unreadable" refusal. A path that
exists but cannot be read still maps to unreadable.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops import warp_run_deliverable
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.session import claim_index, liveness
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "ask-20261216T100000-aaaaaa"
SIB = "ask-20261216T100001-bbbbbb"
OLD = "global-doctrine/CLAUDE.md"
NEW = "global-doctrine/AGENTS.md"
BODY = "".join(f"line {i}\n" for i in range(1, 30))


class _Found(dict):
    recorded_kind = None


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _declare(repo: Path, run: str, paths: list) -> None:
    rdir = record_dir(repo, run)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(json.dumps({"review_declared_paths": paths}), encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    _git(tmp_path, "config", "core.autocrlf", "false")
    files = {OLD: BODY, NEW: BODY, "docs/plans/p.md": "---\nplan_id: pln-test-1\n---\n\n# p\n"}
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8", newline="\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    _declare(tmp_path, RUN, [OLD])
    _declare(tmp_path, SIB, [OLD])
    monkeypatch.setattr(claim_index, "lookup", lambda paths, **kw: _Found({p: [] for p in paths}))
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: False)
    monkeypatch.setattr(liveness, "session_abandoned", lambda sid, cwd=None: False)
    monkeypatch.setattr(warp_run_deliverable, "live_run_write_claims", lambda *a, **kw: {})
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: rid == SIB)
    return tmp_path


def _prep(repo: Path) -> dict:
    return rp._handler(
        {
            "run_id": RUN,
            "base": _git(repo, "rev-parse", "HEAD").strip(),
            "worktree": True,
            "plan_path": "docs/plans/p.md",
            "session_id": "sess-own",
        },
        repo,
    )


def test_a_pure_deletion_of_a_tracked_file_freezes_as_the_runs_delta(repo: Path) -> None:
    (repo / OLD).unlink()

    reply = _prep(repo)

    assert "unreadable" not in (reply.get("error") or ""), reply
    assert not reply.get("error"), reply
    assert {"path": OLD, "owner": "", "outcome": "deleted"} in reply["shared_hunks"], reply
    assert (repo / NEW).read_text(encoding="utf-8") == BODY


def test_a_pure_deletion_of_a_product_file_freezes_into_a_slice(repo: Path) -> None:
    old, new = "pkg/old.py", "pkg/new.py"
    for rel in (old, new):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(BODY, encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "pair")
    _declare(repo, RUN, [old])
    _declare(repo, SIB, [old])
    (repo / old).unlink()

    reply = _prep(repo)

    assert not reply.get("error"), reply
    assert [p for s in reply["slices"] for p in s["files"]] == [old], reply
    frozen = "".join(Path(s["diff_path"]).read_text(encoding="utf-8") for s in reply["slices"])
    assert f"diff --git a/{old} b/{old}" in frozen and "deleted file mode" in frozen, frozen


def test_a_deletion_view_is_not_unreadable(repo: Path) -> None:
    (repo / OLD).unlink()

    view = rp._own_hunk_views(repo, RUN, [OLD], {OLD: (SIB,)})[OLD]

    assert view.view is None and view.has_view and not view.drop
    assert ("unreadable", "") not in view.named


def test_a_deleted_file_git_never_tracked_does_not_refuse_the_prep(repo: Path) -> None:
    gone, kept = "pkg/never_tracked.py", "pkg/kept.py"
    (repo / "pkg").mkdir()
    (repo / kept).write_text("kept = 1\n", encoding="utf-8", newline="\n")
    _declare(repo, RUN, [gone, kept])
    _declare(repo, SIB, [gone])

    reply = _prep(repo)

    assert not reply.get("error"), reply
    assert [p for s in reply["slices"] for p in s["files"]] == [kept], reply


def test_an_existing_path_that_cannot_be_read_stays_unreadable(repo: Path) -> None:
    (repo / OLD).unlink()
    (repo / OLD).mkdir()

    view = rp._own_hunk_views(repo, RUN, [OLD], {OLD: (SIB,)})[OLD]

    assert view.named == (("unreadable", ""),) and not view.has_view
    shutil.rmtree(repo / OLD)
