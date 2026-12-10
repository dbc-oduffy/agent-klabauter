"""Shared git runner for dispatch_emit tests that build a scratch repo."""

from __future__ import annotations

import subprocess
from pathlib import Path

from coordinator_core.win_portability import no_console_creationflags


def _git(args, cwd: Path) -> str:
    """Run ``git <args>`` in ``cwd``; raise on non-zero exit and return stdout."""
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout


def seed_repo(root: Path) -> Path:
    """Create ``root`` as a git repo with one seed commit and a throwaway identity."""
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / "README.md").write_text("seed\n", encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    return root


_BASETEMP: list[Path] = []


def register_basetemp(path: Path) -> None:
    """Record the session's pytest basetemp; `write_checkout_head` refuses any target outside it. Unset, it accepts a `pytest-of-*` ancestor."""
    _BASETEMP[:] = [Path(path).resolve()]


def _under_pytest_temp(path: Path) -> bool:
    if _BASETEMP:
        return path.is_relative_to(_BASETEMP[0])
    return any(part.startswith("pytest-of-") for part in path.parts)


def write_checkout_head(root: Path) -> Path:
    """Make `root` look like a git checkout (`.git/HEAD`); refuses a root outside the pytest temp tree.

    Trap: an empty or relative root resolves against the cwd, which is the real repo."""
    target = Path(root)
    if not target.is_absolute():
        raise AssertionError(f"checkout fixture root must be absolute: {str(root)!r}")
    resolved = target.resolve()
    if not _under_pytest_temp(resolved):
        raise AssertionError(f"checkout fixture root is outside the pytest temp tree: {resolved}")
    (resolved / ".git").mkdir(parents=True, exist_ok=True)
    (resolved / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
    return target
