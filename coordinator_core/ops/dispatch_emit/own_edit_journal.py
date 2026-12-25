"""Per-run journal of the edits a run made, replayed onto HEAD to rebuild the run's own delta of a path.

The journal is ``own-edits.jsonl`` under the run's record_dir: one JSON object per line, written at edit
time, so each hunk is attributed to the run that wrote it. ``replay`` applies those edits by exact string
replacement onto HEAD's bytes, with no line cap and no process spawn.
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Tuple
from coordinator_core.git import call_io_scope
from coordinator_core.session import record_homes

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
    """Append one entry as one LF-terminated line, creating ``record_dir`` when absent.

    The line goes through ``atomic_append.append_line``, so concurrent appenders never damage or lose it, and
    the call returns only once it is on disk. A write failure raises.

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
    from coordinator_core.atomic_append import append_line

    append_line(target, line, wait_secs=None)
    _index_edit(record_dir, record["path"], kind, new)


def _index_edit(record_dir, path: str, kind: str, new: str) -> None:
    """Append a `written` own-delta entry beside the journal line (blob sha for a whole-file `write`, None for
    an `edit`). Advisory: never raises, a failed append leaves the journal line standing."""
    try:
        from coordinator_core.ops.dispatch_emit import kept_work, own_delta_index

        blob = kept_work.blob_sha(new.encode("utf-8")) if kind == KIND_WRITE else None
        own_delta_index.append(
            Path(record_dir), [own_delta_index.Entry(path=path, kind="written", blob=blob, source="own_edit_journal.append")]
        )
    except Exception:  # noqa: BLE001 -- the index is advisory; the reader falls back
        pass


def _valid(record: object) -> bool:
    return (
        isinstance(record, dict)
        and isinstance(record.get("path"), str)
        and record.get("kind") in KINDS
        and isinstance(record.get("old"), str)
        and isinstance(record.get("new"), str)
    )


_LINK_FIELDS = ("resumed_from", "predecessor", "chain_parent", "supersedes")
_LINEAGE_HOP_CAP = 16
_RUN_STAMP = re.compile(r"\d{8}T\d{6}")
_SIZING_TAG = re.compile(r"[0-9a-f]{6,}")
_WARP_ROOTS = (tuple(record_homes.home_rel("warp").split("/")), ("scratch", "warp"))


def _repo_root_of(record_dir: Path) -> Optional[Path]:
    """The repo root a ``<root>/{state,scratch}/warp/<run id>`` record dir sits under; None for any other shape."""
    parent = record_dir.parent
    if parent.name != "warp" or (parent.parent.name, parent.name) not in _WARP_ROOTS:
        return None
    return parent.parent.parent


