"""coordinator_core.sidecar_reap — the delete-by-convention sweep over the
subagent-share sidecar homes (DR-091), shared by `coordinator/bin/reap-stale-subagent-sidecars.py`
and the `updatedocs.gates` 11j gate so the gate reaps in-process instead of spawning the CLI.

Deletion gate — session liveness AND/OR an age floor, NEVER `status:` alone:

  1. LIVENESS (per session directory). Each child of a share root is named for the
     requesting lead session; a live session's directory is preserved whole. The
     decision is `session_live()` only — never mtime/pid of the directory for liveness.
  2. AGE FLOOR (per file). A sidecar younger than the floor is preserved.
  3. STATUS can only subtract: `blocked` / `thrashing` are never reaped.

Negative spec: never mutates a sidecar's contents; only deletes whole files that clear
every gate. A file of a kept run (`ops.kept_runs`) is never queued. Tracked sidecars go through one `git rm` + one `git commit`; untracked
ones (everything under the gitignored machinery root) through plain `os.remove`.
"""

from __future__ import annotations

import os
import sys
import time
import uuid
from pathlib import Path as _Path
from typing import Callable, Optional, TextIO

from coordinator_core.git.run import run_git

DEFAULT_AGE_FLOOR_DAYS = 14

#: status: values that NEVER get reaped, regardless of liveness/age.
_STATUS_NEVER_REAP = {"blocked", "thrashing"}

#: Entries under a share root that are not session-id leaves.
_NON_SESSION_DIR_NAMES = {".git", "__pycache__"}

_PROG = "reap-stale-subagent-sidecars.py"


def fm_field(path: str, key: str) -> str:
    """Single-key frontmatter scan (first frontmatter line starting `key:`), quotes stripped."""
    prefix = key + ":"
    val = ""
    try:
        decided, val = _fm_field_from_head(path, prefix)
        if decided:
            return _unquote(val)
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            in_fm = False
            for line in fh:
                # `"---" in line` is the C-speed gate before the strip: most lines are neither fence nor key.
                if not in_fm:
                    if "---" in line and line.strip() == "---":
                        in_fm = True
                    continue
                if line.startswith(prefix):
                    val = line[len(prefix):].strip()
                    break
                if "---" in line and line.strip() == "---":
                    break
    except OSError:
        return ""
    return _unquote(val)


def _unquote(val: str) -> str:
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


_HEAD_BYTES = 4096


def _fm_field_from_head(path: str, prefix: str) -> tuple:
    """`(decided, val)` from one raw read of the file head; `decided` False means scan the whole file.

    A sidecar's frontmatter fits the head, and a raw read skips the text-layer construction that
    dominates the per-file cost. Only complete lines are judged (the last one may be cut by the
    read), so a verdict here is the same one the full scan reaches.
    """
    with open(path, "rb", buffering=0) as fh:
        raw = fh.read(_HEAD_BYTES)
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    at_eof = len(raw) < _HEAD_BYTES
    if not at_eof:
        lines.pop()
    in_fm = False
    for line in lines:
        if not in_fm:
            if "---" in line and line.strip() == "---":
                in_fm = True
            continue
        if line.startswith(prefix):
            return True, line[len(prefix):].strip()
        if "---" in line and line.strip() == "---":
            return True, ""
    return at_eof, ""


def write_pathspec_file(paths: list) -> str:
    """Write `paths` newline-delimited to a unique temp file for `--pathspec-from-file`.

    The argv form of a tracked-reap pathspec list exceeds the ~32KB Windows
    CreateProcess ceiling (WinError 206) at population scale; the file form also
    keeps the tracked reap one atomic commit. Caller owns cleanup.
    """
    from coordinator_core.temp_layout import managed_tempdir

    pathspec_path = os.path.join(
        managed_tempdir(), f"reap-stale-sidecars-pathspec-{os.getpid()}-{uuid.uuid4().hex}.txt"
    )
    with open(pathspec_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(paths) + "\n")
    return pathspec_path


