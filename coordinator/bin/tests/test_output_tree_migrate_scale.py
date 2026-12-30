"""output-tree-migrate at scale: the command at default arguments uses a fixed number of git processes."""
import os
import subprocess
import sys
from pathlib import Path
from coordinator_core.testing import git_setup

_SCRIPT = Path(__file__).resolve().parents[1] / "output-tree-migrate.py"
_NC = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_TREE = "docs/plans"
_INDEX = f"{_TREE}/REDIRECTS.md"


def _git(repo: Path, *args: str, date: str | None = None) -> str:
    env = dict(os.environ, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date) if date else None
    return git_setup.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          check=True, creationflags=_NC, env=env).stdout


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_a_whole_tree_moves_with_at_most_six_git_processes(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for key, value in (("user.email", "t@example.com"), ("user.name", "t"), ("commit.gpgsign", "false"),
                       ("core.autocrlf", "false")):
        _git(repo, "config", key, value)

    renames: list[tuple[str, str]] = []
    for i in range(1200):
        month = f"2026-{i % 5 + 1:02d}"
        name = f"{month}-{i % 27 + 1:02d}-plan-{i:04d}.md"
        renames.append((f"{_TREE}/{name}", f"{_TREE}/{month}/{name}"))
    renames.append((f"{_TREE}/undated.md", f"{_TREE}/2026-06/undated.md"))
    for name in ("one.md", "deep/two.md"):
        renames.append((f"{_TREE}/run-a/{name}", f"{_TREE}/2026-06/run-a/{name}"))
    for old, _new in renames:
        _write(repo, old, f"{old}\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "c", date="2026-06-15T12:00:00Z")
    head = _git(repo, "rev-parse", "HEAD")

    trace = tmp_path / "trace"
    trace.mkdir()
    res = subprocess.run(
        [sys.executable, str(_SCRIPT), _TREE, "--repo-root", str(repo)],
        capture_output=True, text=True, check=False, creationflags=_NC,
        env=dict(os.environ, GIT_TRACE2_EVENT=str(trace)),
    )
    assert res.returncode == 0, res.stdout + res.stderr
    processes = len(list(trace.iterdir()))
    assert 0 < processes <= 6

    status = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    expected_status = {f"R  {new}\0{old}" for old, new in renames} | {f"A  {_INDEX}"}
    tokens = status.split("\0")[:-1]
    entries = []
    while tokens:
        entry = tokens.pop(0)
        entries.append(f"{entry}\0{tokens.pop(0)}" if entry.startswith("R") else entry)
    assert sorted(entries) == sorted(expected_status)

    diff = _git(repo, "diff", "--cached", "-M", "--name-status", "-z").split("\0")[:-1]
    seen = []
    while diff:
        code = diff.pop(0)
        seen.append((code, diff.pop(0), diff.pop(0) if code.startswith("R") else ""))
    assert sorted(seen) == sorted([("R100", old, new) for old, new in renames] + [("A", _INDEX, "")])
    assert _git(repo, "rev-parse", "HEAD") == head
