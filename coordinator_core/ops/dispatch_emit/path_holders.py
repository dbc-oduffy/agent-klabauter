"""``dispatch.path_holders``: which runs hold a path, computed from the ``release_halted_path`` hold truth.

Params: ``{"paths": [str], "own_run_id"?: str}``. Reply: ``{ok: true, holders: {path: [run_id]}}``; a path no run
holds maps to ``[]``. A run counts as a holder only when ``release_halted_path.hold_reason`` answers None for it
(a landed, superseded, released or never-withheld run never does) and its id has a run-id shape, so a bucket token
such as ``withheld`` is never named. Candidates are the halted-withheld index entries and the live declaring runs
of ``halted_record_commit.claimant_runs``. Read-only: no write, no spawn, no git call.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, Optional

from coordinator_core.ipc import register_op

OP_NAME = "dispatch.path_holders"
_RUN_ID_SHAPE = re.compile(r"^(?:ask|warp)-.*\d{8}T\d{6}-[0-9a-f]{6}\Z")


def _norm(path: object) -> str:
    text = str(path or "").replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def held_by(root: Path, paths: Iterable[str], *, own_run_ids: Iterable[str] = ()) -> dict:
    """`{path: sorted run ids}` of the runs that hold each of `paths` per `release_halted_path.hold_reason`,
    leaving out `own_run_ids` and any id that is not run-id shaped. A path with no holder maps to `[]`.
    Never raises: an unreadable source names no holder."""
    wanted = [p for p in dict.fromkeys(p for p in (paths or ()) if isinstance(p, str) and p)]
    out: dict = {p: [] for p in wanted}
    try:
        own = {r for r in (own_run_ids or ()) if isinstance(r, str)}
        candidates: dict = {p: set() for p in wanted}
        by_norm: dict = {}
        for p in wanted:
            by_norm.setdefault(_norm(p), []).append(p)
        try:
            from coordinator_core.ops.dispatch_emit import halted_withheld_index

            for run_id, entry in halted_withheld_index.entries(Path(root)).items():
                for norm in {_norm(x) for x in tuple(entry.paths) + tuple(entry.declared)} & by_norm.keys():
                    for p in by_norm[norm]:
                        candidates[p].add(run_id)
        except Exception:  # noqa: BLE001 -- an unreadable index names no halted holder
            pass
        try:
            from coordinator_core.ops.dispatch_emit import halted_record_commit

            for p, runs in halted_record_commit.claimant_runs(Path(root), "", wanted).items():
                for run_id, stage in runs.items():
                    if stage != "halted":
                        candidates[p].add(run_id)
        except Exception:  # noqa: BLE001 -- an unreadable claim scan names no live holder
            pass
        from coordinator_core.ops.dispatch_emit import release_halted_path

        for p in wanted:
            out[p] = sorted(
                r for r in candidates[p]
                if r not in own and _RUN_ID_SHAPE.match(r) and release_halted_path.hold_reason(Path(root), r, p) is None
            )
    except Exception:  # noqa: BLE001 -- the reply stays complete over every asked path
        pass
    return out


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.path_holders": the held run ids per path; read-only."""
    if repo_root is None:
        return {"ok": False, "error": f"{OP_NAME} requires repo_root"}
    from coordinator_core.lifecycle import main_worktree_root

    p = params if isinstance(params, dict) else {}
    paths = p.get("paths")
    if not isinstance(paths, list) or not all(isinstance(x, str) for x in paths):
        return {"ok": False, "error": "paths must be a list of strings; pass {\"paths\": [\"<repo-relative path>\"]}"}
    own = p.get("own_run_id")
    return {
        "ok": True,
        "holders": held_by(main_worktree_root(Path(repo_root)), paths, own_run_ids=(own,) if isinstance(own, str) and own else ()),
    }