def tracked_paths(repo_root: str, rel_paths: list, *, under) -> set:
    """Which of `rel_paths` are tracked, from ONE `git ls-files` spawn scoped to `under`.

    `under` is keyword-only with no default and takes the WHOLE root set: git accepts
    many pathspecs in one invocation, and a default naming one root silently classified
    every candidate under a second root as untracked. A spawn failure returns the empty
    set for all roots (an unclassifiable path is reaped by plain rm, never `git rm`).
    `git ls-files` echoes POSIX separators even on Windows; both legs compare via
    `.as_posix()` and the result keeps the caller's original strings.
    """
    if not rel_paths:
        return set()
    roots = [under] if isinstance(under, str) else list(under)
    if not roots:
        return set()
    result = run_git(["ls-files", "--", *(_Path(root).as_posix() for root in roots)], cwd=repo_root)
    if result.returncode != 0:
        return set()
    tracked_posix = {line for line in result.stdout.splitlines() if line}
    posix_by_orig = {rel: _Path(rel).as_posix() for rel in rel_paths}
    return {rel for rel, posix in posix_by_orig.items() if posix in tracked_posix}


def _md_files(session_dir: str) -> list:
    """`*.md` regular files directly under `session_dir`, sorted, as `(path, mtime)`.

    One scandir supplies the type and mtime; a file is opened only if it reaches the
    status check.
    """
    out = []
    try:
        with os.scandir(session_dir) as it:
            for entry in it:
                if not entry.name.endswith(".md"):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    out.append((entry.path, entry.stat().st_mtime))
                except OSError:
                    continue
    except OSError:
        return []
    out.sort()
    return out


#: The share-root child keyed by plan/run slug, not session id: no dead owning session exists for it.
_DISPATCH_REPORTS = "dispatch-reports"


def _all_files(root_dir: str) -> list:
    """Every regular file under `root_dir`, recursively, as `(path, mtime)` sorted; symlinks are never followed."""
    out = []
    stack = [root_dir]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            out.append((entry.path, entry.stat(follow_symlinks=False).st_mtime))
                    except OSError:
                        continue
        except OSError:
            continue
    out.sort()
    return out


def _is_status_retained(path: str) -> bool:
    """A `.md` sidecar whose `status:` is blocked/thrashing; any other file is never opened."""
    return path.endswith(".md") and fm_field(path, "status").lower() in _STATUS_NEVER_REAP


def _dispatch_report_groups(files: list, dispatch_dir: str) -> list:
    """Group `files` by the dispatch-reports subdir holding them; a file directly under the dir is its own group."""
    groups: dict = {}
    for f, mtime in files:
        rel = os.path.relpath(f, dispatch_dir)
        head = rel.split(os.sep, 1)[0] if os.sep in rel else rel
        groups.setdefault(head, []).append((f, mtime))
    return [groups[k] for k in sorted(groups)]


def _owner_dir(path: str, roots: list) -> str:
    """The share-root child (session dir or dispatch-reports) holding `path`, '' when under no root."""
    for root in roots:
        rel = os.path.relpath(path, root)
        if not rel.startswith(os.pardir):
            return os.path.join(root, rel.split(os.sep, 1)[0])
    return ""


def prune_empty_dirs(removed: list, roots: list) -> int:
    """Remove each now-empty directory above a removed file, up to (never including) its share-root child.

    Returns the number of directories removed; a non-empty or unremovable directory ends that walk."""
    pruned = 0
    for f in removed:
        owner = _owner_dir(f, roots)
        current = os.path.dirname(f)
        while owner and current != owner and current.startswith(owner + os.sep):
            try:
                os.rmdir(current)
            except OSError:
                break
            pruned += 1
            current = os.path.dirname(current)
    return pruned


