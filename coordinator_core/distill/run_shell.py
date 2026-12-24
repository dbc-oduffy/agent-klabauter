"""coordinator_core.distill.run_shell — the shell that replaces a distilled run's requirements.md,
and the period-split ask-to-outcome index.

Reads files and renders text only: no git, no writes.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Sequence

from coordinator_core.session.record_homes import home_rel

SHELL_MARK = "<!-- distilled run shell v1 -->"
SHELL_MAX_BYTES = 1024
INDEX_MAX_BYTES = 200_000
UNKNOWN = "unknown"

_ASK_CHARS = 200
_WIKI_SHOWN = 3
_RUN_BYTES, _SIZING_BYTES, _OUTCOME_BYTES, _WIKI_BYTES, _INDEX_BYTES = 160, 200, 80, 100, 100
_ASK_FILES = ("relayed-ask.md", "ask.md", "pm-intent.md")
_ASK_READ_BYTES = 8192
_STAMP_RE = re.compile(r"(\d{4})(\d{2})(\d{2})T\d{6}")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


@dataclass(frozen=True)
class RunFacts:
    """What the shell and the index say about one run; an unknown value reads ``unknown``."""

    run: str
    started: str
    ended: str
    sizing: str
    outcome: str
    wiki: tuple[str, ...]
    ask_line: str


def _read(path: Path, limit: int = -1) -> str:
    try:
        with open(path, "rb") as fh:
            return fh.read(limit).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _json(path: Path) -> dict:
    try:
        data = json.loads(_read(path) or "null")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _day_of(value: object) -> str:
    m = _DATE_RE.match(_text(value))
    return m.group(0) if m else ""


def _mtime_day(path: Path) -> str:
    try:
        stamp = os.stat(path).st_mtime
    except OSError:
        return ""
    return datetime.fromtimestamp(stamp, timezone.utc).date().isoformat()


def _started(run: str, run_dir: Path) -> str:
    stamp = _STAMP_RE.search(run)
    if stamp:
        return "-".join(stamp.groups())
    named = _DATE_RE.search(run)
    return named.group(0) if named else _mtime_day(run_dir / "run.json") or UNKNOWN


def _ask_line(run_dir: Path) -> str:
    for name in _ASK_FILES:
        for line in _read(run_dir / name, _ASK_READ_BYTES).splitlines():
            line = line.strip()
            if line.startswith("#") or line.startswith("<!--"):
                continue
            line = line.lstrip(">").strip()
            if line:
                return line[:_ASK_CHARS]
    return UNKNOWN


def gather_facts(root: str | Path, run: str, wiki: str | Sequence[str]) -> RunFacts:
    """The facts of run ``run`` from its run.json, tracked outcome, run-outcome.json, halted.json
    and ask files. ``wiki`` is one page (or a ``none: <why>`` note) or a sequence of pages."""
    base = Path(root)
    run_dir = base / home_rel("warp") / run
    run_json = _json(run_dir / "run.json")
    from coordinator_core.ops.dispatch_emit.run_artifacts import outcome_locate

    tracked = _json(base / outcome_locate(base, run))
    result = _json(run_dir / "run-outcome.json")
    halted = _json(run_dir / "halted.json")

    closure = tracked.get("closure")
    verdict = _text(closure.get("verdict")) if isinstance(closure, dict) else ""
    outcome = _text(tracked.get("state")) or _text(halted.get("state")) or _text(result.get("ledger_verdict"))
    if verdict:
        outcome = f"{outcome} ({verdict})" if outcome else verdict

    superseded = halted.get("superseded_evidence")
    ended = _day_of(superseded.get("at")) if isinstance(superseded, dict) else ""
    for name in ("run-outcome.json", "halted.json"):
        ended = ended or _mtime_day(run_dir / name)

    pages = (wiki,) if isinstance(wiki, str) else tuple(wiki)
    return RunFacts(
        run=run,
        started=_started(run, run_dir),
        ended=ended or UNKNOWN,
        sizing=_text(run_json.get("sizing_rel")) or _text(tracked.get("sizing_rel"))
        or _text(halted.get("sizing_rel")) or UNKNOWN,
        outcome=outcome or UNKNOWN,
        wiki=tuple(p.strip() for p in pages if p.strip()) or (UNKNOWN,),
        ask_line=_ask_line(run_dir),
    )


def is_shell(text_or_bytes: str | bytes) -> bool:
    """True when the first line is ``SHELL_MARK``; no other line is looked at."""
    mark = SHELL_MARK.encode("utf-8") if isinstance(text_or_bytes, bytes) else SHELL_MARK
    newline = b"\n" if isinstance(text_or_bytes, bytes) else "\n"
    return text_or_bytes.split(newline, 1)[0].rstrip() == mark


def _one_line(value: str) -> str:
    return " ".join(value.split()) or UNKNOWN


def _clip(value: str, max_bytes: int) -> str:
    value = _one_line(value)
    raw = value.encode("utf-8")
    if len(raw) <= max_bytes:
        return value
    return raw[: max_bytes - 3].decode("utf-8", errors="ignore") + "..."


def render_shell(facts: RunFacts, index_rel: str, *, shelled_at: str = "") -> str:
    """The shell text, at most ``SHELL_MAX_BYTES``, holding no ``## `` heading. Names at most three
    wiki pages (fewer when the bytes do not allow), then ``+N more``."""
    run = _clip(facts.run, _RUN_BYTES)
    shown = min(len(facts.wiki), _WIKI_SHOWN)
    while True:
        wiki = [_clip(p, _WIKI_BYTES) for p in facts.wiki[:shown]]
        if len(facts.wiki) > shown:
            wiki.append(f"+{len(facts.wiki) - shown} more")
        text = "\n".join((
            SHELL_MARK,
            f"# Requirements -- run {run} (distilled)",
            "",
            f"- run: {run}",
            f"- started: {_clip(facts.started, 32)}",
            f"- ended: {_clip(facts.ended, 32)}",
            f"- sizing: {_clip(facts.sizing, _SIZING_BYTES)}",
            f"- outcome: {_clip(facts.outcome, _OUTCOME_BYTES)}",
            f"- wiki: {', '.join(wiki)}",
            f"- index: {_clip(index_rel, _INDEX_BYTES)}",
            *([f"- shelled: {shelled_at}"] if shelled_at else []),
            "",
        ))
        if len(text.encode("utf-8")) <= SHELL_MAX_BYTES or shown == 0:
            return text
        shown -= 1


def _cell(value: str) -> str:
    return _one_line(value).replace("|", "\\|")


def render_index_line(facts: RunFacts) -> str:
    """One newline-terminated table row: run, ask (200 characters at most), sizing, outcome, wiki."""
    cells = (
        facts.run,
        _one_line(facts.ask_line)[:_ASK_CHARS],
        facts.sizing,
        facts.outcome,
        ", ".join(facts.wiki[:_WIKI_SHOWN])
        + (f", +{len(facts.wiki) - _WIKI_SHOWN} more" if len(facts.wiki) > _WIKI_SHOWN else ""),
    )
    return "| " + " | ".join(_cell(c) for c in cells) + " |\n"


def _part_rel(day: str, part: int) -> str:
    suffix = "" if part == 1 else f"-{part}"
    return f"{home_rel('records')}/ask-index/{day[:7]}/{day}{suffix}.md"


def index_file_for(
    root: str | Path, day: str, line_bytes: int, pending: Mapping[str, int] | None = None
) -> str:
    """Repo-relative path of the first part of ``day``'s index that takes ``line_bytes`` more and
    stays within ``INDEX_MAX_BYTES``. ``pending`` maps a part's path to bytes already queued for it
    in this call and not yet written."""
    base, queued, part = Path(root), pending or {}, 1
    while True:
        rel = _part_rel(day, part)
        try:
            size = os.stat(base / rel).st_size
        except FileNotFoundError:
            size = 0
        size += queued.get(rel, 0)
        if size == 0 or size + line_bytes <= INDEX_MAX_BYTES:
            return rel
        part += 1


def indexed_runs(root: str | Path, day: str) -> set[str]:
    """Run ids already holding a row in any part of ``day``'s index. An unreadable part raises
    OSError, so a caller never adds a second row on a partial view."""
    folder = Path(root) / home_rel("records") / "ask-index" / day[:7]
    name = re.compile(re.escape(day) + r"(?:-\d+)?\.md")
    try:
        parts = [p for p in folder.iterdir() if name.fullmatch(p.name)]
    except FileNotFoundError:
        return set()
    runs: set[str] = set()
    for path in parts:
        for line in path.read_text(encoding="utf-8").split("\n"):
            if line.startswith("| "):
                runs.add(line[2:].split(" | ", 1)[0])
    return runs
