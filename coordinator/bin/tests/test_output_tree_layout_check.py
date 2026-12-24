"""output-tree-layout-check: exit codes and messages over real git repos."""
from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.testing import git_setup

_BIN = Path(__file__).resolve().parents[1]
_NC = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _load(stem: str):
    name = stem.replace("-", "_") + "_under_check"
    spec = importlib.util.spec_from_file_location(name, _BIN / f"{stem}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


check = _load("output-tree-layout-check")


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", "-C", str(root), *args], capture_output=True, check=True, creationflags=_NC)


def _write(root: Path, rel: str, text: str = "x\n") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(root: Path) -> None:
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", "commit", "-qm", "c")


@pytest.fixture
def repo(tmp_path):
    root = tmp_path.resolve() / "w"
    _write(root, "docs/plans/2026-01/2026-01-02-a.md")
    _write(root, "docs/plans/REDIRECTS.md")
    _git(root, "init", "-q")
    _commit(root)
    return root


def _run(root: Path, capsys):
    rc = check.main(["--repo-root", str(root)])
    return rc, capsys.readouterr()


def test_clean_repo_exits_zero(repo, capsys):
    rc, out = _run(repo, capsys)
    assert (rc, out.out) == (0, "")


def test_flat_entries_are_each_named(repo, capsys):
    _write(repo, "docs/plans/2025-12-31-legacy.md")
    _write(repo, "state/sizings/run-a/notes.md")
    rc, out = _run(repo, capsys)
    assert rc == 1
    assert out.out.splitlines() == ["docs/plans/2025-12-31-legacy.md", "state/sizings/run-a"]


def test_an_entry_a_live_run_names_is_listed_and_not_counted(repo, capsys):
    _write(repo, "docs/plans/2025-12-31-parked.md")
    _write(repo, "state/warp/warp-2026-01-02-r/halted.json", '{"plan": "docs/plans/2025-12-31-parked.md"}')
    rc, out = _run(repo, capsys)
    assert rc == 0
    assert out.out.splitlines() == ["held: docs/plans/2025-12-31-parked.md -- named by live run warp-2026-01-02-r"]
    _write(repo, "docs/plans/2025-12-31-parked.evidence.yaml")
    rc, out = _run(repo, capsys)
    assert rc == 0 and ("held: docs/plans/2025-12-31-parked.evidence.yaml -- kept with docs/plans/2025-12-31-parked.md, "
                        "named by live run warp-2026-01-02-r") in out.out
    _write(repo, "docs/plans/2025-12-31-stray.md")
    rc, out = _run(repo, capsys)
    assert rc == 1 and out.out.splitlines()[-1] == "docs/plans/2025-12-31-stray.md"
    assert "1 layout violation(s): 1 flat" in out.err


def test_undeclared_tree_names_the_repo_file(repo, capsys):
    _write(repo, "state/mystery/a.md")
    rc, out = _run(repo, capsys)
    assert rc == 1
    assert "state/mystery: undeclared tree" in out.out and "state/output-tree-layout.json" in out.out


@pytest.mark.parametrize(("body", "reason"), [
    ("{nope", "malformed"),
    (json.dumps({"version": 1, "rows": [{"tree": "state/mine", "shard": "none"}]}), "needs a reason"),
])
def test_bad_repo_file_exits_two_with_the_reason(repo, capsys, body, reason):
    _write(repo, "state/output-tree-layout.json", body)
    rc, out = _run(repo, capsys)
    assert rc == 2 and reason in out.err


def test_repo_row_for_a_shared_tree_is_noted_not_an_error(repo, capsys):
    rows = [{"tree": "state/sizings/", "shard": "none", "reason": "r"}]
    _write(repo, "state/output-tree-layout.json", json.dumps({"version": 1, "rows": rows}))
    rc, out = _run(repo, capsys)
    assert (rc, out.out) == (0, "") and "note: state/sizings: the shared row applies" in out.err


def test_non_git_root_exits_two(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve().parent))
    rc, out = _run(tmp_path, capsys)
    assert rc == 2 and "not a git worktree" in out.err


def test_default_root_is_the_git_toplevel(repo, capsys, monkeypatch):
    _write(repo, "docs/plans/notes.md")
    monkeypatch.chdir(repo / "docs")
    assert check.main([]) == 1
    assert "docs/plans/notes.md" in capsys.readouterr().out


def test_stdout_is_written_as_utf8(repo, monkeypatch):
    _write(repo, "docs/plans/ünï-→.md")
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="ascii"))
    assert check.main(["--repo-root", str(repo)]) == 1
    sys.stdout.flush()
    assert ".md" in raw.getvalue().decode("utf-8")


def test_owner_row_then_migrate_all_then_check_passes(repo, capsys):
    _write(repo, "docs/plans/2025-12-31-legacy.md")
    _write(repo, "state/mystery/2026-02-03-a.md")
    _commit(repo)
    assert _run(repo, capsys)[0] == 1
    _write(repo, "state/output-tree-layout.json",
           json.dumps({"version": 1, "rows": [{"tree": "state/mystery", "shard": "month"}]}))
    _commit(repo)
    # A second process reads the repo file; this one has already cached its absence.
    for script, args in (("output-tree-migrate.py", ["--all"]), ("output-tree-layout-check.py", [])):
        res = subprocess.run([sys.executable, str(_BIN / script), *args, "--repo-root", str(repo)],
                             capture_output=True, text=True, creationflags=_NC)
        assert res.returncode == 0, res.stdout + res.stderr
    assert (repo / "state/mystery/2026-02/2026-02-03-a.md").is_file()
