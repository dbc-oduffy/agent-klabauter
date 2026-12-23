"""The one status model every family's status line renders from, and the cross-family conformance check."""
from __future__ import annotations

import importlib
import importlib.util
import re
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import ModuleType

from coordinator_core.tui_status import fields

FAMILIES = ("claude", "codex", "grok", "agy", "vibe", "muse")

IDLE_TOKEN = "wf idle"
SEPARATOR = fields.SEPARATOR

ORANGE_AT = {"compaction": 75, "window": 40}
RED_AT = {"compaction": 90, "window": 47}
ORANGE, RED, GOLD, SCARLET, DIM, RESET = (
    "\033[38;5;208m", "\033[31m", "\033[38;5;220m", "\033[38;5;196m", "\033[2m", "\033[0m")
GROUP_EM_GLYPH = "\U0001F9ED"
UHURA_GLYPH = "\U0001F4DE"
BADGE_COLUMNS = 5


@dataclass(frozen=True)
class StatusModel:
    """One session's status facts; `run` is a run record (Mapping or object) or None when idle.

    `holds_uhura` and `group_em` are the standing badges: Uhura leads the line in scarlet, the Group EM
    glyph follows in gold, and the name takes the colour of the strongest one held.
    """

    name: str | None = None
    context_pct: float | None = None
    context_basis: str = "compaction"
    usd: float | None = None
    partial: bool = False
    run: object | None = None
    model: str | None = None
    effort: str | None = None
    extras: tuple[str, ...] = ()
    holds_uhura: bool = False
    group_em: bool = False
    cost_note: str | None = None

    def __post_init__(self) -> None:
        if self.context_basis not in fields.CONTEXT_BASES:
            raise ValueError(f"context_basis must be one of {sorted(fields.CONTEXT_BASES)}, not {self.context_basis!r}")
        model, effort = fields.clean_model_effort(self.model, self.effort)
        object.__setattr__(self, "model", model)
        object.__setattr__(self, "effort", effort)


def paint(text: str, tone: str | None) -> str:
    """Wrap `text` in the ANSI `tone`; `NO_COLOR` or no tone returns it bare."""
    if tone is None or os.environ.get("NO_COLOR"):
        return text
    return f"{tone}{text}{RESET}"


def gauge_tone(pct: float | None, basis: str) -> str | None:
    """Pressure tone of the gauge: dim when unobserved, orange then red toward its 100."""
    if pct is None:
        return DIM
    if pct >= RED_AT[basis]:
        return RED
    return ORANGE if pct >= ORANGE_AT[basis] else None


def badges(status: StatusModel) -> tuple[str, ...]:
    """The standing glyphs leading the line, painted, Uhura first."""
    return (*((paint(UHURA_GLYPH, SCARLET),) if status.holds_uhura else ()),
            *((paint(GROUP_EM_GLYPH, GOLD),) if status.group_em else ()))


def render(status: StatusModel, *, family: str, columns: int | None = None, reserve: int = 0,
           styled: bool = False) -> str:
    """Render `status` as `name · model · effort · context · cost · workflow · extras`.

    One glyph set and one field order for every family; an idle run renders `wf idle`; `reserve` columns
    are held back from `columns`. `family` is validated against `FAMILIES` and never alters the output.
    `styled` adds the one ANSI design: the standing badges, the name's standing tone and the gauge's
    pressure tone.
    """
    if family not in FAMILIES:
        raise KeyError(family)
    held = BADGE_COLUMNS * len(badges(status)) if styled else 0
    budget = None if columns is None else max(0, columns - reserve - held)
    parts, gauge = fields.format_parts(
        status.name, status.context_pct, status.usd, status.partial, tuple(part for part in status.extras if part),
        basis=status.context_basis, run=status.run, columns=budget, run_slot=True,
        lead_optional=(status.model, status.effort), idle=IDLE_TOKEN, cost_note=status.cost_note)
    if not styled:
        return SEPARATOR.join(parts)
    parts = list(parts) or [""]
    if status.name and (status.holds_uhura or status.group_em):
        parts[0] = paint(parts[0], SCARLET if status.holds_uhura else GOLD)
    if gauge is not None and gauge < len(parts):
        parts[gauge] = paint(parts[gauge], gauge_tone(status.context_pct, status.context_basis))
    return SEPARATOR.join((*badges(status), *parts))


REFERENCE = StatusModel(
    name="unimatrix-one", context_pct=42, context_basis="compaction", usd=1.5, partial=False,
    run={"run_id": "ask-20261203T212859-001d69", "stage": "C1", "terminal_outcome": None,
         "exit_code": None, "freshness": "live", "next_action": "review"},
    model="opus", effort="high", extras=("repo",))

_BIN = Path(__file__).resolve().parents[2] / "coordinator" / "bin"
_SOURCES: dict[str, str | Path] = {
    "claude": _BIN / "statusline.py",
    "codex": "coordinator_core.codex_status.render",
    "grok": "coordinator_core.tui_status.grok",
    "agy": "coordinator_core.tui_status.agy",
    "vibe": _BIN / "vibe-status-companion.py",
    "muse": _BIN / "muse-coordinator.py",
}


def _load(source: str | Path) -> ModuleType:
    if isinstance(source, str):
        return importlib.import_module(source)
    if str(_BIN) not in sys.path:
        sys.path.append(str(_BIN))
    spec = importlib.util.spec_from_file_location(f"_tui_status_{source.stem.replace('-', '_')}", source)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {source}")
    module = importlib.util.module_from_spec(spec)
    bin_dir = str(source.parent)
    added = bin_dir not in sys.path
    if added:
        sys.path.append(bin_dir)
    try:
        spec.loader.exec_module(module)
    finally:
        if added and bin_dir in sys.path:
            sys.path.remove(bin_dir)
    return module


def _reference_model(family: str) -> StatusModel:
    module = _load(_SOURCES[family])
    reference = getattr(module, "reference_model", None)
    if reference is None:
        raise LookupError(f"{family} has no reference_model")
    return reference()


ADAPTERS: dict[str, Callable[[], StatusModel]] = {family: partial(_reference_model, family) for family in FAMILIES}


def conformance(columns: int | None = None) -> list[tuple[str, str, bool]]:
    """One `(family, line, conformant)` per family, the line styled.

    Conformant means the family's model equals `REFERENCE` and its line, from the family's own production
    `render_line`, is byte-identical (ANSI included) to the shared design's. A family that fails to load or
    differs is not conformant.
    """
    expected = render(REFERENCE, family="claude", columns=columns, styled=True)
    rows = []
    for family in FAMILIES:
        try:
            status = ADAPTERS[family]()
            line = _load(_SOURCES[family]).render_line(status, columns)
            ok = status == REFERENCE and line == expected
        except Exception as exc:
            line, ok = f"not conformant ({type(exc).__name__}: {exc})", False
        rows.append((family, line, ok))
    return rows
