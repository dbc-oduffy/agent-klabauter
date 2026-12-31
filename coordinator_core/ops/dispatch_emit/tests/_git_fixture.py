"""Shared git runner for dispatch_emit tests that build a scratch repo."""

from __future__ import annotations

import subprocess
from pathlib import Path

from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.testing import git_setup


def _git(args, cwd: Path) -> str:
    """Run ``git <args>`` in ``cwd``; raise on non-zero exit and return stdout."""
    return git_setup.run(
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


def journaled_write(root: Path, run_id: str, rel: str, text: str) -> None:
    """Write ``rel`` as run ``run_id``'s worker does: the file plus the edit-journal lines its edit hook appends."""
    from difflib import SequenceMatcher

    from coordinator_core.ops.dispatch_emit import own_edit_journal
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    path, home = Path(root) / rel, record_dir(Path(root), run_id)
    before = path.read_text(encoding="utf-8") if path.is_file() else None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    if before is None:
        own_edit_journal.append(home, rel, "write", "", text)
        return
    old, new = before.splitlines(True), text.splitlines(True)
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, old, new, False).get_opcodes():
        if tag == "equal":
            continue
        if i1 == i2 and i1:
            i1, j1 = i1 - 1, j1 - 1
        elif i1 == i2 and old:
            i2, j2 = i2 + 1, j2 + 1
        own_edit_journal.append(home, rel, "edit", "".join(old[i1:i2]), "".join(new[j1:j2]))


def head_before_record_commits(root) -> str:
    """HEAD with the terminal's own trailing run-record commits (`warp run <id>: record of ...`, paths
    all run records or delivery notes) peeled off: the commit a landing left, or the unmoved HEAD of one that refused."""
    def git(*args: str) -> str:
        return git_setup.run(
            ["git", *args], cwd=str(root), check=True, capture_output=True, text=True, **no_console_creationflags()
        ).stdout

    rev = git("rev-parse", "HEAD").strip()
    while True:
        subject = git("log", "-1", "--format=%s", rev).strip()
        paths = git("show", "--name-only", "--format=", rev).split()
        if not (subject.startswith("warp run ") and ": record of " in subject
                and paths and all(p.startswith(("state/warp/", "state/run-evidence/", "docs/delivery/")) for p in paths)):
            return rev
        rev = git("rev-parse", f"{rev}^").strip()


def assert_no_product_landed(root, before: str) -> None:
    """A refused landing may commit the run's records, never a product path."""
    changed = subprocess.run(
        ["git", "diff", "--name-only", before.strip(), "HEAD"], cwd=str(root), capture_output=True, text=True,
        check=True, **no_console_creationflags(),
    ).stdout.split()
    assert all(c.startswith(("state/warp/", "state/run-evidence/", "docs/delivery/")) for c in changed), changed
