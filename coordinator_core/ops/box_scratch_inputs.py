"""box.scratch_inputs: code lines and config keys that take an input from a scratch folder. Reads only.

One call covers one registered repo, or part of one. A refused repo is neither opened nor named, and a path
that is refused or looks like a credential is never printed.
"""

from __future__ import annotations

import base64
import binascii
import bisect
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Optional

from coordinator_core import scratch_inputs
from coordinator_core.git import git_state
from coordinator_core.ipc import CallerFacingValidationError, register_op
from coordinator_core.ops import box_root_inventory as bri
from coordinator_core.scratch_reads import configured_scratch_root, scannable

DEFAULT_BUDGET_MS = 150
MAX_BUDGET_MS = 200
#: Listing plus scan; what the listing used comes out of the scan's share.
CALL_SCAN_MS = 450
READ_MAX = 4 * 1024 * 1024
PARSE_MAX = 192 * 1024
NOTE = (
    "Only tracked code, JSON, YAML and TOML files are read; top state, docs and archive folders are not; code that "
    "does not parse is not reported. A listed path is a lead to check. This is not a delete list."
)
LISTS_NOTE = (
    "No repo file was opened and every path is withheld: this box's refusal lists (machine-local "
    "distill.refused_words, distill.refused_senders, distill.refused_repos) are %s. An empty list states that "
    "nothing is refused."
)

_SCHEMA = {
    "type": "object",
    "properties": {
        "cursor": {"type": "string"},
        "budget_ms": {"type": "integer", "minimum": 1, "maximum": MAX_BUDGET_MS},
    },
    "additionalProperties": False,
}
_CURSOR_VERSION = 1
_CURSOR_CAP = 8 * 1024
_SKIPS_PER_CLOCK_CHECK = 512
_RECORD_TOPS = frozenset({"state", "docs", "archive"})
_RECORD_SEGMENTS = frozenset({"scratch", ".coordinator-local"})
_CAPTURE_SEGMENTS = frozenset({"fixtures", "testdata", "captures", "results", "output"})
_SCRATCH_TAILS = (("scratch",), ("state", "scratch"))
_RELATIVE_SCRATCH = ("scratch/", "state/scratch/")
_DRIVE = re.compile(r"[A-Za-z]:")

#: ``((repo path, scratch root, index identity), files)`` of the last repo listed; replaced in one assignment.
_LISTED: Optional[tuple] = None


def _refuse() -> CallerFacingValidationError:
    return CallerFacingValidationError(
        "box.scratch_inputs: the cursor is malformed or the repo list, scratch root or refusal lists changed; "
        "start again without a cursor"
    )


def _fingerprint(repos: list, scratch_root: str, words: tuple) -> str:
    return hashlib.sha256(json.dumps([repos, scratch_root, words]).encode("utf-8")).hexdigest()[:16]


def _encode(fingerprint: str, repo_key: str, last: str) -> str:
    raw = json.dumps([_CURSOR_VERSION, fingerprint, repo_key, last]).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode(cursor: str, fingerprint: str, keys: list) -> tuple[int, str]:
    """``(repo index, last file finished)``."""
    if len(cursor) > _CURSOR_CAP:
        raise _refuse()
    try:
        payload = json.loads(base64.b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True))
        version, seen, repo_key, last = payload
        if version != _CURSOR_VERSION or seen != fingerprint or not isinstance(last, str):
            raise _refuse()
        return keys.index(repo_key), last
    except (binascii.Error, UnicodeError, ValueError, TypeError, RecursionError) as exc:
        raise _refuse() from exc


def _repos(registry: dict, words: tuple) -> tuple[list, int]:
    """``([(key, path)], refused count)``, one entry per canonical path, by key."""
    found: list = []
    seen: set = set()
    refused = 0
    for key, value in sorted(bri._registered_repos(registry).items()):
        expanded = bri._expanded_path(value, registry)
        path = expanded or value
        if (
            bri._closed(key, words)
            or bri._closed(path, words)
            or (expanded and (bri._closed_path(expanded, words) or bri._refused_checkout(expanded, words)))
        ):
            refused += 1
            continue
        canon = bri._canon(expanded) if expanded else path
        if canon not in seen:
            seen.add(canon)
            found.append((key, path))
    return found, refused


