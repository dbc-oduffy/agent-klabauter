"""_research_roots -- per-repo declaration of the research working root and permanent root.

Reads ``.coordinator/research-roots.json``. Stdlib only. Both roots are repo-relative POSIX paths
checked with the same rules as ``_research_trail._check_rel``.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

ROOTS_FILE = ".coordinator/research-roots.json"
DEFAULT_WORKING_ROOT = "docs/research"
SUPPORTED_WORKING_ROOT = DEFAULT_WORKING_ROOT


class ResearchRootsError(ValueError):
    """A research-roots declaration problem; ``key`` names the offending JSON key."""

    def __init__(self, key: str, message: str) -> None:
        self.key = key
        super().__init__(f"{ROOTS_FILE}:{key}: {message}")


@dataclass(frozen=True)
class Roots:
    """Resolved roots. ``permanent_root`` is None when the repo declares none."""

    working_root: str
    permanent_root: Optional[str]

    def require_permanent(self) -> str:
        """The permanent root, or ``ResearchRootsError(key="permanent_root")`` when undeclared."""
        if self.permanent_root is None:
            raise ResearchRootsError("permanent_root", "not declared")
        return self.permanent_root


def _check_root(value: object, key: str) -> str:
    if not isinstance(value, str) or not value:
        raise ResearchRootsError(key, "must be a non-empty string")
    if "\\" in value:
        raise ResearchRootsError(key, f"carries a backslash: {value!r}")
    if value.startswith("/") or (len(value) > 1 and value[1] == ":"):
        raise ResearchRootsError(key, f"is absolute: {value!r}")
    if ".." in value.split("/"):
        raise ResearchRootsError(key, f"carries a '..' segment: {value!r}")
    norm = value.rstrip("/")
    if not norm:
        raise ResearchRootsError(key, f"names no directory: {value!r}")
    return norm


def resolve(worktree: Path) -> Roots:
    """Roots declared in ``worktree``'s ``.coordinator/research-roots.json``.

    A missing file yields ``Roots("docs/research", None)``. Raises ``ResearchRootsError`` for an
    unreadable or non-object file, an unsafe root, a working_root other than ``docs/research``
    (the layout and trail locator hard-code it), or a permanent_root equal to or under working_root.
    """
    path = Path(worktree) / ROOTS_FILE
    if not path.is_file():
        return Roots(DEFAULT_WORKING_ROOT, None)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ResearchRootsError("file", f"unreadable: {exc}") from exc
    if not isinstance(data, dict):
        raise ResearchRootsError("file", "must be a JSON object")
    working = _check_root(data.get("working_root", DEFAULT_WORKING_ROOT), "working_root")
    if working != SUPPORTED_WORKING_ROOT:
        raise ResearchRootsError(
            "working_root", f"only {SUPPORTED_WORKING_ROOT!r} is supported, got {working!r}"
        )
    permanent: Optional[str] = None
    if data.get("permanent_root") is not None:
        permanent = _check_root(data["permanent_root"], "permanent_root")
        if permanent == working or permanent.startswith(working + "/"):
            raise ResearchRootsError(
                "permanent_root", f"must not equal or sit under working_root {working!r}: {permanent!r}"
            )
    return Roots(working, permanent)
