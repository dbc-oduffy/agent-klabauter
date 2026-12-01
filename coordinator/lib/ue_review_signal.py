"""Decides whether a repo is Unreal, and so whether its plans owe the `unreal` review signal."""
import sys
from pathlib import Path

UNREAL_SIGNAL = "unreal"
_ENGINE_ROOT = Path(__file__).resolve().parents[2]


def _holds(directory: Path, pattern: str) -> bool:
    try:
        return directory.is_dir() and any(directory.glob(pattern))
    except OSError:
        return False


def is_unreal_repo(repo_root) -> bool:
    """The engine's one rule: the declaration decides; a root *.uproject decides when nothing is declared.

    Raises ModuleNotFoundError when no engine is importable: "cannot tell" is never answered "not Unreal".
    """
    if (_ENGINE_ROOT / "coordinator_core").is_dir() and str(_ENGINE_ROOT) not in sys.path:
        sys.path.append(str(_ENGINE_ROOT))
    from coordinator_core.ue_project_detection import is_ue_repo

    return is_ue_repo(repo_root)


def ue_signal_for_writes(writes, repo_root) -> bool:
    """True when `repo_root` is an Unreal repo.

    `writes` never decides it: a `Plugins/` path or a .uplugin in another kind of repo is not Unreal work.
    """
    return is_unreal_repo(repo_root)
