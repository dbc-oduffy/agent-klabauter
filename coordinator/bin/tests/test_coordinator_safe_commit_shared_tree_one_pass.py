"""Shared-tree pathspec: absent-everywhere paths skip, refusals report in one pass."""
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

spec = importlib.util.spec_from_file_location("safe_commit_one_pass_under_test", _SCRIPT)
assert spec is not None and spec.loader is not None
safe_commit = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = safe_commit
spec.loader.exec_module(safe_commit)


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "r"
    root.mkdir()
    _git(tmp_path, "init", "-q", str(root))
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    _git(root, "commit", "-q", "--allow-empty", "-m", "init")
    return root


def _stub_dispatch(monkeypatch, root: Path):
    """Run `do_pathspec` up to the `ceremony.commit_v2` hop and capture its params."""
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


@pytest.mark.spawns_process
def test_a_path_absent_everywhere_is_skipped_and_the_rest_commits_live(tmp_path):
    root = _repo(tmp_path)
    (root / "a.txt").write_text("a\n", encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, str(_SCRIPT), "add a", "--", "a.txt", "gone/archived.md"],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    assert proc.returncode == 0, proc.stderr
    assert "skipped gone/archived.md" in proc.stderr
    assert _git(root, "log", "--oneline", "-1").split(maxsplit=1)[1].strip() == "add a"
    assert _git(root, "ls-tree", "-r", "--name-only", "HEAD").split() == ["a.txt"]


def test_an_all_absent_pathspec_exits_zero_without_dispatching(monkeypatch, tmp_path, capsys):
    root = _repo(tmp_path)
    calls = _stub_dispatch(monkeypatch, root)

    safe_commit.do_pathspec(safe_commit.parse_args(["subject", "--", "gone/a.md", "gone/b.md"]))

    err = capsys.readouterr().err
    assert "skipped gone/a.md" in err and "skipped gone/b.md" in err
    assert "NOTHING TO COMMIT" in err
    assert calls == []


def test_the_commit_asks_for_ignored_paths_to_be_dropped(monkeypatch, tmp_path):
    root = _repo(tmp_path)
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    calls = _stub_dispatch(monkeypatch, root)

    safe_commit.do_pathspec(safe_commit.parse_args(["subject", "--", "a.txt"]))

    assert calls[0][0] == "ceremony.commit_v2"
    assert calls[0][1]["drop_ignored"] is True


def test_a_named_deletion_is_its_own_declared_revert(monkeypatch, tmp_path):
    root = _repo(tmp_path)
    (root / "gone.txt").write_text("g\n", encoding="utf-8")
    _git(root, "add", "--", "gone.txt")
    _git(root, "commit", "-q", "-m", "add gone")
    (root / "gone.txt").unlink()
    calls = _stub_dispatch(monkeypatch, root)

    safe_commit.do_pathspec(
        safe_commit.parse_args(["--declared-revert", "other.txt", "subject", "--", "gone.txt"])
    )

    params = calls[0][1]
    assert params["deleted_paths"] == ["gone.txt"]
    assert params["declared_reverts"] == ["other.txt", "gone.txt"]


def test_a_commit_naming_no_deletion_declares_no_revert(monkeypatch, tmp_path):
    root = _repo(tmp_path)
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    calls = _stub_dispatch(monkeypatch, root)

    safe_commit.do_pathspec(safe_commit.parse_args(["subject", "--", "a.txt"]))

    assert "declared_reverts" not in calls[0][1]


