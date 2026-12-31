"""End to end: output-tree-layout-check and output-tree-migrate as subprocesses on one git repo."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_BIN.parent / "lib"))
import output_tree_layout as otl  # noqa: E402
from coordinator_core.testing import git_setup

_NC = getattr(subprocess, "CREATE_NO_WINDOW", 0)

DATED = "docs/plans/2026-11-01-alpha.md"
RUN = "state/run-evidence/warp-2026-10-02-x"
UNDATED = "docs/plans/notes.md"
DOT_DIR = "state/handoffs/.archive"
FOREIGN = "state/foo"
OLD_FILES = (DATED, f"{RUN}/outcome.json", UNDATED, f"{DOT_DIR}/old.md")


def _git(repo: Path, *args: str) -> None:
    env = dict(os.environ, GIT_AUTHOR_DATE="2026-03-15T12:00:00Z", GIT_COMMITTER_DATE="2026-03-15T12:00:00Z")
    git_setup.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env, creationflags=_NC)


def _commit(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "c")


def _write(repo: Path, rel: str, text: str = "x\n") -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _tool(script: str, repo: Path, *args: str) -> tuple[int, str]:
    res = subprocess.run(
        [sys.executable, str(_BIN / script), *args, "--repo-root", str(repo)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        cwd=str(repo), creationflags=_NC,
    )
    return res.returncode, res.stdout + res.stderr


def _check(repo: Path) -> tuple[int, str]:
    return _tool("output-tree-layout-check.py", repo)


def test_check_migrate_check(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for key, value in (("user.email", "t@example.com"), ("user.name", "t"), ("commit.gpgsign", "false")):
        _git(repo, "config", key, value)
    for rel in (*OLD_FILES, f"{FOREIGN}/a.txt"):
        _write(repo, rel)
    _commit(repo)

    rc, out = _check(repo)
    assert rc == 1, out
    for name in (DATED, RUN, UNDATED, DOT_DIR, FOREIGN):
        assert name in out
    assert "state/output-tree-layout.json" in out

    rc, out = _tool("output-tree-migrate.py", repo, "--all")
    assert rc == 0, out
    assert f"undeclared: {FOREIGN}" in out
    for name in (DATED, RUN, UNDATED, DOT_DIR):
        assert not (repo / name).exists(), out
    _commit(repo)
    rc, out = _check(repo)
    assert rc == 1, out
    findings = [line for line in out.splitlines() if not line.startswith("#")]
    assert len(findings) == 1 and findings[0].startswith(FOREIGN), out

    _write(repo, otl.REPO_LAYOUT_REL,
           '{"version": 1, "rows": [{"tree": "state/foo", "shard": "none", "reason": "fixed files"}]}\n')
    _commit(repo)
    rc, out = _tool("output-tree-migrate.py", repo, "--all")
    assert rc == 0, out
    rc, out = _check(repo)
    assert rc == 0, out

    for old in OLD_FILES:
        new = otl.resolve(old, repo)
        assert new != old and (repo / new).is_file(), (old, new)
