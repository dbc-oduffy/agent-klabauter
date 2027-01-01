"""coordinator_core.ops.prune_claude_temp — prune stale Claude Code per-session
temp dirs under `<tempdir>/claude/<project>/<session>`.

Run detached (`spawn_detached`) by the SessionStart async dispatcher; also runnable
as `python prune_claude_temp.py [session_id] [repo_root] [--drain] [--trigger NAME]`. A session dir is
deleted only when nothing inside it (nor the dir itself) was modified within
`RETENTION_DAYS`. A stamp file throttles real runs (machine-local `temp_prune.throttle_hours`,
default 15min); the coordinator Temp roots use idle age `temp_prune.coordinator_idle_hours` (default
4h). Never raises.

With a repo root, also prunes the repo's gitignored scratch spaces (`REPO_SPACES`) at
unit depth 1: symlinks and junctions are never followed or deleted through, and any
unit containing a git-tracked path or a git repository is kept, as is one
`state/scratch-keep.yaml` names. A held repo (`records_off_switch`) keeps all of them.

Also prunes the fleet root and the repo's coordinator root (`temp_layout`) by mtime
age, plus a top-level pass over the system Temp dir for legacy coordinator names and
empty `.tmpXXXXXX` dirs. All passes share a process-time budget; a pass that stops on
it leaves its stamp unwritten and records a `.prune-cursor` the next run resumes after.
`--drain` ignores budget and throttle.

Every removal is recorded through `DeletionJournal` first: the repo's log for paths under the
repo, the settings-home log otherwise. `<repo>/scratch/codex-home` and `codex-tmp` are kept while
a Codex worker runs in the repo. The journal may spawn one `git grep` for deletions under scratch.

Every removal first asks the box-wide keep lists (`ops.kept_runs`), opened only at the first candidate.
"""

from __future__ import annotations

import fnmatch
import os
import re
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Sequence

from coordinator_core.ops.unique_git_work import holds_repository
from coordinator_core.temp_layout import (
    FLEET_DIRNAME,
    coordinator_temp_root,
    fleet_temp_root,
    is_legacy_top_level,
)

if TYPE_CHECKING:
    from coordinator_core.ops.deletion_journal import DeletionJournal

GENERATES = []

RETENTION_DAYS = 7
KEY_THROTTLE_HOURS = "temp_prune.throttle_hours"
DEFAULT_THROTTLE_HOURS = 0.25
KEY_COORDINATOR_IDLE_HOURS = "temp_prune.coordinator_idle_hours"
DEFAULT_COORDINATOR_IDLE_HOURS = 4
STAMP_NAME = ".prune-stamp"
CURSOR_NAME = ".prune-cursor"
_SHARE_SPACE = ".coordinator-local/subagent-share"
_SIDECAR_SPACE = ".coordinator-local/workflow-sidecars"
REPO_SPACES = (_SHARE_SPACE, _SIDECAR_SPACE, "scratch", "tasks")  # owner-keyed first: scratch alone can spend the shared budget
#: Owner-keyed repo spaces -> whether an unmarked unit is named for its owning session. Their units
#: are deleted when the owner is provably gone and idle past `OWNER_FLOOR_HOURS`; a unit with no
#: determinable owner keeps the `RETENTION_DAYS` age bar.
OWNER_SPACES = {_SHARE_SPACE: True, _SIDECAR_SPACE: False}
OWNER_FLOOR_HOURS = 24
STALL_DUMPS_DIRNAME = "stall-dumps"
BUDGET_SECONDS = 0.3
_REPARSE_POINT = 0x400
_EXT_PREFIX = "\\\\?\\"
_EMPTY_TMP_RE = re.compile(r"^\.tmp[A-Za-z0-9]{6}$")
_AUTONOMOUS_PREFIX = "autonomous-run-"
_PYTEST_CHILD = "pytest"
_TOP_LEVEL_BUDGET_SECONDS = 0.05
_REAP_BYTES_BUDGET_SECONDS = 0.05
KEY_SCRATCH_GIB = "scratch_budget.per_session_gib"
DEFAULT_SCRATCH_GIB = 5
GIB = 1024 ** 3
BUDGET_MIN_IDLE_SECONDS = 3600


class _Budget:
    """Process-time budget shared by every pass of one run; `limit=None` is unbounded."""

    def __init__(self, limit: "Optional[float]" = BUDGET_SECONDS) -> None:
        self.limit = limit
        self._start = time.process_time()
        self.stopped = False

    def check(self) -> bool:
        """Latch and return True once the budget is spent."""
        if self.limit is not None and time.process_time() - self._start >= self.limit:
            self.stopped = True
        return self.stopped