class _Keeper:
    """The pass's keep list, opened at the first candidate; `holds` is True for keep."""

    def __init__(self, repo_root: str) -> None:
        self._repo_root = repo_root
        self._pass = None
        self._failed = False

    def holds(self, path: str) -> bool:
        if self._failed:
            return True
        try:
            if self._pass is None:
                from coordinator_core.ops import kept_runs

                self._pass = kept_runs.open_pass(self._repo_root, "sidecar_reap")
            return self._pass.holds(path)
        except Exception as exc:  # noqa: BLE001 -- invariant: an unreadable keep list keeps everything
            self._failed = True
            sys.stderr.write(f"{_PROG}: keep list reader failed, keeping everything: {exc}\n")
            return True

    def report(self) -> None:
        if self._pass is None:
            return
        try:
            self._pass.report()
        except Exception as exc:  # noqa: BLE001 -- a report fault never fails the reap
            sys.stderr.write(f"{_PROG}: keep list report failed: {exc}\n")


def classify_sidecars(
    share_dirs: list,
    session_live: Callable,
    *,
    repo_root: str,
    now: float,
    age_floor_days: int,
    limit: Optional[int] = None,
) -> tuple:
    """The reap decision: `(to_reap, preserved_live, preserved_status, preserved_too_young)`.

    Pure over the filesystem and the injected `session_live` predicate — no git, no
    mutation. Age is tested before status so a young file is never opened; a young
    blocked/thrashing sidecar is therefore counted as too-young, not as status-retained.
    `limit` stops classifying once that many are queued for reaping (counts then undercount).
    """
    to_reap: list = []
    preserved_live_session = 0
    preserved_too_young = 0
    preserved_status = 0
    kept = _Keeper(repo_root)

    for share_dir in share_dirs:
        with os.scandir(share_dir) as it:
            session_entries = sorted((e.name, e.path, e.is_dir()) for e in it)
        for session_id, session_dir, is_dir in session_entries:
            if session_id in _NON_SESSION_DIR_NAMES or not is_dir:
                continue

            files = _all_files(session_dir)
            if session_id == _DISPATCH_REPORTS:
                groups = _dispatch_report_groups(files, session_dir)
            elif session_live(session_id, cwd=repo_root):
                preserved_live_session += len(files)
                continue
            else:
                groups = [[fm] for fm in files]

            for group in groups:
                newest = max(m for _, m in group)
                if session_id == _DISPATCH_REPORTS and max(0.0, (now - newest) / 86400.0) < age_floor_days:
                    preserved_too_young += len(group)
                    continue
                for f, mtime in group:
                    if session_id != _DISPATCH_REPORTS and max(0.0, (now - mtime) / 86400.0) < age_floor_days:
                        preserved_too_young += 1
                        continue
                    if _is_status_retained(f):
                        preserved_status += 1
                        continue
                    if kept.holds(f):
                        continue
                    to_reap.append(f)
                    if limit is not None and len(to_reap) >= limit:
                        kept.report()
                        return to_reap, preserved_live_session, preserved_status, preserved_too_young

    kept.report()
    return to_reap, preserved_live_session, preserved_status, preserved_too_young


#: Minimum seconds between two cadence reaps; the stamp's mtime is the clock.
REAP_INTERVAL_S = 6 * 3600

#: Removals per cadence reap — keeps one hot-path call inside the process budget.
REAP_BATCH_CAP = 500

_STAMP_LEAF = "sidecar-reap.stamp"


def _stamp_path(repo_root: str) -> str:
    from coordinator_core.session.machinery_paths import machinery_root

    return os.path.join(machinery_root(repo_root), _STAMP_LEAF)


def reap_is_due(repo_root: str, *, now: Optional[float] = None, interval_s: float = REAP_INTERVAL_S) -> bool:
    """One `stat`: True when no cadence reap has stamped within `interval_s`. Never raises."""
    now = time.time() if now is None else now
    try:
        return now - os.stat(_stamp_path(repo_root)).st_mtime >= interval_s
    except FileNotFoundError:
        return True
    except Exception:
        return False