def _listing(repo: str, scratch_root: str) -> list:
    """The repo's tracked paths of a scanned file type, sorted."""
    global _LISTED
    identity = (repo, scratch_root, git_state.read_index_stat_identity(repo))
    held = _LISTED
    if held is not None and held[0] == identity:
        return held[1]
    wanted: dict = {}
    files = []
    for name in git_state.read_index_paths(repo):
        suffix = name[name.rfind(".") :]
        keep = wanted.get(suffix)
        if keep is None:
            keep = wanted[suffix] = scannable("a" + suffix) or scratch_inputs.data_scannable("a" + suffix)
        if keep:
            files.append(name)
    files.sort()
    _LISTED = (identity, files)
    return files


def _is_record(rel: str, data: bool) -> bool:
    parts = rel.split("/")
    folders = parts[:-1]
    if folders and folders[0] in _RECORD_TOPS:
        return True
    if not _RECORD_SEGMENTS.isdisjoint(folders):
        return True
    return data and not _CAPTURE_SEGMENTS.isdisjoint(folders)


def _exists(path: str, folders: list, settings: dict, words: tuple) -> tuple[bool, Optional[bool]]:
    """``(withheld, target_exists)``; ``folders`` are tried in turn for a relative path."""
    if scratch_inputs.looks_secret(path) or bri._closed(path, words):
        return True, None
    if "*" in path or path.startswith("paths.scratch_root"):
        return False, None
    if path.startswith(("${", "~")):
        expanded = bri._expanded_path(path, settings)
        if expanded is None:
            return False, None
        candidates = [expanded]
    elif path.startswith(("$", "%", "{")) or (os.name != "nt" and _DRIVE.match(path)):
        return False, None
    elif os.path.isabs(path):
        candidates = [os.path.normpath(path)]
    else:
        candidates = [os.path.normpath(os.path.join(folder, path)) for folder in folders]
    for candidate in candidates:
        # The string test comes first: the path test resolves links, which looks at the target.
        if bri._closed(candidate, words) or scratch_inputs.looks_secret(candidate):
            return True, None
        if bri._closed_path(candidate, words):
            return True, None
    if not candidates:
        return False, None
    return False, any(os.path.lexists(candidate) for candidate in candidates)


def _shown_key(key: Optional[str], words: tuple) -> tuple[Optional[str], bool]:
    """``(key, withheld)``."""
    if key is not None and (bri._closed(key, words) or scratch_inputs.looks_secret(key)):
        return None, True
    return key, False


def _file_rows(repo: str, rel: str, hits: list, settings: dict, words: tuple) -> list:
    folders = [repo, os.path.join(repo, os.path.dirname(rel))]
    rows = []
    for hit in hits:
        withheld, exists = _exists(hit.path, folders, settings, words)
        key, key_withheld = _shown_key(hit.key, words)
        rows.append({
            "file": rel,
            "line": hit.line,
            "key": key,
            "path": None if withheld else hit.path,
            "withheld": withheld or key_withheld,
            "target_exists": exists,
        })
    return rows


