"""coordinator_core.distill.warp_consumed — classify each state/warp run directory as consumed,
not-terminal or not-consumed, and name the runs distill has read.

A run is terminal when its directory holds ``run-outcome.json`` and no ``halted.json``, or when its
tracked outcome (``state/run-evidence/<run>/outcome.json``) says landed, closed or abandoned; without
``run-outcome.json`` the directory must also hold no parked-work marker. It is consumed when a distillation-log row (DistillLogRow) names the run
record file or the run directory itself, no PRESERVE row holds it, a DISTILLED/PROMOTE row names
a committed wiki page, and its record was built from the files a wipe would drop. ``box_exclusion`` judges an
offered run on the box its record names. No git spawn, no writes.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Callable, Iterable, Literal

from coordinator_core.distill._common import DistillLogRow, parse_distillation_log
from coordinator_core.distill.log_store import (
    CANONICAL_LOG_RELPATH,
    SHARD_DIR_RELPATH,
    parse_shard_name,
    read_log_text,
)
from coordinator_core.distill.run_shell import is_shell
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_objects import read_object
from coordinator_core.git.git_state import _parse_tree_entries, head_blobs, head_sha
from coordinator_core.git.rollback_check import _blob_at_commit
from coordinator_core.group_em import box_registry
from coordinator_core.machine_resolver import registry_get
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_OUTCOME_FILE
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.ops.state_commit_policy import PERMANENT_RUN_FILES
from coordinator_core.session.record_homes import home_dir, home_rel

RunClass = Literal["consumed", "not-terminal", "not-consumed"]

CONSUMING_DISPOSITIONS = frozenset({"DISTILLED", "PROMOTE", "EPHEMERAL"})
_ENDED_STATES = frozenset({"landed", "closed", "abandoned"})
_HELD_MARKERS = ("kept.json", "withheld-own-delta.json")
_PAGE_DISPOSITIONS = frozenset({"DISTILLED", "PROMOTE"})
_WIKI_PATH_RE = re.compile(r"(?:coordinator/)?docs/wiki/[A-Za-z0-9._/-]+\.md")

RECORD_FILE = "distill-record.md"
#: The run files a wipe drops or shells.
WIPED_SOURCES = ("requirements.md", "revisions.jsonl", "notes.jsonl")
_RECORD_SOURCES = (*WIPED_SOURCES, "ask.md", "relayed-ask.md", "pm-intent.md")
_DIGEST_HEAD = "<!-- sources:"


def source_digest_line(run_dir: str | Path) -> str:
    """The record line binding it to the source files it was built from, "" when the run has none."""
    parts = []
    for name in _RECORD_SOURCES:
        try:
            data = (Path(run_dir) / name).read_bytes()
        except OSError:
            continue
        parts.append(f"{name}={hashlib.sha256(data).hexdigest()}")
    return f"{_DIGEST_HEAD} {' '.join(parts)} -->" if parts else ""


def record_matches(run_dir: str | Path) -> bool:
    """True when every file a wipe would drop is byte-identical to what the record was built from.
    A shelled requirements.md is already wiped. An unreadable file or record reads False."""
    run_dir = Path(run_dir)
    present: dict[str, str] = {}
    for name in WIPED_SOURCES:
        try:
            data = (run_dir / name).read_bytes()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if name == "requirements.md" and is_shell(data):
            continue
        present[name] = hashlib.sha256(data).hexdigest()
    if not present:
        return True
    try:
        lines = (run_dir / RECORD_FILE).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    line = next((ln for ln in reversed(lines) if ln.startswith(_DIGEST_HEAD)), "")
    built = dict(p.partition("=")[::2] for p in line[len(_DIGEST_HEAD):].split() if "=" in p)
    return all(built.get(name) == sha for name, sha in present.items())


def _run_and_rest(path: str) -> tuple[str, str]:
    path = path.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    prefix = home_rel("warp") + "/"
    if not path.startswith(prefix):
        return "", ""
    run, _, rest = path[len(prefix):].partition("/")
    return run, rest


def own_rows(log_rows: Iterable[DistillLogRow], run: str) -> list[DistillLogRow]:
    """The rows naming the run's record file or its run directory."""
    return [r for r in log_rows if _run_and_rest(r.path) in ((run, ""), (run, RECORD_FILE))]