class _Keeper:
    """The pass's box-wide keep list, opened at the first candidate; `holds` is True for keep."""

    def __init__(self, repo_root: str, budget_seconds: "Optional[float]") -> None:
        self._repo_root = repo_root
        self._budget_seconds = budget_seconds
        self._pass = None
        self._failed = False

    def holds(self, path: str) -> bool:
        if self._failed:
            return True
        try:
            if self._pass is None:
                from coordinator_core.ops import kept_runs

                opened = kept_runs.open_pass(self._repo_root or os.getcwd(), "prune_claude_temp", box_wide=True)
                if self._budget_seconds is not None:
                    opened.unmatched  # invariant: runs are resolved before the folder-read deadline starts
                    opened.deadline = time.monotonic() + self._budget_seconds / 2
                self._pass = opened
            return self._pass.holds(path)
        except Exception as exc:  # noqa: BLE001 -- invariant: an unreadable keep list keeps everything
            self._failed = True
            sys.stderr.write(f"prune_claude_temp: keep list reader failed, keeping everything: {exc}\n")
            return True

    def report(self) -> None:
        if self._pass is None:
            return
        try:
            self._pass.report()
        except Exception as exc:  # noqa: BLE001 -- housekeeping never fails loud
            sys.stderr.write(f"prune_claude_temp: keep list report failed: {exc}\n")


class _Resume:
    """Level-0 resume point (`after`), last name handled (`last`), scan reached its end (`done`)."""

    def __init__(self, after: str = "") -> None:
        self.after = after
        self.last: "Optional[str]" = None
        self.done = False


def _read_cursor(root: Path) -> str:
    try:
        return (root / CURSOR_NAME).read_text(encoding="utf-8").rstrip("\r\n")
    except (OSError, UnicodeError):
        return ""


def _write_cursor(root: Path, name: str) -> None:
    try:
        (root / CURSOR_NAME).write_text(name, encoding="utf-8")
    except (OSError, UnicodeError):
        pass


def _clear_cursor(root: Path) -> None:
    try:
        (root / CURSOR_NAME).unlink()
    except OSError:
        pass


def claude_temp_root() -> Path:
    return Path(tempfile.gettempdir()) / "claude"


def _claude_retention_days() -> float:
    """Idle age in days for the claude temp root: machine-local `transcript_retention.max_age_hours` (default 48)."""
    from coordinator_core.ops.claude_home_census import transcript_max_age_seconds

    return transcript_max_age_seconds() / 86400


def _hours_key(key: str, default: float, get=None) -> float:
    from coordinator_core.ops import claude_home_census as census

    return census._positive_number((get or census._registry_get)(key), default)


def throttle_seconds(get=None) -> float:
    """Pass throttle from machine-local `temp_prune.throttle_hours` (default 0.25)."""
    return _hours_key(KEY_THROTTLE_HOURS, DEFAULT_THROTTLE_HOURS, get) * 3600


def coordinator_retention_days(get=None) -> float:
    """Idle age in days for the fleet and repo coordinator Temp roots: machine-local `temp_prune.coordinator_idle_hours` (default 4)."""
    return _hours_key(KEY_COORDINATOR_IDLE_HOURS, DEFAULT_COORDINATOR_IDLE_HOURS, get) / 24


def stamp_is_fresh(root: Path, now: Optional[float] = None) -> bool:
    """True when the throttle stamp exists and is younger than `throttle_seconds()`."""
    try:
        age = (time.time() if now is None else now) - (root / STAMP_NAME).stat().st_mtime
    except OSError:
        return False
    return age < throttle_seconds()


def _is_link(path: str) -> bool:
    """Symlink or Windows junction/reparse point (never followed)."""
    try:
        if os.path.islink(path):
            return True
        return bool(getattr(os.lstat(path), "st_file_attributes", 0) & _REPARSE_POINT)
    except OSError:
        return True


def _gitignored(repo_root: str, space: str) -> bool:
    """True when the last .gitignore line matching the space or one of its ancestor dirs ignores it.

    TRAP: a glob line (`.coordinator-local/*`) names no ancestor literally; a literal-name match
    left every `.coordinator-local` space unlisted, so its prune never ran."""
    try:
        text = Path(repo_root, ".gitignore").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    parts = space.split("/")
    candidates = ["/".join(parts[: i + 1]) for i in range(len(parts))]
    ignored = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        pattern = (line[1:] if negated else line).strip().strip("/")
        if pattern and any(fnmatch.fnmatchcase(c, pattern) for c in candidates):
            ignored = not negated
    return ignored


def find_repo_root(cwd: str) -> str:
    """Nearest ancestor of `cwd` holding a `.git` directory; '' when none."""
    if not cwd:
        return ""
    try:
        cur = Path(cwd).resolve()
    except OSError:
        return ""
    for d in (cur, *cur.parents):
        if (d / ".git").is_dir():
            return str(d)
    return ""


def _is_under(path: Path, repo_root: str) -> bool:
    try:
        Path(path).relative_to(repo_root)
        return True
    except ValueError:
        return False


def _read_index(repo_root: str) -> "Optional[bytes]":
    try:
        return Path(repo_root, ".git", "index").read_bytes()
    except OSError:
        return None


def _has_fresh_entry(path: str, cutoff: float) -> bool:
    """True when `path` or anything beneath it has mtime >= cutoff (early exit)."""
    path = _long(path)
    try:
        if os.stat(path).st_mtime >= cutoff:
            return True
        if not os.path.isdir(path) or os.path.islink(path):
            return False
    except FileNotFoundError:
        return False  # vanished underneath us: nothing left to keep
    except OSError:
        return True  # unreadable: treat as live, keep it
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.stat(follow_symlinks=False).st_mtime >= cutoff:
                            return True
                        if entry.is_dir(follow_symlinks=False) and not _is_link(entry.path):
                            stack.append(entry.path)
                    except FileNotFoundError:
                        continue  # vanished mid-scan
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


