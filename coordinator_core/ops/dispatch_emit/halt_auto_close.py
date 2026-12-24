"""Close a halted run's marker once every withheld path's own-delta blob is HEAD's blob.

The unlanded-ask sweep's detector: `candidate_paths`, a zero-spawn blob precheck against HEAD's tree, then
one landing-sha `git log` and one `dispatch.record_halted_run_landed` call for a run that passes it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional

_FULL_SHA = re.compile(r"[0-9a-f]{40}")


def _norm(path: str) -> str:
    return path.replace("\\", "/")


def _withheld_paths(record_dir: Path) -> list:
    """The paths the halt withheld, normalised, read as `dispatch.record_halted_run_landed` reads them."""
    from coordinator_core.ops.dispatch_emit import halted_run

    return sorted({_norm(p) for p in halted_run.halted_withheld_strict(record_dir) if p})


def _own_delta_blobs(root: Path, run_id: str) -> dict:
    """`{path: blob sha}` of the run's own-delta record. {} (nothing provable) when the record is absent or
    unreadable, names an `unlandable` path (run work no blob stands for), or holds an entry with no blob or
    one equal to its own `base`."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE

    try:
        doc = json.loads((record_dir(root, run_id) / WITHHELD_OWN_DELTA_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    paths = doc.get("paths") if isinstance(doc, dict) else None
    if not isinstance(paths, dict) or doc.get("unlandable"):
        return {}
    out: dict = {}
    for path, spec in paths.items():
        blob = spec.get("blob") if isinstance(spec, dict) else None
        if not isinstance(blob, str) or not blob or blob == spec.get("base"):
            return {}
        out[_norm(path)] = blob
    return out


def _landing_shas(root: Path, run_id: str, paths: list) -> list:
    """The newest commit between the run's base and HEAD naming each of `paths`, distinct, newest first.
    One `git log` spawn for all paths; [] when any path has no naming commit or the log is unreadable."""
    from coordinator_core.git.run import run_git
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract

    base = ask_fanout_contract.pinned_run_base(root, run_id)
    if not base:
        return []
    done = run_git(
        ["-c", "core.quotepath=false", "log", "--format=%H", "--name-only", "--no-renames",
         f"{base}..HEAD", "--", *paths],
        cwd=str(root),
    )
    if done.returncode != 0:
        return []
    newest: dict = {}
    current = None
    for line in done.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        if _FULL_SHA.fullmatch(line):
            current = line
        elif current is not None:
            newest.setdefault(_norm(line), current)
    if any(p not in newest for p in paths):
        return []
    return list(dict.fromkeys(newest[p] for p in paths))


def candidate_paths(root: Path, run_id: str) -> list:
    """The withheld paths of a halted run when HEAD holds every own-delta path at its recorded blob, else [].

    Zero spawns. [] for no `halted` marker, no withheld path, a withheld path with no recorded blob, any
    recorded path (withheld or kept) HEAD holds differently, or any unreadable input. Never raises.
    """
    try:
        from coordinator_core.git.git_state import head_blobs
        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        root = Path(root)
        marker = halted_run.read_strict(record_dir(root, run_id))
        if not marker or marker.get("status") != halted_run.STATUS_HALTED:
            return []
        withheld = _withheld_paths(record_dir(root, run_id))
        blobs = _own_delta_blobs(root, run_id)
        if not withheld or any(p not in blobs for p in withheld):
            return []
        heads = head_blobs(root, sorted(blobs))
        if any(p not in heads or heads[p][1] != blob for p, blob in blobs.items()):
            return []
        return withheld
    except Exception:  # noqa: BLE001 -- an unreadable input proves nothing landed
        return []


def close_if_landed(root: Path, run_id: str, plan: Optional[str] = None) -> Optional[dict]:
    """Record `run_id`'s halt marker landed when `candidate_paths` holds and a commit since the run's base
    names every withheld path.

    None when the run is not a candidate (fail-closed; a path touch alone never counts) or a row of `plan`, or of
    the plan its halt marker names, is still open: such a run stays halted. Otherwise
    `{"run_id", "sha", "recorded", "error"?}` from one `halted_run_landed._handler({"run_id", "shas"})` call;
    a refusal leaves the marker halted and never raises.
    """
    root = Path(root)
    withheld = candidate_paths(root, run_id)
    if not withheld:
        return None
    try:
        shas = _landing_shas(root, run_id, withheld)
    except Exception:  # noqa: BLE001 -- an unreadable log proves nothing landed
        return None
    if not shas:
        return None
    try:
        from coordinator_core.ops.dispatch_emit import halted_run, halted_run_landed
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        named = (halted_run.read_strict(record_dir(root, run_id)) or {}).get("plan")
        if any(halted_run_landed._unlanded_plan_rows(root, p, shas[0], shas, strict=True) for p in {plan, named} if p):
            return None
    except Exception:  # noqa: BLE001 -- an unreadable plan may still have open rows
        return None
    try:
        from coordinator_core.ops.dispatch_emit import halted_run_landed

        reply = halted_run_landed._handler({"run_id": run_id, "shas": shas}, repo_root=root)
    except Exception as exc:  # noqa: BLE001 -- the sweep never raises on a refused close
        return {"run_id": run_id, "sha": shas[0], "recorded": False, "error": f"{type(exc).__name__}: {exc}"}
    if isinstance(reply, dict) and reply.get("ok") is True:
        sha = reply.get("sha")
        return {"run_id": run_id, "sha": sha if isinstance(sha, str) and sha else shas[0], "recorded": True}
    error = reply.get("error") if isinstance(reply, dict) else None
    return {"run_id": run_id, "sha": shas[0], "recorded": False, "error": str(error or "refused")}
