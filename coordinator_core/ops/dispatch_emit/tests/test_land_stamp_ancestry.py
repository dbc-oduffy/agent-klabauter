"""Stamp-ancestry gate: verdicts and the advisory-only trial, on tmp_path repos."""

import subprocess
from pathlib import Path

import pytest

from coordinator_core.git.run import GitResult
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import land_stamp_ancestry as lsa


def _g(root: Path, *args: str) -> str:
    out = git_setup.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return out.stdout.strip()


def _commit(root: Path, name: str, text: str, msg: str) -> str:
    (root / name).write_text(text, encoding="utf-8", newline="\n")
    _g(root, "add", name)
    _g(root, "commit", "-q", "-m", msg)
    return _g(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    _g(root, "init", "-q", "-b", "main")
    _g(root, "config", "user.name", "t")
    _g(root, "config", "user.email", "t@example.invalid")
    _g(root, "config", "commit.gpgsign", "false")
    _g(root, "config", "core.autocrlf", "false")
    _commit(root, "a.txt", "1\n2\n3\n", "base a")
    _commit(root, "b.txt", "x\ny\nz\n", "base b")
    return root


def _stamp_on_side(root: Path, name: str, text: str) -> str:
    _g(root, "checkout", "-q", "-b", "side", "HEAD")
    sha = _commit(root, name, text, "stamp")
    _g(root, "checkout", "-q", "main")
    return sha


def _counting(monkeypatch):
    calls = []
    real = lsa.run_git
    monkeypatch.setattr(lsa, "run_git", lambda *a, **k: calls.append(a) or real(*a, **k))
    return calls


def _snapshot(root: Path):
    return {
        "head": _g(root, "rev-parse", "HEAD"),
        "index": _g(root, "ls-files", "-s"),
        "files": {p: (root / p).read_bytes() for p in ("a.txt", "b.txt")},
        "merge_head": (root / ".git" / "MERGE_HEAD").exists(),
    }


def test_live_stamp_reads_the_running_engine_root_in_process(monkeypatch):
    from coordinator_core.warm import skew

    seen = []
    monkeypatch.setattr(skew, "read_engine_stamp_sha", lambda root: seen.append(Path(root)) or "ab12")
    monkeypatch.setattr(lsa, "run_git", lambda *a, **k: pytest.fail("spawned"))
    assert lsa.live_stamp_sha() == "ab12"
    assert (seen[0] / "coordinator_core" / "ops" / "dispatch_emit" / "land_stamp_ancestry.py").is_file()


def test_unstamped_tree_yields_none(monkeypatch, tmp_path):
    from coordinator_core.warm import skew

    # An engine root with no `_engine_stamp` is a dev checkout: unknown, never a merge target.
    assert skew.read_engine_stamp_sha(tmp_path) is None
    monkeypatch.setattr(skew, "_engine_stamp_path", lambda root: tmp_path / "absent")
    assert lsa.live_stamp_sha() is None


def test_none_stamp_is_unknown_with_zero_spawns(repo, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("spawned")

    monkeypatch.setattr(lsa, "run_git", boom)
    assert lsa.check(repo, None) == lsa.Verdict(lsa.UNKNOWN, None)


def test_current_when_stamp_is_ancestor(repo):
    head = _g(repo, "rev-parse", "HEAD")
    assert lsa.check(repo, head).state == lsa.CURRENT


def test_behind_when_stamp_not_in_head(repo):
    stamp = _stamp_on_side(repo, "b.txt", "x\nY\nz\n")
    _commit(repo, "c.txt", "c\n", "main moves")
    assert lsa.check(repo, stamp) == lsa.Verdict(lsa.BEHIND, stamp)


def test_unknown_when_object_absent(repo):
    assert lsa.check(repo, "0" * 40).state == lsa.UNKNOWN


def test_check_is_one_spawn(repo, monkeypatch):
    calls = _counting(monkeypatch)
    lsa.check(repo, _g(repo, "rev-parse", "HEAD"))
    assert len(calls) == 1


def test_clean_trial_is_behind_with_the_route_and_no_merge(repo, monkeypatch):
    stamp = _stamp_on_side(repo, "b.txt", "x\nY\nz\n")
    _commit(repo, "c.txt", "c\n", "main moves")
    before = _snapshot(repo)
    calls = _counting(monkeypatch)
    out = lsa.merge_stamp(repo, stamp, "main")
    assert out["state"] == lsa.BEHIND and "refused" not in out and "merged" not in out
    assert out["stamp_sha"] == stamp and out["conflicted_paths"] == []
    assert f"merge-tree --write-tree main {stamp}" in out["merge_route"]
    assert "commit-tree" in out["merge_route"] and "update-ref refs/heads/main" in out["merge_route"]
    assert out["remedy"] == out["merge_route"] and out["merge_route"] in out["advisory"]
    assert out["advisory"].startswith("stamp-behind") and stamp in out["advisory"]
    assert len(calls) == 1 and "merge-tree" in calls[0][0]
    assert _snapshot(repo) == before
    assert lsa.check(repo, stamp).state == lsa.BEHIND


def test_conflicting_trial_is_behind_and_leaves_everything_untouched(repo, monkeypatch):
    stamp = _stamp_on_side(repo, "a.txt", "1\nSIDE\n3\n")
    _commit(repo, "a.txt", "1\nMAIN\n3\n", "main edits same line")
    (repo / "b.txt").write_text("dirty\n", encoding="utf-8")
    before = _snapshot(repo)
    calls = _counting(monkeypatch)
    out = lsa.merge_stamp(repo, stamp, "main")
    assert out["state"] == lsa.BEHIND and "refused" not in out
    assert out["stamp_sha"] == stamp and out["conflicted_paths"] == ["a.txt"]
    assert f"merge-tree --write-tree main {stamp}" in out["advisory"] and "a.txt" in out["advisory"]
    assert len(calls) == 1
    assert _snapshot(repo) == before


def test_conflict_outside_the_run_writes_says_so(repo):
    stamp = _stamp_on_side(repo, "a.txt", "1\nSIDE\n3\n")
    _commit(repo, "a.txt", "1\nMAIN\n3\n", "main edits same line")
    out = lsa.merge_stamp(repo, stamp, "main", ["src/x.py", "docs"])
    assert out["state"] == lsa.BEHIND
    assert out["conflicted_paths"] == ["a.txt"]
    assert "does not write" in out["advisory"]


@pytest.mark.parametrize("writes", [["a.txt"], ["src/x.py", "a.txt"], ["a.txt/"]])
def test_conflict_on_a_written_path_is_still_behind_and_says_so(repo, writes):
    stamp = _stamp_on_side(repo, "a.txt", "1\nSIDE\n3\n")
    _commit(repo, "a.txt", "1\nMAIN\n3\n", "main edits same line")
    before = _snapshot(repo)
    out = lsa.merge_stamp(repo, stamp, "main", writes)
    assert out["state"] == lsa.BEHIND and "refused" not in out
    assert out["conflicted_paths"] == ["a.txt"]
    assert "including paths this run writes" in out["advisory"]
    assert _snapshot(repo) == before


def test_dirt_and_staged_changes_no_longer_matter(repo):
    stamp = _stamp_on_side(repo, "b.txt", "x\nY\nz\n")
    _commit(repo, "c.txt", "c\n", "main moves")
    (repo / "b.txt").write_text("x\ny\nmine\n", encoding="utf-8", newline="\n")
    (repo / "a.txt").write_text("1\n2\nstaged\n", encoding="utf-8", newline="\n")
    _g(repo, "add", "a.txt")
    before = _snapshot(repo)
    out = lsa.merge_stamp(repo, stamp, "main")
    assert out["state"] == lsa.BEHIND and out["conflicted_paths"] == []
    assert _snapshot(repo) == before


def test_merge_tree_error_rc_is_unknown_not_a_refusal(repo, monkeypatch):
    calls = []

    def fake(args, **kw):
        calls.append(args)
        return GitResult(2, False, "", "fatal: unsupported")

    monkeypatch.setattr(lsa, "run_git", fake)
    out = lsa.merge_stamp(repo, "a" * 40, "main")
    assert out["state"] == lsa.UNKNOWN and "refused" not in out
    assert len(calls) == 1


def test_the_module_never_runs_a_porcelain_merge():
    src = Path(lsa.__file__).read_text(encoding="utf-8")
    assert '"merge", "--no-edit"' not in src and "stamp-merge-conflict" not in src