def test_a_directory_is_still_refused_beside_a_skipped_path(tmp_path, capsys):
    root = _repo(tmp_path)
    (root / "pkg").mkdir()
    (root / "pkg" / "f.py").write_text("x\n", encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        safe_commit._split_paths_for_commit_v2(str(root), ["pkg", "gone.md"])

    assert exc.value.code == 1
    assert "BLOCKED: pkg is a directory" in capsys.readouterr().err


def test_a_contested_path_and_a_directory_are_reported_in_one_refusal(monkeypatch, tmp_path, capsys):
    root = _repo(tmp_path)
    (root / "pkg").mkdir()
    (root / "pkg" / "f.py").write_text("x\n", encoding="utf-8")
    (root / "held.py").write_text("x\n", encoding="utf-8")

    cs_core = types.SimpleNamespace(resolve_session_id=lambda: "me")
    cs_scope = types.SimpleNamespace(
        contested_by_live_peers=lambda paths, sid, wt: {"held.py": ["peer-a"]}
    )
    monkeypatch.setattr(
        safe_commit, "_import_session", lambda: (cs_core, None, cs_scope, None)
    )
    monkeypatch.setattr(safe_commit, "_paths_with_no_uncommitted_content", lambda p, r: set())

    with pytest.raises(SystemExit) as exc:
        safe_commit._refuse_contested_pathspec(["held.py", "pkg"], str(root))

    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "held.py is held by" in err
    assert "BLOCKED: pkg is a directory" in err


def test_a_gitignored_only_remainder_and_a_directory_are_reported_in_one_pass(
    monkeypatch, tmp_path, capsys
):
    root = _repo(tmp_path)
    (root / ".gitignore").write_text("ign.txt\n", encoding="utf-8")
    (root / "ign.txt").write_text("i\n", encoding="utf-8")
    (root / "pkg").mkdir()
    (root / "pkg" / "f.py").write_text("x\n", encoding="utf-8")
    calls = _stub_dispatch(monkeypatch, root)

    with pytest.raises(SystemExit) as exc:
        safe_commit.do_pathspec(safe_commit.parse_args(["subject", "--", "ign.txt", "pkg"]))

    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "BLOCKED: pkg is a directory" in err
    assert "gitignored and untracked" in err
    assert calls == []


def test_an_ignored_path_beside_a_committable_one_is_not_refused(monkeypatch, tmp_path):
    root = _repo(tmp_path)
    (root / ".gitignore").write_text("ign.txt\n", encoding="utf-8")
    (root / "ign.txt").write_text("i\n", encoding="utf-8")
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    calls = _stub_dispatch(monkeypatch, root)

    safe_commit.do_pathspec(safe_commit.parse_args(["subject", "--", "ign.txt", "a.txt"]))

    assert len(calls) == 1


def test_the_preflight_reasons_ride_the_contested_refusal(monkeypatch, tmp_path, capsys):
    root = _repo(tmp_path)
    (root / "held.py").write_text("x\n", encoding="utf-8")
    cs_core = types.SimpleNamespace(resolve_session_id=lambda: "me")
    cs_scope = types.SimpleNamespace(
        contested_by_live_peers=lambda paths, sid, wt: {"held.py": ["peer-a"]}
    )
    monkeypatch.setattr(safe_commit, "_import_session", lambda: (cs_core, None, cs_scope, None))
    monkeypatch.setattr(safe_commit, "_paths_with_no_uncommitted_content", lambda p, r: set())

    with pytest.raises(SystemExit) as exc:
        safe_commit._refuse_contested_pathspec(
            ["held.py"], str(root), also_refused=["ERROR: staged rollback x"]
        )

    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "held.py is held by" in err
    assert "ERROR: staged rollback x" in err


def test_a_preflight_refusal_stops_the_dispatch(monkeypatch, tmp_path, capsys):
    root = _repo(tmp_path)
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    calls = _stub_dispatch(monkeypatch, root)
    monkeypatch.setattr(safe_commit, "_preflight_refusals", lambda *a, **k: ["ERROR: undeclared revert"])

    with pytest.raises(SystemExit) as exc:
        safe_commit.do_pathspec(safe_commit.parse_args(["subject", "--", "a.txt"]))

    assert exc.value.code == 1
    assert "ERROR: undeclared revert" in capsys.readouterr().err
    assert calls == []


def test_a_broken_preflight_probe_leaves_the_commit_op_as_the_gate(monkeypatch, tmp_path):
    root = _repo(tmp_path)
    (root / "a.txt").write_text("a\n", encoding="utf-8")

    def _boom(*_a, **_k):
        raise RuntimeError("probe broke")

    def _boom_run(*_a, **_k):
        raise OSError("git gone")

    monkeypatch.setattr(safe_commit, "_rollback_refusal_detail", _boom)
    monkeypatch.setattr(safe_commit.subprocess, "run", _boom_run)

    assert safe_commit._preflight_refusals(str(root), ["a.txt"], [], [], []) == []
