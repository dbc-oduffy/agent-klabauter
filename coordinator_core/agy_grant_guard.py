"""Agy headless read grants and the tamper guard over them.

Agy has no read-only workspace grant: an `--add-dir` is writable under `--mode accept-edits`. A stage reads
the installed settings-home `bin/` and `unimatrix/` outside the repo, so those are granted; this module hashes
their code surfaces before and after the stage so a write into them is detected, not prevented.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Mapping
from pathlib import Path

from coordinator_core._settings_home import settings_home

REFUSAL_KIND = "agy_grant_tamper"
MARKER_NAME = "agy-grant-tamper.json"
_UNIMATRIX_ROOT = "unimatrix"
_RUNTIME_SUFFIXES = (".log", ".lock", ".pid", ".tmp")
_UNIMATRIX_CODE_SUBTREES = frozenset({"_unimatrix", "lib", "agy-plugin"})


def grant_dirs(environ: Mapping[str, str] | None = None) -> list[Path]:
    """Existing read-grant dirs for an Agy stage; never the settings home or engine root themselves."""
    environ = os.environ if environ is None else environ
    override = environ.get("COORDINATOR_SETTINGS_HOME")
    home = Path(override) if override else settings_home()
    return [d for d in (home / "bin", home / "unimatrix") if d.is_dir()]


def _hash_file(path: str, out: dict[str, str]) -> None:
    try:
        with open(path, "rb") as fh:
            out[path] = hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        out[path] = "unreadable"


def _walk_tree(root: str, out: dict[str, str]) -> None:
    for dirpath, names, files in os.walk(root):
        names[:] = [n for n in names if n != "__pycache__"]
        for name in files:
            if not name.endswith(_RUNTIME_SUFFIXES):
                _hash_file(os.path.join(dirpath, name), out)


def snapshot(dirs) -> dict[str, str]:
    """{path: sha256} for the code surfaces under `dirs`; content-hashed, so a restored mtime hides nothing.

    A root named `unimatrix` hashes only its top-level *.py and the _unimatrix/, lib/ and agy-plugin/ subtrees
    (an allowlist: its runtime files must never read as tamper); any other root hashes whole. `__pycache__` and `*.log`/`*.lock`/`*.pid`/`*.tmp` files are skipped.
    """
    out: dict[str, str] = {}
    for root in dirs:
        if os.path.basename(os.path.normpath(root)) != _UNIMATRIX_ROOT:
            _walk_tree(os.fspath(root), out)
            continue
        try:
            entries = sorted(os.listdir(root))
        except OSError:
            continue
        for name in entries:
            path = os.path.join(root, name)
            if name in _UNIMATRIX_CODE_SUBTREES and os.path.isdir(path):
                _walk_tree(path, out)
            elif name.endswith(".py") and os.path.isfile(path):
                _hash_file(path, out)
    return out


def changed_paths(before: Mapping[str, str], after: Mapping[str, str]) -> list[str]:
    return sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))


def marker_path() -> Path:
    return settings_home() / MARKER_NAME


def write_marker(paths: list[str]) -> None:
    """Record the tamper where `engine.drift` reads it; best effort, the refusal never depends on it."""
    try:
        marker_path().write_text(json.dumps({"paths": paths, "at": time.time()}), encoding="utf-8")
    except OSError:
        pass


def read_marker() -> dict | None:
    try:
        value = json.loads(marker_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None