def reap_untracked_if_due(
    repo_root: str,
    session_live: Callable,
    *,
    now: Optional[float] = None,
    interval_s: float = REAP_INTERVAL_S,
    batch_cap: int = REAP_BATCH_CAP,
    age_floor_days: int = DEFAULT_AGE_FLOOR_DAYS,
) -> int:
    """Throttled, spawn-free reap of the gitignored share root; returns the count removed.

    Rides the SubagentStart sidecar-provisioning hook (`cater_subagent_start._handler`),
    so the not-due case is one `stat`. Only the machinery share root is touched: it is
    gitignored, so every file there is untracked by construction and plain
    `os.remove` is correct with no git call. The tracked legacy root stays with
    `reap_stale_sidecars`. The stamp is claimed before the scan, so a racing
    peer skips rather than double-scans; any failure returns 0 and never raises.
    A backlog beyond `batch_cap` drains one batch per `interval_s`.
    """
    from coordinator_core.session.machinery_paths import share_root

    now = time.time() if now is None else now
    if not reap_is_due(repo_root, now=now, interval_s=interval_s):
        return 0
    from coordinator_core.ops.records_off_switch import prune_held

    if prune_held(repo_root):
        return 0
    stamp = _stamp_path(repo_root)
    root = share_root(repo_root)
    if not os.path.isdir(root):
        return 0
    try:
        with open(stamp, "a", encoding="utf-8"):
            pass
        os.utime(stamp, (now, now))
        to_reap = classify_sidecars(
            [root], session_live, repo_root=repo_root, now=now, age_floor_days=age_floor_days, limit=batch_cap,
        )[0]
    except OSError:
        return 0

    from coordinator_core.review_trail.sweep_tombstone import record_swept

    by_session: dict = {}
    removed: list = []
    for f in to_reap:
        try:
            os.remove(f)
        except OSError:
            continue
        removed.append(f)
        by_session.setdefault(os.path.basename(_owner_dir(f, [root])), []).append(os.path.relpath(f, repo_root))
    for sid, rels in by_session.items():
        record_swept(repo_root, sid, rels, "sidecar_reap", now)
    prune_empty_dirs(removed, [root])
    return len(removed)


