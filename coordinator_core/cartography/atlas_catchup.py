"""Idle and workday-close atlas drift catch-up: drift that no commit route recorded.

`catch_up` reads HEAD without a spawn, compares it with a watermark, and only when HEAD moved reads
the unfolded commits, records what they changed and replaces the queue with the pages whose
recorded `files:` count differs from the count of HEAD's tree. It never commits, never stages and
never writes a tracked file; the queued pages ride the next engine commit.

The watermark moves only over commits whose facts were recorded. This module is the only reader
and writer of the watermark and pending files. Every read-modify-write runs under a cross-process
lock that is never held across a git call, and lands by write-temp-then-`os.replace`.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path

from coordinator_core.cartography import atlas_freshness
from coordinator_core.cartography.atlas_freshness import ActedFact
from coordinator_core.cartography.atlas_record import is_source_candidate, load_recorded_atlas
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_objects import read_object, read_object_header
from coordinator_core.git.git_state import read_commit, read_tree_spine
from coordinator_core.git.run import run_git
from coordinator_core.locked_write import LockTimeout, held_lock

FRESHNESS_DIR_RELPATH = ".coordinator-local/freshness"
WATERMARK_RELPATH = f"{FRESHNESS_DIR_RELPATH}/atlas-watermark.json"
"""`{"sha": <last caught-up HEAD>, "folded": [<shas a commit route already recorded>]}`."""
PENDING_RELPATH = f"{FRESHNESS_DIR_RELPATH}/atlas-pending.json"
"""`{"<page relpath>": <correct count minus recorded count>}`: pages behind their tree."""

CATCHUP_INTERVAL_SECS = 600
"""Minimum seconds between idle-tick catch-ups of one repo."""
CATCHUP_RANGE_CAP = 200
"""Max commits read per run, oldest first; the rest are read by later runs."""
FOLDED_CAP = 256
"""Max shas kept in the watermark's `folded` list."""
LOCK_WAIT_SECS = 1.0
"""Max wait for the state lock; `settle_commit` sits on the commit route."""

_ATLAS_MARKER = "docs/architecture/file-index.md"
_INDEX_PAGE = _ATLAS_MARKER
_SYSTEMS_PREFIX = "docs/architecture/systems/"
_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_log = logging.getLogger(__name__)
_next_tick: dict[Path, float] = {}

_Commit = tuple[str, list[str], list[tuple[str, str]]]
"""`(sha, parent shas, [(status letter, path)])`."""


@dataclass(frozen=True)
class CatchUpResult:
    """Outcome of one `catch_up`: `ran` is True when a `git log` range was folded; `spawns` counts
    the subprocesses it started; `facts` the acted facts recorded; `pending` the pages queued."""

    ran: bool
    spawns: int
    facts: int
    pending: int
    reason: str


def _idle(reason: str, spawns: int = 0) -> CatchUpResult:
    return CatchUpResult(False, spawns, 0, 0, reason)


def _gitdirs(repo: Path) -> tuple[Path, Path] | None:
    """Return `(gitdir, commondir)`; a worktree's `.git` file points at its own gitdir."""
    dot_git = repo / ".git"
    try:
        if dot_git.is_file():
            text = dot_git.read_text(encoding="utf-8").strip()
            if not text.startswith("gitdir:"):
                return None
            gitdir = Path(text[len("gitdir:"):].strip())
            if not gitdir.is_absolute():
                gitdir = repo / gitdir
        else:
            gitdir = dot_git
        common = gitdir
        marker = gitdir / "commondir"
        if marker.is_file():
            common = gitdir / marker.read_text(encoding="utf-8").strip()
        return gitdir, common
    except OSError:
        return None


def _packed_ref(common: Path, ref: str) -> str | None:
    try:
        for line in (common / "packed-refs").read_text(encoding="utf-8").splitlines():
            parts = line.split(" ", 1)
            if len(parts) == 2 and parts[1].strip() == ref and _SHA_RE.match(parts[0]):
                return parts[0]
    except OSError:
        pass
    return None


