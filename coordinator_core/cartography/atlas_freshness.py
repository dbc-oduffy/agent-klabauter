"""Atlas freshness: count each system page's files from a commit's tree, and record what the
engine did about drift.

Contract: `recount` and `page_corrections` read the mapping rules and pages from the named
commit's own tree, in process, and spawn at most one `git ls-tree`. `plan_repair` and
`apply_repair` spawn nothing. The commit route rewrites only a page's `files:` frontmatter count;
`with_page_counts` also rewrites `lines:`, for `architecture_survey.file_index_regen`. Page prose
is never touched.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from coordinator_core.cartography.atlas_record import (
    ATLAS_PARSED_ZERO_RULES,
    ATLAS_UNREADABLE,
    RecordedAtlas,
    count_recorded_mapping,
    is_source_candidate,
    load_recorded_atlas,
    mapped_path_prefixes,
    parse_page_fingerprint,
    parse_recorded_atlas,
    recorded_system_for_path,
)
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_objects import read_object
from coordinator_core.git.git_state import head_sha, read_commit, read_tree_spine
from coordinator_core.git.run import run_git

ACTED_LEDGER_RELPATH = ".coordinator-local/freshness/atlas-acted.jsonl"
"""Repo-root-relative ledger of acted facts, one JSON object per line."""

_SYSTEMS_DIR = "docs/architecture/systems"
_FILE_INDEX = "docs/architecture/file-index.md"
_BLOB_MODES = (0o100644, 0o100755)
_FILES_LINE_RE = re.compile(r"^(files:[ \t]*)(\d+)([ \t]*\r?)$", re.MULTILINE)
_LINES_LINE_RE = re.compile(r"^(lines:[ \t]*)(\d+)([ \t]*\r?)$", re.MULTILINE)
_UNCOMMITTED_SHA = "uncommitted"
_DETAIL_PATH_CAP = 5


@dataclass(frozen=True)
class RepairPlan:
    """A mechanical repair of one system page: `files_count` is its correct `files:` count."""

    page_relpath: str
    files_count: int


@dataclass(frozen=True)
class Corrections:
    """What a commit's tree says about the atlas pages.

    `pages` holds new bytes for each page whose count is wrong; `counts` the correct count of
    every page that has a `files:` line, keyed by page relpath.
    """

    pages: dict[str, bytes]
    counts: dict[str, int]


@dataclass(frozen=True)
class _CommitPage:
    system: str
    data: bytes


@dataclass(frozen=True)
class ActedFact:
    """What the engine already did about drift on `page` at commit `sha`.

    `kind` is "repaired", "repair_pending", "content_drift", "uncovered", "page_dirty",
    "catch_up_capped", "catch_up_reseeded" or "fold_error". `at` is an
    ISO-8601 UTC date so a reader can order it against a page's `last_attested` date (a sha is not
    orderable against a date).
    """

    page: str
    sha: str
    kind: str
    detail: str
    at: str = ""


def _norm(relpath: str) -> str:
    return relpath.replace("\\", "/").lstrip("/")


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _detail(paths: Sequence[str]) -> str:
    shown = ", ".join(paths[:_DETAIL_PATH_CAP])
    extra = len(paths) - _DETAIL_PATH_CAP
    return f"{shown} (+{extra} more)" if extra > 0 else shown


def _frontmatter_line(pattern: re.Pattern[str], text: str) -> re.Match[str] | None:
    """`pattern`'s match inside `text`'s frontmatter, or None."""
    fm_end = text.find("\n---", 3) if text.startswith("---") else -1
    return pattern.search(text, 0, fm_end) if fm_end >= 0 else None


def _files_line(text: str) -> re.Match[str] | None:
    """The `files:` line inside `text`'s frontmatter, or None."""
    return _frontmatter_line(_FILES_LINE_RE, text)


def recorded_files_count(page: bytes) -> int | None:
    """The count a system page's `files:` frontmatter line states, or None when it has none."""
    match = _files_line(page.decode("utf-8", "replace"))
    return int(match.group(2)) if match else None


