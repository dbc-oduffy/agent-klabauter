"""coordinator-publish runs the invoking checkout's publish.py and coordinator_core when launched
from another one; otherwise it runs its own publish.py read from the round's commit, never the working
tree. Drives the real wrapper file at default arguments against tmp_path trees."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]

_WRAPPER = Path(__file__).resolve().parents[1] / "coordinator-publish.py"

_STUB_DRIVER = textwrap.dedent(
    """
    import sys
    import coordinator_core
    print("DRIVER=" + __file__)
    print("CORE=" + coordinator_core.__file__)
    print("MARK=first")
    sys.exit(0)
    """
)


def _make_tree(root: Path, *, git: bool, wrapper: bool) -> Path:
    bin_dir = root / "coordinator" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "publish.py").write_text(_STUB_DRIVER, encoding="utf-8")
    (root / "coordinator_core").mkdir()
    (root / "coordinator_core" / "__init__.py").write_text("", encoding="utf-8")
    if wrapper:
        shutil.copy2(_WRAPPER, bin_dir / "coordinator-publish.py")
    if git:
        (root / ".git").mkdir()
    return root


def _fields(proc: subprocess.CompletedProcess) -> dict[str, str]:
    assert proc.returncode == 0, proc.stderr
    return dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)


def _same(a: str, b: Path) -> bool:
    return Path(a).resolve() == b.resolve()


def test_runs_clone_driver_and_core_when_launched_from_a_clone(tmp_path):
    worktree = _make_tree(tmp_path / "worktree", git=True, wrapper=True)
    clone = _make_tree(tmp_path / "clone", git=True, wrapper=False)
    sub = clone / "scratch"
    sub.mkdir()
    proc = subprocess.run(
        [sys.executable, str(worktree / "coordinator" / "bin" / "coordinator-publish.py")],
        cwd=str(sub), capture_output=True, text=True, timeout=60, **no_console_creationflags(),
    )
    out = _fields(proc)
    assert _same(out["DRIVER"], clone / "coordinator" / "bin" / "publish.py")
    assert _same(out["CORE"], clone / "coordinator_core" / "__init__.py")


def test_in_process_leg_with_worktree_paths_already_on_sys_path(tmp_path):
    """The Windows leg: exec_cli has put the worktree root and bin ahead of everything."""
    worktree = _make_tree(tmp_path / "worktree", git=True, wrapper=True)
    clone = _make_tree(tmp_path / "clone", git=True, wrapper=False)
    wbin = worktree / "coordinator" / "bin"
    harness = tmp_path / "harness.py"
    harness.write_text(
        textwrap.dedent(
            f"""
            import runpy, sys
            sys.path[:0] = [{str(wbin)!r}, {str(worktree)!r}]
            sys.argv = [{str(wbin / 'coordinator-publish.py')!r}]
            runpy.run_path(sys.argv[0], run_name="__main__")
            """
        ),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, str(harness)],
        cwd=str(clone), capture_output=True, text=True, timeout=60, **no_console_creationflags(),
    )
    out = _fields(proc)
    assert _same(out["DRIVER"], clone / "coordinator" / "bin" / "publish.py")
    assert _same(out["CORE"], clone / "coordinator_core" / "__init__.py")


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _real_repo(root: Path) -> Path:
    """A committed git repo carrying the real wrapper, loader and temp_layout beside a stub driver."""
    bin_dir = root / "coordinator" / "bin"
    (bin_dir / "lib").mkdir(parents=True)
    (root / "coordinator_core").mkdir()
    (root / "coordinator_core" / "__init__.py").write_text("", encoding="utf-8")
    shutil.copy2(_WRAPPER.parents[2] / "coordinator_core" / "temp_layout.py", root / "coordinator_core" / "temp_layout.py")
    shutil.copy2(_WRAPPER, bin_dir / "coordinator-publish.py")
    shutil.copy2(_WRAPPER.parent / "lib" / "pinned_source.py", bin_dir / "lib" / "pinned_source.py")
    shutil.copy2(_WRAPPER.parent / "lib" / "python_interp.py", bin_dir / "lib" / "python_interp.py")
    (bin_dir / "publish.py").write_text(_STUB_DRIVER, encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    return root


def _run(repo: Path, cwd: Path, tmp_path: Path, *argv: str) -> subprocess.CompletedProcess:
    cache = tmp_path / "tmp"
    cache.mkdir(exist_ok=True)
    env = {**os.environ, "TMP": str(cache), "TEMP": str(cache), "TMPDIR": str(cache)}
    return subprocess.run(
        [sys.executable, str(repo / "coordinator" / "bin" / "coordinator-publish.py"), *argv],
        cwd=str(cwd), env=env, capture_output=True, text=True, timeout=120, **no_console_creationflags(),
    )


def _pinned_sha(proc: subprocess.CompletedProcess) -> str:
    assert proc.returncode == 0, proc.stderr
    found = re.search(r"running from checkout pinned at ([0-9a-f]{40})", proc.stderr)
    assert found, proc.stderr
    return found.group(1)


@pytest.mark.parametrize("where", ["own-tree", "no-checkout", "checkout-without-driver"])
def test_a_dirty_tree_runs_heads_driver_from_the_checkout_and_writes_no_copy(tmp_path, where):
    repo = _real_repo(tmp_path / "repo")
    cwd = repo
    if where != "own-tree":
        cwd = tmp_path / "elsewhere"
        cwd.mkdir()
        if where == "checkout-without-driver":
            (cwd / ".git").mkdir()
    live_driver = repo / "coordinator" / "bin" / "publish.py"
    live_driver.write_text("print('DIRTY-DRIVER-RAN')\nraise SystemExit(9)\n", encoding="utf-8")
    proc = _run(repo, cwd, tmp_path)
    assert _pinned_sha(proc) == _git(repo, "rev-parse", "HEAD")
    out = _fields(proc)
    assert out["MARK"] == "first" and "DIRTY-DRIVER-RAN" not in proc.stdout
    assert _same(out["DRIVER"], live_driver)
    assert _same(out["CORE"], repo / "coordinator_core" / "__init__.py")
    assert not list((tmp_path / "tmp").rglob("agent-klabauter-commit-clone"))
    assert live_driver.read_text(encoding="utf-8").startswith("print('DIRTY-DRIVER-RAN')")


def test_explicit_commit_runs_that_commits_driver_not_heads(tmp_path):
    repo = _real_repo(tmp_path / "repo")
    first = _git(repo, "rev-parse", "HEAD")
    driver = repo / "coordinator" / "bin" / "publish.py"
    driver.write_text(_STUB_DRIVER.replace("MARK=first", "MARK=later"), encoding="utf-8")
    _git(repo, "commit", "-qam", "later")
    proc = _run(repo, tmp_path, tmp_path, "--commit", first)
    assert _pinned_sha(proc) == first
    assert _fields(proc)["MARK"] == "first"


def test_a_loader_failure_refuses_and_never_runs_the_working_tree(tmp_path):
    repo = _real_repo(tmp_path / "repo")
    (repo / "coordinator" / "bin" / "lib" / "pinned_source.py").write_text(
        "def code_commit(root, sha):\n    raise RuntimeError('injected loader failure')\n", encoding="utf-8"
    )
    _git(repo, "commit", "-qam", "broken loader")
    proc = _run(repo, repo, tmp_path)
    assert proc.returncode == 1
    assert "refused" in proc.stderr and "nothing ran from the working tree" in proc.stderr
    assert "injected loader failure" in proc.stderr
    assert "DRIVER=" not in proc.stdout


def test_unresolvable_commit_refuses_and_never_runs_the_working_tree(tmp_path):
    repo = _real_repo(tmp_path / "repo")
    proc = _run(repo, repo, tmp_path, "--commit", "no-such-ref")
    assert proc.returncode == 1
    assert "refused" in proc.stderr
    assert "DRIVER=" not in proc.stdout


def _source_repo(root: Path, text: str) -> Path:
    """A one-commit git repo at `root`."""
    root.mkdir()
    (root / "f.txt").write_text(text + "\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", text)
    return root


def _gate_rows(repo: Path, rows: list[tuple[str, Path]]) -> None:
    """Commit a gate stub in `repo` answering `list-targets --source-dirs` with one `row|source_dir`
    line per row (the gate runs from the commit, so it must be in one)."""
    lines = [f"{name}|{src}" for name, src in rows]
    (repo / "coordinator" / "bin" / "percolate-gate.py").write_text(
        f"print({chr(10).join(lines)!r})\n" if lines else "raise SystemExit(1)\n", encoding="utf-8"
    )
    _git(repo, "add", "coordinator/bin/percolate-gate.py")
    _git(repo, "commit", "-qm", "gate rows")


def _target_source(tmp_path: Path, repo: Path) -> tuple[Path, str]:
    """A second repo holding one commit `repo` lacks, and a gate stub in `repo` naming it as the sole row's source."""
    source = _source_repo(tmp_path / "target-source", "target")
    _gate_rows(repo, [("agent-coordinator", source)])
    return source, _git(source, "rev-parse", "HEAD")


