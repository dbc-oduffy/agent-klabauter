"""Check a refire's inherited DONE rows against the live tree before a dependent row is staged.

A row counted DONE from a predecessor's `returns.json` is trusted only while its declared writes hold the
bytes the lineage recorded for them (`evicted.json`, else `kept.json`, of the nearest record naming the path).
A missing or different path is put back through `halt_tree_evict.restore_for_run` from its owning record, or the
row is reopened (removed from the successor's `returns.json`). A path no record in the lineage names was never
withheld and is left alone. Live bytes are hashed in process; git is spawned only inside `restore`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Mapping, Optional, Sequence

from coordinator_core.ops.dispatch_emit import halt_tree_evict, kept_work, requirements_ledger, row_returns
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

PRESENT = "present"
REMATERIALISED = "rematerialised"
REOPENED = "reopened"


def _live(root: Path, rel: str) -> Optional[str]:
    try:
        return kept_work.blob_sha((root / rel).read_bytes())
    except OSError:
        return None


def _lineage(root: Path, predecessor: str) -> list[tuple[str, Path]]:
    """`[(run_id, record_dir)]` from `predecessor` back along `resumed_from`, bounded and cycle-guarded."""
    out: list[tuple[str, Path]] = []
    seen: set[str] = set()
    cur: Optional[str] = predecessor
    while isinstance(cur, str) and cur and cur not in seen and len(out) < requirements_ledger.CARRIED_HOP_CAP:
        seen.add(cur)
        try:
            rdir = record_dir(root, cur)
        except ValueError:
            break
        out.append((cur, rdir))
        cur = (requirements_ledger.read_run(rdir) or {}).get(requirements_ledger.RESUMED_FROM_FIELD)
    return out


def _owner(rel: str, lineage: Sequence[tuple[str, Path]], evicted: Mapping, kept: Mapping) -> Optional[tuple]:
    """`(run_id, record_dir, "evicted"|"kept", recorded blobs)` of the nearest record naming `rel`, else None."""
    for run_id, rdir in lineage:
        entry = evicted[run_id].get(rel)
        if entry is not None:
            return run_id, rdir, "evicted", frozenset((entry["blob"],))
        blobs = kept[run_id].get(rel)
        if blobs:
            return run_id, rdir, "kept", blobs
    return None


def _blob_intact(rdir: Path, blob: str) -> bool:
    try:
        return kept_work.blob_sha((rdir / halt_tree_evict.BLOBS_DIR / blob).read_bytes()) == blob
    except OSError:
        return False


def drop_returns(rdir: Path, rows: Iterable[str]) -> None:
    """Remove `rows` from `rdir`'s `returns.json`, keeping every other entry byte-for-byte; replaced atomically."""
    drop = set(rows)
    path = rdir / row_returns.RETURNS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict) or not drop & set(data):
        return
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(
            json.dumps({r: e for r, e in data.items() if r not in drop}, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        tmp.replace(path)
    except OSError:
        tmp.unlink(missing_ok=True)


def verify(
    root: Path,
    run_id: str,
    predecessor: str,
    inherited_rows: Iterable[str],
    row_writes: Mapping[str, Sequence[str]],
) -> dict[str, str]:
    """`{row: "present" | "rematerialised" | "reopened"}` for each inherited DONE row.

    `present`: every declared write holds its recorded bytes, or no record in `predecessor`'s lineage names it.
    `rematerialised`: a mismatching write was restored from its owning record. `reopened`: a write could not be
    restored (refused, drifted, blob missing or corrupt, or a kept-only record), so the row is removed from
    run `run_id`'s `returns.json` and runs again. Restore runs once per owning record.
    """
    root = Path(root)
    rows = list(inherited_rows)
    lineage = _lineage(root, predecessor)
    evicted = {rid: halt_tree_evict._load(rdir) for rid, rdir in lineage}
    kept = {rid: kept_work.kept_fingerprints(rdir) for rid, rdir in lineage}

    mismatched: dict[str, list[tuple[str, tuple]]] = {}
    reopen: set[str] = set()
    for row in rows:
        for rel in row_writes.get(row) or ():
            owner = _owner(rel, lineage, evicted, kept)
            if owner is None or _live(root, rel) in owner[3]:
                continue
            run, rdir, kind, _blobs = owner
            if kind == "kept" or not _blob_intact(rdir, evicted[run][rel]["blob"]):
                reopen.add(row)
                continue
            mismatched.setdefault(row, []).append((rel, owner))

    restored_owners: set[str] = set()
    for owner in {o[0]: o for pairs in mismatched.values() for _rel, o in pairs}.values():
        run, rdir = owner[0], owner[1]
        if run not in restored_owners:
            restored_owners.add(run)
            halt_tree_evict.restore_for_run(root, rdir, run)

    verdicts: dict[str, str] = {}
    for row in rows:
        if row in reopen:
            verdicts[row] = REOPENED
        elif row in mismatched:
            ok = all(_live(root, rel) in owner[3] for rel, owner in mismatched[row])
            verdicts[row] = REMATERIALISED if ok else REOPENED
        else:
            verdicts[row] = PRESENT
    reopened = [row for row, verdict in verdicts.items() if verdict == REOPENED]
    if reopened:
        drop_returns(record_dir(root, run_id), reopened)
    return verdicts
