"""Parse EM revise notes that rule failing test nodes sibling-owned.

A live note carrying `sibling_owned` or "not this run's" and naming node ids, a test file,
bare test names or `name_prefix*` globs rules the matching entries of the failing list.
Pure: no I/O.
"""

from __future__ import annotations

import re
from typing import Dict, Mapping, Sequence, Union

Note = Union[str, Mapping[str, object]]

_RULING = re.compile(r"sibling[_ -]?owned|not\s+this\s+run[’']?s", re.IGNORECASE)
_TOKEN = re.compile(r"[A-Za-z0-9_./\\:\[\]-]+\*?")
_OWNER = re.compile(
    r"\b(?:run|session)\s+((?:ask|warp)-[\w-]+|[0-9a-f]{6,})\b", re.IGNORECASE
)


def _text(note: Note) -> str:
    """The note's prose; a retracted or textless dict yields ''."""
    if isinstance(note, str):
        return note
    if not isinstance(note, Mapping) or note.get("retracted"):
        return ""
    for key in ("note", "text", "message"):
        val = note.get(key)
        if isinstance(val, str):
            return val
    return ""


def _split(node_id: str) -> tuple:
    """(posix file, test name without parameters) of a node id."""
    path, _, name = node_id.replace("\\", "/").partition("::")
    return path, name.rsplit("::", 1)[-1].split("[", 1)[0]


def _names(token: str, node_id: str) -> bool:
    token = token.replace("\\", "/").rstrip(".,;:")
    if not token:
        return False
    node = node_id.replace("\\", "/")
    path, name = _split(node_id)
    if token == node or token == node.split("[", 1)[0]:
        return True
    if token.endswith("*"):
        prefix = token[:-1]
        if "::" in prefix:
            tfile, _, tprefix = prefix.partition("::")
            return bool(tprefix) and _file_is(tfile, path) and name.startswith(tprefix)
        return bool(prefix) and name.startswith(prefix)
    if token.endswith(".py"):
        return _file_is(token, path)
    if "::" in token:
        tfile, _, tname = token.partition("::")
        return _file_is(tfile, path) and tname == name
    return token == name


def _file_is(token: str, path: str) -> bool:
    return bool(token) and (path == token or path.endswith("/" + token))


def parse_revise_ruling(notes: Sequence[Note], failing: Sequence[str]) -> Dict[str, str]:
    """Map each `failing` node id a live note rules sibling-owned to the ruling's owning
    run token ("" when the note names none). Retracted dict notes are skipped; a later
    note's ruling for the same node wins."""
    ruled: Dict[str, str] = {}
    for note in notes or ():
        text = _text(note)
        if not text or not _RULING.search(text):
            continue
        owner_match = _OWNER.search(text)
        owner = owner_match.group(1) if owner_match else ""
        tokens = _TOKEN.findall(text)
        specific = [t for t in tokens if not t.rstrip(".,;:").endswith(".py")]
        named = [t for t in specific if t.startswith("test_") or "::" in t or len(t) > 1 and t.endswith("*")]
        pool = specific if named else [t for t in tokens if t not in specific]
        hit = {n for n in failing if any(_names(t, n) for t in pool)}
        for node_id in hit:
            ruled[node_id] = owner
    return ruled
