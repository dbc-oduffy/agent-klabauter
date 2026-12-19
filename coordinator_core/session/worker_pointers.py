"""Worker pointers: one small file per worker key under the headless fires root, naming the artifact dir that holds its receipts.

A pointer is only a lead. The reader opens the pointer, then re-reads the receipt it names and
applies the same proof as before, so a reused pid or a stale pointer proves nothing. Keys are
`pid-<pid>` (from `attempts.json`) and `session-<native_thread_id>` (from `process.json`).
"""
from __future__ import annotations

import os
import re
from pathlib import Path

_SAFE_KEY = re.compile(r"^[A-Za-z0-9._-]+$")
KIND_PID = "pid"
KIND_SESSION = "session"
_KINDS = (KIND_PID, KIND_SESSION)
#: fires roots whose pointers were filled from a scan once in this process; a miss after that never lists.
_BACKFILLED: set[str] = set()


def _pointer_path(fires_root: Path, kind: str, key: object) -> Path | None:
    text = str(key) if isinstance(key, (str, int)) and not isinstance(key, bool) else ""
    if kind not in _KINDS or not text or text in (".", "..") or not _SAFE_KEY.match(text):
        return None
    return Path(fires_root) / f"{kind}-{text}"


def fires_root_of(artifact_dir: Path) -> Path | None:
    """The headless fires root above `artifact_dir` (`<root>/<fire>/agents/<agent>`), else None."""
    artifact_dir = Path(artifact_dir)
    if artifact_dir.parent.name != "agents":
        return None
    return artifact_dir.parent.parent.parent


def write_pointer(artifact_dir: Path, kind: str, key: object) -> None:
    """Point `kind`-`key` at `artifact_dir`; best effort, never raises. Write it after the receipt it names."""
    try:
        root = fires_root_of(artifact_dir)
        path = _pointer_path(root, kind, key) if root is not None else None
        if path is None:
            return
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(str(Path(artifact_dir)), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        return


def read_pointer(fires_root: Path, kind: str, key: object) -> Path | None:
    """The artifact dir `kind`-`key` points at, or None when there is no readable pointer."""
    path = _pointer_path(fires_root, kind, key)
    if path is None:
        return None
    try:
        target = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return Path(target) if target else None


def remove_pointers_for(artifact_dir: Path) -> None:
    """Remove every pointer that names `artifact_dir`: the receipts are gone with it."""
    root = fires_root_of(artifact_dir)
    if root is None:
        return
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if entry.is_file() and entry.name.startswith(tuple(f"{k}-" for k in _KINDS)):
                    try:
                        if Path(entry.path).read_text(encoding="utf-8").strip() == str(Path(artifact_dir)):
                            os.unlink(entry.path)
                    except OSError:
                        continue
    except OSError:
        return


def backfill_once(fires_root: Path, files_by_name) -> bool:
    """Fill pointers from the existing receipts of `fires_root`, once per process.

    `files_by_name(name)` lists receipt paths named `name`. Returns True when this call filled,
    False when an earlier call in this process already did: the caller then makes no listing."""
    import json

    key = str(fires_root)
    if key in _BACKFILLED:
        return False
    _BACKFILLED.add(key)
    for name, kind, field in (("attempts.json", KIND_PID, "pid"), ("process.json", KIND_SESSION, "native_thread_id")):
        for path in files_by_name(name):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            rows = data if isinstance(data, list) else [data]
            for row in rows:
                if isinstance(row, dict) and row.get(field) is not None:
                    write_pointer(path.parent, kind, row[field])
    return True