def _run_json(record_dir: Path) -> dict:
    try:
        data = json.loads(call_io_scope.record_text(record_dir / "run.json"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _stamp(run_id: str) -> str:
    found = _RUN_STAMP.findall(run_id)
    return found[-1] if found else ""


def _linked_dirs(root: Path, record_dir: Path) -> List[Path]:
    """Record dirs reachable from ``record_dir`` through ``resumed_from`` / ``predecessor`` / ``chain_parent``,
    cycle-safe, at most ``CARRIED_HOP_CAP`` hops; an unsafe or unrecorded id is skipped."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir as locate
    from coordinator_core.ops.dispatch_emit.requirements_ledger import CARRIED_HOP_CAP

    seen = {record_dir.name}
    found: List[Path] = []
    frontier = [record_dir]
    for _ in range(CARRIED_HOP_CAP):
        nxt: List[Path] = []
        for rec in frontier:
            run = _run_json(rec)
            for field in _LINK_FIELDS:
                link = run.get(field)
                if not isinstance(link, str) or link in seen:
                    continue
                seen.add(link)
                try:
                    target = locate(root, link)
                except ValueError:
                    continue
                if target.is_dir():
                    found.append(target)
                    nxt.append(target)
        if not nxt:
            break
        frontier = nxt
    return found


def _tagged_listing(base: Path, tag: str) -> List[str]:
    """Names under `base` carrying `tag` as a `-`-delimited segment after the first (`...-tag` or `...-tag-...`); one directory listing per `base` and one tag filter per open `call_io_scope`, [] when unreadable."""
    from coordinator_core.git import call_io_scope

    def names() -> List[str]:
        try:
            return os.listdir(base)
        except OSError:
            return []

    def tagged() -> List[str]:
        return [n for n in call_io_scope.memo("warp-record-listing", str(base), names) if tag in n and tag in n.split("-")[1:]]

    return call_io_scope.memo("warp-record-names", f"{base}\0{tag}", tagged)


def _sizing_siblings(root: Path, record_dir: Path, run: dict) -> List[Path]:
    """Earlier record dirs whose run.json ``sizing_rel`` equals this run's, found by one listing of each warp
    record root filtered on the sizing tag the run id carries; only those candidates' run.json are read."""
    sizing = run.get("sizing_rel")
    if not isinstance(sizing, str) or not sizing:
        return []
    tag = Path(sizing).stem.rsplit("-", 1)[-1]
    if not _SIZING_TAG.fullmatch(tag):
        return []
    own_stamp = _stamp(record_dir.name)
    own_name = record_dir.name
    out: List[Path] = []
    names = set()
    for parts in _WARP_ROOTS:
        base = root.joinpath(*parts)
        listing = _tagged_listing(base, tag)
        for name in listing:
            if name == own_name or name in names:
                continue
            if not _stamp(name) < own_stamp:
                continue
            candidate = base / name
            if _run_json(candidate).get("sizing_rel") == sizing:
                names.add(name)
                out.append(candidate)
    return out


def _lineage(record_dir: Path) -> List[Path]:
    """Journal-bearing record dirs of a run, oldest attempt first, ``record_dir`` last."""
    root = _repo_root_of(record_dir)
    if root is None:
        return [record_dir]
    run = _run_json(record_dir)
    dirs = {d.name: d for d in _linked_dirs(root, record_dir)}
    for sibling in _sizing_siblings(root, record_dir, run):
        dirs.setdefault(sibling.name, sibling)
    ordered = sorted(dirs.values(), key=lambda d: (_stamp(d.name), d.name))
    return [*ordered, record_dir]


def _lineage_dirs(record_dir) -> List[Path]:
    from coordinator_core.git import call_io_scope

    rec = Path(record_dir)
    return call_io_scope.memo("own-edit-lineage", str(rec), lambda: _lineage(rec))


def _lineage_lines(record_dir) -> List[str]:
    """Journal lines of the run's lineage, oldest first. A line a later journal repeats from an earlier one
    (an inherited copy) is read once; repeats inside one journal are kept."""
    merged: Counter = Counter()
    lines: List[str] = []
    for rec in _lineage_dirs(record_dir):
        try:
            raw = call_io_scope.record_text(journal_path(rec), errors="replace")
        except OSError:
            continue
        own = [ln for ln in raw.splitlines() if ln.strip()]
        counts = Counter(own)
        skip = {ln: merged[ln] for ln in counts}
        for ln in own:
            if skip[ln] > 0:
                skip[ln] -= 1
                continue
            lines.append(ln)
        for ln, n in counts.items():
            merged[ln] = max(merged[ln], n)
    return lines


def entries(record_dir) -> Dict[str, List[dict]]:
    """``{path: [entry, ...]}`` oldest attempt first; ``{}`` when no journal is present or readable.

    Reads the run's own journal and those of its lineage: records linked by ``resumed_from``,
    ``predecessor`` or ``chain_parent`` (``CARRIED_HOP_CAP`` hops), and earlier records whose run.json
    ``sizing_rel`` equals this run's. A journal line an inherited copy repeats is read once. A torn or
    malformed line is skipped, never raised: a journal is advisory input to a replay that refuses on a
    missing hunk. Opens no run.json beyond the links and the sizing-tagged siblings; spawns no process.
    """
    out: Dict[str, List[dict]] = {}
    for line in _lineage_lines(record_dir):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if _valid(record):
            record["path"] = norm_path(record["path"])
            out.setdefault(record["path"], []).append(record)
    return out


def has_journal(record_dir) -> bool:
    """True when ``entries(record_dir)`` holds at least one valid entry from the run or its lineage."""
    return bool(entries(record_dir))


def whole(record_dir) -> bool:
    """True when every journal line of the run and its lineage reads as a valid entry; `entries` skips the others."""
    for line in _lineage_lines(record_dir):
        try:
            if not _valid(json.loads(line)):
                return False
        except ValueError:
            return False
    return True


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