def _read_head(repo: Path) -> str | None:
    """Resolve HEAD to a sha with file reads only; None when unborn or unreadable."""
    dirs = _gitdirs(repo)
    if dirs is None:
        return None
    gitdir, common = dirs
    try:
        head = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if _SHA_RE.match(head):
        return head
    if not head.startswith("ref:"):
        return None
    ref = head[len("ref:"):].strip()
    for base in (gitdir, common):
        try:
            value = (base / ref).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if _SHA_RE.match(value):
            return value
    return _packed_ref(common, ref)


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def _read_watermark(repo: Path) -> tuple[str, list[str]]:
    raw = _read_json(repo / WATERMARK_RELPATH)
    if not isinstance(raw, dict):
        return "", []
    folded = raw.get("folded")
    sha = raw.get("sha")
    return (
        sha if isinstance(sha, str) else "",
        [s for s in folded if isinstance(s, str)] if isinstance(folded, list) else [],
    )


def _write_watermark(repo: Path, sha: str, folded: list[str]) -> None:
    _write_json(repo / WATERMARK_RELPATH, {"sha": sha, "folded": folded[-FOLDED_CAP:]})


def read_pending(repo: str | Path) -> dict[str, int]:
    """Return the queued count difference per page relpath; an absent file is an empty dict."""
    raw = _read_json(Path(repo) / PENDING_RELPATH)
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, int) and v != 0}


def _state_lock(root: Path) -> AbstractContextManager[None]:
    return held_lock(root / WATERMARK_RELPATH, timeout=LOCK_WAIT_SECS, holder_label="atlas-catchup")


def _git_log(repo: Path, wm: str, tip: str) -> list[_Commit] | None:
    """One `git log` over the first-parent chain `wm..tip`, newest first, at most
    `CATCHUP_RANGE_CAP` commits; a merge is diffed against its first parent. None when git fails."""
    proc = run_git(
        ["-c", "core.quotepath=off", "log", "-m", "--first-parent", "--no-renames", "--name-status",
         "--format=%H %P", "-n", str(CATCHUP_RANGE_CAP), f"{wm}..{tip}"],
        cwd=str(repo),
    )
    if proc.returncode != 0:
        return None
    commits: list[_Commit] = []
    for line in proc.stdout.splitlines():
        if "\t" in line:
            if commits:
                status, _, path = line.partition("\t")
                commits[-1][2].append((status[:1], path.rsplit("\t", 1)[-1]))
            continue
        shas = line.split()
        if shas and all(_SHA_RE.match(s) for s in shas):
            commits.append((shas[0], shas[1:], []))
    return commits


def _capped_tip(repo: Path, wm: str, head: str) -> str | None:
    """The `CATCHUP_RANGE_CAP`th oldest commit of `wm..head` (or `head`); None when git fails."""
    proc = run_git(["rev-list", "--first-parent", "--reverse", f"{wm}..{head}"], cwd=str(repo))
    if proc.returncode != 0:
        return None
    shas = proc.stdout.split()
    return shas[CATCHUP_RANGE_CAP - 1] if len(shas) > CATCHUP_RANGE_CAP else head


def _commit_missing(repo: Path, sha: str) -> bool:
    """True only when the object store positively does not hold `sha`."""
    if not _SHA_RE.match(sha):
        return True
    try:
        return read_object_header(resolve_git_common_dir(repo), sha) is None
    except Exception:  # noqa: BLE001 -- an unreadable store is not a missing commit
        return False


def _net_changes(commits: list[_Commit]) -> tuple[list[str], set[str], set[str]]:
    """Fold newest-first commits into `(paths, deleted, added)` net of the whole range: a path
    added then deleted is dropped, one deleted then re-added is a modification."""
    first: dict[str, str] = {}
    last: dict[str, str] = {}
    for _, _, changes in reversed(commits):
        for status, path in changes:
            first.setdefault(path, status)
            last[path] = status
    paths: list[str] = []
    deleted: set[str] = set()
    added: set[str] = set()
    for path, op in last.items():
        existed, exists = first[path] != "A", op != "D"
        if not existed and not exists:
            continue
        paths.append(path)
        if existed and not exists:
            deleted.add(path)
        elif exists and not existed:
            added.add(path)
    return paths, deleted, added


def _any_counted(repo: Path, paths: list[str]) -> bool:
    if any(is_source_candidate(p) for p in paths):
        return True
    # An ordered-prefix atlas counts every file under `coordinator/`.
    return (
        any(p.startswith("coordinator/") for p in paths)
        and load_recorded_atlas(repo).ordered_prefix_table
    )


