"""`--prefer-staged` / `--prefer-deliberate-stage` parse, reach ceremony.commit_v2,
and commit the staged blob while a peer's unstaged hunk stays in the worktree."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
import types
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

_BIN_DIR = Path(__file__).resolve().parent.parent
_SCRIPT = _BIN_DIR / "coordinator-safe-commit.py"

spec = importlib.util.spec_from_file_location("safe_commit_prefer_staged_under_test", _SCRIPT)
assert spec is not None and spec.loader is not None
safe_commit = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = safe_commit
spec.loader.exec_module(safe_commit)

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_BASE = "".join(f"line {i}\n" for i in range(1, 21))
_MINE = _BASE.replace("line 2\n", "line 2 MINE\n")
_BOTH = _MINE.replace("line 19\n", "line 19 PEER\n")


def _git(root: Path, *args: str, stdin: str | None = None) -> str:
    return git_setup.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        input=stdin,
        creationflags=_NO_WINDOW,
    ).stdout


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "r"
    root.mkdir()
    _git(tmp_path, "init", "-q", str(root))
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    (root / "f.txt").write_text(_BASE, encoding="utf-8")
    _git(root, "add", "f.txt")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _stage_my_hunk_only(root: Path) -> None:
    """Worktree carries both hunks; the shared index carries only mine."""
    (root / "f.txt").write_text(_BOTH, encoding="utf-8")
    blob = _git(root, "hash-object", "-w", "--stdin", stdin=_MINE).strip()
    _git(root, "update-index", "--cacheinfo", f"100644,{blob},f.txt")


@pytest.mark.spawns_process
def test_the_staged_hunk_commits_and_the_peer_hunk_stays_in_the_worktree(tmp_path):
    root = _repo(tmp_path)
    _stage_my_hunk_only(root)

    proc = subprocess.run(
        [sys.executable, str(_SCRIPT), "land my hunk", "--prefer-staged", "f.txt", "--", "f.txt"],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=180,
        creationflags=_NO_WINDOW,
    )

    assert proc.returncode == 0, proc.stderr
    shown = _git(root, "show", "HEAD", "--", "f.txt")
    assert "+line 2 MINE" in shown
    assert "PEER" not in shown
    assert (root / "f.txt").read_text(encoding="utf-8") == _BOTH
    assert "+line 19 PEER" in _git(root, "diff", "--", "f.txt")


def _stub_dispatch(monkeypatch, root: Path):
    calls: list[tuple[str, dict]] = []

    def _fake_cc_invoke(op, params, worktree_root):
        calls.append((op, params))
        return {"committed": True, "sha": "deadbeef", "warnings": []}

    fake = types.ModuleType("cc_invoke")
    fake.cc_invoke = _fake_cc_invoke
    fake.require_engine_on_path = lambda *_a, **_k: None
    monkeypatch.setitem(sys.modules, "cc_invoke", fake)
    monkeypatch.setattr(safe_commit, "_bootstrap_engine", lambda: None)
    safe_commit.require_engine_on_path = lambda *_a, **_k: None
    monkeypatch.setattr(safe_commit, "_refuse_contested_pathspec", lambda *a, **k: None)
    monkeypatch.setattr(safe_commit, "_warn_undeclared_untracked_siblings", lambda *a, **k: None)
    monkeypatch.setattr(safe_commit, "_resolve_pre_sha_for_reconcile", lambda r: None)
    monkeypatch.setattr(safe_commit, "_merge_in_progress", lambda r: False)
    monkeypatch.setattr(
        safe_commit,
        "_classify_paths_for_commit_v2",
        lambda r, paths: (*safe_commit._split_paths_for_commit_v2(r, paths), []),
    )
    monkeypatch.setattr(safe_commit, "_print_committed_state", lambda *a, **k: None)
    monkeypatch.chdir(root)
    return calls


def _run(argv):
    safe_commit.do_pathspec(safe_commit.parse_args(argv))


def test_prefer_staged_reaches_the_op_params(monkeypatch, tmp_path):
    root = _repo(tmp_path)
    calls = _stub_dispatch(monkeypatch, root)
    _run(["s subject", "--prefer-staged", "f.txt", "--", "f.txt"])
    op, params = calls[0]
    assert op == "ceremony.commit_v2"
    assert params["prefer_staged"] == ["f.txt"]
    assert "prefer_deliberate_stage" not in params


def test_prefer_deliberate_stage_reaches_the_op_params(monkeypatch, tmp_path):
    root = _repo(tmp_path)
    calls = _stub_dispatch(monkeypatch, root)
    _run(["s subject", "--prefer-deliberate-stage", "--", "f.txt"])
    params = calls[0][1]
    assert params["prefer_deliberate_stage"] is True
    assert "prefer_staged" not in params


def test_an_ordinary_commit_gains_no_new_keys(monkeypatch, tmp_path):
    root = _repo(tmp_path)
    calls = _stub_dispatch(monkeypatch, root)
    _run(["s subject", "--", "f.txt"])
    params = calls[0][1]
    assert "prefer_staged" not in params
    assert "prefer_deliberate_stage" not in params


def test_the_flag_is_repeatable_and_survives_the_pathspec_form():
    args = safe_commit.parse_args(
        ["--prefer-staged", "a.py", "--prefer-staged", "./b.py", "subject", "--", "a.py", "b.py"]
    )
    assert args.prefer_staged == ["a.py", "./b.py"]
    assert args.subject == "subject"


def test_a_prefer_staged_path_outside_the_pathspec_is_refused():
    with pytest.raises(safe_commit.UsageError, match="not among the pathspec"):
        safe_commit.parse_args(["--prefer-staged", "other.py", "subject", "--", "a.py"])


def test_the_flags_need_the_pathspec_form():
    with pytest.raises(safe_commit.UsageError, match="`-- <paths>` form only"):
        safe_commit.parse_args(["--prefer-staged", "a.py", "subject"])
    with pytest.raises(safe_commit.UsageError, match="`-- <paths>` form only"):
        safe_commit.parse_args(["--prefer-deliberate-stage", "subject"])


def test_a_missing_or_flag_shaped_value_is_refused():
    with pytest.raises(safe_commit.UsageError, match="requires a path"):
        safe_commit.parse_args(["--prefer-staged"])
    with pytest.raises(safe_commit.UsageError, match="requires a path"):
        safe_commit.parse_args(["--prefer-staged", "--", "a.py", "subject"])
