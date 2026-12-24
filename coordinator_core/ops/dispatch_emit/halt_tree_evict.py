"""Record a halt's run-owned bytes in the halted record; the working tree is never written.

Bytes live at `<record_dir>/withheld-blobs/<blob sha1>`, indexed by `<record_dir>/evicted.json`:
`{path: {"blob": sha1, "head": sha1, "base": sha1 | null}}`. `head` is the blob sha the halt commit's tree carries for the path
(HEAD's blob for a withheld path; null: untracked), not the working-tree bytes; `base` is the path's HEAD blob at
eviction (null: untracked), the bytes the own delta was taken against. Other live runs read the tree, so a halt
resets nothing. An entry written by an older halt may carry `head: null` or a `base` (the tree was reset):
`restore` and `restore_own_delta` still put those back. Blob shas come from `kept_work.blob_sha`. In process.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from coordinator_core.ops.dispatch_emit import tree_write_fence
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.session.declared_writes import declare_write

EVICTED_FILE = "evicted.json"
BLOBS_DIR = "withheld-blobs"


def _load(record_dir: Path) -> dict:
    try:
        data = json.loads((Path(record_dir) / EVICTED_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        p: e
        for p, e in data.items()
        if isinstance(e, dict)
        and isinstance(e.get("blob"), str)
        and (e.get("head") is None or isinstance(e.get("head"), str))
    }


def _read(root: Path, rel: str) -> bytes | None:
    try:
        return (Path(root) / rel).read_bytes()
    except OSError:
        return None


def evict(
    root: Path, record_dir: Path, paths: Sequence[str], *, committed_heads: dict[str, str | None] | None = None
) -> dict:
    """Copy each path's tree bytes into `record_dir` and write `evicted.json`; the tree is not touched.

    A path whose tree file is gone is skipped; a re-halt of a path replaces its entry with the bytes
    now in the tree. `head` is `committed_heads[rel]` when given, else the path's HEAD blob (None:
    untracked): the blob the halt commit's tree carries for a withheld path. Returns the mapping.
    """
    root, record_dir = Path(root), Path(record_dir)
    index = _load(record_dir)
    blobs = record_dir / BLOBS_DIR
    heads = _current_heads(root, list(paths)) if paths else {}
    stamped = committed_heads if committed_heads is not None else heads
    for rel in paths:
        data = _read(root, rel)
        if data is None:
            continue
        sha = blob_sha(data)
        blobs.mkdir(parents=True, exist_ok=True)
        blob_path = blobs / sha
        blob_path.write_bytes(data)
        declare_write(blob_path)
        index[rel] = {"blob": sha, "head": stamped.get(rel), "base": heads.get(rel)}
    if index:
        _write_index(record_dir, index)
    return index


def _write_index(record_dir: Path, index: dict) -> None:
    record_dir.mkdir(parents=True, exist_ok=True)
    index_path = record_dir / EVICTED_FILE
    index_path.write_text(json.dumps(index, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    declare_write(index_path)


def restamp_heads(record_dir: Path, heads: dict[str, str | None]) -> list[str]:
    """Set each indexed path's `head` to `heads[path]` (None: untracked); rewrite `evicted.json` only when
    one changed. A path absent from `heads` or from the index is left alone. Returns the changed paths, sorted."""
    record_dir = Path(record_dir)
    index = _load(record_dir)
    changed = sorted(rel for rel, entry in index.items() if rel in heads and entry.get("head") != heads[rel])
    if not changed:
        return []
    for rel in changed:
        index[rel] = {**index[rel], "head": heads[rel]}
    _write_index(record_dir, index)
    return changed


def _current_heads(root: Path, paths: Sequence[str]) -> dict[str, str]:
    """`{path: HEAD blob sha}` for the tracked `paths`, one batched in-process read; unreadable: empty."""
    from coordinator_core.git import git_state

    try:
        return {p: sha for p, (_mode, sha) in git_state.head_blobs(root, list(paths)).items()}
    except Exception:  # noqa: BLE001 - an unreadable HEAD makes every head None, which fences
        return {}


def restore(
    root: Path,
    record_dir: Path,
    *,
    owned_paths: Iterable[str] | None = None,
    run_id: str | None = None,
) -> dict:
    """Write evicted bytes back to the tree; idempotent.

    A path is written only while the tree still holds the recorded HEAD bytes (absent when `head`
    is null); otherwise the tree is left untouched and the path is reported as `restore-drift`.
    A path outside `owned_paths` (the record run's write set; None or empty owns nothing), or whose
    recorded `head` is no longer HEAD's blob, is not written: it is returned under `refused` and
    recorded through `tree_write_fence.record_refusal`. An entry carrying `base` (the tree kept
    foreign hunks) is written as `live_write_guard.merge_or_refuse` output, or refused the same way.
    Returns `{"restored": [paths], "drift": {path: "restore-drift"}, "refused": {path: reason}}`.
    No `evicted.json`: all empty.
    """
    root, record_dir = Path(root), Path(record_dir)
    restored: list[str] = []
    drift: dict[str, str] = {}
    refused: dict[str, str] = {}
    index = _load(record_dir)
    heads = _current_heads(root, list(index)) if index else {}
    for rel, entry in sorted(index.items()):
        current = _read(root, rel)
        current_sha = None if current is None else blob_sha(current)
        if current_sha == entry["blob"]:
            continue
        if current_sha != entry["head"]:
            drift[rel] = "restore-drift"
            continue
        try:
            data = (record_dir / BLOBS_DIR / entry["blob"]).read_bytes()
        except OSError:
            drift[rel] = "restore-drift"
            continue
        if blob_sha(data) != entry["blob"]:
            drift[rel] = "restore-drift"
            continue
        reason = tree_write_fence.check_tree_write(
            rel, owned_paths=owned_paths, base_blob=entry.get("base", entry["head"]), head_blob=heads.get(rel)
        )
        if reason:
            refused[rel] = reason
            tree_write_fence.record_refusal(record_dir, rel, reason, run_id)
            continue
        if "base" in entry:
            # The tree holds HEAD plus kept foreign hunks: write the merge, never the bare blob.
            from coordinator_core.ops.dispatch_emit import live_write_guard

            merged, refusal = live_write_guard.merge_or_refuse(root, run_id, rel, data)
            if refusal:
                refused[rel] = refusal
                tree_write_fence.record_refusal(record_dir, rel, refusal, run_id)
                continue
            data = merged
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        restored.append(rel)
    return {"restored": restored, "drift": drift, "refused": refused}


def restore_for_run(root: Path, record_dir: Path, run_id: str) -> dict:
    """`restore` fenced to run `run_id`'s own write set (`run_write_set`, no own session)."""
    from coordinator_core.ops.dispatch_emit import run_write_set

    owned = run_write_set.run_write_set(Path(root), run_id, "")
    return restore(root, record_dir, owned_paths=owned, run_id=run_id)


OWN_EDIT_SUPERSEDED = "own-edit-superseded"


def _holds_own_edits(root: Path, record_dir: Path, rel: str, current: bytes, head_sha: str | None, common) -> bool:
    """True when `current` is HEAD's `rel` plus exactly the run's journaled edits (its own-edits.jsonl)."""
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit import own_edit_journal
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form

    path_entries = own_edit_journal.entries(record_dir).get(own_edit_journal.norm_path(rel))
    if not path_entries:
        return False
    head = None
    if head_sha is not None:
        if common is None:
            return False
        obj = read_object(common, head_sha)
        if obj is None or obj[0] != "blob":
            return False
        head = obj[1]
    image, _unapplied = own_edit_journal.replay_path(rel, head, path_entries, root=root)
    if image is None:
        return False
    return current.replace(b"\r\n", b"\n") == image or _image_form(root, rel, current, head) == image


HEAD_SUPERSEDED = "head-superseded"
_UNKNOWN_BASE = object()


def _record_base(root: Path, run_id: str, rel: str, entry: dict) -> Any:
    """The blob sha (None: absent) the record's own delta was taken against, or `_UNKNOWN_BASE`.

    Order: the entry's `base`; its `head` when that differs from `blob`; the run's `write_baseline` for `rel`."""
    if "base" in entry:
        return entry["base"]
    if entry["head"] != entry["blob"]:
        return entry["head"]
    from coordinator_core.ops.dispatch_emit import halted_hunk_attribution

    try:
        baseline = halted_hunk_attribution._baseline(root, run_id)
    except Exception:  # noqa: BLE001 - an unreadable manifest leaves the base unknown, which writes nothing
        return _UNKNOWN_BASE
    key = halted_hunk_attribution._norm(rel)
    if baseline is None or key not in baseline:
        return _UNKNOWN_BASE
    return baseline[key]


def _drop_superseded(record_dir: Path, rel: str) -> None:
    """Remove `rel` from `evicted.json` and the `withheld-own-delta.json` sidecar: HEAD already supersedes it."""
    from coordinator_core.atomic_replace import atomic_write_bytes
    from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE

    record_dir = Path(record_dir)
    for name, rows_of in ((EVICTED_FILE, lambda doc: doc), (WITHHELD_OWN_DELTA_FILE, lambda doc: doc.get("paths"))):
        path = record_dir / name
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rows = rows_of(doc) if isinstance(doc, dict) else None
        if not isinstance(rows, dict) or rel not in rows:
            continue
        del rows[rel]
        atomic_write_bytes(path, (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8"))
        declare_write(path)


def restore_own_delta(root: Path, record_dir: Path, run_id: str) -> dict:
    """Restore only the halt's HEAD-plus-own-delta image, never its raw parked image.

    A path whose bytes are HEAD plus this run's own journaled edits reports `own-edit-superseded` and is left
    as is. The own delta is written only while the path still holds the record base (entry `base`, else the
    recorded `head`, else the run's `write_baseline`); a base nobody recorded reports `skipped`
    (`unknown-base`). A path holding HEAD's bytes while HEAD differs from the base reports `head-superseded`,
    is left as is and its record is dropped; any other moved path reports `skipped` (`restore-drift` or
    `older-than-head`) and is never written over."""
    from coordinator_core.atomic_replace import atomic_write_bytes
    from coordinator_core.git import git_state
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit import live_write_guard, run_write_set
    from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE

    index = _load(record_dir)
    result: dict[str, dict] = {}
    if not index:
        return result
    try:
        sidecar = json.loads((record_dir / WITHHELD_OWN_DELTA_FILE).read_text(encoding="utf-8"))
        deltas = sidecar.get("paths", {}) if isinstance(sidecar, dict) else {}
    except (OSError, ValueError):
        deltas = {}
    owned = run_write_set.run_write_set(root, run_id, "")
    try:
        heads = {p: sha for p, (_mode, sha) in git_state.head_blobs(root, list(index)).items()}
    except (OSError, ValueError):
        return {p: {"status": "skipped", "reason": "unreadable-head"} for p in index}
    common = resolve_git_common_dir(root)
    union = None
    for rel, entry in sorted(index.items()):
        target = root / rel
        delta = deltas.get(rel) if isinstance(deltas, dict) else None
        oid = delta.get("blob") if isinstance(delta, dict) else None
        payload: Optional[bytes] = None
        try:
            held_early = blob_sha(target.read_bytes())
        except OSError:
            held_early = None
        if held_early is not None and held_early == entry["blob"]:
            result[rel] = {"status": "already-restored"}
            continue
        if not (isinstance(oid, str) and len(oid) == 40 and all(c in "0123456789abcdef" for c in oid)):
            if union is None:
                from coordinator_core.ops.dispatch_emit.refire_own_delta_union import own_delta_union

                union = own_delta_union(root, run_id)
            # A path only ``evicted.json`` names holds the parked raw image: that is a missing delta, not a refusal.
            if rel in union.refused and union.refused[rel].source != "evicted":
                result[rel] = {"status": "skipped", "reason": f"refire-own-delta-refused: {union.refused[rel].reason}"}
                continue
            image = union.paths[rel].image if rel in union.paths else None
            if image is not None:
                payload, oid = image, blob_sha(image)
        settled_oid = oid if isinstance(oid, str) else entry["blob"]
        try:
            held = blob_sha(target.read_bytes())
        except OSError:
            held = None
        if held is not None and held == settled_oid:
            result[rel] = {"status": "already-restored"}
            continue
        # The fence compares HEAD with itself (no base from the entry's `head`); the `restore-drift` check
        # below carries the guard.
        try:
            on_disk = target.read_bytes()
        except OSError:
            on_disk = None
        if on_disk is not None and _holds_own_edits(root, record_dir, rel, on_disk, heads.get(rel), common):
            result[rel] = {"status": OWN_EDIT_SUPERSEDED}
            continue
        base = _record_base(root, run_id, rel, entry)
        base_known = base is not _UNKNOWN_BASE
        head_sha = heads.get(rel)
        on_disk_sha = None if on_disk is None else blob_sha(on_disk)
        if (
            base_known and on_disk_sha is not None and on_disk_sha == head_sha and base != head_sha
            and tree_write_fence.check_tree_write(rel, owned_paths=owned, base_blob=None, head_blob=None) is None
        ):
            _drop_superseded(record_dir, rel)
            result[rel] = {"status": HEAD_SUPERSEDED}
            continue
        reason = tree_write_fence.check_tree_write(
            rel, owned_paths=owned, base_blob=head_sha, head_blob=head_sha,
        )
        if not reason and (target.resolve() != target.absolute() or not target.resolve().is_relative_to(root.resolve())):
            reason = "outside-own-paths"
        if not reason and (not isinstance(oid, str) or len(oid) != 40 or any(c not in "0123456789abcdef" for c in oid)):
            reason = "missing-own-delta"
        if not reason:
            try:
                current = target.read_bytes()
            except FileNotFoundError:
                current = None
            except OSError:
                result[rel] = {"status": "skipped", "reason": "unreadable-worktree"}
                continue
            current_sha = None if current is None else blob_sha(current)
            if current_sha == oid:
                result[rel] = {"status": "already-restored"}
                continue
            if not base_known:
                reason = "unknown-base"
            elif current_sha != base:
                reason = "restore-drift"
            elif base != head_sha:
                reason = tree_write_fence.OLDER_THAN_HEAD
        if not reason:
            obj = ("blob", payload) if payload is not None else read_object(common, oid)
            if obj is None or obj[0] != "blob" or blob_sha(obj[1]) != oid:
                reason = "missing-own-delta"
            else:
                reason = live_write_guard.check_live_write(root, run_id, rel, obj[1])
                if not reason:
                    # Trap: no lock spans check and replace; a foreign write in that gap must survive.
                    try:
                        latest = target.read_bytes()
                    except FileNotFoundError:
                        latest = None
                    except OSError:
                        latest = Ellipsis
                    if latest != current:
                        result[rel] = {"status": "skipped", "reason": "restore-drift"}
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write_bytes(target, obj[1])
                    declare_write(target)
                    if target.read_bytes() != obj[1]:
                        result[rel] = {"status": "skipped", "reason": "restore-drift"}
                        continue
                    result[rel] = {"status": "restored"}
                    continue
        result[rel] = {"status": "skipped", "reason": reason}
    return result
