"""`coordinator-safe-commit --dry-run --gate-check -- <paths>` runs `ceremony.commit_v2`'s pre-commit
gates on the exact pathspec and mutates nothing: HEAD, the index bytes and the worktree stay as they were.

The op call is routed in-process to `commit_v2._handler` so the gates under test are this checkout's.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import pathlib
import subprocess

import pytest
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_BIN_DIR = pathlib.Path(__file__).resolve().parent.parent


def _load_cli_module():
    loader = importlib.machinery.SourceFileLoader(
        "coordinator_safe_commit_gate_check", str(_BIN_DIR / "coordinator-safe-commit.py")
    )
    spec = importlib.util.spec_from_loader("coordinator_safe_commit_gate_check", loader)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    loader.exec_module(mod)
    return mod


def _git(args, cwd) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def _write(repo: pathlib.Path, rel: str, text: str) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    r = tmp_path / "repo"
    r.mkdir()
    _git(["init", "-q"], r)
    _git(["config", "user.email", "t@t.example"], r)
    _git(["config", "user.name", "t"], r)
    _write(r, "pkg/__init__.py", "")
    _write(r, "pkg/b.py", "def keep():\n    return 1\n\n\ndef used():\n    return 2\n\n\ndef spare():\n    return 3\n")
    _write(r, "pkg/importer.py", "from pkg.b import used\n\nvalue = used()\n")
    _write(r, "docs/a.md", "a\n")
    _write(r, "docs/c.md", "c\n")
    _git(["add", "-A"], r)
    _git(["commit", "-q", "-m", "seed"], r)
    monkeypatch.chdir(r)
    return r


@pytest.fixture
def run_cli(repo, monkeypatch, capsys):
    """Drive `main` with `ceremony.commit_v2` served in-process; returns (exit code, stderr)."""
    mod = _load_cli_module()
    mod._bootstrap_engine()
    import cc_invoke
    from coordinator_core.ops.ceremony import commit_v2

    def _in_process(op, params, worktree_root, *a, **k):
        assert op == "ceremony.commit_v2"
        return commit_v2._handler(params, repo_root=pathlib.Path(worktree_root) / ".git")

    monkeypatch.setattr(cc_invoke, "cc_invoke", _in_process)

    def _run(paths, dry_run=True):
        capsys.readouterr()
        code = 0
        flags = ["--dry-run", "--gate-check"] if dry_run else ["--gate-check"]
        try:
            mod.main([*flags, "subject", "--", *paths])
        except SystemExit as exc:
            code = int(exc.code or 0)
        return code, capsys.readouterr().err

    return _run


def _snapshot(repo: pathlib.Path) -> tuple:
    worktree = {
        str(p.relative_to(repo)): p.read_bytes()
        for p in sorted(repo.rglob("*")) if p.is_file() and ".git" not in p.relative_to(repo).parts
    }
    return (
        _git(["rev-parse", "HEAD"], repo),
        (repo / ".git" / "index").read_bytes(),
        worktree,
    )


def test_a_removal_that_dangles_an_importer_is_refused_and_nothing_mutates(repo, run_cli):
    _write(repo, "pkg/b.py", "def keep():\n    return 1\n\n\ndef spare():\n    return 3\n")
    _write(repo, "docs/a.md", "a2\n")
    _write(repo, "docs/c.md", "c2\n")
    before = _snapshot(repo)

    code, err = run_cli(["pkg/b.py", "docs/a.md", "docs/c.md"])

    assert code == 1, err
    assert "GATES REFUSED" in err and "import_closure_gate" in err and "used" in err
    assert "import_closure_gate: REFUSED process_ms=" in err
    assert "spawns=" in err and "total: process_ms=" in err
    assert _snapshot(repo) == before


def test_an_unreadable_head_passes_with_an_advisory_and_exits_zero(repo, run_cli, monkeypatch):
    from coordinator_core.ops.ceremony import commit_gates

    def unreadable(*_a, **_k):
        raise commit_gates._HeadReadError("forced")

    monkeypatch.setattr(commit_gates, "_head_py_matching", unreadable)
    _write(repo, "pkg/b.py", "def keep():\n    return 1\n\n\ndef spare():\n    return 3\n")
    _write(repo, "docs/a.md", "a2\n")
    _write(repo, "docs/c.md", "c2\n")
    before = _snapshot(repo)

    code, err = run_cli(["pkg/b.py", "docs/a.md", "docs/c.md"])

    assert code == 0, err
    assert "import_closure_gate: advisory: HEAD could not be read (forced)" in err
    assert "GATES PASSED" in err and "GATES REFUSED" not in err
    assert _snapshot(repo) == before


def test_a_valid_removal_prints_gates_passed_and_nothing_mutates(repo, run_cli):
    _write(repo, "pkg/b.py", "def keep():\n    return 1\n\n\ndef used():\n    return 2\n")
    _write(repo, "docs/a.md", "a2\n")
    _write(repo, "docs/c.md", "c2\n")
    before = _snapshot(repo)

    code, err = run_cli(["pkg/b.py", "docs/a.md", "docs/c.md"])

    assert code == 0, err
    assert "GATES PASSED" in err
    assert "import_closure_gate: passed process_ms=" in err
    assert "GATES REFUSED" not in err
    assert _snapshot(repo) == before


def test_gate_check_then_mutation_inspect_the_same_three_paths_with_one_verdict(repo, monkeypatch):
    """Packed v7-shaped repo: a removed def plus a removed imported name; the read-only check and the
    one valid mutation see the same pathspec and agree on the verdict, and only the mutation moves HEAD."""
    from coordinator_core.ops.ceremony import commit_v2

    _write(repo, "pkg/util.py", "def table_file_name():\n    return 'x'\n")
    _write(repo, "pkg/targets.py", "from pkg.util import table_file_name\n\n\ndef build():\n    return 1\n")
    _write(repo, "tests/test_t.py", "def test_a():\n    pass\n\n\ndef test_gone():\n    pass\n")
    _git(["add", "-A"], repo)
    _git(["commit", "-q", "-m", "v7 seed"], repo)
    _git(["gc", "-q", "--aggressive"], repo)
    _write(repo, "pkg/targets.py", "def build():\n    return 1\n")
    _write(repo, "tests/test_t.py", "def test_a():\n    pass\n")
    _write(repo, "docs/a.md", "a2\n")
    paths = ["pkg/targets.py", "tests/test_t.py", "docs/a.md"]
    params = {"paths": paths, "deleted_paths": [], "message": "v7", "drop_ignored": True}
    git_dir = repo / ".git"
    before = _snapshot(repo)

    checked = commit_v2._handler({**params, "gate_check": True}, repo_root=git_dir)

    assert checked["passed"] is True and checked["committed"] is False
    assert [g["gate"] for g in checked["gates"]] and all("spawns" in g for g in checked["gates"])
    assert _snapshot(repo) == before

    landed = commit_v2._handler(dict(params), repo_root=git_dir)

    assert landed["committed"] is True
    changed = _git(["diff", "--name-only", "HEAD~1", "HEAD"], repo).split()
    assert sorted(changed) == sorted(paths)


def test_gate_check_without_dry_run_never_commits(repo, run_cli):
    _write(repo, "pkg/b.py", "def keep():\n    return 1\n\n\ndef spare():\n    return 3\n")
    _write(repo, "docs/a.md", "a2\n")
    before = _snapshot(repo)

    code, err = run_cli(["pkg/b.py", "docs/a.md"], dry_run=False)

    assert code == 1, err
    assert "GATES REFUSED" in err and "import_closure_gate" in err
    assert _snapshot(repo) == before
