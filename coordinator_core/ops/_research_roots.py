"""_research_roots -- per-repo declaration of the research working root and permanent roots.

Reads ``.coordinator/research-roots.json``. Stdlib only. ``permanent_root`` is either a string
(one root serving every audience) or an object with one root per audience (``client``,
``internal``). Every root is a repo-relative POSIX path
checked with the same rules as ``_research_trail._check_rel``.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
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


AUDIENCES = ("client", "internal")


def _undeclared() -> dict[str, Optional[str]]:
    return {a: None for a in AUDIENCES}


@dataclass(frozen=True)
class Roots:
    """Resolved roots. ``permanent_root`` maps each audience to its root, None when undeclared."""

    working_root: str
    permanent_root: dict[str, Optional[str]] = field(default_factory=_undeclared)

    def permanent_for(self, audience: str) -> str:
        """The permanent root for ``audience`` (``client`` or ``internal``).

        Raises ``ResearchRootsError(key="audience")`` for any other audience and
        ``ResearchRootsError(key="permanent_root.<audience>")`` when that root is undeclared.
        """
        if audience not in AUDIENCES:
            raise ResearchRootsError("audience", f"must be one of {AUDIENCES}, got {audience!r}")
        root = self.permanent_root.get(audience)
        if root is None:
            raise ResearchRootsError(f"permanent_root.{audience}", "not declared")
        return root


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

    ``permanent_root`` is a non-empty string (the root for every audience) or an object
    ``{client, internal}`` (per audience); a missing file or key leaves that audience undeclared
    (``Roots.permanent_for`` refuses it). Raises ``ResearchRootsError`` for an
    unreadable or non-object file, an empty string or other non-string non-object ``permanent_root``,
    an unknown audience key, an unsafe root, a working_root other than ``docs/research`` (the layout and trail
    locator hard-code it), or a permanent root strictly under working_root. A permanent root equal
    to working_root is allowed.
    """
    path = Path(worktree) / ROOTS_FILE
    if not path.is_file():
        return Roots(DEFAULT_WORKING_ROOT)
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
    permanent: dict[str, Optional[str]] = _undeclared()
    declared = data.get("permanent_root")
    if isinstance(declared, str):
        root = _check_root(declared, "permanent_root")
        if root.startswith(working + "/"):
            raise ResearchRootsError(
                "permanent_root", f"must not sit under working_root {working!r}: {root!r}"
            )
        for audience in AUDIENCES:
            permanent[audience] = root
    elif declared is not None:
        if not isinstance(declared, dict):
            raise ResearchRootsError(
                "permanent_root", "must be a non-empty string or an object {client, internal}"
            )
        for audience, value in declared.items():
            if audience not in AUDIENCES:
                raise ResearchRootsError(
                    f"permanent_root.{audience}", f"unknown audience, expected one of {AUDIENCES}"
                )
            if value is None:
                continue
            key = f"permanent_root.{audience}"
            root = _check_root(value, key)
            if root.startswith(working + "/"):
                raise ResearchRootsError(key, f"must not sit under working_root {working!r}: {root!r}")
            permanent[audience] = root
    return Roots(working, permanent)