def test_a_commit_held_only_by_the_target_source_repo_runs_checkout_head(tmp_path):
    repo = _real_repo(tmp_path / "repo")
    _source, target_sha = _target_source(tmp_path, repo)
    head = _git(repo, "rev-parse", "HEAD")
    proc = _run(repo, tmp_path, tmp_path, "agent-coordinator", "--percolate-root", "x", "--commit", target_sha)
    assert _pinned_sha(proc) == head != target_sha


def test_a_commit_absent_from_checkout_and_target_source_repo_refuses_naming_that_repo(tmp_path):
    repo = _real_repo(tmp_path / "repo")
    source, _target_sha = _target_source(tmp_path, repo)
    proc = _run(repo, tmp_path, tmp_path, "agent-coordinator", "--percolate-root", "x", "--commit", "d" * 40)
    assert proc.returncode == 1
    assert "does not resolve to a commit" in proc.stderr and str(source) in proc.stderr
    assert "DRIVER=" not in proc.stdout


def test_a_target_commit_with_no_nameable_rows_still_refuses(tmp_path):
    repo = _real_repo(tmp_path / "repo")
    _source, target_sha = _target_source(tmp_path, repo)
    _gate_rows(repo, [])
    proc = _run(repo, tmp_path, tmp_path, "--commit", target_sha)
    assert proc.returncode == 1
    assert "does not resolve to a commit" in proc.stderr


