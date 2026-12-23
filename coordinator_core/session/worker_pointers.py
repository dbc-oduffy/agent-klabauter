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
#: In the fires root: receipt path -> [mtime_ns, size, pointer names] already filled from.
_SEEN_NAME = "backfill-seen.json"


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


def _replace_text(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def write_pointer(artifact_dir: Path, kind: str, key: object) -> bool:
    """Point `kind`-`key` at `artifact_dir`; best effort, never raises. Write it after the receipt it names.

    Returns False only when a write failed; a key or dir that can hold no pointer is True."""
    try:
        root = fires_root_of(artifact_dir)
        path = _pointer_path(root, kind, key) if root is not None else None
        if path is not None:
            _replace_text(path, str(Path(artifact_dir)))
    except OSError:
        return False
    return True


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


def backfill_once(fires_root: Path, files_by_name, stat_of=Path.stat) -> bool:
    """Fill pointers from the existing receipts of `fires_root`, once per process.

    `files_by_name(name)` lists receipt paths named `name`, newest first; `stat_of(path)` answers its
    stat, so a caller that already listed the path need not stat it again. A receipt an earlier process
    filled from, unchanged and with its pointers still present, is not read again. Returns True when
    this call filled, False when an earlier call in this process already did: the caller then makes no
    listing."""
    import json

    key = str(fires_root)
    if key in _BACKFILLED:
        return False
    _BACKFILLED.add(key)
    seen_path = Path(fires_root) / _SEEN_NAME
    try:
        seen = json.loads(seen_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        seen = {}
    if not isinstance(seen, dict):
        seen = {}
    current: dict = {}
    written: set[str] = set()
    # One listing answers "is the pointer still there" for every held receipt.
    try:
        present = set(os.listdir(key))
    except OSError:
        present = set()
    for name, kind, field in (("attempts.json", KIND_PID, "pid"), ("process.json", KIND_SESSION, "native_thread_id")):
        # Oldest first, so a key two receipts share ends on the newer one, as `write_pointer` leaves it.
        for path in reversed(list(files_by_name(name))):
            try:
                stat = stat_of(path)
                stamp = [stat.st_mtime_ns, stat.st_size]
                held = seen.get(str(path))
                # A key just written from an older receipt makes this one be read again, so it takes the key back.
                if (isinstance(held, list) and len(held) == 3 and held[:2] == stamp and isinstance(held[2], list)
                        and written.isdisjoint(held[2]) and present.issuperset(held[2])):
                    current[str(path)] = held
                    continue
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                continue
            pointers, filled = [], True
            for row in data if isinstance(data, list) else [data]:
                if isinstance(row, dict) and row.get(field) is not None:
                    if not write_pointer(path.parent, kind, row[field]):
                        filled = False
                    pointer = _pointer_path(fires_root, kind, row[field])
                    if pointer is not None:
                        pointers.append(pointer.name)
                        written.add(pointer.name)
                        present.add(pointer.name)
            if filled:
                current[str(path)] = [*stamp, pointers]
    if current != seen:
        try:
            _replace_text(seen_path, json.dumps(current))
        except OSError:
            pass
    return True