def _with_files_count(page: bytes, count: int) -> bytes | None:
    """`page` with only its `files:` count replaced; None when nothing would change."""
    text = page.decode("utf-8")
    match = _files_line(text)
    if match is None or int(match.group(2)) == count:
        return None
    return f"{text[:match.start(2)]}{count}{text[match.end(2):]}".encode("utf-8")


def with_page_counts(page: bytes, files: int, lines: int) -> bytes | None:
    """`page` with its frontmatter `files:` and `lines:` counts set; None when nothing would change.

    A page with no `files:` line is never written, and a missing `lines:` line is not added.
    """
    text = page.decode("utf-8")
    if _files_line(text) is None:
        return None
    for pattern, count in ((_FILES_LINE_RE, files), (_LINES_LINE_RE, lines)):
        match = _frontmatter_line(pattern, text)
        if match and int(match.group(2)) != count:
            text = f"{text[:match.start(2)]}{count}{text[match.end(2):]}"
    data = text.encode("utf-8")
    return data if data != page else None


class _ReadFailed(Exception):
    """A git object the commit names could not be read."""


def _read_commit_atlas(
    root: Path, commit_sha: str
) -> tuple[RecordedAtlas, dict[str, _CommitPage]] | None:
    """The atlas as `commit_sha` holds it: `(rules, {page relpath: page})`.

    None when there is nothing to count. Raises `_ReadFailed` when the commit cannot be read.
    """
    commit = read_commit(root, commit_sha)
    if commit is None:
        raise _ReadFailed(commit_sha)
    spine = read_tree_spine(root, [_FILE_INDEX, f"{_SYSTEMS_DIR}/_"], root_tree_sha=commit.tree)
    if spine is None:
        raise _ReadFailed(commit_sha)
    index_entry = spine.get("docs/architecture", {}).get("file-index.md")
    if index_entry is None or index_entry[0] not in _BLOB_MODES:
        return None
    common_dir = resolve_git_common_dir(root)

    def _blob(sha: str) -> bytes:
        obj = read_object(common_dir, sha)
        if obj is None or obj[0] != "blob":
            raise _ReadFailed(sha)
        return obj[1]

    index_bytes = _blob(index_entry[1])
    pages: dict[str, _CommitPage] = {}
    texts: list[str] = []
    for name, (mode, sha) in sorted(spine.get(_SYSTEMS_DIR, {}).items()):
        if mode not in _BLOB_MODES or not name.endswith(".md"):
            continue
        data = _blob(sha)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return None
        texts.append(text)
        fingerprint = parse_page_fingerprint(text)
        if fingerprint and _files_line(text):
            pages[f"{_SYSTEMS_DIR}/{name}"] = _CommitPage(fingerprint[0], data)
    if not pages:
        return None
    atlas = parse_recorded_atlas(index_bytes.decode("utf-8", "replace"), texts)
    if atlas.error in (ATLAS_UNREADABLE, ATLAS_PARSED_ZERO_RULES):
        return None
    return atlas, pages


def _count_commit(
    root: Path, commit_sha: str, added: Collection[str], removed: Collection[str]
) -> tuple[dict[str, _CommitPage], dict[str, int]] | None:
    """`(pages, {page relpath: correct count})`; both empty when there is nothing to count,
    None when a git read or the listing fails."""
    try:
        read = _read_commit_atlas(root, commit_sha)
        if read is None:
            return {}, {}
        atlas, pages = read
        listing = run_git(
            ["ls-tree", "-r", "-z", "--name-only", commit_sha, "--", *mapped_path_prefixes(atlas)],
            cwd=str(root),
            binary=True,
        )
    except Exception:  # noqa: BLE001 -- an unreadable store is "could not count", never a raise
        return None
    if not listing.ok:
        return None
    tracked = set(listing.stdout_bytes.decode("utf-8", "surrogateescape").split("\0"))
    tracked.discard("")
    tracked.difference_update(map(_norm, removed))
    tracked.update(map(_norm, added))
    by_system = count_recorded_mapping(tracked, atlas)
    return pages, {path: by_system.get(page.system, 0) for path, page in pages.items()}