def _long(path: str) -> str:
    """Windows extended-length form so >260-char paths stay reachable; identity elsewhere."""
    if os.name != "nt" or path.startswith(_EXT_PREFIX):
        return path
    full = os.path.abspath(path)
    if full.startswith("\\\\"):
        return _EXT_PREFIX + "UNC\\" + full[2:]
    return _EXT_PREFIX + full


def _scan_path(path: str) -> str:
    """Normalise a caller-supplied `\\\\?\\` root before scandir.

    TRAP: a hand-built extended-length root (mixed separators, doubled prefix)
    made the walk return 0 files; strip it and re-derive one canonical form."""
    if not path.startswith(_EXT_PREFIX):
        return path
    bare = path[len(_EXT_PREFIX):]
    while bare.startswith(_EXT_PREFIX):
        bare = bare[len(_EXT_PREFIX):]
    if bare.startswith("UNC\\"):
        bare = "\\\\" + bare[4:]
    return _long(os.path.normpath(bare))


def _rmtree_tolerant(path: str) -> None:
    """rmtree clearing read-only bits (git objects); a vanished path is a no-op."""
    from coordinator_core.benchmarks.isolated_clone import _rmtree_clearing_readonly

    _rmtree_clearing_readonly(Path(_long(_scan_path(path))))


class _Journals:
    """The repo journal for paths under `repo_root`, the settings-home journal for every other path."""

    def __init__(self, repo_root: str = "") -> None:
        from coordinator_core.ops.deletion_journal import DeletionJournal

        self._repo_root = repo_root
        self._repo = (
            DeletionJournal(repo_root, "prune_claude_temp", roots=REPO_SPACES) if repo_root else None
        )
        self.outside = DeletionJournal(None, "prune_claude_temp")

    def _for(self, path: str) -> "DeletionJournal":
        if self._repo is not None and _is_under(Path(path), self._repo_root):
            return self._repo
        return self.outside

    def before(self, path: str, size: "Optional[int]" = None) -> None:
        self._for(path).before([(path, size)])

    def after(self, path: str, error: "Optional[BaseException]" = None) -> None:
        self._for(path).after(path, error=error)

    def finish(self) -> None:
        if self._repo is not None:
            self._repo.finish()
        self.outside.finish()


def _delete(path: str, is_dir: bool, journals: "Optional[_Journals]", size: "Optional[int]" = None) -> None:
    """Record `path`, then remove it; a failure is recorded and re-raised."""
    if journals is not None:
        journals.before(path, size)
    try:
        if is_dir:
            _rmtree_tolerant(path)
        else:
            os.unlink(_long(path))
    except OSError as exc:
        if journals is not None:
            journals.after(path, exc)
        raise
    if journals is not None:
        journals.after(path)


def _reap_tombstones(
    path: str, budget: "_Budget", journals: "Optional[_Journals]" = None, kept: "Optional[_Keeper]" = None
) -> int:
    """Remove every child of a scratch tombstone dir whatever its age; links are unlinked, never followed."""
    removed = 0
    if _is_link(path):
        return 0
    try:
        children = list(os.scandir(path))
    except OSError:
        return 0
    for child in children:
        if budget.stopped:
            break
        try:
            if kept is not None and kept.holds(child.path):
                continue
            is_dir = not _is_link(child.path) and child.is_dir(follow_symlinks=False)
            _delete(child.path, is_dir, journals)
            removed += 1
        except OSError:
            continue
        finally:
            budget.check()
    return removed


def _is_session_unit(name: str) -> bool:
    """A subagent-share child named for a session: not a dot-dir (`.pre-review`) or a lock."""
    return not name.startswith(".") and not name.endswith(".lock")


def _share_session_live(session_id: str, repo_root: str) -> bool:
    from coordinator_core.session import liveness

    return bool(liveness.session_live(session_id, cwd=repo_root))


_ALIVE = "alive"
_DEAD = "dead"
_UNOWNED = "unowned"


def _unit_owner_state(path: str, name: str, repo_root: str, session_units: bool) -> str:
    """`alive` (keep), `dead` (owner provably gone) or `unowned` (no determinable owner) for a unit dir.

    An `.owner.json` mark decides through `owner_mark.owner_alive` (unknown keeps) and its ttl floor;
    an unmarked session-named unit asks the per-session liveness decision."""
    from coordinator_core import owner_mark

    if owner_mark.is_kept(path):
        return _ALIVE
    mark = owner_mark.read_mark(path)
    if mark is not None:
        if owner_mark.owner_alive(mark) is not False or owner_mark.past_ttl(mark) is False:
            return _ALIVE
        return _DEAD
    if session_units and _is_session_unit(name):
        return _ALIVE if _share_session_live(name, repo_root) else _DEAD
    return _UNOWNED


def _tombstone_sidecars(repo_root: str, session_id: str, unit_path: str) -> None:
    from coordinator_core.review_trail.sweep_tombstone import record_swept
    from coordinator_core.sidecar_reap import _md_files

    files = [f for f, _ in _md_files(unit_path)]
    record_swept(repo_root, session_id, files, "prune_claude_temp", time.time())


