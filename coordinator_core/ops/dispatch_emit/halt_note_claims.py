"""What a halted run's delivery note claims as shipped and HEAD will not hold once the halt commit lands.

A halt commit never refuses over its note: the missing files are named in the note's `## Not in HEAD` section and in
the commit's `Left-Out:` lines. HEAD is read once, in process, however many files the note names.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, Mapping, Optional

HEADING = "## Not in HEAD"
#: Opens every `Left-Out:` reason this module gives; `land_run_halt._resend_blocker` never holds a file back for it.
CLAIM_REASON = "claimed in the delivery note"
_SECTION = re.compile(r"^## Not in HEAD[ \t]*\n.*?(?=^#{1,2} |\Z)", re.M | re.S)
_FIRST_H2 = re.compile(r"^## ", re.M)
_FILE_NAME = re.compile(r"^[^*?<>{}|]+/[^/*?<>{}|]+\.\w+$")
_DELETION = re.compile(r"\b(?:delet|remov|retir|drop|gone\b)", re.I)
_WHY_MAX = 160


def _missing(root: Path, note_rel: str, text: str, landing: set, deleted: set, withheld: Mapping) -> Optional[dict]:
    """`{path: why}` of the claimed files HEAD plus `landing` lacks; None when the note is neither landing nor at
    HEAD, or HEAD is unreadable. A claimed deletion (gone from disk, not withheld, so worded) is not missing."""
    from coordinator_core.ops.dispatch_emit.land_run_halt import _differs, _entries_at
    from coordinator_core.ops.dispatch_emit.shipped_claims import _safe_rel, extract_shipped_claims

    claims = {
        c.path: c.anchor for c in extract_shipped_claims(text)
        if _FILE_NAME.match(c.path) and _safe_rel(c.path) and c.path not in landing and c.path not in deleted
    }
    entries = _entries_at(root, None, [note_rel, *claims])
    if entries is None or (note_rel not in landing and note_rel not in entries):
        return None
    changed = set().union(*_differs(root, entries, sorted(p for p in claims if p in entries and p in withheld)))
    out: dict = {}
    for path, anchor in claims.items():
        held = " ".join(str(withheld.get(path) or "").split())[:_WHY_MAX]
        if path in entries:
            if path in changed:
                out[path] = f"the change is withheld: {held}"
        elif held:
            out[path] = f"withheld: {held}"
        elif (root / path).is_file():
            out[path] = "untracked on disk"
        elif not _DELETION.search(anchor):
            out[path] = "no such file on disk"
    return out


def _with_section(text: str, missing: Mapping[str, str]) -> str:
    body = _SECTION.sub("", text)
    if not missing:
        return body
    lines = "\n".join(f"- `{p}`: {why}" for p, why in sorted(missing.items()))
    section = f"{HEADING}\n\nClaimed below, and not in HEAD after the halt commit that lands this note:\n\n{lines}\n\n"
    at = _FIRST_H2.search(body)
    return body[: at.start()] + section + body[at.start():] if at else body.rstrip("\n") + "\n\n" + section.rstrip("\n") + "\n"


def settle(
    root: Path, note_rel: str, *, landing: Iterable[str], deleted: Iterable[str] = (), withheld: Mapping[str, str] = {},
) -> tuple[dict, bool]:
    """`({path: Left-Out reason}, rewritten)`: the note's section brought up to date on disk and what it names.
    Advisory: any failure gives `({}, False)` and the halt commit lands as it would have."""
    try:
        note = root / note_rel
        if not note.is_file():
            return {}, False
        raw = note.read_bytes().decode("utf-8")
        text = raw.replace("\r\n", "\n")
        missing = _missing(root, note_rel, text, set(landing), set(deleted), withheld)
        if missing is None:
            return {}, False
        after = _with_section(text, missing)
        if after != text:
            from coordinator_core.atomic_replace import atomic_write_bytes
            from coordinator_core.git import call_io_scope

            atomic_write_bytes(note, (after.replace("\n", "\r\n") if "\r\n" in raw else after).encode("utf-8"))
            call_io_scope.invalidate(path=note)
        return {p: f"{CLAIM_REASON}: {why}" for p, why in missing.items()}, after != text
    except Exception:  # noqa: BLE001 -- the halt record lands in every case
        return {}, False
