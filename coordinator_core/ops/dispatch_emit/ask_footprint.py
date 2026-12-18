"""Footprint leg for an existing XS sizing: when the leg is owed, its return schema and its prompt.

Pure: no I/O, no spawn. `ask_compose.compose_ask_script` wires the leg ahead of the gate agent.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Collection, Mapping, Optional, Sequence

from coordinator_core.ops.dispatch_emit.ledger_remaining_paths import _clean
from coordinator_core.ops.dispatch_emit.sizing_fire import ARM_XS

#: Same shape `ask_compose._obj` emits.
FOOTPRINT_SCHEMA = {
    "type": "object",
    "required": ["writes"],
    "properties": {
        "writes": {"type": "array", "items": {"type": "string"}},
        "created_dirs": {"type": "array", "items": {"type": "string"}},
    },
}


#: One lexical rule for an admitted footprint write, written in the subset Python `re` and JS `RegExp`
#: share so the composed script and the unit tests apply the same definition. Rejects: empty or
#: blank, POSIX-absolute, `~`, Windows drive, any backslash, glob characters, a `..` segment, a
#: bare `.`, a trailing slash (directory), leading or trailing whitespace, and any CR or LF.
ADMIT_WRITE_PATTERN = (
    r"^(?!/|~|[A-Za-z]:|\.$)(?!.*[\\*?\[\]{}\n\r])(?!(?:.*/)?\.\.(?:/|$))[^\s/](?:.*[^/\s])?$"
)

_ADMIT_RE = re.compile(ADMIT_WRITE_PATTERN)
_PROSE_RE = re.compile(r"[,()]|[^/]{256}")


def is_admitted_write(path: object) -> bool:
    """True when `path` is a repo-relative, in-tree, glob-free file path (lexical; no I/O).

    Also refuses prose: a comma or parenthesis, or a 256-character run without a slash (past any
    filesystem's name limit), never belongs to a path entry.
    """
    return isinstance(path, str) and _ADMIT_RE.fullmatch(path) is not None and _PROSE_RE.search(path) is None


def split_footprint_entry(entry: object) -> tuple[list, list]:
    """``(admitted, refused)`` for one worker footprint/evidence entry.

    An admitted entry is returned whole. A comma-joined list is split on commas: a piece that is
    admitted and names a directory (carries a ``/``) is admitted; every other piece, and a non-string
    entry, is refused by its text (the whole entry when it has no comma). Lexical; no I/O.
    """
    if is_admitted_write(entry):
        return [entry], []
    if not isinstance(entry, str) or "," not in entry:
        return [], [entry if isinstance(entry, str) else repr(entry)]
    admitted: list = []
    refused: list = []
    for piece in (p.strip() for p in entry.split(",")):
        if not piece:
            continue
        (admitted if "/" in piece and is_admitted_write(piece) else refused).append(piece)
    return admitted, refused


def partition_footprint(entries: Sequence[object]) -> tuple[list, list]:
    """``(admitted, refused)`` over *entries* by `split_footprint_entry`, each deduplicated in first-seen order."""
    admitted: dict = {}
    refused: dict = {}
    for entry in entries:
        ok, bad = split_footprint_entry(entry)
        admitted.update(dict.fromkeys(ok))
        refused.update(dict.fromkeys(bad))
    return list(admitted), list(refused)


def admit_writes_js() -> str:
    """JS predicate source `(w) => ...` equal to `is_admitted_write`, for the composed script's filter."""
    return f"((w) => typeof w === 'string' && new RegExp({json.dumps(ADMIT_WRITE_PATTERN)}).test(w))"


def admit_created_dirs_js() -> str:
    """JS expression `((d) => ...)` admitting a `created_dirs` entry: the file rule applied to the entry minus one trailing slash, re-suffixed `/`."""
    return (
        "((d) => typeof d === 'string' && d.endsWith('/') && "
        f"new RegExp({json.dumps(ADMIT_WRITE_PATTERN)}).test(d.replace(/\\/+$/, '')))"
    )


def expand_run_created_dirs(
    repo_root: Path, dirs: Sequence[str], *, existing_at_start: Collection[str] = ()
) -> list[str]:
    """POSIX repo-relative files now under each directory in *dirs* that the run created.

    A directory present in *existing_at_start* (the run-start snapshot, POSIX, no trailing slash) is
    skipped: its files stay governed by the lexical admit rule. A directory failing the lexical rule,
    absent on disk or resolving outside *repo_root* contributes nothing. Pathlib walk, sorted, deduplicated.
    """
    root = Path(repo_root).resolve()
    start = {str(d).replace("\\", "/").strip("/") for d in existing_at_start}
    found: dict[str, None] = {}
    for entry in dirs:
        rel = str(entry).replace("\\", "/").rstrip("/")
        if not is_admitted_write(rel) or rel in start:
            continue
        base = (root / rel).resolve()
        if not base.is_dir() or root not in base.parents:
            continue
        for path in sorted(base.rglob("*")):
            if path.is_file() and not path.is_symlink():
                found.setdefault(path.relative_to(root).as_posix(), None)
    return list(found)


_BATON_SECTIONS = frozenset({"what this covers", "specification", "acceptance criteria"})
_HEADING = re.compile(r"^##\s+(.*?)\s*$")
_BACKTICKED = re.compile(r"`([^`\n]+)`")


def declared_footprint(baton_text: str) -> tuple[str, ...]:
    """Repo-relative file paths the baton's covers, specification and acceptance sections name in backticks.

    Token normalisation is `ledger_remaining_paths._clean`; absolute, drive-lettered, `..` and
    scratch/ tokens are refused there. Pure and lexical: no existence check, first-seen order, deduplicated.
    """
    found: dict[str, None] = {}
    in_section = False
    for line in baton_text.splitlines():
        heading = _HEADING.match(line)
        if heading:
            in_section = heading.group(1).strip().lower() in _BATON_SECTIONS
            continue
        if not in_section:
            continue
        for token in _BACKTICKED.findall(line):
            cleaned = _clean(token)
            if cleaned is not None:
                found.setdefault(cleaned, None)
    return tuple(found)


def memo_send_only(sizing: Mapping, *, writes: Sequence[str] = (), ledger_paths: Sequence[str] = ()) -> bool:
    """True when the sizing's only owed act is a memo send: it names a receiver (`memo_to`), every given write is a memo-outbox draft, and no open register row names a product file (*ledger_paths*)."""
    from coordinator_core.ops.fleet.memo_wire import memo_outbox_topic

    to = sizing.get("memo_to")
    return (
        isinstance(to, str) and bool(to.strip()) and not ledger_paths
        and all(memo_outbox_topic(str(w).replace("\\", "/")) for w in writes)
    )


def footprint_owed(*, arm: Optional[str], writes: Sequence[str], sized_in_run: bool, memo_send: bool = False) -> bool:
    """True when an existing XS sizing reaches the gate with no file footprint.

    A raw or intake ask is sized in run and its scout already authors `writes`, so it is never owed.
    A memo-send-only sizing (`memo_send_only`) owes no product footprint: its one row is the memo's own draft.
    """
    return arm == ARM_XS and not writes and not sized_in_run and not memo_send


def footprint_prompt(*, sizing_rel: str, baton_path: Optional[str]) -> str:
    """The prompt asking an agent for the repo-relative files the ask writes."""
    parts = [
        f"Read the XS sizing at {sizing_rel} (intent, premise.evidence, exit_criterion)."
    ]
    if baton_path:
        parts.append(
            f"Also read the baton record at {baton_path} (its ## Specification and ## Acceptance criteria)."
        )
    parts.append(
        "Return `writes`: the repo-relative FILE paths this ask will create or modify, tests included. "
        "List files only in `writes`: no globs and no directories. Every path is inside this repo. "
        "A directory the ask will create that does not exist in the repo now goes in `created_dirs` "
        "with a trailing slash (e.g. `tests/fixtures/new_dir/`); never list an existing directory there. "
        "Write nothing yourself and run no command."
    )
    return " ".join(parts)
