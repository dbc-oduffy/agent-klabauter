"""dispatch.land_run default path: the live stamp source is merged first, or the land refuses typed."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.git.run import run_git as real_run_git
from coordinator_core.ops.dispatch_emit import land_stamp_ancestry
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import (  # noqa: F401  (repo is a fixture)
    RUN,
    _author,
    _declare,
    _git,
    _land,
    _record_dir,
    _write,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _sha(root: Path, rev: str = "HEAD") -> str:
    return _git(["rev-parse", rev], root).strip()


def _is_ancestor(root: Path, ancestor: str) -> bool:
    import subprocess

    from coordinator_core.win_portability import no_console_creationflags

    return subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, "HEAD"], cwd=str(root), **no_console_creationflags()
    ).returncode == 0


def _stamp_commit(root: Path, rel: str, text: str) -> str:
    """A commit on a side branch off HEAD, so the working branch lacks it; returns its sha."""
    branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], root).strip()
    _git(["checkout", "-q", "-b", "stamp-side"], root)
    _write(root, rel, text)
    _git(["add", rel], root)
    _git(["commit", "-q", "-m", "stamp source"], root)
    stamp = _sha(root)
    _git(["checkout", "-q", branch], root)
    return stamp


def _advance_branch(root: Path, rel: str, text: str) -> None:
    _write(root, rel, text)
    _git(["add", rel], root)
    _git(["commit", "-q", "-m", "branch work"], root)


def _pin_stamp(monkeypatch: pytest.MonkeyPatch, sha) -> None:
    monkeypatch.setattr(land_stamp_ancestry, "live_stamp_sha", lambda: sha)


def _ready(root: Path) -> None:
    journaled_write(root, RUN, "src/a.py", "a = 1\n")
    _author(root, "src/a.py", "a = 1\n")
    _declare(root, "src/a.py")
    _record_dir(root)


def _route_advisories(out: dict, stamp: str) -> list:
    return [
        a for a in out.get("advisories") or []
        if a.startswith("stamp-behind") and stamp in a and "merge-tree --write-tree " in a and "commit-tree" in a
    ]


def test_behind_and_clean_trial_lands_with_a_route_advisory_and_no_merge(repo, monkeypatch) -> None:
    stamp = _stamp_commit(repo, "stamp.txt", "from the stamp\n")
    _advance_branch(repo, "branch.txt", "branch only\n")
    _pin_stamp(monkeypatch, stamp)
    _ready(repo)
    head = _sha(repo)

    out = _land(repo)

    assert out["committed"] is True, out
    assert not _is_ancestor(repo, stamp)
    assert _sha(repo, "HEAD~1") == head
    assert not (repo / ".git" / "MERGE_HEAD").exists()
    assert not (repo / "stamp.txt").exists()
    assert "stamp_merge" not in out
    assert _route_advisories(out, stamp), out.get("advisories")


def test_run_writes_conflict_lands_with_the_route_and_conflict_list(repo, monkeypatch) -> None:
    stamp = _stamp_commit(repo, "src/a.py", "a = 0\n")
    _advance_branch(repo, "src/a.py", "a = 9\n")
    _pin_stamp(monkeypatch, stamp)
    _ready(repo)
    head = _sha(repo)

    out = _land(repo)

    assert out["committed"] is True and not out.get("refused"), out
    assert _sha(repo, "HEAD~1") == head
    assert not _is_ancestor(repo, stamp)
    assert not (repo / ".git" / "MERGE_HEAD").exists()
    assert "stamp_merge" not in out
    advisories = _route_advisories(out, stamp)
    assert advisories and f"merge-tree --write-tree {_git(['rev-parse', '--abbrev-ref', 'HEAD'], repo).strip()} {stamp}" in advisories[0]
    assert "src/a.py" in advisories[0] and "including paths this run writes" in advisories[0]


def test_conflict_outside_the_run_writes_lands_with_an_advisory_and_no_merge(repo, monkeypatch) -> None:
    stamp = _stamp_commit(repo, "README.md", "stamp side\n")
    _advance_branch(repo, "README.md", "branch side\n")
    _pin_stamp(monkeypatch, stamp)
    _ready(repo)
    head = _sha(repo)

    out = _land(repo)

    assert out["committed"] is True, out
    assert not _is_ancestor(repo, stamp)
    assert _sha(repo, "HEAD~1") == head
    assert not (repo / ".git" / "MERGE_HEAD").exists()
    assert "stamp_merge" not in out
    assert _route_advisories(out, stamp), out.get("advisories")
    assert any("does not write" in a for a in out["advisories"])


def test_current_branch_spends_one_gate_spawn_and_reports_nothing(repo, monkeypatch) -> None:
    _pin_stamp(monkeypatch, _sha(repo))
    calls: list = []

    def counting(args, **kw):
        calls.append(list(args))
        return real_run_git(args, **kw)

    monkeypatch.setattr(land_stamp_ancestry, "run_git", counting)
    _ready(repo)

    out = _land(repo)

    assert out["committed"] is True, out
    assert len(calls) == 1 and "--is-ancestor" in calls[0], calls
    assert "stamp_merge" not in out and not out.get("advisories")


@pytest.mark.parametrize("stamp", ["f" * 40, None])
def test_an_unresolvable_or_foreign_stamp_lands_with_the_advisory(repo, monkeypatch, stamp) -> None:
    _pin_stamp(monkeypatch, stamp)
    _ready(repo)

    out = _land(repo)

    assert out["committed"] is True, out
    assert any(a.startswith("stamp-ancestry-unknown") for a in out["advisories"]), out.get("advisories")
    assert "stamp_merge" not in out
