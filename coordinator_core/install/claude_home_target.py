"""Check whether a repository scaffold would target Claude Home."""
from __future__ import annotations

import ntpath
import os
import re
from pathlib import Path
from typing import Dict, Optional


_WINDOWS_SPELLED_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")


def _is_windows_spelled(path: str) -> bool:
    return bool(_WINDOWS_SPELLED_RE.match(path))


def _join_onto_cwd(raw: str, cwd: Optional[str]) -> str:
    if _is_windows_spelled(raw) or Path(raw).is_absolute() or not cwd:
        return raw
    if _is_windows_spelled(cwd):
        return ntpath.join(cwd, raw)
    return str(Path(cwd) / raw)


def _canonical(path: str) -> str:
    if not (_is_windows_spelled(path) and os.name != "nt"):
        path = str(Path(path).resolve())
    if _is_windows_spelled(path):
        return ntpath.normpath(path).casefold()
    return path


def _resolve_claude_home(env: Dict[str, str]) -> Optional[str]:
    """Canonical, resolved path to Claude Home, or ``None`` if unresolvable.

    Prefer the supplied ``CLAUDE_CONFIG_DIR``, then the ``.claude`` directory
    below ``HOME`` or ``USERPROFILE``. Use only the supplied environment.
    """
    config_dir = env.get("CLAUDE_CONFIG_DIR")
    if config_dir:
        try:
            return _canonical(config_dir)
        except OSError:
            pass
    for key in ("HOME", "USERPROFILE"):
        val = env.get(key)
        if not val:
            continue
        try:
            return _canonical(_join_onto_cwd(".claude", val))
        except OSError:
            continue
    return None


def resolves_to_claude_home(path: str, env: Dict[str, str]) -> bool:
    claude_home = _resolve_claude_home(env)
    if not claude_home:
        return False
    try:
        return _canonical(path) == claude_home
    except OSError:
        return False