def held_run_names(log_rows: Iterable[DistillLogRow]) -> set[str]:
    """Runs with a PRESERVE row anywhere under them."""
    return {_run_and_rest(r.path)[0] for r in log_rows if r.disposition == "PRESERVE"} - {""}


def check_wiki_pages(repo_root: str | Path, rows: Iterable[DistillLogRow]) -> tuple[list[str], str]:
    """``(pages, hold reason)`` for the wiki pages ``rows`` name. A DISTILLED/PROMOTE run holds on
    ``no-wiki-page`` when it names none or one is missing, and on ``wiki-page-uncommitted`` when (in a
    git repo) a page on disk is not its HEAD blob, line endings aside."""
    owing = [r for r in rows if r.disposition in _PAGE_DISPOSITIONS]
    if not owing:
        return [], ""
    pages = sorted({m for r in owing for m in _WIKI_PATH_RE.findall(r.fate)})
    root = Path(repo_root)
    if not pages or any(".." in p.split("/") or not (root / p).is_file() for p in pages):
        return pages, "no-wiki-page"
    if (root / ".git").exists():
        head = head_blobs(root, pages)
        for page in pages:
            data = (root / page).read_bytes()
            if page not in head or head[page][1] not in (blob_sha(data), blob_sha(data.replace(b"\r\n", b"\n"))):
                return pages, "wiki-page-uncommitted"
    return pages, ""


def wiki_pages(repo_root: str | Path, rows: Iterable[DistillLogRow]) -> list[str] | None:
    """``check_wiki_pages``'s pages, or None when the run must be held."""
    pages, reason = check_wiki_pages(repo_root, rows)
    return None if reason else pages


