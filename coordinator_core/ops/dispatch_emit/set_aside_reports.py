"""Set-aside reports: record a row report moved to ``<row>.prior.md`` by path and hash, and restore it.

``set-aside.json`` in a run record dir is ``{"rows": {row: {report, archive, sha256[, adopted]}}, "not_run": [row]}``.
Invariant: an archive is evidence only when its bytes match a recorded hash, or lineage proves the row finished.
Stdlib only; spawns no process.
"""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Iterable, Iterator, NamedTuple, Optional, Sequence

from coordinator_core import locked_write
from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ops._path_guard import contained_path, safe_id
from coordinator_core.ops.dispatch_emit import kept_work, requirements_ledger, row_returns
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir as run_record_dir
from coordinator_core.ops.dispatch_emit.done_unlanded import _reads_delivered
from coordinator_core.session.declared_writes import declare_write

FILE = "set-aside.json"

RESTORED = "restored"
LIVE = "live"
CHANGED = "changed"
MISSING = "missing"
UNRECORDED = "unrecorded"

_LOCK_SECONDS = 5.0


class Restored(NamedTuple):
    """``verdict`` is one of restored, live, changed, missing, unrecorded; only the first two are evidence.
    ``archive`` is repo-relative posix, ``""`` when nothing was ever set aside for the row."""

    verdict: str
    archive: str
    detail: str


class SetAsideUnreadable(ValueError):
    """``set-aside.json`` exists but cannot be read or parsed; never the same as no record."""


def _is_rel(value: object) -> bool:
    if not isinstance(value, str) or not value or "\\" in value or ":" in value:
        return False
    path = PurePosixPath(value)
    return not path.is_absolute() and ".." not in path.parts