def _prune_level(
    path: str,
    level: int,
    depth: int,
    cutoff: float,
    session_id: str,
    tracked: "Optional[tuple[bytes, str]]" = None,
    budget: "Optional[_Budget]" = None,
    keep: "frozenset[str]" = frozenset(),
    leaf_keep: "frozenset[str]" = frozenset(),
    share_repo: str = "",
    session_units: bool = True,
    legacy_cutoff: float = 0.0,
    resume: "Optional[_Resume]" = None,
    journals: "Optional[_Journals]" = None,
    kept: "Optional[_Keeper]" = None,
) -> int:
    """Delete stale units at `depth` below the root; rmdir emptied intermediates.

    `keep` names level-0 children never touched; `leaf_keep` names units (deepest
    level) never touched. `share_repo`, set for an owner-keyed repo space, makes `cutoff` the
    age floor under which nothing is touched and `_unit_owner_state` the verdict: a live or
    unknown owner's unit is kept, a dead owner's unit is deleted (a session unit's `*.md`
    sidecars tombstoned first), an unowned unit waits for `legacy_cutoff`. Intermediates of
    such a space are never rmdir'd. At least one child is examined before the budget can stop the scan.
    `resume` (level 0 only) orders children by name, skips those at or before `resume.after` and
    records the last child fully handled."""
    removed = 0
    try:
        children = list(os.scandir(_scan_path(path)))
    except OSError:
        return 0
    if resume is not None:
        children = sorted(
            (c for c in children if c.name > resume.after and c.name != CURSOR_NAME), key=lambda c: c.name
        )
    elif level and level == depth - 1:
        children.sort(key=_entry_mtime)  # invariant: the keep list is asked about session folders oldest first
    broke = False
    incomplete = False
    for child in children:
        if budget is not None and budget.stopped:
            broke = True
            break
        if level == 0 and child.name in keep:
            if resume is not None:
                resume.last = child.name
            continue
        incomplete = False
        try:
            # TRAP: DirEntry.is_dir(follow_symlinks=False) is True for a Windows
            # junction, so without this skip an intermediate junction is recursed
            # into and the target's stale children are deleted.
            if _is_link(child.path):
                continue
            is_dir = child.is_dir(follow_symlinks=False)
            if is_dir and level < depth - 1:
                removed += _prune_level(
                    child.path, level + 1, depth, cutoff, session_id, tracked, budget,
                    leaf_keep=leaf_keep, share_repo=share_repo, session_units=session_units,
                    legacy_cutoff=legacy_cutoff, journals=journals, kept=kept,
                )
                incomplete = budget is not None and budget.stopped
                if not share_repo:
                    try:
                        if kept is not None:
                            with os.scandir(child.path) as inside:
                                occupied = next(inside, None) is not None
                            if occupied or kept.holds(child.path):
                                continue
                        os.rmdir(child.path)  # succeeds only when empty
                    except OSError:
                        pass
                continue
            if session_id and child.name == session_id:
                continue
            if child.name in leaf_keep:
                continue
            if tracked is not None:
                if child.name == STAMP_NAME:
                    continue
                rel = os.path.relpath(child.path, tracked[1]).replace(os.sep, "/")
                if rel.encode("utf-8", "surrogateescape") in tracked[0]:
                    continue
            if _has_fresh_entry(child.path, cutoff):
                continue
            if tracked is not None and is_dir and holds_repository(
                _long(child.path), lambda: budget is not None and budget.check()
            ):
                continue
            if share_repo and is_dir:
                state = _unit_owner_state(child.path, child.name, share_repo, session_units)
                if state == _ALIVE:
                    continue
                if state == _UNOWNED and _has_fresh_entry(child.path, legacy_cutoff):
                    continue
            elif share_repo and _has_fresh_entry(child.path, legacy_cutoff):
                continue
            if kept is not None and kept.holds(child.path):
                continue
            if share_repo and is_dir and state == _DEAD and session_units and _is_session_unit(child.name):
                _tombstone_sidecars(share_repo, child.name, child.path)
            _delete(child.path, is_dir, journals)
            removed += 1
        except OSError:
            continue
        finally:
            if budget is not None:
                budget.check()
            if resume is not None and not incomplete:
                resume.last = child.name
    if resume is not None:
        resume.done = not broke and not incomplete
    return removed


_LIVE_CHILD_SPACES = ("scratchpad", "tasks")


def _entry_mtime(entry: "os.DirEntry") -> float:
    try:
        return entry.stat(follow_symlinks=False).st_mtime
    except OSError:
        return 0.0


def _prune_live_children(
    root: Path, live: "frozenset[str]", cutoff: float, budget: "_Budget", journals: "Optional[_Journals]" = None,
    kept: "Optional[_Keeper]" = None,
) -> int:
    """Live session dirs are never removed, but stale entries in their `scratchpad`/`tasks` children are."""
    removed = 0
    if not live:
        return 0
    try:
        projects = list(os.scandir(root))
    except OSError:
        return 0
    for proj in projects:
        if budget.stopped:
            break
        if _is_link(proj.path) or not proj.is_dir(follow_symlinks=False):
            continue
        for sid in live:
            for space in _LIVE_CHILD_SPACES:
                sub = os.path.join(proj.path, sid, space)
                if os.path.isdir(sub) and not _is_link(sub):
                    removed += _prune_level(sub, 0, 1, cutoff, "", None, budget, journals=journals, kept=kept)
    return removed