def read_by_successor(repo_root: str | Path, runs: set[str], wiped: set[str]) -> set[str]:
    """Those of ``runs`` whose notes or revisions a successor outside ``wiped`` still reads: one linked
    to it that has not ended, or one whose unshelled view points into it."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger

    warp_root = Path(home_dir(str(repo_root), "warp"))
    held = {
        r for r in runs
        if any((warp_root / r / name).is_file() for name in ("notes.jsonl", "revisions.jsonl"))
    }
    if not held:
        return set()
    out: set[str] = set()
    for entry in os.scandir(warp_root):
        if entry.name in wiped or not entry.is_dir(follow_symlinks=False):
            continue
        try:
            view = (Path(entry.path) / "requirements.md").read_bytes()
        except OSError:
            view = b""
        if is_shell(view):
            continue
        text = view.decode("utf-8", errors="replace")
        out.update(r for r in held if f"{home_rel('warp')}/{r}/" in text)
        own = ledger.read_run(Path(entry.path))
        if own is None or _is_terminal(str(repo_root), entry.path, entry.name):
            continue
        linked = ledger._linked_runs(Path(repo_root), entry.name, own, ledger._NOTE_LINKS)
        out.update(held.intersection(pid for pid, _ in linked))
    return out


#: Registry key listing the boxes whose runs may be distilled; unset clears none.
CLEARED_BOXES_KEY = "distill.cleared_boxes"
NOT_CLEARED = "box-not-cleared"
NO_BOX_NO_JOURNAL = "no-box-no-local-journal"
EXCLUSION_REASONS = (NOT_CLEARED, NO_BOX_NO_JOURNAL)


def consumed_run_names(log_rows: Iterable[DistillLogRow]) -> set[str]:
    """Run directory names that a log row path equals or sits under (`state/warp/<run>[/...]`)."""
    prefix = home_rel("warp") + "/"
    names: set[str] = set()
    for row in log_rows:
        path = row.path.strip().replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        if not path.startswith(prefix):
            continue
        run = path[len(prefix):].split("/", 1)[0]
        if run:
            names.add(run)
    return names


def _committed_log_text(common: Path, commit: str) -> str | None:
    """The log's old file and shards as ``commit`` holds them, in append order; None when it holds
    neither. Raises OSError when a named object is unreadable."""
    def blob(sha: str) -> bytes:
        found = read_object(common, sha)
        if found is None:
            raise OSError(f"unreadable object {sha}")
        return found[1]

    old = _blob_at_commit(common, commit, CANONICAL_LOG_RELPATH)
    shards = _blob_at_commit(common, commit, SHARD_DIR_RELPATH)
    if old is None or shards is None:
        raise OSError(f"unreadable tree at {commit}")
    parts = [blob(old)] if isinstance(old, str) else []
    if isinstance(shards, str):
        entries = _parse_tree_entries(blob(shards))
        if entries is None:
            raise OSError(f"unreadable {SHARD_DIR_RELPATH} at {commit}")
        names = sorted(
            (n for n in entries if n.endswith(".md")), key=lambda n: (parse_shard_name(n) or ("", 0), n)
        )
        parts += [blob(entries[n][1]) for n in names]
    return "\n".join(p.decode("utf-8") for p in parts) if parts else None


def read_committed_log_rows(repo_root: str | Path, commit: str | None = None) -> list[DistillLogRow] | None:
    """Canonical-log rows, shards included, as committed at ``commit`` (default HEAD); [] when that
    commit has no log; None when unreadable. A directory that is no git repo reads the files on disk."""
    root = Path(repo_root)
    if not (root / ".git").exists():
        return read_log_rows(root)
    try:
        commit = commit or head_sha(root)
        if commit is None:
            return []
        text = _committed_log_text(resolve_git_common_dir(root), commit)
        return [] if text is None else parse_distillation_log(text)
    except (OSError, ValueError):
        return None


def read_log_rows(repo_root: str | Path) -> list[DistillLogRow] | None:
    """Canonical-log rows, shards included; [] when no log file exists; None when any is unreadable."""
    try:
        text = read_log_text(Path(repo_root) / CANONICAL_LOG_RELPATH)
    except (OSError, UnicodeDecodeError):
        return None
    return [] if text is None else parse_distillation_log(text)


def distill_read_runs(repo_root: str | Path) -> set[str] | None:
    """Run names distill has read and whose files may be dropped, from the committed log. A missing
    log is the empty set; None means the log is unreadable and the caller must delete nothing."""
    rows = read_committed_log_rows(repo_root)
    on_disk = read_log_rows(repo_root)
    if rows is None or on_disk is None:
        return None
    consuming = [r for r in rows if r.disposition in CONSUMING_DISPOSITIONS]
    held = held_run_names([*rows, *on_disk])
    names = set()
    for run in {_run_and_rest(r.path)[0] for r in consuming} - held - {""}:
        mine = own_rows(consuming, run)
        run_dir = Path(home_dir(str(repo_root), "warp")) / run
        if mine and wiki_pages(repo_root, mine) is not None and record_matches(run_dir):
            names.add(run)
    return names - read_by_successor(repo_root, names, names)


def record_needed(run_dir: str | Path) -> bool:
    """True while requirements.md is still unshelled: cleanup needs the record to shell it."""
    try:
        return not is_shell((Path(run_dir) / "requirements.md").read_bytes())
    except FileNotFoundError:
        return False
    except OSError:
        return True


def read_box(path: Path, field: str) -> tuple[bool, str | None]:
    """(read succeeded, box named by ``field`` of the JSON record at ``path``). A malformed record or the
    shared ``local`` id names no box; a failed read is ``(False, None)`` and must not be cached."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        return False, None
    except ValueError:
        return True, None
    box = data.get(field) if isinstance(data, dict) else None
    if not isinstance(box, str) or not box or box_registry.same_box(box, box_registry.LOCAL_BOX_ID):
        return True, None
    return True, box


def run_boxes(
    run_dir: str | Path, read: Callable[[Path, str], str | None] | None = None
) -> tuple[str | None, str | None]:
    """(the box run.json says made the run, the box halted.json says wrote the halt); ``read`` overrides
    how one file's box is fetched, so a caller can cache it."""
    from coordinator_core.ops.dispatch_emit.halted_run import HALT_WRITER_FIELD, HALTED_FILE
    from coordinator_core.ops.dispatch_emit.requirements_ledger import BOX_FIELD, RUN_FILE

    fetch = read or (lambda path, field: read_box(path, field)[1])
    home = Path(run_dir)
    return fetch(home / RUN_FILE, BOX_FIELD), fetch(home / HALTED_FILE, HALT_WRITER_FIELD)


