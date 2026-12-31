"""coordinator_core.run_watermark -- the commit-gated coverage watermark a distill or
learn-lessons run reads its delta against.

Purpose: one JSON per run kind at ``state/run-watermarks/<kind>.json`` holds a pass base
(git sha plus, when example-retrieval-repo's read-contract view is present, an ``index_generation``),
a cursor through the sorted backlog, the changed files still owed (``deferred``) and content
fingerprints of files already scanned (``scanned``). A run scopes a file budget drawn from the
owed changed files and the next backlog slice, stages a proposed watermark in its run dir
(``stage``), and only the run's own commit point calls ``promote``, so an uncommitted run never
advances coverage.

Delta source, in order: the example-retrieval-repo ``doc_files`` view (settings key
``paths.project_rag_doc_files_db``, opened ``mode=ro``, no process spawn); when the key is
unset or the db unreadable, ONE ``git diff --name-only <base_sha>`` through the shared git
runner. Never an MCP or CLI spawn.

Invariants: ``candidates_sorted`` handed to ``select`` ascends in ``str`` order of the same
strings the cursor holds (date-prefixed names sort that way); the cursor ends the unbroken
stretch of covered or already-scanned candidates. ``propose`` moves the base to HEAD / the current generation, so a
changed file among the candidates that a run leaves out survives only through ``deferred``; a
caller whose candidates are a subset of the corpus keeps the old base.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import logging
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import AbstractSet, Callable, Optional, Sequence

from coordinator_core.git.run import git_out
from coordinator_core.machine_resolver import registry_get
from coordinator_core.session.claimed_write import replace_bytes
from coordinator_core.session.record_homes import home_rel

DOC_FILES_DB_KEY = "paths.project_rag_doc_files_db"
WATERMARK_DIR_REL = home_rel("run-watermarks")
PENDING_NAME = "watermark.pending.json"

_GENERATION_QUERIES = (
    "SELECT MAX(index_generation) FROM generation",
    "SELECT MAX(index_generation) FROM doc_files",
)


class ChangedSinceError(RuntimeError):
    """No delta source could answer (git failed and no readable doc_files view)."""


@dataclass(frozen=True)
class Watermark:
    """``cursor`` is the backlog position reached (None before any coverage). ``deferred`` holds
    changed candidates still owed, oldest debt first. ``scanned`` maps a scanned candidate to its
    content fingerprint, so the same change reported again is not owed again."""

    kind: str
    base_sha: str
    base_generation: Optional[int] = None
    cursor: Optional[str] = None
    pass_complete: bool = False
    deferred: tuple[str, ...] = ()
    scanned: dict[str, str] = field(default_factory=dict)


class ChangedSet(set):
    """Changed paths plus ``generation``: the generation read in the same connection
    (None when no db answered), which ``propose`` records as the next base_generation."""

    generation: Optional[int] = None


def watermark_path(repo_root: Path, kind: str) -> Path:
    return Path(repo_root) / WATERMARK_DIR_REL / f"{kind}.json"


def _from_dict(data: object, kind: str) -> Optional[Watermark]:
    if not isinstance(data, dict) or not isinstance(data.get("base_sha"), str):
        return None
    gen = data.get("base_generation")
    cursor = data.get("cursor")
    if gen is not None and (isinstance(gen, bool) or not isinstance(gen, int)):
        return None
    if cursor is not None and not isinstance(cursor, str):
        return None
    deferred = data.get("deferred", [])
    scanned = data.get("scanned", {})
    # Malformed owed data reads as no watermark, so the next run is a first run.
    if not isinstance(deferred, list) or not all(isinstance(k, str) for k in deferred):
        logging.getLogger(__name__).warning("run watermark %s: malformed 'deferred', ignored whole", kind)
        return None
    if not isinstance(scanned, dict) or not all(isinstance(v, str) for v in scanned.values()):
        logging.getLogger(__name__).warning("run watermark %s: malformed 'scanned', ignored whole", kind)
        return None
    return Watermark(
        kind=kind,
        base_sha=data["base_sha"],
        base_generation=gen,
        cursor=cursor,
        pass_complete=data.get("pass_complete") is True,
        deferred=tuple(deferred),
        scanned=dict(scanned),
    )


def _to_dict(wm: Watermark) -> dict:
    """``asdict`` without the empty owed/scanned fields."""
    return {k: v for k, v in asdict(wm).items() if k not in ("deferred", "scanned") or v}


def content_fingerprint(path: Path) -> Optional[str]:
    """Short content hash of ``path``, line-ending neutral; None when unreadable."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()[:16]