def scratch_budget_bytes(get=None) -> int:
    """Per-session scratch ceiling from machine-local `scratch_budget.per_session_gib` (default 5)."""
    from coordinator_core.ops import claude_home_census as census

    raw = (get or census._registry_get)(KEY_SCRATCH_GIB)
    return int(census._positive_number(raw, DEFAULT_SCRATCH_GIB) * GIB)


def _tree_stats(path: str, budget: "_Budget") -> "Optional[tuple[int, float]]":
    """(bytes, newest mtime) under `path`; None when the budget stopped the walk. Vanished entries are skipped."""
    total = 0
    newest = 0.0
    try:
        top = os.lstat(_long(path))
    except OSError:
        return 0, 0.0
    if not stat.S_ISDIR(top.st_mode):
        return top.st_size, top.st_mtime
    stack = [_long(path)]
    while stack:
        if budget.check():
            return None
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                        newest = max(newest, st.st_mtime)
                        if entry.is_dir(follow_symlinks=False):
                            if not _is_link(entry.path):
                                stack.append(entry.path)
                        else:
                            total += st.st_size
                    except FileNotFoundError:
                        continue
        except FileNotFoundError:
            continue
        except OSError:
            continue
    return total, newest or top.st_mtime


def _session_scratch_children(root: Path) -> "list[tuple[str, str]]":
    """(session key, scratchpad/tasks child path) for every session under every project of `root`."""
    out: "list[tuple[str, str]]" = []
    try:
        projects = list(os.scandir(root))
    except OSError:
        return out
    for proj in projects:
        try:
            if _is_link(proj.path) or not proj.is_dir(follow_symlinks=False):
                continue
            sessions = list(os.scandir(proj.path))
        except OSError:
            continue
        for sess in sessions:
            for space in _LIVE_CHILD_SPACES:
                sub = os.path.join(sess.path, space)
                if not os.path.isdir(sub) or _is_link(sub):
                    continue
                try:
                    for child in os.scandir(sub):
                        if not _is_link(child.path):
                            out.append((sess.path, child.path))
                except OSError:
                    continue
    return out


def over_budget_sessions(
    root: "Optional[Path]" = None, limit: "Optional[int]" = None, budget: "Optional[_Budget]" = None
) -> "dict[str, int]":
    """Session dir -> scratch bytes for every session over the per-session budget (report only)."""
    root = claude_temp_root() if root is None else root
    limit = scratch_budget_bytes() if limit is None else limit
    budget = budget or _Budget()
    sizes: "dict[str, int]" = {}
    for sess, child in _session_scratch_children(root):
        stats = _tree_stats(child, budget)
        if stats is None:
            break
        sizes[sess] = sizes.get(sess, 0) + stats[0]
    return {s: n for s, n in sizes.items() if n > limit}


def _enforce_scratch_budget(
    root: Path, limit: int, now: float, budget: "_Budget", journals: "Optional[_Journals]" = None,
    kept: "Optional[_Keeper]" = None,
) -> int:
    """Delete the oldest idle scratchpad/tasks children of each over-budget session until it fits.

    A child written within `BUDGET_MIN_IDLE_SECONDS` is never taken, so a session's
    in-flight work survives even when it alone exceeds the budget."""
    per_session: "dict[str, list[tuple[float, int, str]]]" = {}
    for sess, child in _session_scratch_children(root):
        stats = _tree_stats(child, budget)
        if stats is None:
            return 0
        size, newest = stats
        per_session.setdefault(sess, []).append((newest, size, child))
    removed = 0
    for entries in per_session.values():
        total = sum(size for _m, size, _c in entries)
        for newest, size, child in sorted(entries):
            if total <= limit or budget.stopped:
                break
            if now - newest < BUDGET_MIN_IDLE_SECONDS:
                break
            if kept is not None and kept.holds(child):
                continue
            try:
                _delete(child, os.path.isdir(child), journals, size)
            except OSError:
                continue
            total -= size
            removed += 1
            budget.check()
    return removed


def default_roots(repo_root: str = "") -> "list[tuple[Path, int, float]]":
    """(root path, unit depth below root, retention days) for every pruned space.

    Repo spaces are listed only when they are real directories that .gitignore
    names (read as text; no git spawn). The fleet root and the repo's coordinator
    root are pruned at depth 1, as is the warm service's stall-dumps dir; the
    workflow-sidecars space holds its units two levels down."""
    roots = [
        (claude_temp_root(), 2, _claude_retention_days()),
        (fleet_temp_root(), 1, coordinator_retention_days()),
    ]
    try:
        from coordinator_core.warm.breadcrumb import svc_dir

        roots.append((svc_dir() / STALL_DUMPS_DIRNAME, 1, RETENTION_DAYS))
    except Exception:  # noqa: BLE001 -- an unresolvable svc dir leaves the root unlisted
        pass
    if repo_root:
        try:
            roots.append((coordinator_temp_root(repo_root), 1, coordinator_retention_days()))
        except ValueError:
            pass
    listed = {Path(r[0]) for r in roots}
    try:
        siblings = sorted(p for p in fleet_temp_root().parent.iterdir() if p.is_dir() and not _is_link(str(p)))
    except OSError:
        siblings = []
    for sibling in siblings:  # every repo's coordinator root, not only the current repo's
        if sibling not in listed:
            roots.append((sibling, 1, coordinator_retention_days()))
    if repo_root:
        for space in REPO_SPACES:
            p = Path(repo_root, *space.split("/"))
            if p.is_dir() and not _is_link(str(p)) and _gitignored(repo_root, space):
                roots.append((p, 2 if space == _SIDECAR_SPACE else 1, RETENTION_DAYS))
    return roots


