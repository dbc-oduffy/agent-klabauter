"""Structured per-run withhold list: product paths an EM ruled out of a run's terminal commit.

Invariant: a withhold lives only in a run's record dir (beside ``notes.jsonl``). It binds that run
and its successors (``lineage_dirs``), never a predecessor or an unrelated run, until a release line
or a landed ``blocker_run`` lifts it. Spawns no process.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterable

from coordinator_core.session.declared_writes import declare_write
from coordinator_core.session.record_homes import home_dir

WITHHOLD_FILE = "withhold.jsonl"
MAX_ENTRIES = 64
REASON_CAP = 500
_SAFE_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,200}")
_RECORD_PREFIX = Path(home_dir("", "warp")).as_posix() + "/"


def lineage_dirs(root: Path, run_id: str) -> list[Path]:
    """Record dirs whose withholds bind ``run_id``: predecessors oldest first, then the run's own, so
    that in ``read`` the later run wins. An unrecorded or unreadable predecessor adds nothing."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir

    root = Path(root)
    own = record_dir(root, run_id)
    earlier: list[Path] = []
    try:
        linked = rl._linked_runs(root, run_id, rl.read_run(own) or {}, rl._NOTE_LINKS)
        earlier = [rl.run_dir(root, pid) for pid, rec in reversed(linked) if rec is not None]
    except Exception:  # noqa: BLE001 -- an unreadable lineage adds no predecessor; own dirs are still read
        earlier = []
    scratch = root / RUN_DIR_ROOT / run_id
    return list(dict.fromkeys([*earlier, *([scratch] if scratch != own else []), own]))


def validate(raw: object) -> list[dict]:
    """Normalise ``[{path, reason}]``; raise ``ValueError`` naming the first bad entry."""
    from coordinator_core.ops.dispatch_emit.run_artifacts import _norm_rel

    if not isinstance(raw, (list, tuple)):
        raise ValueError("withhold_paths must be a list of {path, reason}")
    if len(raw) > MAX_ENTRIES:
        raise ValueError(f"withhold_paths holds {len(raw)} entries; the cap is {MAX_ENTRIES}")
    out: list[dict] = []
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f"withhold_paths[{i}] is not an object with path and reason")
        path = _norm_rel(entry.get("path"))
        if path is None:
            raise ValueError(f"withhold_paths[{i}].path {entry.get('path')!r} is not a clean repo-relative path")
        if path.startswith(_RECORD_PREFIX):
            raise ValueError(f"withhold_paths[{i}].path {path!r} is under {_RECORD_PREFIX}; the record dir lands with the run")
        reason = entry.get("reason")
        reason = reason.strip() if isinstance(reason, str) else ""
        if not reason:
            raise ValueError(f"withhold_paths[{i}].reason is empty")
        item = {"path": path, "reason": reason[:REASON_CAP]}
        blocker = entry.get("blocker_run")
        if blocker is not None:
            if not isinstance(blocker, str) or not _SAFE_RUN_ID.fullmatch(blocker):
                raise ValueError(f"withhold_paths[{i}].blocker_run {blocker!r} is not a run id")
            item["blocker_run"] = blocker
        out.append(item)
    return out


def record(dir_: Path, entries: list[dict], at: str) -> Path:
    """Append one ``{path, reason, at[, blocker_run]}`` JSON line per entry to ``dir_/withhold.jsonl``."""
    from coordinator_core.atomic_append import append_line

    sink = Path(dir_) / WITHHOLD_FILE
    sink.parent.mkdir(parents=True, exist_ok=True)
    for e in entries:
        obj = {"path": e["path"], "reason": e["reason"], "at": at}
        if e.get("blocker_run"):
            obj["blocker_run"] = e["blocker_run"]
        append_line(sink, (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    declare_write(sink)
    return sink


def release(dir_: Path, entries: list[dict], at: str, record_dirs: Iterable[Path] | None = None) -> Path:
    """Append one ``{path, reason, at, released: true}`` line per exact path to ``dir_/withhold.jsonl``.

    Every path must be live in ``read(record_dirs or [dir_])``; otherwise ``ValueError`` names it and
    nothing is written. The journal is never rewritten; a later ``record`` of the path withholds it again.
    """
    from coordinator_core.atomic_append import append_line

    if not isinstance(entries, (list, tuple)) or not entries:
        raise ValueError("release must be a non-empty list of {path, reason}")
    if len(entries) > MAX_ENTRIES:
        raise ValueError(f"release holds {len(entries)} entries; the cap is {MAX_ENTRIES}")
    clean = validate(entries)
    live = read(list(record_dirs) if record_dirs is not None else [dir_])
    for e in clean:
        if e["path"] not in live:
            raise ValueError(f"release path {e['path']!r} is not currently withheld")
    sink = Path(dir_) / WITHHOLD_FILE
    sink.parent.mkdir(parents=True, exist_ok=True)
    for e in clean:
        line = json.dumps({"path": e["path"], "reason": e["reason"], "at": at, "released": True}, ensure_ascii=False)
        append_line(sink, (line + "\n").encode("utf-8"))
    declare_write(sink)
    return sink


def _blocker_landed(dir_: Path, blocker: str) -> bool:
    """True when run *blocker*'s record (a sibling of *dir_* under either run-record root) reads landed; never raises."""
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run

    try:
        d = Path(dir_)
        roots = [d.parent]
        for rel in (ask_contract.RECORD_DIR_ROOT, ask_contract.RUN_DIR_ROOT):
            if d.parent.as_posix().endswith("/" + rel):
                base = d.parent
                for _ in Path(rel).parts:
                    base = base.parent
                roots += [base / ask_contract.RECORD_DIR_ROOT, base / ask_contract.RUN_DIR_ROOT]
                break
        for cand in dict.fromkeys(r / blocker for r in roots):
            marker = halted_run._read(cand)
            if isinstance(marker, dict) and marker.get("status") == halted_run.STATUS_LANDED:
                return True
            try:
                stage = json.loads((cand / ask_contract.RUN_STAGE_FILE).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(stage, dict) and stage.get("stage") == "landed":
                return True
    except Exception:  # noqa: BLE001 -- an unreadable blocker record reads not landed
        return False
    return False


def read(record_dirs: Iterable[Path]) -> dict[str, str]:
    """``{path: reason}`` of the live withholds across the dirs; never raises.

    Later line wins per path. A release line drops its path; a path whose ``blocker_run`` has landed
    (``_blocker_landed``, one check per distinct blocker) is dropped.
    """
    merged: dict[str, tuple[str, str | None, Path]] = {}
    for d in record_dirs:
        try:
            text = (Path(d) / WITHHOLD_FILE).read_text(encoding="utf-8")
        except (OSError, ValueError):
            continue
        for line in text.splitlines():
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            path, reason = obj.get("path"), obj.get("reason")
            if not (isinstance(path, str) and path and isinstance(reason, str) and reason):
                continue
            if obj.get("released") is True:
                merged.pop(path, None)
                continue
            blocker = obj.get("blocker_run")
            merged[path] = (reason, blocker if isinstance(blocker, str) and blocker else None, Path(d))
    landed: dict[tuple[Path, str], bool] = {}
    live: dict[str, str] = {}
    for path, (reason, blocker, d) in merged.items():
        if blocker is not None:
            key = (d, blocker)
            if key not in landed:
                landed[key] = _blocker_landed(d, blocker)
            if landed[key]:
                continue
        live[path] = reason
    return live