def reap_stale_sidecars(
    repo_root: str,
    session_live: Callable,
    *,
    dry_run: bool = False,
    age_floor_days: int = DEFAULT_AGE_FLOOR_DAYS,
    out: Optional[TextIO] = None,
    err: Optional[TextIO] = None,
) -> int:
    """Run the sweep against `repo_root`; returns the CLI exit code (0 normal, 1 git failure).

    Stdout lines are the CLI's contract (`reaped <path>` per file, then a count line);
    `out`/`err` default to the process streams and let an in-process caller capture them.
    """
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err

    from coordinator_core.session.machinery_paths import share_roots

    share_dirs = [d for d in share_roots(repo_root) if os.path.isdir(d)]
    if not share_dirs:
        print(f"{_PROG}: no subagent-share root exists; nothing to do", file=out)
        return 0

    to_reap, preserved_live_session, preserved_status, preserved_too_young = classify_sidecars(
        share_dirs, session_live, repo_root=repo_root, now=time.time(), age_floor_days=age_floor_days,
    )

    if not to_reap:
        print("nothing to reap", file=out)
        if preserved_live_session:
            print(f"{preserved_live_session} sidecar(s) retained (owning session still live)", file=out)
        if preserved_status:
            print(f"{preserved_status} sidecar(s) retained (status: blocked/thrashing)", file=out)
        if preserved_too_young:
            print(f"{preserved_too_young} sidecar(s) retained (younger than {age_floor_days}-day age floor)", file=out)
        return 0

    rel_by_file = {f: os.path.relpath(f, repo_root) for f in to_reap}
    tracked_rels: set = tracked_paths(
        repo_root,
        list(rel_by_file.values()),
        under=[os.path.relpath(share_dir, repo_root) for share_dir in share_dirs],
    )
    tracked_to_reap = []
    untracked_to_reap = []
    for f in to_reap:
        if rel_by_file[f] in tracked_rels:
            tracked_to_reap.append(f)
        else:
            untracked_to_reap.append(f)

    if dry_run:
        for f in tracked_to_reap:
            print(f"{_PROG}: [dry-run] would reap {f}", file=out)
        for f in untracked_to_reap:
            print(f"{_PROG}: [dry-run] would reap {f} (untracked; plain rm)", file=out)
        print(f"{len(to_reap)} stale subagent-share sidecar(s) would be reaped (dry-run)", file=out)
        if preserved_live_session:
            print(f"{preserved_live_session} sidecar(s) would be retained (owning session still live)", file=out)
        if preserved_status:
            print(f"{preserved_status} sidecar(s) would be retained (status: blocked/thrashing)", file=out)
        if preserved_too_young:
            print(f"{preserved_too_young} sidecar(s) would be retained (younger than {age_floor_days}-day age floor)", file=out)
        return 0

    from coordinator_core.review_trail.sweep_tombstone import record_swept

    def _tombstone(files: list) -> None:
        by_session: dict = {}
        for f in files:
            by_session.setdefault(os.path.basename(_owner_dir(f, share_dirs)), []).append(rel_by_file[f])
        for sid, rels in by_session.items():
            record_swept(repo_root, sid, rels, "sidecar_reap", time.time())

    for f in untracked_to_reap:
        try:
            os.remove(f)
        except OSError:
            pass
        else:
            _tombstone([f])
        print(f"reaped {f} (untracked, plain rm)", file=out)
    prune_empty_dirs(untracked_to_reap, share_dirs)

    if tracked_to_reap:
        tracked_rel = [os.path.relpath(f, repo_root) for f in tracked_to_reap]
        pathspec_file = write_pathspec_file(tracked_rel)
        try:
            rm_res = run_git(["rm", "-q", f"--pathspec-from-file={pathspec_file}"], cwd=repo_root)
            if rm_res.timed_out:
                err.write(f"{_PROG}: git rm timed out\n")
                return 1
            if rm_res.returncode != 0:
                err.write(rm_res.stderr)
                return rm_res.returncode
            _tombstone(tracked_to_reap)

            commit_msg = f"reap {len(tracked_to_reap)} stale subagent-share sidecar(s)"
            commit_res = run_git(
                ["commit", "-q", "-m", commit_msg, f"--pathspec-from-file={pathspec_file}"],
                cwd=repo_root,
            )
            if commit_res.timed_out:
                err.write(
                    f"{_PROG}: git commit timed out after git rm — "
                    f"{len(tracked_to_reap)} sidecar(s) staged for deletion, not committed:\n"
                )
                for f in tracked_to_reap:
                    err.write(f"  {f}\n")
                return 1
            if commit_res.returncode != 0:
                err.write(
                    f"{_PROG}: git commit failed after git rm — "
                    f"{len(tracked_to_reap)} sidecar(s) staged for deletion, not committed:\n"
                )
                for f in tracked_to_reap:
                    err.write(f"  {f}\n")
                return commit_res.returncode
        finally:
            try:
                os.remove(pathspec_file)
            except OSError:
                pass
        for f in tracked_to_reap:
            print(f"reaped {f}", file=out)
        prune_empty_dirs(tracked_to_reap, share_dirs)

    print(f"{len(to_reap)} stale subagent-share sidecar(s) reaped", file=out)
    if preserved_live_session:
        print(f"{preserved_live_session} sidecar(s) retained (owning session still live)", file=out)
    if preserved_status:
        print(f"{preserved_status} sidecar(s) retained (status: blocked/thrashing)", file=out)
    if preserved_too_young:
        print(f"{preserved_too_young} sidecar(s) retained (younger than {age_floor_days}-day age floor)", file=out)
    return 0
