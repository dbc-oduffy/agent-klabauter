"""Stamp a run's ``test-leg.json`` with when and on which commit it was measured, and judge a read of it stale.

Unknown is stale: a leg with no stamp, an unreadable stamp, or a stamp the tree has outrun is re-measured, never cited.
The tree outruns a stamp by losing one of the run's own files as tested, not by HEAD moving: other commits leave it fresh.
No git spawn: HEAD, commits and trees are read in-process.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Mapping, Optional

from coordinator_core.git import call_io_scope, commit, git_state
from coordinator_core.ops.dispatch_emit import landing_integrity
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

#: Manifest keys naming the run's own-diff paths, first present wins (the manifest carries `review_declared_paths` today).
OWN_DIFF_KEYS = ("own_diff_paths", "review_declared_paths")


def stamp(result: dict, *, measured_at: str, head_sha: Optional[str]) -> dict:
    """`result` plus `measured_at` (UTC ISO-8601, measurement start) and `head_sha` (the commit measured, or None).

    The caller passes both from `started_stamp`, taken before the run: never HEAD re-read at write time.
    """
    return {**result, "measured_at": measured_at, "head_sha": head_sha}


def started_stamp(repo_root, head_rev: Optional[str]) -> tuple[str, Optional[str]]:
    """`(measured_at, head_sha)` to take BEFORE the leg runs.

    `head_rev` None or "HEAD" measures the working tree's HEAD (read in-process); any other value is the
    full commit sha the leg measures and is stamped as given; a ref name never equals HEAD, so it reads stale.
    """
    measured_at = datetime.now(timezone.utc).isoformat()
    if head_rev is None or head_rev == "HEAD":
        return measured_at, git_state.head_sha(repo_root)
    return measured_at, head_rev


def leg_stamp(record: Optional[Mapping]) -> dict:
    """`{measured_at, head_sha}` of a leg record; each None when absent or not a non-empty string."""
    def field(name: str) -> Optional[str]:
        value = record.get(name) if isinstance(record, Mapping) else None
        return value if isinstance(value, str) and value else None

    return {"measured_at": field("measured_at"), "head_sha": field("head_sha")}


def _epoch(measured_at: str) -> Optional[float]:
    try:
        moment = datetime.fromisoformat(measured_at)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _own_diff_paths(manifest: Optional[Mapping]) -> list[str]:
    if not isinstance(manifest, Mapping):
        return []
    for key in OWN_DIFF_KEYS:
        paths = manifest.get(key)
        if isinstance(paths, list):
            return [p for p in paths if isinstance(p, str) and p]
    return []


#: Message prefix of a ``measured_rev`` candidate commit: HEAD at measure time (its parent) plus the run's files.
_CANDIDATE_PREFIX = "measured-rev "


def _leaf_shas(worktree_root: Path, tree_sha: str, paths) -> Optional[dict]:
    """`{path: blob sha or None when absent}` in `tree_sha`, or None when a tree on the way is unreadable."""
    spine = git_state.read_tree_spine(worktree_root, paths, root_tree_sha=tree_sha)
    if spine is None:
        return None
    out = {}
    for path in paths:
        parent, _, leaf = path.rpartition("/")
        entry = spine.get(parent, {}).get(leaf)
        out[path] = entry[1] if entry is not None else None
    return out


def _lost_own_path(worktree_root: Path, measured_sha: str, current: str, paths) -> Optional[str]:
    """Why commit `current` no longer carries the run's own `paths` as tested on `measured_sha`, or None.

    A path is carried when `current` holds the blob `measured_sha` holds. For a measured-rev candidate the
    blob its parent holds also carries it; for any other commit the worktree's bytes do. Anything unreadable
    is a reason.
    """
    own = sorted({
        p.as_posix() for raw in paths
        if (p := PurePosixPath(raw.replace("\\", "/"))).parts and not p.is_absolute() and ".." not in p.parts
    })
    if not own:
        return "no own paths are on record to compare"
    measured = git_state.read_commit(worktree_root, measured_sha)
    head = git_state.read_commit(worktree_root, current)
    if measured is None or head is None:
        return "a commit to compare is unreadable"
    trees = [measured.tree]
    candidate = measured.message.startswith(_CANDIDATE_PREFIX) and bool(measured.parents)
    if candidate:
        base = git_state.read_commit(worktree_root, measured.parents[0])
        if base is None:
            return "the measured commit's parent is unreadable"
        trees.append(base.tree)
    held = [_leaf_shas(worktree_root, tree, own) for tree in (head.tree, *trees)]
    if any(shas is None for shas in held):
        return "a tree to compare is unreadable"
    now, *tested = held
    for path in own:
        if any(shas[path] == now[path] for shas in tested):
            continue
        if not candidate and now[path] is not None and commit.checkin_blob_sha(worktree_root, path) == now[path]:
            continue
        return f"HEAD no longer carries {path} as tested"
    return None


def _stale_reason(record: Optional[dict], worktree_root: Path, manifest: Optional[Mapping]) -> Optional[str]:
    if record is None:
        return "no test-leg.json for the run"
    stamped = leg_stamp(record)
    if stamped["measured_at"] is None or stamped["head_sha"] is None:
        return "test leg carries no measured_at/head_sha stamp"
    current = git_state.head_sha(worktree_root)
    if current is None:
        return "current HEAD is unreadable"
    if stamped["head_sha"] != current:
        lost = _lost_own_path(worktree_root, stamped["head_sha"], current, _own_diff_paths(manifest))
        if lost is not None:
            return f"test leg measured {stamped['head_sha'][:12]}, HEAD is {current[:12]}: {lost}"
    measured = _epoch(stamped["measured_at"])
    if measured is None:
        return "test leg measured_at is not an ISO-8601 time"
    newest = _newest_write(worktree_root, _own_diff_paths(manifest))
    if newest is not None and newest[0] > measured:
        return f"{newest[1]} was written after the test leg was measured"
    return None


def _newest_write(worktree_root: Path, paths) -> Optional[tuple[float, str]]:
    """`(mtime, path)` of the most recently written of `paths`, or None. A path that no longer exists
    (a deletion) has no mtime and is not seen."""
    newest: Optional[tuple[float, str]] = None
    for rel in paths:
        relative = Path(rel)
        if relative.is_absolute() or ".." in relative.parts:
            continue
        try:
            mtime = (worktree_root / relative).stat().st_mtime
        except OSError:
            continue
        if newest is None or mtime > newest[0]:
            newest = (mtime, rel)
    return newest


#: Engine-written record homes: a landing writes these itself, so their mtime is not an edit of the run's work.
_RECORD_PREFIXES = ("state/", ".coordinator-local/", "docs/plans/")


def _record_nodes(record: Mapping) -> set[str]:
    baseline = record.get("baseline")
    caused = baseline.get("caused") if isinstance(baseline, Mapping) else None
    return {
        landing_integrity.norm_node_id(str(n))
        for raw in (record.get("failing"), caused) if isinstance(raw, list) for n in raw
    }


def _leg_is_this_red(leg: Mapping, verdict: Mapping, nodes) -> bool:
    """True when the red leg record names the same failure as the carried `verdict`."""
    if leg.get("status_after", leg.get("status")) not in ("fail", "error") and not leg.get("failing"):
        return False
    if nodes:
        return {landing_integrity.norm_node_id(n) for n in nodes} <= _record_nodes(leg)
    return verdict.get("tests_failed") in (None, leg.get("tests_failed"))


def red_outrun_by_own_edit(
    worktree_root: Path, run_id: Optional[str], params: Mapping, verdict: Mapping, nodes,
    landed_paths, retest_record: Optional[Path],
) -> Optional[tuple[str, list[str]]]:
    """`(reason, failing nodes)` when the red `verdict` was measured before the last write to one of the
    run's own paths, else None. None also when the measurement time is unknown.

    The time is the verdict's own `measured_at`, else the `test-leg.json` stamp when that leg reports the
    same failure. A failing retest record measured (``measured_at``, else written) after the edit counts.
    Own paths are `landed_paths`, `params.paths` and the manifest's own-diff keys, less engine records.
    A moved HEAD is not an edit.
    """
    root = Path(worktree_root)
    leg = landing_integrity.test_leg_record(root, run_id)
    same = leg is not None and _leg_is_this_red(leg, verdict, nodes)
    stamp_text = verdict.get("measured_at")
    if not (isinstance(stamp_text, str) and stamp_text):
        stamp_text = leg_stamp(leg)["measured_at"] if same else None
    measured = _epoch(stamp_text) if stamp_text else None
    if measured is None:
        return None
    manifest = None
    if run_id:
        try:
            record_dir = root / RECORD_DIR_ROOT / run_id
            raw = call_io_scope.read_bytes(record_dir / "manifest.json")
            manifest = json.loads(raw.decode("utf-8")) if raw is not None else None
        except (OSError, ValueError):
            manifest = None
    declared = params.get("paths")
    own = [
        norm for p in [*(landed_paths or ()), *(declared if isinstance(declared, list) else []),
                       *_own_diff_paths(manifest)]
        if isinstance(p, str)
        and not (norm := p.replace("\\", "/")).startswith(_RECORD_PREFIXES)
        and not norm.endswith(".evidence.yaml")
    ]
    newest = _newest_write(root, own)
    if newest is None or newest[0] <= measured:
        return None
    if retest_record is not None:
        try:
            retest = json.loads(retest_record.read_text(encoding="utf-8"))
            began = retest.get("measured_at")
            at = _epoch(began) if isinstance(began, str) else None
            if retest.get("status") == "fail" and (retest_record.stat().st_mtime if at is None else at) >= newest[0]:
                return None
        except (OSError, ValueError, AttributeError):
            pass
    found = list(nodes)
    if same:
        found += [str(n) for n in leg.get("failing") or ()]
    return f"{newest[1]} was written after it was measured", list(dict.fromkeys(found))


def is_stale(worktree_root, run_id: Optional[str], manifest: Optional[Mapping]) -> Optional[str]:
    """A reason string when the run's test leg was not measured on the work being judged, else None.

    Stale: no leg, no stamp, a moved HEAD that no longer carries an own-diff path as tested (or a moved HEAD
    with no own-diff path on record), or `measured_at` older than the newest mtime of an own-diff path
    (`manifest` `own_diff_paths`, else `review_declared_paths`).
    """
    root = Path(worktree_root)
    return _stale_reason(landing_integrity.test_leg_record(root, run_id), root, manifest)


_UNREAD = object()


def halt_stamp(record_dir, manifest: Optional[Mapping] = None, *, record=_UNREAD) -> dict:
    """`{measured_at, head_sha, current_head, stale}` for the leg in `record_dir` (`<root>/<RECORD_DIR_ROOT>/<run_id>`).

    One leg read, or none when the caller passes the `record` it already read (a dict, or None for no leg);
    a missing leg gives null stamps and `stale: True`. A record dir outside that layout reads as no leg.
    A `manifest` of None is read from the record dir's `manifest.json` (unreadable reads as no manifest), so the
    own-diff mtime check applies to a halt payload built without one.
    """
    record_dir = Path(record_dir)
    if manifest is None:
        try:
            raw = call_io_scope.read_bytes(record_dir / "manifest.json")
            manifest = json.loads(raw.decode("utf-8")) if raw is not None else None
        except (OSError, ValueError):
            manifest = None
    depth = len(Path(RECORD_DIR_ROOT).parts)
    root = record_dir.parents[depth] if len(record_dir.parents) > depth else None
    if root is None:
        record = None
    elif record is _UNREAD:
        record = landing_integrity.test_leg_record(root, record_dir.name)
    stamped = leg_stamp(record)
    current = git_state.head_sha(root) if root is not None else None
    reason = _stale_reason(record, root, manifest) if root is not None else "no test-leg.json for the run"
    return {**stamped, "current_head": current, "stale": reason is not None}
