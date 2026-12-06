"""Resolve the one status-bar line for a host process from the native host registry; read-only, never raises."""
from __future__ import annotations

import sys
import time
from collections.abc import Callable
from pathlib import Path

CACHE_SECONDS = 1.0
RESCAN_SECONDS = 10.0
LABELS = {"mistral": "vibe"}

_clock: Callable[[], float] = time.monotonic
_lines: dict[tuple, tuple[float, str]] = {}
_matched: dict[tuple[str, int], tuple[str, float]] = {}


def _registry() -> object:
    """The engine's external_registry module, putting the engine root on sys.path when it is not importable."""
    try:
        from coordinator_core.session import external_registry
        return external_registry
    except ImportError:
        from _unimatrix.hook_roots import hook_engine_root
        root = str(hook_engine_root(__file__))
        if root not in sys.path:
            sys.path.insert(0, root)
        from coordinator_core.session import external_registry
        return external_registry


def _tree(pid: int) -> set[int]:
    found = {pid}
    try:
        import psutil
        found.update(c.pid for c in psutil.Process(pid).children(recursive=True))
    except Exception:
        pass
    return found


def _recency(row: dict) -> float:
    for key in ("observed_at", "start_epoch"):
        value = row.get(key)
        if type(value) in (int, float):
            return float(value)
    return 0.0


def _newest_row(registry, vendor: str, pid: int) -> dict | None:
    tree = _tree(pid)
    rows = [r for r in registry.snapshot().values() if r.get("provider") == vendor and r.get("pid") in tree]
    return max(rows, key=_recency) if rows else None


def _resolve(registry, vendor: str, pid: int, now: float) -> dict | None:
    key = (vendor, pid)
    held = _matched.get(key)
    if held is not None and now - held[1] < RESCAN_SECONDS:
        row = registry.lookup(held[0])
        if row is not None and row.get("provider") == vendor:
            return row
    row = _newest_row(registry, vendor, pid)
    if row is None:
        _matched.pop(key, None)
        return None
    _matched[key] = (row["session_id"], now)
    return row


def _session_run(session_id: str) -> object | None:
    """The run published to this session's registration; None when idle or unreadable."""
    try:
        from coordinator_core.tui_status.session_status import SessionStatusStore
        status = SessionStatusStore().read(session_id)
        return status.run if status is not None else None
    except Exception:
        return None


def _family(provider: object, families: tuple[str, ...]) -> str:
    """The status family for a registry provider; an unlisted provider renders with the default glyph set."""
    family = {"mistral": "vibe"}.get(provider, provider)
    return family if family in families else "claude"


def _named(shown: str, name: object) -> str:
    """`shown` with an unresolved leading route slot (`unknown`) replaced by the registry row's own name.

    invariant: the matched row is the evidence of the route, so a renderer that cannot re-resolve it never hides it.
    """
    if not (isinstance(name, str) and name):
        return shown
    first, sep, rest = shown.partition(" · ")
    return f"{name}{sep}{rest}" if first == "unknown" else shown


def _text(row: dict, label: str, render: Callable[[str], str] | None) -> str:
    sid = row["session_id"]
    name = row.get("name")
    if render is not None:
        try:
            shown = render(sid)
            if isinstance(shown, str) and shown.strip():
                return _named(shown, name)
        except Exception:
            pass
    if not (isinstance(name, str) and name):
        return f"{label} · unnamed"
    try:
        from coordinator_core.tui_status.model import FAMILIES, StatusModel, render
        return render(StatusModel(name=name, run=_session_run(sid)), family=_family(row.get("provider"), FAMILIES))
    except Exception:
        return name


def _local_box() -> str | None:
    try:
        from _unimatrix.paths import local_box
        return local_box() or None
    except Exception:
        return None


def _box_suffix(row: dict) -> str:
    """` @<box>` for the row's own box, else this box; "" when neither resolves."""
    box = row.get("box")
    box = box if isinstance(box, str) and box.strip() else _local_box()
    return f" @{box}" if box else ""


def _boxed(line: str, row: dict) -> str:
    """`line` with the box suffix after its leading session-name slot; unchanged when no box resolves."""
    first, sep, rest = line.partition(" · ")
    return f"{first}{_box_suffix(row)}{sep}{rest}"


def line_for_pid(vendor: str, pid: int, render: Callable[[str], str] | None = None) -> str:
    """The status line for the `vendor` session registered under `pid` or a descendant; `<vendor> · starting` before one is.

    `vendor` is the registry provider. The newest registration wins. `render(session_id)` supplies the host's own text,
    else the registered name plus the workflow token when one is published. A registered line carries
    `@<box>` beside the session name. Cached for one second; never raises.
    """
    label = LABELS.get(vendor, vendor)
    key = (vendor, pid, render)
    try:
        now = _clock()
        cached = _lines.get(key)
        if cached is not None and now - cached[0] < CACHE_SECONDS:
            return cached[1]
        row = _resolve(_registry(), vendor, pid, now)
        line = f"{label} · starting" if row is None else _boxed(_text(row, label, render), row)
    except Exception:
        line = f"{label} · starting"
    _lines[key] = (_clock(), line)
    return line