def _top_level_stamp_root() -> Path:
    return fleet_temp_root().parent


def _prune_top_level(
    cutoff: float,
    budget: "Optional[_Budget]" = None,
    keep: "frozenset[str]" = frozenset(),
    journals: "Optional[_Journals]" = None,
    kept: "Optional[_Keeper]" = None,
) -> int:
    """One scandir of system Temp: stale legacy-named entries and stale empty `.tmpXXXXXX` dirs.

    `keep` names entries never touched (live sessions' legacy autonomous-run sentinels,
    still honoured by the dual-read in `autonomous_sentinel`)."""
    removed = 0
    try:
        entries = list(os.scandir(tempfile.gettempdir()))
    except OSError:
        return 0
    for entry in entries:
        if budget is not None and budget.stopped:
            break
        try:
            name = entry.name
            if name in keep:
                continue
            legacy = is_legacy_top_level(name)
            if not legacy and not _EMPTY_TMP_RE.match(name):
                continue
            if _is_link(entry.path):
                continue
            if legacy:
                if _has_fresh_entry(entry.path, cutoff):
                    continue
                if kept is not None and kept.holds(entry.path):
                    continue
                _delete(entry.path, entry.is_dir(follow_symlinks=False), journals)
                removed += 1
            elif entry.is_dir(follow_symlinks=False):
                if entry.stat(follow_symlinks=False).st_mtime >= cutoff:
                    continue
                with os.scandir(entry.path) as inside:
                    if next(inside, None) is not None:
                        continue
                if kept is not None and kept.holds(entry.path):
                    continue
                if journals is not None:
                    journals.before(entry.path)
                try:
                    os.rmdir(entry.path)  # fails unless empty
                except OSError as exc:
                    if journals is not None:
                        journals.after(entry.path, exc)
                    raise
                if journals is not None:
                    journals.after(entry.path)
                removed += 1
        except OSError:
            continue
        finally:
            if budget is not None:
                budget.check()
    return removed


def _pytest_leg_roots() -> list:
    """Sweep roots for this prune.

    trap: under pytest, ``gettempdir`` is often a tmp_path inside the worktree while
    ``pytest_sweep_roots`` still names the host temp. Reaping that host temp from a test
    is not this leg. A real prune (no ``PYTEST_CURRENT_TEST``) uses every sweep root.
    """
    from coordinator_core.ops.fleet.pytest_basetemp_sweep import pytest_sweep_roots

    roots = list(pytest_sweep_roots())
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return roots
    temp = Path(tempfile.gettempdir()).resolve()
    kept = []
    for root in roots:
        try:
            Path(root).resolve().relative_to(temp)
        except ValueError:
            continue
        kept.append(root)
    return kept


def _pytest_backlog(roots: "Optional[Sequence[Path]]" = None, now: Optional[float] = None) -> bool:
    """True while a dead run is untombstoned or `.reap` changed since the top-level stamp."""
    from coordinator_core.ops.fleet.pytest_basetemp_sweep import pytest_backlog

    try:
        since: "Optional[float]" = (_top_level_stamp_root() / STAMP_NAME).stat().st_mtime
    except OSError:
        since = None
    return pytest_backlog(roots=_pytest_leg_roots() if roots is None else roots, now=now, since=since, retain=True)


def _run_pytest_leg(
    budget: "_Budget", roots: "Optional[Sequence[Path]]", now: float, journal=None
) -> int:
    """Tombstone dead runs under half of `budget`, then drain `.reap` at least as many entries as moved in.

    Counting the moved entries is itself budget-capped, so the floor is at most one unlink per entry
    already scanned. Past the floor the drain stops on `budget`. Writes `pytest-reap: backlog over bar`
    to stderr when the `.reap` size passes the bar; the caller then keeps the stamp unwritten."""
    from coordinator_core.ops.fleet import pytest_basetemp_sweep as sweep

    if budget.check():
        return 0
    leg_roots = _pytest_leg_roots() if roots is None else roots
    tomb_budget = _Budget(None if budget.limit is None else budget.limit / 2)
    moved = sweep.tombstone_dead_runs(roots=leg_roots, now=now, check=tomb_budget.check, retain=True)
    if tomb_budget.stopped:
        budget.stopped = True
    entries = getattr(moved, "entries", int(moved))
    drained = sweep.drain_tombstones(roots=leg_roots, check=budget.check, min_entries=entries, journal=journal)
    return int(moved) + (drained or 0)


