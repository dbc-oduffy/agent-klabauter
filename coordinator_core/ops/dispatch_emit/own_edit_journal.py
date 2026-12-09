"""Per-run journal of the edits a run made, replayed onto HEAD to rebuild the run's own delta of a path.

The journal is ``own-edits.jsonl`` under the run's record_dir: one JSON object per line, written at edit
time, so each hunk is attributed to the run that wrote it. ``replay`` applies those edits by exact string
replacement onto HEAD's bytes, with no line cap and no process spawn.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

JOURNAL_FILE = "own-edits.jsonl"
KIND_EDIT = "edit"
KIND_WRITE = "write"
KINDS = (KIND_EDIT, KIND_WRITE)


def norm_path(path: str) -> str:
    """Posix form of a journal path, the key ``entries`` groups by."""
    return str(path).replace("\\", "/")


def journal_path(record_dir) -> Path:
    """The journal file under ``record_dir``."""
    return Path(record_dir) / JOURNAL_FILE


def append(
    record_dir,
    path: str,
    kind: str,
    old: str,
    new: str,
    replace_all: bool = False,
    run_id: Optional[str] = None,
    agent_id: Optional[str] = None,
) -> None:
    """Append one entry as a single ``O_APPEND`` write of one line, creating ``record_dir`` when absent.

    ``kind`` is ``edit`` (``old`` replaced by ``new``) or ``write`` (``new`` is the file's full content,
    ``old`` is ignored). ``run_id`` and ``agent_id``, when given, name the dispatching run and the agent
    that made the edit; a line without them is still valid. Raises ``ValueError`` for another kind.
    Spawns no process.
    """
    if kind not in KINDS:
        raise ValueError(f"own-edit kind must be one of {KINDS}, got {kind!r}")
    record = {
        "path": norm_path(path),
        "kind": kind,
        "old": "" if kind == KIND_WRITE else old,
        "new": new,
        "replace_all": bool(replace_all),
    }
    if run_id:
        record["run_id"] = run_id
    if agent_id:
        record["agent_id"] = agent_id
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    target = journal_path(record_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(target), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def _valid(record: object) -> bool:
    return (
        isinstance(record, dict)
        and isinstance(record.get("path"), str)
        and record.get("kind") in KINDS
        and isinstance(record.get("old"), str)
        and isinstance(record.get("new"), str)
    )


def entries(record_dir) -> Dict[str, List[dict]]:
    """``{path: [entry, ...]}`` in journal order; ``{}`` when the journal is absent or unreadable.

    A torn or malformed line is skipped, never raised: a journal is advisory input to a replay that
    refuses on a missing hunk.
    """
    try:
        raw = journal_path(record_dir).read_bytes()
    except OSError:
        return {}
    out: Dict[str, List[dict]] = {}
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if _valid(record):
            record["path"] = norm_path(record["path"])
            out.setdefault(record["path"], []).append(record)
    return out


def _lf(text: str) -> bytes:
    return text.encode("utf-8").replace(b"\r\n", b"\n")


def replay(
    head: Optional[bytes],
    path_entries: Iterable[Mapping],
    *,
    root=None,
    path: str = "",
) -> Optional[bytes]:
    """HEAD's LF bytes of one path plus only the journaled edits, applied in order; None when one cannot apply.

    ``head`` is HEAD's bytes of the path, None for a path absent from HEAD. An ``edit`` needs its old text
    in the current image, exactly once unless ``replace_all``; an empty old text never applies. A ``write``
    replaces the whole image and is valid only as the first entry or for a path absent from HEAD. With
    ``root`` and ``path`` the head image takes ``grind_landing_select._image_form`` (None when it has no
    LF form); without them CRLF becomes LF. No entries returns the head image unchanged.
    """
    if head is None:
        image: Optional[bytes] = None
    elif root is not None:
        from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form

        image = _image_form(root, path, head, head)
        if image is None:
            return None
    else:
        image = head.replace(b"\r\n", b"\n")
    for index, entry in enumerate(path_entries):
        if entry.get("kind") == KIND_WRITE:
            if index != 0 and head is not None:
                return None
            image = _lf(entry.get("new", ""))
            continue
        if entry.get("kind") != KIND_EDIT or image is None:
            return None
        old, new = _lf(entry.get("old", "")), _lf(entry.get("new", ""))
        if not old:
            return None
        count = image.count(old)
        if count == 0 or (count > 1 and not entry.get("replace_all")):
            return None
        image = image.replace(old, new) if entry.get("replace_all") else image.replace(old, new, 1)
    return image


def replay_path(
    path: str,
    head: Optional[bytes],
    path_entries: Iterable[Mapping],
    *,
    root=None,
) -> Tuple[Optional[bytes], Optional[str]]:
    """``(image, None)`` on success, ``(None, path)`` naming the path whose entries could not replay."""
    image = replay(head, path_entries, root=root, path=path)
    return (image, None) if image is not None else (None, norm_path(path))