def _load(rdir: Path) -> dict:
    path = Path(rdir) / FILE
    try:
        doc = json.loads(path.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        return {"rows": {}, "not_run": []}
    except (OSError, ValueError) as exc:
        raise SetAsideUnreadable(f"unreadable {path}: {exc}") from exc
    rows = doc.get("rows") if isinstance(doc, dict) else None
    not_run_ids = doc.get("not_run") if isinstance(doc, dict) else None
    if (
        not isinstance(rows, dict)
        or not isinstance(not_run_ids, list)
        or not all(isinstance(i, str) for i in not_run_ids)
        or not all(
            isinstance(e, dict) and all(isinstance(e.get(k), str) for k in ("report", "archive", "sha256"))
            for e in rows.values()
        )
    ):
        raise SetAsideUnreadable(f"malformed {path}")
    return doc


@contextmanager
def _locked(rdir: Path) -> Iterator[dict]:
    """The record under its lock, saved when the block changed it. A lock not taken raises ``SetAsideUnreadable``."""
    path = Path(rdir) / FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with locked_write.held_lock(path, timeout=_LOCK_SECONDS):
            doc = _load(rdir)
            before = json.dumps(doc, sort_keys=True)
            yield doc
            if json.dumps(doc, sort_keys=True) != before:
                body = json.dumps(doc, sort_keys=True, indent=2) + "\n"
                atomic_write_bytes(path, body.encode("utf-8"), preserve_mode=False)
                declare_write(path)
    except locked_write.LockTimeout as exc:
        raise SetAsideUnreadable(f"{path} is locked: {exc}") from exc


def _create(path: Path, data: bytes) -> bool:
    """Create ``path`` whole; False when it already exists (another run wrote its report first)."""
    tmp = path.with_name(f"{path.name}.{os.urandom(8).hex()}.tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        tmp.write_bytes(data)
        try:
            os.link(tmp, path)
        except FileExistsError:
            return False
        except OSError:  # external-constraint: a filesystem without hard links
            with open(path, "xb") as handle:
                handle.write(data)
    except FileExistsError:
        return False
    finally:
        tmp.unlink(missing_ok=True)
    declare_write(path)
    return True


def record(record_dir: Path, row_id: str, report_rel: str, archive_rel: str, data: bytes) -> None:
    """Record that ``data``, the report at ``report_rel``, is being set aside to ``archive_rel``.

    Call before the rename. Replaces the row's earlier entry. Raises ValueError (unsafe id or path,
    unreadable record) or OSError; the caller must not rename then.
    """
    if not (safe_id(row_id) and _is_rel(report_rel) and _is_rel(archive_rel)):
        raise ValueError(f"set-aside refused for row {row_id!r}: {report_rel!r} -> {archive_rel!r}")
    with _locked(record_dir) as doc:
        doc["rows"][row_id] = {
            "report": report_rel,
            "archive": archive_rel,
            "sha256": hashlib.sha256(data).hexdigest(),
        }


def mark_not_run(record_dir: Path, row_ids: Iterable[str]) -> None:
    """Replace the set of rows this run does not launch. Raises as ``record`` does."""
    ids = sorted(set(row_ids))
    if not all(safe_id(i) for i in ids):
        raise ValueError(f"set-aside refused: unsafe row id in {ids!r}")
    with _locked(record_dir) as doc:
        doc["not_run"] = ids


def not_run(record_dir: Path) -> frozenset[str]:
    """The rows the run does not launch; empty with no record. Raises ``SetAsideUnreadable``."""
    return frozenset(_load(record_dir)["not_run"])


def lineage_dirs(root: Path, run_id: str, kept_runs: Iterable[str] = ()) -> list[Path]:
    """``run_id``'s record dir, then its ``resumed_from`` predecessors, then each of ``kept_runs`` the chain does
    not name; hop-bounded and cycle-safe."""
    out: list[Path] = []
    seen: set[str] = set()
    current: object = run_id
    while (
        isinstance(current, str)
        and safe_id(current)
        and current not in seen
        and len(out) <= requirements_ledger.CARRIED_HOP_CAP
    ):
        seen.add(current)
        try:
            rdir = run_record_dir(root, current)
        except ValueError:
            break
        out.append(rdir)
        current = (requirements_ledger.read_run(rdir) or {}).get(requirements_ledger.RESUMED_FROM_FIELD)
    for kept in sorted({k for k in kept_runs if isinstance(k, str) and safe_id(k)}):
        rdir = run_record_dir(root, kept)
        if rdir not in out:
            out.append(rdir)
    return out


def restore(
    root: Path, record_dirs: Sequence[Path], row_id: str, report_rel: str, *, kept: bool = False
) -> Restored:
    """Put the row's set-aside report back at ``report_rel`` when it is proven; never raises.

    The first of ``record_dirs`` holding an entry for the row decides. Unless ``kept`` (the stage already
    proved the row kept), a matching hash is not enough: an earlier run may have set the report aside to launch
    the row again and died, so the row must also prove finished (`_proves_finished`). With no entry anywhere,
    an archive that reads DONE and proves finished is adopted, its hash recorded in ``record_dirs[0]``. A live
    report is never overwritten and the archive is never deleted.
    """
    root = Path(root)
    if not (safe_id(row_id) and _is_rel(report_rel)):
        return Restored(MISSING, "", f"unsafe row id or report path: {row_id!r} {report_rel!r}")
    live = contained_path(root / report_rel, [root])
    if live is None:
        return Restored(MISSING, "", f"report path escapes the repo: {report_rel}")
    pure = PurePosixPath(report_rel)
    archive_rel = pure.with_name(f"{pure.stem}.prior.md").as_posix()
    try:
        if live.is_file():
            return Restored(LIVE, "", "a live report exists")
        entry = None
        for rdir in record_dirs:
            entry = _load(rdir)["rows"].get(row_id)
            if entry is not None:
                break
    except SetAsideUnreadable as exc:
        return Restored(UNRECORDED, archive_rel, str(exc))
    except OSError as exc:
        return Restored(MISSING, archive_rel, f"unreadable report path: {exc}")

    if entry is not None:
        archive_rel = entry["archive"]
        if entry["report"] != report_rel:
            return Restored(MISSING, archive_rel, f"the record names another report: {entry['report']}")
    archive = contained_path(root / archive_rel, [root]) if _is_rel(archive_rel) else None
    if archive is None:
        return Restored(MISSING, archive_rel, "archive path escapes the repo")
    try:
        data = archive.read_bytes()
    except FileNotFoundError:
        if entry is None:
            return Restored(MISSING, "", "no record and no archive")
        return Restored(MISSING, archive_rel, "the recorded archive is gone")
    except OSError as exc:
        return Restored(MISSING, archive_rel, f"unreadable archive: {exc}")

    if entry is not None:
        if hashlib.sha256(data).hexdigest() != entry["sha256"]:
            return Restored(CHANGED, archive_rel, "the archive no longer matches its recorded hash")
        if not kept and not _proves_finished(root, record_dirs, row_id):
            return Restored(UNRECORDED, archive_rel, "no kept entry or DONE return proves the row finished")
    else:
        refusal = _adopt(root, record_dirs, row_id, report_rel, archive_rel, data)
        if refusal:
            return Restored(UNRECORDED, archive_rel, refusal)

    try:
        if not _create(live, data):
            return Restored(LIVE, "", "a live report exists")
    except OSError as exc:
        return Restored(MISSING, archive_rel, f"the report could not be written back: {exc}")
    return Restored(RESTORED, archive_rel, "")


def _adopt(
    root: Path, record_dirs: Sequence[Path], row_id: str, report_rel: str, archive_rel: str, data: bytes
) -> str:
    """Record an unhashed archive as the row's set-aside; ``""`` on success, else why it is not proven."""
    try:
        if not _reads_delivered(data.decode("utf-8")):
            return "no recorded hash and the archive does not read DONE"
        if not _proves_finished(root, record_dirs, row_id):
            return "no recorded hash and no kept entry or DONE return proves the row finished"
        with _locked(record_dirs[0]) as doc:
            doc["rows"][row_id] = {
                "report": report_rel,
                "archive": archive_rel,
                "sha256": hashlib.sha256(data).hexdigest(),
                "adopted": True,
            }
    except (OSError, ValueError) as exc:
        return f"adoption failed: {exc}"
    return ""


def _proves_finished(root: Path, record_dirs: Sequence[Path], row_id: str) -> bool:
    """True when the newest of ``record_dirs`` that knows the row's outcome says it finished: a ``kept.json`` entry
    whose files still match, else (no entry) a DONE return. An older run's DONE never outranks a newer result."""
    for rdir in record_dirs:
        try:
            entry = kept_work.read(rdir)["chunks"].get(row_id)
            if entry is not None:
                return kept_work.still_kept(
                    root, entry, requirements_ledger.read_notes(rdir), row_id, record_dir=rdir
                )
            returned = row_returns.read(rdir).get(row_id)
        except (OSError, ValueError):
            return False
        if returned is not None:
            return row_returns.is_done(returned["text"])
    return False