def atlas_recount_needed(repo: Path, added: Sequence[str], removed: Sequence[str]) -> bool:
    """True when a commit adding and removing these paths must recount the atlas pages: one of
    them is a file the atlas counts, or a repair is queued."""
    changed = [p.replace("\\", "/") for p in (*added, *removed)]
    return _any_counted(repo, changed) or bool(read_pending(repo))


def _can_change_counts(repo: Path, commits: list[_Commit]) -> bool:
    changes = [change for _, _, per_commit in commits for change in per_commit]
    if any(path == _INDEX_PAGE or path.startswith(_SYSTEMS_PREFIX) for _, path in changes):
        return True
    return _any_counted(repo, [path for status, path in changes if status in ("A", "D")])


def _behind(repo: Path, head: str) -> tuple[dict[str, int] | None, int]:
    """`(behind, processes started)`: the pages of `head`'s tree whose `files:` line is wrong,
    mapped to correct minus recorded; None when the tree could not be counted or read.
    The process count is an upper bound on failure."""
    counts = atlas_freshness.recount(repo, head)
    if counts is None:
        return None, 1
    if not counts:
        return {}, 0
    return differences(repo, head, counts), 1


def differences(repo: Path, head: str, counts: Mapping[str, int]) -> dict[str, int] | None:
    """Each page of `counts` whose `files:` line at `head` disagrees, mapped to counted minus recorded;
    None when any page cannot be read. Starts no process."""
    try:
        commit = read_commit(repo, head)
        if commit is None:
            return None
        spine = read_tree_spine(repo, list(counts), root_tree_sha=commit.tree)
        if spine is None:
            return None
        common_dir = resolve_git_common_dir(repo)
        behind: dict[str, int] = {}
        for page, count in counts.items():
            directory, _, name = page.rpartition("/")
            obj = read_object(common_dir, spine[directory][name][1])
            recorded = None if obj is None else atlas_freshness.recorded_files_count(obj[1])
            if recorded is None:
                return None
            if recorded != count:
                behind[page] = count - recorded
    except Exception:  # noqa: BLE001 -- "could not count", never a partial answer
        return None
    return behind


def _queue_facts(behind: Mapping[str, int]) -> list[ActedFact]:
    """One `repair_pending` fact per page whose queued difference is new or changed."""
    return [
        ActedFact(page, "", "repair_pending", f"files: off by {delta:+d}, queued for the next commit")
        for page, delta in sorted(behind.items())
    ]


def _replace_pending(repo: Path, behind: Mapping[str, int]) -> list[ActedFact]:
    """Make `behind` the whole queue; call under the state lock."""
    old = read_pending(repo)
    if dict(behind) != old:
        _write_json(repo / PENDING_RELPATH, dict(behind))
    return _queue_facts({p: d for p, d in behind.items() if old.get(p) != d})


def _reseed(root: Path, wm: str, head: str) -> CatchUpResult:
    behind, listed = _behind(root, head)
    spawns = 1 + listed
    if behind is None:
        return _idle("recount-failed", spawns)
    with _state_lock(root):
        current, folded = _read_watermark(root)
        if current != wm or _read_head(root) != head:
            return _idle("superseded", spawns)
        facts = [ActedFact(_INDEX_PAGE, "", "catch_up_reseeded", f"watermark {wm[:12]} is not in the repo")]
        facts += _replace_pending(root, behind)
        atlas_freshness.record_acted(root, facts, head)
        _write_watermark(root, head, folded)
        pending = len(read_pending(root))
    return CatchUpResult(False, spawns, len(facts), pending, "reseeded")