def _surface_over_bar(roots: "Optional[Sequence[Path]]", slice_seconds: "Optional[float]") -> bool:
    """Write the over-bar line to stderr when `.reap` is over the bar (own budget slice); True when it is."""
    from coordinator_core.ops.fleet.pytest_basetemp_sweep import reap_backlog

    report = reap_backlog(
        roots=_pytest_leg_roots() if roots is None else roots, check=_Budget(slice_seconds).check
    )
    if not report["over"]:
        return False
    sys.stderr.write(f"pytest-reap: backlog over bar {report['bytes']} > {report['bar_bytes']}\n")
    return True


def _repo_held(repo_root: str) -> bool:
    from coordinator_core.ops.records_off_switch import prune_held

    return bool(repo_root) and prune_held(repo_root)


def roots_due(
    roots: "Optional[list[tuple[Path, int, float]]]" = None,
    repo_root: str = "",
    pytest_roots: "Optional[Sequence[Path]]" = None,
) -> bool:
    if roots is None and _pytest_backlog(pytest_roots):
        return True
    if roots is None and not stamp_is_fresh(_top_level_stamp_root()):
        return True
    held = _repo_held(repo_root)
    return any(
        r.is_dir() and not stamp_is_fresh(r) and not (held and _is_under(r, repo_root))
        for r, _d, _n in (default_roots(repo_root) if roots is None else roots)
    )


def prune(
    session_id: str = "",
    *,
    roots: "Optional[list[tuple[Path, int, float]]]" = None,
    now: Optional[float] = None,
    repo_root: str = "",
    drain: bool = False,
    budget_seconds: "Optional[float]" = BUDGET_SECONDS,
    live_session_ids: "Optional[frozenset[str]]" = frozenset(),
    pytest_roots: "Optional[Sequence[Path]]" = None,
) -> int:
    """Prune stale units under each due root; returns the number removed.

    The pytest leg (dead-pid run dirs tombstoned, `.reap` drained, own sub-budget, no stamp) and the
    top-level Temp pass run only when `roots` is None (the default set); the top-level stamp waits
    until the pytest backlog is empty. A pass
    stamps only when it finished inside the budget. `drain` ignores budget and
    throttle. `autonomous-run-<sid>` in the fleet root is kept for the current and
    any `live_session_ids` session. The claude temp root deletes a session dir only
    when idle past `_claude_retention_days()` and not live; `live_session_ids=None`
    (liveness unresolvable) keeps that whole root."""
    journals = _Journals(repo_root)
    try:
        return _prune_all(
            journals, session_id, roots=roots, now=now, repo_root=repo_root, drain=drain,
            budget_seconds=budget_seconds, live_session_ids=live_session_ids, pytest_roots=pytest_roots,
        )
    finally:
        journals.finish()


def _manifest_keep(root: Path, repo_root: str) -> "Optional[frozenset[str]]":
    """The names under the repo space `root` that `state/scratch-keep.yaml` keeps; None when it cannot be read."""
    if not os.path.lexists(os.path.join(repo_root, "state", "scratch-keep.yaml")):
        return frozenset()
    from coordinator_core.ops.fleet.scratch_hygiene_plan import kept_scratch_paths, manifest_covers

    kept = kept_scratch_paths(Path(repo_root))
    if not kept:
        return kept
    space = os.path.relpath(root, repo_root).replace(os.sep, "/")
    return frozenset(
        name for name in os.listdir(root) if any(manifest_covers(k, f"{space}/{name}") for k in kept)
    )


def _codex_keep(root: Path, repo_root: str) -> "frozenset[str]":
    """The Codex scratch names under `root` to keep because a worker is live in the repo."""
    present = frozenset(n for n in ("codex-home", "codex-tmp") if os.path.lexists(root / n))
    if not present:
        return present
    from coordinator_core.ops.deletion_journal import codex_scratch_in_use

    return present if codex_scratch_in_use(repo_root) else frozenset()


