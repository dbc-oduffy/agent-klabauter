"""The installed example-game-repo-control route-table source for agent routing.

Stat-only: file existence checks, no subprocess, no git. Results are memoised per process;
`clear_caches()` resets them.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from coordinator_core.ops.dispatch_emit.plugin_review_overlay import (
    PLUGIN_ROOTS_ENV,
    _plugin_name,
    installed_plugin_roots,
)
from coordinator_core.ue_project_detection import is_ue_repo  # noqa: F401 -- callers reach it as ue_route_source.is_ue_repo

EXAMPLE_GAME_REPO_PLUGIN = "holo" + "deck-control"
MANIFEST_RELPATHS = ("routing/ue-job-shapes.json", "route-table.json")

_TABLE_PATH_CACHE: dict[tuple[str, str], Optional[Path]] = {}
_ROSTER_CACHE: dict[str, frozenset[str]] = {}


def clear_caches() -> None:
    _TABLE_PATH_CACHE.clear()
    _ROSTER_CACHE.clear()


def example_game_repo_route_table_path() -> Optional[Path]:
    """Manifest file of the first installed example-game-repo-control plugin root, else None.

    Per root, `routing/ue-job-shapes.json` is checked before `route-table.json`.
    """
    memo_key = (os.environ.get(PLUGIN_ROOTS_ENV, ""), os.environ.get("CLAUDE_HOME", ""))
    if memo_key in _TABLE_PATH_CACHE:
        return _TABLE_PATH_CACHE[memo_key]
    found: Optional[Path] = None
    for root in installed_plugin_roots():
        if _plugin_name(root) != EXAMPLE_GAME_REPO_PLUGIN:
            continue
        found = next((root / rel for rel in MANIFEST_RELPATHS if (root / rel).is_file()), None)
        if found is not None:
            break
    _TABLE_PATH_CACHE[memo_key] = found
    return found


def example_game_repo_roster(root: str | os.PathLike[str]) -> frozenset[str]:
    """`example-game-repo-control:<stem>` for each `agents/*.md` under the install `root`."""
    key = os.path.abspath(os.fspath(root))
    cached = _ROSTER_CACHE.get(key)
    if cached is None:
        names: set[str] = set()
        try:
            for entry in os.scandir(os.path.join(key, "agents")):
                if entry.name.endswith(".md") and entry.is_file():
                    names.add(f"{EXAMPLE_GAME_REPO_PLUGIN}:{entry.name[:-3]}")
        except OSError:
            pass
        cached = _ROSTER_CACHE[key] = frozenset(names)
    return cached
