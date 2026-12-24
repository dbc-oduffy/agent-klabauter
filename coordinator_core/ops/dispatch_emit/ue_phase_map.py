"""Engine-held agent_type-to-phase map and the example-game-repo gate-metrics row reader.

Example-Game-Repo rows carry agent_type but no phase. Core agents are mapped here; an agent an installed plugin
declares for a research-belt slot takes its phase from that declaration (pre-planning is planning,
end-of-run is review). No subprocess and no git spawn.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import MappingProxyType
from typing import Any, Optional

from coordinator_core.ops.dispatch_emit import research_belts
from coordinator_core.ops.dispatch_emit.plugin_review_overlay import (
    _claude_home,
    _plugin_name,
    installed_plugin_roots,
)

REQUIRED_PHASES = ("sizing", "planning", "review")

GATE_METRICS_TAIL_BYTES = 4 * 1024 * 1024
GATE_METRICS_DECISIONS = ("deny", "clear", "retrieval")
GATE_METRICS_FIELDS = ("ts", "agent_id", "run_id", "session_id", "agent_type", "decision", "tool")

AGENT_TYPE_PHASE = MappingProxyType(
    {
        "coordinator:sizing-scout": "sizing",
        "coordinator:plan-author": "planning",
        "coordinator:exit-criterion-falsifier": "planning",
        "coordinator:plan-reviewer": "review",
        "coordinator:code-reviewer": "review",
        "coordinator:staff-eng": "review",
        "coordinator:executor": "execution",
    }
)

_BARE_PHASE = MappingProxyType({k.rsplit(":", 1)[-1]: v for k, v in AGENT_TYPE_PHASE.items()})

_SLOT_PHASE = MappingProxyType({research_belts.SLOT_PRE_PLANNING: "planning", research_belts.SLOT_END_OF_RUN: "review"})
_declared_cache: dict[str, Any] = {"key": None, "value": None}


def _mtime(path: Path) -> Optional[int]:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _declared_phases() -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """`(full name -> phases, bare name -> phases)` over installed research-belt declarations.

    Cached on the root list and the mtimes of `installed_plugins.json` and each declaration file, so a
    plugin installed or edited after process start is seen on the next call.
    """
    try:
        roots = [Path(r) for r in installed_plugin_roots()]
        key = (
            tuple(str(r) for r in roots),
            _mtime(_claude_home() / "plugins" / "installed_plugins.json"),
            tuple(
                (str(r), slot, _mtime(r / name))
                for r in roots
                for slot, name in research_belts.DECLARATION_FILE.items()
            ),
        )
    except Exception:
        return {}, {}
    if _declared_cache["key"] == key:
        return _declared_cache["value"]
    full: dict[str, set[str]] = {}
    bare: dict[str, set[str]] = {}
    for root in roots:
        plugin = _plugin_name(root)
        for slot, name in research_belts.DECLARATION_FILE.items():
            try:
                doc = json.loads((root / name).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if research_belts.validate_declaration(slot, plugin, doc):
                continue
            selects = doc["selects"]
            phase = _SLOT_PHASE[slot]
            full.setdefault(selects, set()).add(phase)
            bare.setdefault(selects.rpartition(":")[2], set()).add(phase)
    _declared_cache["key"] = key
    _declared_cache["value"] = (full, bare)
    return full, bare


def phase_of(agent_type: Optional[str]) -> Optional[str]:
    """Phase of an agent type; None for null, empty, unmapped or ambiguous, which is never a pass.

    A bare name resolves only when every mapping of that name (core or declared) agrees on the phase.
    """
    if not isinstance(agent_type, str) or not agent_type.strip():
        return None
    name = agent_type.strip()
    if name in AGENT_TYPE_PHASE:
        return AGENT_TYPE_PHASE[name]
    full, bare = _declared_phases()
    if ":" in name:
        phases = full.get(name, set())
    else:
        phases = set(bare.get(name, set()))
        if name in _BARE_PHASE:
            phases.add(_BARE_PHASE[name])
    return next(iter(phases)) if len(phases) == 1 else None


def _tail_lines(path: Path, max_bytes: int) -> list[str]:
    with path.open("rb") as fh:
        size = fh.seek(0, 2)
        start = max(0, size - max_bytes)
        fh.seek(start)
        data = fh.read()
    lines = data.decode("utf-8", errors="replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]
    return lines


def read_gate_metrics(root: Any, run_id: str, max_bytes: int = GATE_METRICS_TAIL_BYTES) -> list[dict]:
    """Rows of the run from the bounded tail of the metrics log; malformed lines are skipped."""
    path = Path(root) / ".coordinator-local" / "ue-research-gate-metrics.jsonl"
    try:
        lines = _tail_lines(path, max_bytes)
    except OSError:
        return []
    rows: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("run_id") != run_id:
            continue
        if row.get("decision") not in GATE_METRICS_DECISIONS:
            continue
        rows.append({field: row.get(field) for field in GATE_METRICS_FIELDS})
    return rows