def cleared_boxes() -> list[str]:
    """The cleared box ids; a TOML list arrives newline-joined, so one split reads both forms."""
    return [box for box in re.split(r"[,\s]+", registry_get(CLEARED_BOXES_KEY) or "") if box]


def uncleared_box(boxes: tuple[str | None, str | None], cleared: list[str]) -> str | None:
    """The first named box that is not cleared, or None."""
    for box in boxes:
        if box is not None and not any(box_registry.same_box(box, ok) for ok in cleared):
            return box
    return None


def box_exclusion(
    run_dir: str | Path, cleared: list[str], boxes: tuple[str | None, str | None] | None = None
) -> str | None:
    """Why this run is left out of distill, or None to offer it. ``boxes`` is ``run_boxes`` when the
    caller already has it. Only run.json names the maker; an unnamed run needs this box's edit journal."""
    from coordinator_core.ops.dispatch_emit.own_edit_journal import JOURNAL_FILE

    boxes = run_boxes(run_dir) if boxes is None else boxes
    if uncleared_box(boxes, cleared) is not None:
        return NOT_CLEARED
    if boxes[0] is not None or (Path(run_dir) / JOURNAL_FILE).is_file():
        return None
    return NO_BOX_NO_JOURNAL


def removal_targets(run_dir: str | Path) -> list[Path]:
    """What a deletion leg may remove for this run: the whole dir, or, when it holds a permanent
    file, every other top-level entry, the record excepted until requirements.md is shelled. Empty
    when nothing else remains or it is unreadable."""
    try:
        with os.scandir(run_dir) as it:
            entries = list(it)
    except OSError:
        return []
    if not any(e.name in PERMANENT_RUN_FILES for e in entries):
        return [Path(run_dir)]
    keep = PERMANENT_RUN_FILES | ({RECORD_FILE} if record_needed(run_dir) else set())
    return sorted(Path(e.path) for e in entries if e.name not in keep)


def _is_terminal(repo_root: str, run_dir: str, run_id: str) -> bool:
    """A halt record voids ``run-outcome.json``: only the tracked outcome then ends the run."""
    has_outcome = os.path.isfile(os.path.join(run_dir, RUN_OUTCOME_FILE))
    if has_outcome and not os.path.isfile(os.path.join(run_dir, "halted.json")):
        return True
    if not has_outcome and any(os.path.isfile(os.path.join(run_dir, marker)) for marker in _HELD_MARKERS):
        return False
    from coordinator_core.ops.dispatch_emit.run_artifacts import read_tracked_outcome

    state = read_tracked_outcome(Path(repo_root), run_id).get("state")
    return isinstance(state, str) and state in _ENDED_STATES


def classify_runs(repo_root: str, log_rows: Iterable[DistillLogRow]) -> dict[str, RunClass]:
    """Classify every run directory under the warp home.

    ``not-terminal`` wins over consumption: a live run is never cleanable even if a log row names
    it. A missing warp home yields an empty dict.
    """
    warp_root = home_dir(repo_root, "warp")
    rows = list(log_rows)
    held = held_run_names(rows)
    consumed = {
        run for run in consumed_run_names(rows)
        if run not in held and own_rows((r for r in rows if r.disposition not in ("PRESERVE", "SKIP")), run)
    }
    result: dict[str, RunClass] = {}
    try:
        entries = sorted(os.scandir(warp_root), key=lambda e: e.name)
    except FileNotFoundError:
        return result
    for entry in entries:
        if not entry.is_dir(follow_symlinks=False):
            continue
        if not _is_terminal(repo_root, entry.path, entry.name):
            result[entry.name] = "not-terminal"
        elif entry.name in consumed:
            result[entry.name] = "consumed"
        else:
            result[entry.name] = "not-consumed"
    return result
