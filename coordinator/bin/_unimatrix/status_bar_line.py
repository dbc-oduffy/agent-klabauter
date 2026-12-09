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


def _workflow_token(session_id: str) -> str | None:
    """The `wf <run_id> <state>` footer for this session's published run; None when idle or unreadable."""
    from coordinator_core.tui_status.fields import footer

    return footer(_session_run(session_id))


_SIBLINGS: dict[str, object] = {}


def _sibling(filename: str) -> object:
    """A `coordinator/bin` script loaded once by path; invariant: these scripts run no launcher side effect at import (every spawn, exec and env write sits under `__main__`)."""
    module = _SIBLINGS.get(filename)
    if module is None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "_status_bar_" + Path(filename).stem.replace("-", "_"), Path(__file__).resolve().parents[1] / filename)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _SIBLINGS[filename] = module
    return module


def _vibe_facts(sid: str) -> dict:
    companion = _sibling("vibe-status-companion.py")
    home = companion.vibe_home()
    meta = companion.session_meta(home, sid)
    if not meta:
        return {}
    model = companion.meta_model(meta)
    calls = companion.journal_calls(home, sid)
    usd, partial = (None, False)
    if calls is not None:
        usd, partial = companion.usage_usd(companion.model_usages(calls, model, companion.rates_from_config(home)))
    return {"model": model, "effort": companion.session_effort(meta, home, model),
            "context_pct": companion.context_pct(calls, model, home), "usd": usd, "partial": partial}


def _muse_facts(sid: str, status: object) -> dict:
    muse = _sibling("muse-coordinator.py")
    model, pct, log_usd = muse._muse_session_facts(sid)
    settings = muse._muse_settings()
    model = model or (settings.get("model") if isinstance(settings.get("model"), str) else None)
    published = muse.usage_usd(status.usage) if status is not None else None
    return {"model": model, "effort": muse._muse_effort(settings, model), "context_pct": pct,
            "usd": published if published is not None else log_usd}


def _default_status_model(row: dict, sid: str, name: str) -> object:
    """The `StatusModel` for a registry row with every field the host's own files observe; a field nothing observed stays None.

    Never raises and spawns nothing: each provider reads its session files in-process.
    """
    from coordinator_core.tui_status.model import StatusModel

    status = None
    try:
        from coordinator_core.tui_status.session_status import SessionStatusStore
        status = SessionStatusStore().read(sid)
    except Exception:
        status = None
    base = {"name": name, "run": _session_run(sid)}
    provider = row.get("provider")
    try:
        if provider in ("mistral", "vibe"):
            facts = _vibe_facts(sid)
        elif provider == "muse":
            facts = _muse_facts(sid, status)
        elif provider == "grok":
            from coordinator_core.tui_status import grok
            observed = grok.session_model(sid)
            facts = {"model": observed.model, "effort": observed.effort}
        elif provider == "codex":
            facts = _codex_facts(sid)
        else:
            facts = {}
    except Exception:
        facts = {}
    try:
        return StatusModel(**base, **facts)
    except Exception:
        return StatusModel(**base)


def _codex_facts(sid: str) -> dict:
    from coordinator_core._settings_home import settings_home

    if not (settings_home() / "state" / "codex-status" / f"{sid}.json").is_file():
        return {}
    from coordinator_core.codex_status.__main__ import cached_snapshot
    from coordinator_core.codex_status.render import to_model

    observed = to_model(cached_snapshot(sid))
    return {"model": observed.model, "effort": observed.effort, "context_pct": observed.context_pct,
            "context_basis": observed.context_basis, "usd": observed.usd, "partial": observed.partial}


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


def _minted(row: dict) -> object:
    """The row's registered name; for a Claude row, its minted Unimatrix `<repo>-<id>` rather than a harness title.

    One read of the router's memo file; any failure leaves the registered name."""
    name = row.get("name")
    if row.get("provider") != "claude" or not isinstance(name, str):
        return name
    try:
        from _unimatrix import protocol
        memo = protocol.read_minted_memo(protocol.router_state_dir())
        return protocol.minted_name({**row, "sessionId": row.get("sessionId") or row.get("session_id")}, memo) or name
    except Exception:  # noqa: BLE001 -- the status line must never crash
        return name


def _text(row: dict, label: str, render: Callable[[str], str] | None) -> str:
    sid = row["session_id"]
    name = _minted(row)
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
        from coordinator_core.tui_status.model import FAMILIES, render
        return render(_default_status_model(row, sid, name), family=_family(row.get("provider"), FAMILIES),
                      styled=True)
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