def _two_repo_rows(tmp_path: Path, repo: Path) -> tuple[Path, Path, str]:
    repo_a = _source_repo(tmp_path / "repo-a", "a")
    repo_b = _source_repo(tmp_path / "repo-b", "b")
    _gate_rows(repo, [("a", repo_a), ("b", repo_b)])
    return repo_a, repo_b, _git(repo_b, "rev-parse", "HEAD")


@pytest.mark.parametrize("mirror_flags", [(), ("--dest-root-override", "X", "--dest-root-live", "Y")])
def test_a_commit_held_by_one_of_two_row_repos_runs_checkout_head(tmp_path, mirror_flags):
    repo = _real_repo(tmp_path / "repo")
    _a, _b, b_sha = _two_repo_rows(tmp_path, repo)
    head = _git(repo, "rev-parse", "HEAD")
    proc = _run(repo, tmp_path, tmp_path, "a,b", "--percolate-root", "x", "--commit", b_sha, *mirror_flags)
    assert _pinned_sha(proc) == head != b_sha
    assert "does not resolve" not in proc.stderr


@pytest.mark.parametrize("mirror_flags", [(), ("--dest-root-override", "X", "--dest-root-live", "Y")])
def test_a_commit_held_by_no_row_repo_refuses_naming_every_row_and_repo(tmp_path, mirror_flags):
    repo = _real_repo(tmp_path / "repo")
    repo_a, repo_b, _b_sha = _two_repo_rows(tmp_path, repo)
    proc = _run(repo, tmp_path, tmp_path, "a,b", "--percolate-root", "x", "--commit", "d" * 40, *mirror_flags)
    assert proc.returncode == 1
    assert f"row 'a' -> {repo_a}" in proc.stderr and f"row 'b' -> {repo_b}" in proc.stderr
    assert "DRIVER=" not in proc.stdout


def test_a_commit_held_by_a_row_repo_runs_checkout_head_with_no_target_named(tmp_path):
    repo = _real_repo(tmp_path / "repo")
    _a, _b, b_sha = _two_repo_rows(tmp_path, repo)
    head = _git(repo, "rev-parse", "HEAD")
    proc = _run(repo, tmp_path, tmp_path, "--percolate-root", "x", "--commit", b_sha)
    assert _pinned_sha(proc) == head != b_sha


def _recording_gate(repo: Path, log: Path, source: Path) -> None:
    """Commit a gate stub in `repo` that logs its argv (the gate runs from the commit)."""
    (repo / "coordinator" / "bin" / "percolate-gate.py").write_text(
        "import sys\n"
        f"open({str(log)!r}, 'a').write(' '.join(sys.argv[1:]) + chr(10))\n"
        f"print('agent-coordinator|' + {str(source)!r})\n",
        encoding="utf-8",
    )
    _git(repo, "add", "coordinator/bin/percolate-gate.py")
    _git(repo, "commit", "-qm", "recording gate")


def test_the_door_asks_the_gate_for_rows_at_the_named_commit(tmp_path):
    repo = _real_repo(tmp_path / "repo")
    source, target_sha = _target_source(tmp_path, repo)
    log = tmp_path / "gate-argv.txt"
    _recording_gate(repo, log, source)
    proc = _run(repo, tmp_path, tmp_path, "agent-coordinator", "--percolate-root", "x", "--commit", target_sha)
    assert _pinned_sha(proc) == _git(repo, "rev-parse", "HEAD")
    assert f"--source-ref {target_sha}" in log.read_text(encoding="utf-8")


def test_the_door_asks_the_gate_for_rows_at_the_named_source_ref(tmp_path):
    repo = _real_repo(tmp_path / "repo")
    source, target_sha = _target_source(tmp_path, repo)
    log = tmp_path / "gate-argv.txt"
    _recording_gate(repo, log, source)
    _run(repo, tmp_path, tmp_path, "agent-coordinator", "--percolate-root", "x", "--source-ref", target_sha)
    assert f"--source-ref {target_sha}" in log.read_text(encoding="utf-8")


def test_the_door_passes_no_ref_to_the_gate_when_none_was_named(tmp_path):
    import argparse
    import importlib.util

    repo = _real_repo(tmp_path / "repo")
    source, _target_sha = _target_source(tmp_path, repo)
    log = tmp_path / "gate-argv.txt"
    _recording_gate(repo, log, source)
    spec = importlib.util.spec_from_file_location("_cwp_under_test", _WRAPPER)
    door = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(door)

    rows = door._target_source_dirs(
        repo / "coordinator" / "bin",
        argparse.Namespace(percolate_root="x", target="agent-coordinator", commit="", source_ref=""),
    )

    assert rows == [("agent-coordinator", source)]
    assert "--source-ref" not in log.read_text(encoding="utf-8")
