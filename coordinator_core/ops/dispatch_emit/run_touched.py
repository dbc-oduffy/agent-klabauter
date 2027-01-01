"""
coordinator_core.ops.dispatch_emit.run_touched -- the paths one run itself touched.

Purpose: the terminal commit admits undeclared dirt only when it sits in this set, so a
sibling run of the same session in a shared directory is never staged.

Invariant: reads only inputs the commit already holds (request, inline review, run
artifacts); never consults session claims. Stdlib only at module top so the terminal
commit's cold-import pin is unaffected.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Iterable, Optional

if TYPE_CHECKING:
    from coordinator_core.ops.dispatch_emit.commit_request import CommitRequest


def _norm(path: object) -> Optional[str]:
    if not isinstance(path, str) or not path:
        return None
    return path.replace("\\", "/")


TOUCHED_FILE = "touched.json"


def write_touched_json(root: object, run_id: object) -> Optional[str]:
    """Write `touched.json` (`{"run_id", "paths"}`, paths sorted) into the run's record dir: the run's own-delta index
    paths, declared, written, adopted and recorded, never its snapshot entries. One atomic replace. Returns the file's
    path, or None when the run has no record dir or the index or write failed (logged to stderr, never raised): a
    failed pointer never fails the commit. Not `touched_paths`, which is the commit's admission set."""
    import json
    import sys
    from pathlib import Path

    if not isinstance(run_id, str) or not run_id:
        return None
    try:
        from coordinator_core.atomic_replace import atomic_write_bytes
        from coordinator_core.ops.dispatch_emit import clean_overlay_verify
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        home = record_dir(Path(str(root)), run_id)
        # invariant: checked before the index read, which seeds (and so creates) the record dir.
        if not home.is_dir():
            return None
        paths = clean_overlay_verify.own_touched_paths(Path(str(root)), run_id)
        target = home / TOUCHED_FILE
        doc = {"run_id": run_id, "paths": paths}
        atomic_write_bytes(target, (json.dumps(doc, indent=1, sort_keys=True) + "\n").encode("utf-8"))
        return str(target)
    except Exception as exc:  # noqa: BLE001 -- the pointer is advisory
        print(f"[terminal-commit] advisory: {TOUCHED_FILE} not written for {run_id}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None


def touched_paths(
    request: "CommitRequest",
    inline_review: Optional[dict],
    artifact_paths: Iterable[str] = (),
) -> frozenset:
    """Repo-relative forward-slash paths THIS run touched: every chunk's non-empty
    ``report``, every string in ``inline_review["prep"]["slice_files"]`` when that is a
    list, and ``artifact_paths``. Malformed input contributes nothing and never raises.
    Unlike ``terminal_commit._reviewed_files_if_passed`` it does not require a passing review:
    a run's touched files are touched whether or not the review passed."""
    found: set = set()
    for chunk in getattr(request, "chunks", None) or ():
        found.add(_norm(getattr(chunk, "report", "")))
    prep = inline_review.get("prep") if isinstance(inline_review, dict) else None
    files = prep.get("slice_files") if isinstance(prep, dict) else None
    if isinstance(files, list):
        found.update(_norm(f) for f in files)
    try:
        found.update(_norm(p) for p in artifact_paths or ())
    except TypeError:
        pass
    found.discard(None)
    return frozenset(found)
