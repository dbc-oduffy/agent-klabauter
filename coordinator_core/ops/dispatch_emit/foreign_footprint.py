"""Classify a run footprint that lies wholly in one registered sibling repo.

``classify_foreign_footprint`` answers "does every non-record footprint path resolve under one
registered sibling repo, and which". ``OwnerRun`` is the shape the reverify op produces after running
the touched tests in that owner root and the compose halt JS reads; ``CROSS_REPO_ROUTED`` is the
terminal outcome a green owner run ends the run with.

Trap: a run manifest records its footprint repo-relative, so a relative path is judged by presence,
not containment: foreign only when absent under ``root`` and present under exactly one sibling root.
"""

from __future__ import annotations

import posixpath
from pathlib import Path
from typing import Mapping, Optional, Sequence, TypedDict

from coordinator_core.ops.dispatch_emit.cross_repo_write_refusal import _same_root, _under_root

CROSS_REPO_ROUTED = "cross_repo_routed"

#: Run-record trees that belong to the home repo whatever the footprint says; they never vote on ownership.
#: The match is by prefix alone, so a sibling repo's own `state/` files never vote either.
_RECORD_PREFIXES = ("docs/delivery/", "state/")


class OwnerRun(TypedDict):
    """The owner-root test run: ``status`` is ``green`` only when ``tests_run`` > 0 and none failed."""

    owner_repo: str
    owner_root: str
    tests_run: int
    status: str
    argv: list[str]
    failures: list[str]
    paths: list[str]


def _posix(path: str) -> str:
    return path.replace("\\", "/")


def _is_record(posix_path: str) -> bool:
    rel = posixpath.normpath(posix_path).lstrip("/") + "/"
    return rel.startswith(_RECORD_PREFIXES)


def _is_absolute(posix_path: str) -> bool:
    return posix_path.startswith("/") or (len(posix_path) > 2 and posix_path[1] == ":" and posix_path[2] == "/")


def registered_repo_roots() -> dict[str, str]:
    """``{repo name: registered root}`` for every ``repos.*`` key with a non-empty registered value."""
    from coordinator_core.machine_resolver import declared_repo_keys, merged_flat_registry, registry_get

    keys = set(declared_repo_keys()) | {k for k in merged_flat_registry() if k.startswith("repos.")}
    out: dict[str, str] = {}
    for key in sorted(keys):
        value = registry_get(key)
        if value:
            out[key[len("repos."):]] = value
    return out


def classify_foreign_footprint(
    paths: Sequence[str],
    root: Path,
    registered: Optional[Mapping[str, str]] = None,
) -> Optional[dict]:
    """``{owner_repo, owner_root, paths}`` when every non-record path of ``paths`` lies in one
    registered sibling repo of ``root``; else None (own-repo, mixed, ambiguous, unresolvable or empty).

    An absolute path is foreign by containment under a sibling root. A relative path is foreign only
    when absent under ``root`` and present under exactly one sibling root. ``registered`` overrides
    the registry (``{name: root}``); ``root`` itself and aliases of it are never siblings."""
    root = Path(root)
    roots = registered_repo_roots() if registered is None else dict(registered)
    siblings: dict[str, str] = {}
    for name, value in roots.items():
        if _same_root(str(value), root) or any(_same_root(str(value), v) for v in siblings.values()):
            continue
        siblings[name] = str(value)

    voting = [p for p in paths if isinstance(p, str) and p and not _is_record(_posix(p))]
    if not voting or not siblings:
        return None

    owners: set[str] = set()
    for raw in voting:
        posix = _posix(raw)
        if _is_absolute(posix):
            if _under_root(posix, _posix(str(root))):
                return None
            hits = [n for n, r in siblings.items() if _under_root(posix, _posix(r))]
        else:
            rel = posixpath.normpath(posix)
            if rel == ".." or rel.startswith("../") or (root / rel).exists():
                return None
            hits = [n for n, r in siblings.items() if (Path(r) / rel).exists()]
        if len(hits) != 1:
            return None
        owners.add(hits[0])
    if len(owners) != 1:
        return None
    owner = next(iter(owners))
    return {"owner_repo": owner, "owner_root": siblings[owner], "paths": list(voting)}
