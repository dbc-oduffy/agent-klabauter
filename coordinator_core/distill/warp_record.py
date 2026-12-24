"""coordinator_core.distill.warp_record — the one readable record distill reads for a finished
``state/warp/<run>``: what was asked, the live EM notes and the outcome.

Pure reads; the caller writes the text to ``<run>/RECORD_FILE``. Quoted text is
blockquoted so its own headings never split the record.
"""

from __future__ import annotations

import re
from pathlib import Path

from coordinator_core.distill.warp_consumed import RECORD_FILE, source_digest_line
from coordinator_core.ops.dispatch_emit import requirements_ledger, run_notes
from coordinator_core.ops.dispatch_emit.ask_contract import (
    RUN_OUTCOME_FILE,
    _read_json_object,
    halt_cause_text,
)
from coordinator_core.ops.dispatch_emit.run_artifacts import read_tracked_outcome
from coordinator_core.rulings.citations import expand_full_text, full_text_pointers
from coordinator_core.session.record_homes import home_dir

_NOTES_FILE = "notes.jsonl"
_ROW_HEADING_RE = re.compile(r"^## ([A-Z]+\d+) \(")


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _quote(text: str) -> str:
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


def _rows(text: str) -> list[tuple[str, str]]:
    """``(id, text)`` of each ``## <id> (...)`` row; tags (timestamps) are dropped."""
    rows: list[tuple[str, str]] = []
    row_id = ""
    quoted: list[str] = []

    def close() -> None:
        if row_id and quoted:
            rows.append((row_id, "\n".join(line[2:] if line.startswith("> ") else line[1:] for line in quoted)))

    for line in text.splitlines():
        if line.startswith("## "):
            close()
            match = _ROW_HEADING_RE.match(line)
            row_id, quoted = (match.group(1) if match else ""), []
        elif row_id and line.startswith(">"):
            quoted.append(line)
    close()
    return rows


def _requirement_rows(text: str) -> str:
    return "\n\n".join(f"{row_id}:\n{_quote(body)}" for row_id, body in _rows(text))


def _all_rows(root: Path, run_dir: Path) -> list[tuple[str, str]]:
    """Every requirement and revision of the run, whole: the view, the ledger behind it, the inbox."""
    rows = _rows(expand_full_text(root, _read(run_dir / "requirements.md")))
    try:
        ledger = requirements_ledger.read_ledger(root, run_dir)
    except (requirements_ledger.LedgerRefused, OSError, ValueError):
        ledger = None
    rows += [(i.id, i.text) for i in ledger.items] if ledger else []
    rows += [(f"Q{n + 1}", e["text"]) for n, e in enumerate(requirements_ledger._inbox(run_dir))]
    return rows


def asked_section(root: str | Path, run: str) -> str:
    """The body of the record's ``Asked`` section, "" when the run holds no ask."""
    run_dir = Path(home_dir(str(root), "warp")) / run
    base = _read(run_dir / "relayed-ask.md") or _read(run_dir / "ask.md")
    seen: set[str] = set()
    parts = [_quote(base)] if base else []
    for row_id, text in _all_rows(Path(root), run_dir):
        text = text.strip()
        if text and text not in seen and text not in base:
            seen.add(text)
            parts.append(f"{row_id}:\n{_quote(text)}")
    intent = _read(run_dir / "pm-intent.md")
    if intent and " ".join(intent.split()) != " ".join(base.split()):
        parts.append("PM intent:\n\n" + _quote(intent))
    return "\n\n".join(parts)


def _notes_section(run_dir: Path, run: str) -> str:
    notes = run_notes.live(run_notes.entries(run_dir / _NOTES_FILE, run))
    return "\n\n".join(f"{e['id']} at {e['at']}:\n{_quote(e['note'])}" for e in notes)


def _chunk_names(chunks: object) -> str:
    if not isinstance(chunks, list):
        return ""
    names = [str(c.get("id") or c.get("chunk_id") or c) if isinstance(c, dict) else str(c) for c in chunks]
    return ", ".join(names)


def _outcome_section(root: Path, run_dir: Path, run: str) -> str:
    tracked = read_tracked_outcome(root, run)
    local = _read_json_object(run_dir / RUN_OUTCOME_FILE) or {}
    halted = _read_json_object(run_dir / "halted.json") or {}
    lines: list[str] = []
    if tracked.get("state"):
        lines.append(f"- state: {tracked['state']}")
    for key, label in (("landed_chunks", "landed chunks"), ("incomplete_chunks", "incomplete chunks")):
        names = _chunk_names(tracked.get(key) or local.get(key))
        if names:
            lines.append(f"- {label}: {names}")
    if halted.get("halted"):
        lines.append(f"- halt kind: {' '.join(str(halted['halted']).split())}")
    reason = halt_cause_text(halted) if halted else ""
    if reason:
        lines.append(f"- halt reason: {reason}")
    return "\n".join(lines)


def build_record(root: str | Path, run: str, *, same_ask_as: str | None = None) -> str:
    """The run's record as markdown; a section with no content is left out. ``same_ask_as`` names
    an earlier run whose Asked section is identical, and replaces that section with one line."""
    run_dir = Path(home_dir(str(root), "warp")) / run
    digest = source_digest_line(run_dir)
    # A shortened row whose whole text cannot be read leaves the record unbound, so the run is kept.
    if full_text_pointers(expand_full_text(Path(root), _read(run_dir / "requirements.md"))):
        digest = ""
    asked = f"Same ask as run {same_ask_as}." if same_ask_as else asked_section(root, run)
    sections = (
        ("Asked", asked),
        ("EM notes", _notes_section(run_dir, run)),
        ("Outcome", _outcome_section(Path(root), run_dir, run)),
    )
    parts = [f"# {run}"] + [f"## {title}\n\n{body}" for title, body in sections if body]
    if digest:
        parts.append(digest)
    return "\n\n".join(parts) + "\n"