def load(repo_root: Path, kind: str) -> Optional[Watermark]:
    """The committed watermark for ``kind``; None when absent or unreadable (first run)."""
    try:
        data = json.loads(watermark_path(repo_root, kind).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _from_dict(data, kind)


def _under(path: str, scope_dirs: Sequence[str]) -> bool:
    p = path.replace("\\", "/")
    for d in scope_dirs:
        d = d.replace("\\", "/").strip("/")
        if d in ("", "."):
            return True
        if p == d or p.startswith(d + "/"):
            return True
    return False


def _rag_changed(db: str, wm: Watermark, scope_dirs: Sequence[str]) -> ChangedSet:
    conn = sqlite3.connect(Path(db).as_uri() + "?mode=ro", uri=True)
    try:
        if wm.base_generation is not None:
            rows = conn.execute(
                "SELECT path FROM doc_files WHERE index_generation > ?",
                (wm.base_generation,),
            )
        else:
            rows = conn.execute(
                "SELECT path FROM doc_files WHERE indexed_commit IS NOT ?", (wm.base_sha,)
            )
        changed = ChangedSet(r[0] for r in rows if _under(r[0], scope_dirs))
        changed.generation = _generation(conn)
        return changed
    finally:
        conn.close()


def _generation(conn: sqlite3.Connection) -> Optional[int]:
    for q in _GENERATION_QUERIES:
        try:
            value = conn.execute(q).fetchone()
        except sqlite3.Error:
            continue
        if value and isinstance(value[0], int):
            return value[0]
    return None


def _read_generation(db: str) -> Optional[int]:
    try:
        conn = sqlite3.connect(Path(db).as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        return _generation(conn)
    finally:
        conn.close()


def changed_since(repo_root: Path, wm: Optional[Watermark], *, scope_dirs: Sequence[str]) -> ChangedSet:
    """Paths under ``scope_dirs`` changed since ``wm``'s base; empty for a first run (wm None)."""
    db = registry_get(DOC_FILES_DB_KEY)
    if wm is None:
        empty = ChangedSet()
        if db:
            empty.generation = _read_generation(db)
        return empty
    if db:
        try:
            return _rag_changed(db, wm, scope_dirs)
        except sqlite3.Error:
            pass
    argv = ["-C", str(repo_root), "diff", "--name-only", wm.base_sha]
    if scope_dirs:
        argv += ["--", *scope_dirs]
    out = git_out(argv)
    if out is None:
        raise ChangedSinceError(f"git diff --name-only {wm.base_sha} failed")
    return ChangedSet(line for line in out.splitlines() if line)


@dataclass(frozen=True)
class Owed:
    """What a run owes. ``order`` is every owed candidate in the order a budget takes them;
    ``changed`` the owed changed ones, oldest debt first; ``quiet`` those already scanned and
    unchanged since."""

    order: list[str]
    changed: list[str]
    quiet: frozenset[str]


def _cursor_start(candidates_sorted: Sequence[str], wm: Optional[Watermark]) -> int:
    return bisect.bisect_right(candidates_sorted, wm.cursor) if wm and wm.cursor else 0


def owed(
    candidates_sorted: Sequence[str],
    wm: Optional[Watermark],
    changed: ChangedSet,
    *,
    fingerprint: Optional[Callable[[str], Optional[str]]] = None,
) -> Owed:
    """Deferred changed files, then newly changed ones, plus the backlog past the cursor. The
    first of each leads ``order``, so any budget of two or more takes both."""
    known = set(candidates_sorted)
    deferred = [k for k in (wm.deferred if wm else ()) if k in known]
    held = set(deferred)
    quiet: set[str] = set()
    edited: set[str] = set()
    if wm is not None and fingerprint is not None:
        for key, seen in wm.scanned.items():
            if key in known and key not in held:
                (quiet if fingerprint(key) == seen else edited).add(key)
    fresh = sorted((((set(changed) & known) - quiet) | edited) - held)
    owed_changed = deferred + fresh
    backlog = [k for k in candidates_sorted[_cursor_start(candidates_sorted, wm) :] if k not in quiet]
    order = dict.fromkeys(owed_changed[:1] + backlog[:1] + owed_changed[1:] + backlog[1:])
    return Owed(list(order), owed_changed, frozenset(quiet))


def propose(
    candidates_sorted: Sequence[str],
    wm: Optional[Watermark],
    changed: ChangedSet,
    due: Owed,
    covered: AbstractSet[str],
    *,
    kind: str = "",
    head_sha: Optional[str] = None,
    fingerprint: Optional[Callable[[str], Optional[str]]] = None,
) -> Watermark:
    """The watermark for a run that scans ``covered``: the cursor stops before the first backlog
    file left out, and each owed changed file left out stays in ``deferred``."""
    if head_sha is None:
        raise ValueError("head_sha is required")
    start = end = _cursor_start(candidates_sorted, wm)
    while end < len(candidates_sorted) and (candidates_sorted[end] in covered or candidates_sorted[end] in due.quiet):
        end += 1
    cursor = candidates_sorted[end - 1] if end > start else (wm.cursor if wm else None)
    scanned = {
        k: wm.scanned[k] for k in due.quiet if wm is not None and (k in changed or cursor is None or k > cursor)
    }
    if fingerprint is not None:
        for key in sorted(covered):
            seen = fingerprint(key)
            if seen is not None:
                scanned[key] = seen
    return Watermark(
        kind=wm.kind if wm else kind,
        base_sha=head_sha,
        base_generation=changed.generation,
        cursor=cursor,
        pass_complete=end >= len(candidates_sorted) or bool(wm and wm.pass_complete),
        deferred=tuple(k for k in due.changed if k not in covered),
        scanned=scanned,
    )


def select(
    candidates_sorted: Sequence[str],
    wm: Optional[Watermark],
    changed: ChangedSet,
    budget_files: int,
    *,
    kind: str = "",
    head_sha: Optional[str] = None,
    fingerprint: Optional[Callable[[str], Optional[str]]] = None,
) -> tuple[set[str], Watermark]:
    """At most ``budget_files`` owed candidates (``owed``) and the proposed watermark.
    ``head_sha`` is required."""
    due = owed(candidates_sorted, wm, changed, fingerprint=fingerprint)
    scoped = set(due.order[: max(budget_files, 0)])
    return scoped, propose(
        candidates_sorted, wm, changed, due, scoped, kind=kind, head_sha=head_sha, fingerprint=fingerprint
    )


def stage(run_dir: Path, proposed: Watermark) -> Path:
    """Write the proposed watermark into the run dir; nothing is committed yet."""
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    body = json.dumps(_to_dict(proposed), indent=2, sort_keys=True) + "\n"
    return replace_bytes(run_dir / PENDING_NAME, body.encode("utf-8"))


def promote(repo_root: Path, run_dir: Path, kind: str) -> Optional[Path]:
    """Copy the run's pending watermark into state; the returned path joins the caller's
    commit pathspec. No (valid) pending -> None, nothing written."""
    pending = Path(run_dir) / PENDING_NAME
    try:
        data = json.loads(pending.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    wm = _from_dict(data, kind)
    if wm is None:
        return None
    target = watermark_path(repo_root, kind)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {**_to_dict(wm), "run_date": datetime.now(timezone.utc).strftime("%Y-%m-%d")}
    body = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    return replace_bytes(target, body.encode("utf-8"))


def committed_run_date(repo_root: Path, kind: str) -> Optional[str]:
    """The UTC ``YYYY-MM-DD`` the committed watermark for ``kind`` was promoted; None when
    absent, unreadable, or written before ``promote`` stamped a date."""
    try:
        data = json.loads(watermark_path(repo_root, kind).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = data.get("run_date") if isinstance(data, dict) else None
    if not isinstance(value, str):
        return None
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return None
    return value