def recount(
    root: str | Path,
    commit_sha: str,
    added: Collection[str] = (),
    removed: Collection[str] = (),
) -> dict[str, int] | None:
    """The correct `files:` count of every system page, for the tree of `commit_sha` plus `added`
    and minus `removed` (repo-relative paths). The index and working copy are never consulted.

    `{}`, with no process started, when there is nothing to count: the commit has no atlas, its
    atlas is unreadable or has no rule-10 section, or no page has a `files:` line. None when a git
    read or the tree listing fails.
    """
    counted = _count_commit(Path(root), commit_sha, added, removed)
    return None if counted is None else counted[1]


def page_corrections(
    root: str | Path,
    parent_sha: str,
    added: Collection[str],
    removed: Collection[str],
    skip: Collection[str] = (),
) -> Corrections | None:
    """`recount` of `parent_sha` plus the change, with new bytes for each page whose count is wrong.

    Page bytes are built from the page as `parent_sha` holds it. A page named in `skip` gets no
    new bytes but keeps its entry in `counts`. None on the same failures as `recount`.
    """
    counted = _count_commit(Path(root), parent_sha, added, removed)
    if counted is None:
        return None
    pages, counts = counted
    skipped = {_norm(p) for p in skip}
    fixed: dict[str, bytes] = {}
    for path, page in pages.items():
        if path in skipped:
            continue
        data = _with_files_count(page.data, counts[path])
        if data is not None:
            fixed[path] = data
    return Corrections(fixed, counts)


def plan_repair(
    root: str | Path,
    paths: Sequence[str],
    deleted_paths: Collection[str],
    added_paths: Collection[str] = frozenset(),
) -> list[ActedFact]:
    """The facts a commit of `paths` implies beyond the page counts, which `recount` owns.

    `deleted_paths`: members of `paths` absent from the working tree (a stat, no spawn).
    `added_paths`: members of `paths` absent from HEAD. A path in neither set is a modification.

    Returns `[]` when the atlas is unreadable or its rule-10 package table is absent: the
    path-to-system rules are agent-klabauter's own layout, so a repo they do not describe is never judged.
    A covered modification is a `content_drift` fact; an added or modified source candidate no
    rule maps to a page is `uncovered`.
    """
    atlas = load_recorded_atlas(root)
    if atlas.error in (ATLAS_UNREADABLE, ATLAS_PARSED_ZERO_RULES):
        return []

    root_path = Path(root)
    deleted = {_norm(p) for p in deleted_paths}
    added = {_norm(p) for p in added_paths}

    drifted: dict[str, list[str]] = {}
    uncovered: dict[str, list[str]] = {}

    for raw in dict.fromkeys(_norm(p) for p in [*paths, *deleted]):
        if not is_source_candidate(raw) or raw.startswith("state/"):
            continue
        is_deleted = raw in deleted
        is_added = raw in added
        if is_deleted and is_added:
            continue
        system = recorded_system_for_path(raw, atlas)
        if system is None:
            if not is_deleted:
                uncovered.setdefault("docs/architecture/file-index.md", []).append(raw)
            continue
        page = f"{_SYSTEMS_DIR}/{system}.md"
        if system not in atlas.system_files or not (root_path / page).is_file():
            if not is_deleted:
                uncovered.setdefault("docs/architecture/file-index.md", []).append(raw)
            continue
        if not (is_deleted or is_added):
            drifted.setdefault(page, []).append(raw)

    at = _today()
    facts = [
        ActedFact(page, "", "content_drift", _detail(files), at)
        for page, files in sorted(drifted.items())
    ]
    facts += [
        ActedFact(page, "", "uncovered", _detail(files), at)
        for page, files in sorted(uncovered.items())
    ]
    return facts