def _prune_all(
    journals: "_Journals",
    session_id: str,
    *,
    roots: "Optional[list[tuple[Path, int, float]]]",
    now: Optional[float],
    repo_root: str,
    drain: bool,
    budget_seconds: "Optional[float]",
    live_session_ids: "Optional[frozenset[str]]",
    pytest_roots: "Optional[Sequence[Path]]",
) -> int:
    now = time.time() if now is None else now
    budget = _Budget(None if drain else budget_seconds)
    liveness_unknown = live_session_ids is None
    live = set(live_session_ids or ())
    if session_id:
        live.add(session_id)
    keep_live = frozenset(_AUTONOMOUS_PREFIX + sid for sid in live)
    fleet = fleet_temp_root()
    coord_parent = fleet.parent
    removed = 0
    pytest_pending = False
    if roots is None:
        try:
            from coordinator_core.percolate import test_transform_parity as _parity

            removed += _parity.reap_orphan_work_dirs(_parity.work_dir_parent(), journal=journals.outside)
        except Exception:  # noqa: BLE001 -- housekeeping never fails loud
            pass
        # Own slice: a full drain must not latch the age-pass budget or skip its stamp.
        pytest_budget = _Budget(None if drain else budget_seconds)
        leg_roots = _pytest_leg_roots() if pytest_roots is None else pytest_roots
        removed += _run_pytest_leg(pytest_budget, leg_roots, now, journals.outside)
        pytest_pending = _pytest_backlog(leg_roots, now)
        # Own slice again: the leg's budget is spent by now, so sharing it would sum nothing.
        over_slice = (
            None if drain or budget_seconds is None else min(_REAP_BYTES_BUDGET_SECONDS, budget_seconds)
        )
        pytest_pending = _surface_over_bar(leg_roots, over_slice) or pytest_pending
    index = None
    kept = _Keeper(repo_root, None if drain else budget_seconds)
    held = _repo_held(repo_root)
    # The claude root is the costly pass (live-session scratch walks); it runs last so it cannot
    # exhaust the shared budget ahead of the cheap repo spaces, which then never got reached.
    ordered = sorted(
        default_roots(repo_root) if roots is None else roots,
        key=lambda r: Path(r[0]) == claude_temp_root(),
    )
    for root, depth, retention_days in ordered:
        if budget.stopped:
            break
        root = Path(root)
        if not root.is_dir() or (not drain and stamp_is_fresh(root, now)):
            continue
        leaf_keep: "frozenset[str]" = frozenset()
        if root == claude_temp_root():
            if liveness_unknown:
                continue
            retention_days = _claude_retention_days()
            leaf_keep = frozenset(live)
        tracked = None
        if repo_root and _is_under(root, repo_root):
            if held or _is_link(str(root)):
                continue
            index = _read_index(repo_root) if index is None else index
            if index is None:
                continue  # cannot prove nothing is tracked: keep everything
            tracked = (index, repo_root)
        keep: "Optional[frozenset[str]]" = frozenset()
        if tracked is not None:
            keep = _manifest_keep(root, repo_root)
            if keep is None:
                continue
        if root == fleet:
            keep = keep_live
        elif root.parent == coord_parent:
            keep = frozenset({_PYTEST_CHILD})
        elif repo_root and root == Path(repo_root, "scratch"):
            from coordinator_core.ops.scratch_delete import TOMBSTONE_DIRNAME

            keep |= frozenset({TOMBSTONE_DIRNAME}) | _codex_keep(root, repo_root)
            removed += _reap_tombstones(str(root / TOMBSTONE_DIRNAME), budget, journals, kept)
        owner_space = next(
            (s for s in OWNER_SPACES if repo_root and root == Path(repo_root, *s.split("/"))), ""
        )
        legacy_cutoff = now - retention_days * 86400
        resume = _Resume("" if drain else _read_cursor(root))
        removed += _prune_level(
            str(root), 0, depth,
            now - OWNER_FLOOR_HOURS * 3600 if owner_space else legacy_cutoff,
            session_id, tracked, budget, keep, leaf_keep,
            repo_root if owner_space else "",
            OWNER_SPACES.get(owner_space, True), legacy_cutoff,
            resume, journals, kept,
        )
        if leaf_keep:
            removed += _prune_live_children(root, leaf_keep, now - retention_days * 86400, budget, journals, kept)
        if root == claude_temp_root() and not budget.stopped:
            removed += _enforce_scratch_budget(root, scratch_budget_bytes(), now, budget, journals, kept)
        if not budget.stopped:
            _clear_cursor(root)
            try:
                (root / STAMP_NAME).touch()
            except OSError:
                pass
        elif resume.done:
            _clear_cursor(root)
        elif resume.last is not None:
            _write_cursor(root, resume.last)
    if repo_root and roots is None and not budget.stopped and not held:
        # Runs after the stamped roots: its cost came out of their shared budget and starved the repo spaces.
        try:
            from coordinator_core.benchmarks.clone_orphan_sweep import sweep as _sweep_clone_orphans

            _sweep_clone_orphans(repo_root)
        except Exception:  # noqa: BLE001 -- housekeeping never fails loud
            pass
    if roots is None and not pytest_pending:
        stamp_root = _top_level_stamp_root()
        if drain or not stamp_is_fresh(stamp_root, now):
            top_budget = _Budget(
                None if drain else min(_TOP_LEVEL_BUDGET_SECONDS, budget_seconds if budget_seconds is not None else _TOP_LEVEL_BUDGET_SECONDS)
            )
            removed += _prune_top_level(now - RETENTION_DAYS * 86400, top_budget, keep_live, journals, kept)
            if not top_budget.stopped:
                try:
                    stamp_root.mkdir(parents=True, exist_ok=True)
                    (stamp_root / STAMP_NAME).touch()
                except OSError:
                    pass
    kept.report()
    return removed


def main(argv: "list[str]") -> int:
    args = [a for a in argv[1:] if a != "--drain"]
    trigger = ""
    if "--trigger" in args:
        at = args.index("--trigger")
        trigger = "".join(args[at + 1 : at + 2])
        del args[at : at + 2]
    try:
        repo_root = args[1] if len(args) > 1 else ""
        try:
            from coordinator_core.ops.cruft_sweep import box_live_session_ids

            # The claude temp root is shared by every repo: liveness must be box-wide.
            live: "Optional[frozenset[str]]" = box_live_session_ids()
        except Exception:  # noqa: BLE001 -- unresolvable liveness keeps the claude root whole
            live = None
        from coordinator_core.ops.deletion_journal import trigger_scope

        with trigger_scope(trigger):
            prune(
                args[0] if args else "",
                repo_root=repo_root,
                drain="--drain" in argv[1:],
                live_session_ids=live,
            )
    except Exception:  # noqa: BLE001 -- housekeeping child never fails loud
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
