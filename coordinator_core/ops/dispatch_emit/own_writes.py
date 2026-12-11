"""One notion of "this run's own writes": the paths the run's own-edit journal, its last measurement and its recorded session touches name."""
from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit import measured_rev, own_edit_journal


def _norm(path: str) -> str:
    return str(path).replace("\\", "/")


def _worktree_bytes(root: Path, rel: str) -> "bytes | None":
    target = root / rel
    try:
        return target.read_bytes() if target.is_file() else None
    except OSError:
        return None


def _adopted_in_declared(root: Path, run_id: str, rdir: Path) -> set[str]:
    """Declared-write paths the run's stage baseline recorded (`write_baseline`, `foreign_at_baseline`,
    `session_adopted`), whose worktree bytes (check-in form) differ from HEAD's blob or that HEAD lacks, and that
    no other live run holds: a hunk the run adopted in the tree without editing it. A declared path with no
    baseline record is unknown, not adopted. Reads the manifest, the index and the object store in-process; a
    path whose holders cannot be read is left out."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.git_state import head_blobs
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, review_edits, stranded_sibling
    from coordinator_core.ops.dispatch_emit.halted_record_request import _manifest_doc
    from coordinator_core.ops.dispatch_emit.kept_work import checkin_form

    doc = _manifest_doc(rdir)
    based = {
        _norm(p)
        for key in ("write_baseline", "foreign_at_baseline", "session_adopted")
        for p in (doc.get(key) or ())
        if isinstance(p, str)
    }
    declared = sorted(
        p for p in map(_norm, stranded_sibling._declared_paths(doc))
        if p in based and not review_edits.out_of_worktree(p)
    )
    present = {p: data for p in declared if (data := _worktree_bytes(root, p)) is not None}
    if not present:
        return set()
    heads = head_blobs(root, sorted(present))
    common = resolve_git_common_dir(root)
    differing: list[str] = []
    for rel, data in present.items():
        entry = heads.get(rel)
        obj = read_object(common, entry[1]) if entry and entry[0] in (0o100644, 0o100755) else None
        head = obj[1] if obj is not None and obj[0] == "blob" else None
        form = checkin_form(root, rel, data)
        if head is None or (form if form is not None else data) != head:
            differing.append(rel)
    if not differing:
        return set()
    try:
        siblings = {review_edits.norm(p) for p in review_edits.live_sibling_declared(root, run_id)}
    except Exception:  # noqa: BLE001 -- peers unknown: no path is adopted
        return set()
    out: set[str] = set()
    for rel in differing:
        if rel in siblings:
            continue
        try:
            if co_tenant_owner.owner_of(root, rel, exclude_run_id=run_id).get("run_id"):
                continue
        except Exception:  # noqa: BLE001
            continue
        out.add(rel)
    return out


def paths(repo_root: Path, run_id: str, session_id: str = "") -> frozenset[str]:
    """Forward-slash repo paths `run_id` wrote: every path of its own-edit journal (an entry naming another
    run is not the run's), every path of `measured_rev.touched_paths`, every path an EM admitted to the run
    (`run_add_writes.read`), every baselined declared-write path whose worktree bytes differ from HEAD when no
    other live run holds it (a hunk adopted in the tree unedited), and, when a stage snapshot is readable,
    `review_prep.run_touched_paths`. A source that is absent or unreadable adds nothing; never raises; spawns
    no process. `session_id` narrows the session-touch source as `run_touched_paths` does.

    Evidence is the run's own records plus a byte compare, the rule of `halted_record_eviction._own_measured`."""
    out: set[str] = set()
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        rdir = record_dir(Path(repo_root), run_id)
    except Exception:  # noqa: BLE001 -- an unsafe run id has no record
        return frozenset()
    try:
        for path, rows in own_edit_journal.entries(rdir).items():
            if any(row.get("run_id") in (None, "", run_id) for row in rows):
                out.add(_norm(path))
    except Exception:  # noqa: BLE001 -- the journal is advisory
        pass
    try:
        out.update(_norm(p) for p in measured_rev.touched_paths(Path(repo_root), run_id))
    except Exception:  # noqa: BLE001
        pass
    try:
        from coordinator_core.ops.dispatch_emit import run_add_writes

        out.update(_norm(p) for p in run_add_writes.read([rdir]))
    except Exception:  # noqa: BLE001
        pass
    try:
        out.update(_adopted_in_declared(Path(repo_root), run_id, rdir))
    except Exception:  # noqa: BLE001 -- the byte compare is advisory
        pass
    try:
        from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot

        marker = stage_dirt_snapshot.read_snapshot(rdir)
        if marker is not None:
            from coordinator_core.ops import review_prep  # lazy: review_prep imports this module's consumers

            out.update(_norm(p) for p in review_prep.run_touched_paths(Path(repo_root), run_id, session_id, marker))
    except Exception:  # noqa: BLE001
        pass
    return frozenset(out)