def _dirty_pages(root: Path, pages: Sequence[str]) -> set[str]:
    """Pages a repair must not touch: unmerged, staged differently from HEAD (mode, blob or
    absence), or with a working copy that may differ from the index. An unreadable index or
    HEAD marks all dirty.

    A stat mismatch is settled by content: a commit leaves a derived page's entry stat zeroed.
    """
    from coordinator_core.git.git_index import scoped_index_identity, scoped_status

    try:
        unmerged: set[str] = set()
        staged = scoped_index_identity(root, wanted=list(pages), unmerged_out=unmerged)
        head = head_sha(root)
        commit = read_commit(root, head) if head else None
        spine = read_tree_spine(root, list(pages), root_tree_sha=commit.tree) if commit else None
        if spine is None:
            return set(pages)
        unchanged = []
        for p in pages:
            directory, _, name = p.rpartition("/")
            entry = staged.get(p)
            if (
                p not in unmerged
                and entry is not None
                and (entry.mode, entry.sha) == spine.get(directory, {}).get(name)
            ):
                unchanged.append(p)
        # `scoped_status` raises on an unmerged path, so only the unchanged ones reach it.
        verdicts = scoped_status(root, unchanged)
        clean = {
            p for p in unchanged
            if verdicts.get(p) == "clean"
            or (verdicts.get(p) == "candidate" and _blob_sha((root / p).read_bytes()) == staged[p].sha)
        }
    except Exception:  # noqa: BLE001 -- conservative: never sweep a page we cannot prove clean
        return set(pages)
    return set(pages) - clean


def _blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\x00" % len(data) + data).hexdigest()


def apply_repair(root: str | Path, plans: Sequence[RepairPlan]) -> list[str]:
    """Write each plan's page edit under `root`; return the page relpaths actually written.

    Rewrites only the `files:` frontmatter line. A page already modified in the working tree is
    skipped and recorded as a `page_dirty` fact, so a peer's uncommitted page edit is never swept
    into this commit.
    """
    root_path = Path(root)
    if not plans:
        return []
    dirty = _dirty_pages(root_path, [p.page_relpath for p in plans])
    written: list[str] = []
    skipped: list[ActedFact] = []
    at = _today()
    for plan in plans:
        page = plan.page_relpath
        if page in dirty:
            skipped.append(
                ActedFact(page, _UNCOMMITTED_SHA, "page_dirty", f"files: {plan.files_count} not applied", at)
            )
            continue
        target = root_path / page
        try:
            data = _with_files_count(target.read_bytes(), plan.files_count)
        except OSError:
            continue
        if data is None:
            continue
        target.write_bytes(data)
        written.append(page)
    if skipped:
        record_acted(root_path, skipped, _UNCOMMITTED_SHA)
    return written


def record_acted(root: str | Path, facts: Sequence[ActedFact], sha: str) -> None:
    """Append `facts` to the ledger at `ACTED_LEDGER_RELPATH`, stamped with `sha`.

    A fact that already carries a `sha` keeps it; an empty `at` is stamped with today's UTC date.
    """
    if not facts:
        return
    ledger = Path(root) / ACTED_LEDGER_RELPATH
    ledger.parent.mkdir(parents=True, exist_ok=True)
    today = _today()
    lines = [
        json.dumps(
            {
                "page": f.page,
                "sha": f.sha or sha,
                "kind": f.kind,
                "detail": f.detail,
                "at": f.at or today,
            },
            ensure_ascii=False,
        )
        for f in facts
    ]
    with ledger.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines) + "\n")


def read_acted(root: str | Path) -> dict[str, ActedFact]:
    """Return the newest ledger fact per page; an absent ledger is an empty dict.

    Malformed lines are skipped; a later line for the same page replaces an earlier one.
    """
    ledger = Path(root) / ACTED_LEDGER_RELPATH
    try:
        text = ledger.read_text(encoding="utf-8")
    except OSError:
        return {}
    newest: dict[str, ActedFact] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            fact = ActedFact(
                page=str(row["page"]),
                sha=str(row["sha"]),
                kind=str(row["kind"]),
                detail=str(row.get("detail", "")),
                at=str(row.get("at", "")),
            )
        except (ValueError, KeyError, TypeError):
            continue
        newest[fact.page] = fact
    return newest
