"""Record an EM's post-run hand edit of a run-declared path as that run's own latest write print."""

from __future__ import annotations

import json
import time
from pathlib import Path

HAND_EDITS_FILE = "hand-edits.jsonl"
HAND_EDIT_KIND = "em-hand-edit"


def record_hand_edits(root: Path, run_id: str, paths: object, session_id: str = "") -> dict:
    """Print the current blob of each of `paths` into `run_id`'s `write_prints.json` and `print_log.jsonl`, so
    `own_hunk_candidate` reads those bytes as recorded by the run, and append one `HAND_EDIT_KIND` line per
    path to the run's `hand-edits.jsonl` (engine-friction telemetry). A path outside the run's write set, an
    absent file, a non-list `paths` or an unknown run refuses with nothing recorded. Returns
    `{recorded: {path: blob}}` or `{refused: reason}`."""
    from coordinator_core.ops.dispatch_emit import measured_rev, run_write_prints
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
        return {"refused": "hand_edit_paths must be a non-empty list of repo-relative path strings"}
    rd = record_dir(root, run_id)
    if not rd.is_dir():
        return {"refused": f"run {run_id} has no record dir"}
    declared = {run_write_prints._norm(p) for p in measured_rev._run_landing_paths(root, run_id)}
    declared |= {run_write_prints._norm(p) for p in (measured_rev.manifest_declared_paths(root, run_id) or ())}
    keys = [run_write_prints._norm(p) for p in paths]
    outside = sorted(k for k in keys if k not in declared)
    if outside:
        return {"refused": f"{', '.join(outside)}: not in run {run_id}'s declared writes; nothing recorded"}
    missing = sorted(k for k in keys if not (Path(root) / k).is_file())
    if missing:
        return {"refused": f"{', '.join(missing)}: no such file in the tree; nothing recorded"}
    run_write_prints.record(Path(root), run_id, keys)
    blobs = {k: (run_write_prints.read(Path(root), run_id) or {}).get(k) for k in keys}
    with open(rd / HAND_EDITS_FILE, "a", encoding="utf-8", newline="\n") as fh:
        for k in keys:
            fh.write(json.dumps({"kind": HAND_EDIT_KIND, "path": k, "blob": blobs[k], "at": time.time(),
                                 "session_id": session_id}, sort_keys=True) + "\n")
    return {"recorded": blobs}


def blobs(rd: Path, path: str) -> set:
    """Blob shas of `path` an EM recorded as a hand edit in the run dir `rd`. invariant: unlike a print, such a blob
    explains lines even when it equals the tree: the EM asserted those bytes as the run's own."""
    from coordinator_core.ops.dispatch_emit import run_write_prints

    key = run_write_prints._norm(path)
    out: set = set()
    try:
        raw = (Path(rd) / HAND_EDITS_FILE).read_text(encoding="utf-8")
    except OSError:
        return out
    for line in raw.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("kind") == HAND_EDIT_KIND and run_write_prints._norm(str(row.get("path"))) == key:
            if isinstance(row.get("blob"), str) and row["blob"]:
                out.add(row["blob"])
    return out
