"""Per-checkout automatic-recovery hold marker and the git-checkout predicate for autonomous recovery."""
from pathlib import Path

from coordinator_core.git.git_dir import resolve_git_dir

HOLD_MARKER_PARTS = (".coordinator-local", "automatic-recovery.hold")


def automatic_recovery_held(repo_root) -> bool:
    """True when ``<repo_root>/.coordinator-local/automatic-recovery.hold`` exists or cannot be read; an empty or relative root is False (it would resolve against the cwd); never creates anything."""
    try:
        if not str(repo_root).strip() or not Path(repo_root).is_absolute():
            return False
        Path(repo_root, *HOLD_MARKER_PARTS).stat()
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return False
    except OSError:
        return True  # invariant: a hold nobody can read is a hold
    return True


def repo_root_is_checkout(repo_root) -> bool:
    """True only when ``repo_root`` is an absolute, existing directory whose resolved git dir holds a ``HEAD`` file; an empty or relative root is False; never creates anything."""
    try:
        if not str(repo_root).strip():
            return False
        root = Path(repo_root)
        if not root.is_absolute():
            return False
        return root.is_dir() and (resolve_git_dir(root) / "HEAD").is_file()
    except (OSError, RuntimeError, ValueError):
        return False