def _fold(root: Path, wm: str, head: str) -> CatchUpResult:
    commits = _git_log(root, wm, head)
    if commits is None:
        if _commit_missing(root, wm):
            return _reseed(root, wm, head)
        return _idle("log-failed", 1)
    spawns = 1
    tip = head
    capped = len(commits) >= CATCHUP_RANGE_CAP
    if capped:
        tip = _capped_tip(root, wm, head)
        spawns += 1
        if tip is None:
            return _idle("log-failed", spawns)
        if tip != head:
            commits = _git_log(root, wm, tip)
            spawns += 1
            if commits is None:
                return _idle("log-failed", spawns)

    off_chain = not commits or commits[-1][1][:1] != [wm]
    behind: dict[str, int] | None = None
    recounting = off_chain or _can_change_counts(root, commits) or bool(read_pending(root))
    if recounting:
        behind, listed = _behind(root, head)
        spawns += listed
        if behind is None:
            return _idle("recount-failed", spawns)

    with _state_lock(root):
        current, folded = _read_watermark(root)
        if current != wm or (recounting and _read_head(root) != head):
            return _idle("superseded", spawns)
        skip = set(folded)
        paths, deleted, added = _net_changes([c for c in commits if c[0] not in skip])
        facts = atlas_freshness.plan_repair(root, paths, deleted, added)
        if capped and tip != head:
            facts.append(
                ActedFact(
                    _INDEX_PAGE, "", "catch_up_capped",
                    f"read the oldest {CATCHUP_RANGE_CAP} commits; the rest follow on later runs",
                )
            )
        if behind is not None:
            facts += _replace_pending(root, behind)
        atlas_freshness.record_acted(root, facts, tip)
        _write_watermark(root, tip, folded)
        pending = len(read_pending(root))
    return CatchUpResult(True, spawns, len(facts), pending, "folded")


def catch_up(repo: str | Path) -> CatchUpResult:
    """Record the commits since the watermark and queue the pages whose count is wrong.

    A failed `git log` or recount leaves the watermark and queue unchanged, so the next run reads
    the same range. A range longer than `CATCHUP_RANGE_CAP` is read over successive runs.
    """
    root = Path(repo)
    if not (root / _ATLAS_MARKER).is_file():
        return _idle("no-atlas")
    head = _read_head(root)
    if head is None:
        return _idle("no-head")
    wm, _ = _read_watermark(root)
    if wm == head:
        return _idle("up-to-date")
    try:
        if not wm:
            with _state_lock(root):
                if not _read_watermark(root)[0]:
                    _write_watermark(root, head, [])
            return _idle("seeded")
        return _fold(root, wm, head)
    except LockTimeout:
        return _idle("lock-busy")


def on_idle_tick(repos: Iterable[Path]) -> bool:
    """Run `catch_up` for each repo past its interval; True when any repo did work."""
    now = time.monotonic()
    worked = False
    seen: set[Path] = set()
    for raw in repos:
        try:
            repo = Path(raw).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if repo in seen or not repo.is_dir():
            continue
        seen.add(repo)
        if now < _next_tick.get(repo, float("-inf")):
            continue
        _next_tick[repo] = now + CATCHUP_INTERVAL_SECS
        try:
            worked = catch_up(repo).ran or worked
        except Exception as exc:  # noqa: BLE001 -- the tick never fails on a catch-up error
            _log.warning("atlas catch-up failed for %s: %s", repo, exc)
            try:
                atlas_freshness.record_acted(
                    repo, [ActedFact(_INDEX_PAGE, "", "fold_error", f"catch-up: {type(exc).__name__}")], "uncommitted"
                )
            except Exception:  # noqa: BLE001 -- the failure record is best-effort
                pass
    return worked


def settle_commit(repo: str | Path, behind: Mapping[str, int] | None, sha: str, parent_sha: str) -> None:
    """Record that the commit route landed `sha` on `parent_sha` having recounted the atlas.

    `behind` maps the pages still wrong after the commit to their difference and replaces the queue;
    `sha` joins `folded`, and the watermark advances to `sha` when it equals `parent_sha`.
    Nothing changes, leaving the commit to `catch_up`, when `behind` is None, when HEAD is no
    longer `sha`, or when the state lock stays busy.
    """
    root = Path(repo)
    if behind is None or not (root / _ATLAS_MARKER).is_file():
        return
    wrong = {page: delta for page, delta in behind.items() if delta}
    try:
        with _state_lock(root):
            if _read_head(root) != sha:
                return
            if wrong != read_pending(root):
                _write_json(root / PENDING_RELPATH, wrong)
            wm, folded = _read_watermark(root)
            if not wm:
                _write_watermark(root, sha, [sha])
                return
            if sha not in folded:
                folded.append(sha)
            _write_watermark(root, sha if wm == parent_sha else wm, folded)
    except LockTimeout:
        return