def _scan(
    repo: str, files: list, start: int, budget_ms: float, scratch_root: str, settings: dict, words: tuple
) -> tuple[list, dict, list, int]:
    """``(rows, skipped, too_large names, index after the last file finished)``."""
    deadline = time.monotonic() + budget_ms / 1000
    rows: list = []
    skipped = {"run_records": 0, "too_large": 0, "unparsed": 0, "unreadable": 0}
    large: list = []
    drive = bool(_DRIVE.match(scratch_root))
    leaf = scratch_root.replace("\\", "/").rstrip("/").rpartition("/")[2]
    needles = [b"scratch"]
    if leaf:
        needles.append((leaf.lower() if drive else leaf).encode("utf-8"))
    reads = 0
    at = start
    while at < len(files):
        rel = files[at]
        data = scratch_inputs.data_scannable(rel)
        record = _is_record(rel, data)
        refused = not record and bri._closed(rel, words)
        # A skipped file costs next to nothing, so only a long run of them looks at the clock.
        due = reads if not (record or refused) else (at > start and (at - start) % _SKIPS_PER_CLOCK_CHECK == 0)
        if due and time.monotonic() > deadline:
            break
        at += 1
        if record:
            skipped["run_records"] += 1
            continue
        if refused:
            continue
        reads += 1
        raw = bri._read_plain(os.path.join(repo, rel), READ_MAX + 1)
        if raw is None:
            skipped["unreadable"] += 1
            continue
        if len(raw) <= READ_MAX:
            folded = raw.lower() if drive else raw
            if not any(needle in folded for needle in needles):
                continue
        if len(raw) > PARSE_MAX:
            skipped["too_large"] += 1
            large.append(rel)
            continue
        text = raw.decode("utf-8-sig", "replace")
        read = scratch_inputs.data_reads if data else scratch_inputs.code_reads
        hits = read(rel, text, repo_root=repo, scratch_root=scratch_root)
        if hits is None:
            skipped["unparsed"] += 1
            continue
        rows.extend(_file_rows(repo, rel, hits, settings, words))
    return rows, skipped, large, at


def _setting_rows(settings: dict, expand: dict, scratch_root: str, repos: list, words: Optional[tuple]) -> list:
    """Data keys whose value lies in scratch; with ``words`` None every path is withheld."""
    canon = bri._canon if words is not None else lambda p: os.path.normcase(os.path.abspath(p))
    roots = [scratch_root] if scratch_root else []
    roots += [os.path.join(path, *tail) for _key, path in repos if os.path.isabs(path) for tail in _SCRATCH_TAILS]
    roots = [canon(root) for root in roots]
    rows = []
    for name in sorted(settings):
        if not scratch_inputs.is_data_key(name) or (words is not None and bri._closed(name, words)):
            continue
        value = settings[name]
        for item in value if isinstance(value, list) else [value]:
            if not isinstance(item, str):
                continue
            expanded = bri._expanded_path(item, expand)
            if expanded is None:
                if not item.replace("\\", "/").startswith(_RELATIVE_SCRATCH):
                    continue
                shown = item
            else:
                refused = words is not None and bri._closed(expanded, words)
                target = os.path.normcase(expanded) if refused else canon(expanded)
                if not any(bri._within(target, root) for root in roots):
                    continue
                shown = expanded
            key = None if scratch_inputs.looks_secret(name) else name
            if words is None:
                withheld, exists = True, None
            else:
                withheld, exists = _exists(shown, [], expand, words)
            rows.append({
                "key": key,
                "path": None if withheld else shown,
                "withheld": withheld or key is None,
                "target_exists": exists,
            })
    return rows


def scratch_input_page(cursor: Optional[str] = None, budget_ms: int = DEFAULT_BUDGET_MS) -> dict:
    """One page; follow ``cursor`` until ``complete``."""
    started_cpu = time.thread_time()
    scratch_root = configured_scratch_root() or ""
    registry, words, lists = bri._refusals()
    settings, unread = bri._settings()
    expand = {k: v for k, v in settings.items() if k != "paths.scratch_root"}
    if scratch_root:
        expand["paths.scratch_root"] = scratch_root
    reply = {
        "settings": None,
        "settings_unread": unread,
        "repo": None,
        "rows": [],
        "skipped": {"run_records": 0, "too_large": 0, "unparsed": 0, "unreadable": 0},
        "too_large_files": [],
        "repos_refused": 0,
        "refusal_lists": lists,
        "note": NOTE,
        "complete": True,
        "cursor": None,
    }

    if words is None:
        repos = [
            (key, bri._expanded_path(value, settings) or value)
            for key, value in sorted(bri._registered_repos(settings).items())
        ]
        reply["settings"] = _setting_rows(settings, expand, scratch_root, repos, None)
        reply["note"] = f"{LISTS_NOTE % lists} {NOTE}"
    else:
        repos, reply["repos_refused"] = _repos(registry, words)
        keys = [key for key, _path in repos]
        fingerprint = _fingerprint(repos, scratch_root, words)
        index, last = _decode(cursor, fingerprint, keys) if cursor else (0, "")
        if not cursor:
            reply["settings"] = _setting_rows(settings, expand, scratch_root, repos, words)
        if repos:
            _page(reply, repos, index, last, fingerprint, budget_ms, scratch_root, expand, words)

    reply["process_ms"] = round((time.thread_time() - started_cpu) * 1000, 1)
    return reply


def _page(
    reply: dict, repos: list, index: int, last: str, fingerprint: str, budget_ms: int,
    scratch_root: str, settings: dict, words: tuple,
) -> None:
    """Fill ``reply`` with repo ``index`` from the file after ``last``, and point the cursor past what it covered."""
    key, path = repos[index]
    state, files = "ok", []
    listing_started = time.thread_time()
    if not os.path.isdir(path):
        state = "missing"
    elif not os.path.lexists(os.path.join(path, ".git")):
        state = "not_a_repo"
    else:
        try:
            files = _listing(path, scratch_root)
        except Exception:  # noqa: BLE001 -- a split, unmerged or malformed index costs that repo, not the pass
            state = "unreadable"
    listed_ms = (time.thread_time() - listing_started) * 1000
    reply["repo"] = {"key": key, "path": path, "state": state}

    start = bisect.bisect_right(files, last) if last else 0
    share = max(0.0, min(budget_ms, CALL_SCAN_MS - listed_ms))
    rows, skipped, large, at = _scan(path, files, start, share, scratch_root, settings, words)
    reply.update(rows=rows, skipped=skipped, too_large_files=large)

    if at < len(files):
        # A page that finished no file repeats the one it was given.
        following = (key, files[at - 1] if at else "")
    elif index + 1 < len(repos):
        following = (repos[index + 1][0], "")
    else:
        return
    reply["complete"] = False
    reply["cursor"] = _encode(fingerprint, *following)


@register_op("box.scratch_inputs", params_schema=_SCHEMA)
def scratch_inputs_op(params: object, repo_root: Optional[Path] = None) -> dict:
    """Inputs that registered repos and machine-local data keys take from a scratch folder, one repo per page.

    A repo scratch folder, state/scratch and paths.scratch_root count. `rows` names file, line (code) or key
    (JSON, YAML, TOML), path and `target_exists`; the first page's `settings` names data keys already set that
    way. A `withheld` row's path is refused or looks like a credential. Skipped files are counted in `skipped`,
    and each file too large to parse is named. Refusal lists other than `ok` mean no repo file was opened.

    No argument is needed for a first page; pass `cursor` back until `complete`. Optional `budget_ms` (default
    150, max 200) bounds one call's scan. Reads only, writes nothing, and is not a delete or move list.
    """
    p = params if isinstance(params, dict) else {}
    unknown = set(p) - set(_SCHEMA["properties"])
    if unknown:
        raise CallerFacingValidationError(f"box.scratch_inputs: unknown fields {sorted(unknown)}")
    cursor = p.get("cursor")
    if cursor is not None and not isinstance(cursor, str):
        raise CallerFacingValidationError("box.scratch_inputs: cursor must be a string")
    budget = p.get("budget_ms", DEFAULT_BUDGET_MS)
    if isinstance(budget, bool) or not isinstance(budget, int) or not 1 <= budget <= MAX_BUDGET_MS:
        raise CallerFacingValidationError(f"box.scratch_inputs: budget_ms must be an integer in 1..{MAX_BUDGET_MS}")
    return scratch_input_page(cursor, budget)
