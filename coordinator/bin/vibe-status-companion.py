#!/usr/bin/env python3
"""Vibe status companion: one Mistral (Vibe) session's address, spend and workflow, read-only.

The owner is the registered native session UUID: the address is the alias the engine registry
holds for that exact UUID (a stale or wrong-PID row resolves to nothing, shown `unknown`), and the
workflow is the run published to that UUID's registration. Vibe's own session files supply the
rest: the model from `unified/<sid>/meta.json`, per-call token usage from the session journal,
and effective USD-per-million rates and `auto_compact_threshold` from `[[models]]` in
`<vibe home>/config.toml` (the threshold falls back to `model_catalog_cache.json`, which feeds
the context gauge). A missing count or rate shows `unknown`, never 0. `--follow` re-renders on
every change without a refresh.

`live_sessions` still lists the sessions Vibe's active locks report, for inventory only; a lock is
never used to pick the owner. Never writes anything. Vibe paths derive from $VIBE_HOME, else
`<home>/.vibe`.
"""
from __future__ import annotations

import json
import os
import sys
import time
import tomllib
from collections.abc import Callable
from pathlib import Path

from _unimatrix.proc import pid_alive  # trap: os.kill(pid, 0) is CTRL_C_EVENT on Windows
from _unimatrix.pty_bar import paint_row


_ENGINE_ROOT: str | None = None


def use_engine_root(root: str | None) -> None:
    """Resolve the engine from this verified root (a hook's --engine-root) instead of the locator ladder."""
    global _ENGINE_ROOT
    _ENGINE_ROOT = root


def _run_time_root() -> str | None:
    """The engine root the hook resolver names (registry key under the settings home); None when it names none."""
    try:
        from _unimatrix.hook_roots import hook_engine_root

        return str(hook_engine_root(__file__))
    except Exception:
        return None


def _stamped(root: str) -> bool:
    try:
        return bool((Path(root) / "coordinator_core" / "_engine_stamp").read_bytes())
    except OSError:
        return False


def _unstamped_root() -> str | None:
    """The explicit root, else the run-time root, when it lacks the engine stamp; None when the root is stamped or none resolves."""
    root = _ENGINE_ROOT or _run_time_root()
    return root if root and not _stamped(root) else None


def _engine_ready() -> bool:
    """Put the engine on sys.path (the same route vibe-coordinator uses); False when it is absent.

    An explicit root must carry the engine stamp. With none, the run-time resolver's root is used when stamped,
    else the locator ladder; `_unstamped_root` names the root a fallback or a refusal skipped.
    """
    try:
        root = _ENGINE_ROOT
        if root:
            if not _stamped(root):
                return False
        else:
            root = _run_time_root()
            if root and not _stamped(root):
                root = None
        lib = str(Path(__file__).resolve().parent / "lib")
        if lib not in sys.path:
            sys.path.insert(0, lib)
        import cc_invoke

        if root:
            cc_invoke.place_engine_root_on_path(root)
        else:
            cc_invoke.ensure_engine_on_path(__file__)
        import coordinator_core.tui_status.session_status  # noqa: F401
        return True
    except Exception:
        return False


def vibe_home(env: dict[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    return Path(env["VIBE_HOME"]) if env.get("VIBE_HOME") else Path.home() / ".vibe"


def _session_dir(home: Path, sid: str) -> Path | None:
    # Subagent sessions live beside roots as child-<hex>; only real session dirs carry a meta.json.
    d = home / "logs" / "session" / "unified" / sid
    return d if (d / "meta.json").is_file() else None


def _index_entry(home: Path, sid: str) -> dict:
    try:
        index = json.loads((home / "logs" / "session" / "unified" / ".session-index.json").read_text(encoding="utf-8"))
        entries = index.get("sessions", index) if isinstance(index, dict) else index
        for e in entries if isinstance(entries, list) else []:
            if isinstance(e, dict) and (e.get("session_id") == sid or e.get("id") == sid):
                return e
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return {}


def registered_owner(sid: str) -> object | None:
    """The engine's SessionOwner for exactly this native UUID, or None (unregistered, ended, stale PID/birth)."""
    if not _engine_ready():
        return None
    from coordinator_core.tui_status.session_status import registered_session_owner

    try:
        return registered_session_owner(sid)
    except Exception:
        return None


def routing_name(sid: str, resolve_owner=None) -> str | None:
    """The versioned engine address registered for this session UUID; None when it has none."""
    owner = (resolve_owner or registered_owner)(sid)
    alias = getattr(owner, "alias", None)
    return alias if isinstance(alias, str) and alias else None


def session_meta(home: Path, sid: str) -> dict:
    sdir = _session_dir(home, sid)
    if sdir is None:
        return {}
    try:
        return json.loads((sdir / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def meta_model(meta: dict) -> str | None:
    cfg = meta.get("config") or {}
    model = cfg.get("active_model") or cfg.get("model_name")
    return model if isinstance(model, str) and model else None


VIBE_EFFORT_ENV = "COORDINATOR_VIBE_EFFORT"


def _text(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def session_effort(meta: dict, home: Path, model: str | None) -> str | None:
    """The thinking level of one session: `meta.json` config, then `COORDINATOR_VIBE_EFFORT` (the launcher exports the `--thinking` it passed, which Vibe does not save), then `config.toml` (the matching `[[models]]` entry, else top-level `thinking`)."""
    cfg = meta.get("config") if isinstance(meta, dict) else None
    cfg = cfg if isinstance(cfg, dict) else {}
    for value in (cfg.get("thinking"), cfg.get("reasoning_effort"), os.environ.get(VIBE_EFFORT_ENV)):
        if (found := _text(value)) is not None:
            return found
    try:
        doc = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    for entry in doc.get("models") or []:
        if isinstance(entry, dict) and model and model in (entry.get("name"), entry.get("alias")):
            if (found := _text(entry.get("thinking"))) is not None:
                return found
    return _text(doc.get("thinking"))


_JOURNAL_INCREMENTAL_FLOOR = 65_536
_JOURNAL_TAIL_CHECK = 64
_JOURNAL_CACHE: dict[Path, tuple[tuple[int, int, int], int, bytes, list[tuple[str, str | None, dict]]]] = {}


def _parse_completion_lines(text: str) -> list[tuple[str, str | None, dict]]:
    rows: list[tuple[str, str | None, dict]] = []
    for raw_line in text.splitlines():
        try:
            rec = json.loads(raw_line)
        except ValueError:
            continue
        res = (rec.get("payload") or {}).get("result") if isinstance(rec, dict) else None
        if not isinstance(res, dict) or res.get("type") != "completion_succeeded":
            continue
        action = res.get("action_id")
        if not isinstance(action, str):
            continue
        result = res.get("result") or {}
        usage, model = result.get("usage"), result.get("model")
        rows.append((action, model if isinstance(model, str) else None, usage if isinstance(usage, dict) else {}))
    return rows


def _journal_completions(path: Path) -> list[tuple[str, str | None, dict]] | None:
    """(action id, model, usage) per completed call in one journal file; uses an offset watermark past 64 KiB."""
    try:
        info = path.stat()
        stamp = (info.st_dev, info.st_ino, info.st_mtime_ns)
        cached = _JOURNAL_CACHE.get(path)
        if cached is not None and cached[0] == stamp and cached[1] == info.st_size:
            return cached[3]
        if (
            cached is not None
            and cached[0][:2] == (info.st_dev, info.st_ino)
            and cached[1] >= _JOURNAL_INCREMENTAL_FLOOR
            and info.st_size >= cached[1]
        ):
            offset, tail, prev_rows = cached[1], cached[2], cached[3]
            with path.open("rb") as fh:
                check_len = min(offset, _JOURNAL_TAIL_CHECK)
                fh.seek(offset - check_len)
                if fh.read(check_len) == tail:
                    delta = fh.read()
                    last_nl = delta.rfind(b"\n")
                    complete = delta[: last_nl + 1] if last_nl >= 0 else b""
                    new_offset = offset + len(complete)
                    rows = (
                        [*prev_rows, *_parse_completion_lines(complete.decode("utf-8", errors="replace"))]
                        if complete
                        else prev_rows
                    )
                    new_tail = (tail + complete)[-_JOURNAL_TAIL_CHECK:] if complete else tail
                    _JOURNAL_CACHE[path] = (stamp, new_offset, new_tail, rows)
                    return rows
        if info.st_size >= _JOURNAL_INCREMENTAL_FLOOR:
            raw = path.read_bytes()
            last_nl = raw.rfind(b"\n")
            complete = raw[: last_nl + 1] if last_nl >= 0 else b""
            rows = _parse_completion_lines(complete.decode("utf-8", errors="replace"))
            _JOURNAL_CACHE[path] = (stamp, len(complete), complete[-_JOURNAL_TAIL_CHECK:], rows)
            return rows
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    rows = _parse_completion_lines(text)
    _JOURNAL_CACHE[path] = (stamp, info.st_size, b"", rows)
    return rows


def journal_calls(home: Path, sid: str) -> list[dict] | None:
    """Each completed model call's usage object once (by action id), oldest first; a call that reports no usage
    carries an empty usage, so its model prices as unknown; None when no journal is readable."""
    jdir = home / "logs" / "session" / "unified" / sid / "journal"
    try:
        files = sorted(jdir.glob("*.jsonl"))
    except OSError:
        return None
    if not files:
        return None
    seen: set[str] = set()
    calls: list[dict] = []
    for path in files:
        rows = _journal_completions(path)
        if rows is None:
            return None
        for action, model, usage in rows:
            if action not in seen:
                seen.add(action)
                calls.append({"model": model, "usage": usage})
    return calls


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def model_usages(calls: list[dict], default_model: str | None, rates_for) -> tuple:
    """One ModelUsage per model: uncached input (input minus cached, so no token bills twice), output, cache reads and writes.

    A count absent from any call of that model is None for the whole model.
    """
    from coordinator_core.tui_status.session_status import ModelUsage

    totals: dict[str, dict] = {}
    for call in calls:
        model = call["model"] or default_model or "unknown"
        u = call["usage"]
        cached = _count(u.get("cached_input_tokens"))
        total_in = _count(u.get("input_tokens"))
        fields = {
            "input": None if total_in is None or cached is None or cached > total_in else total_in - cached,
            "output": _count(u.get("output_tokens")),
            "cache_read": cached,
            "cache_write": _count(u.get("cache_write_tokens")),
        }
        acc = totals.setdefault(model, {k: 0 for k in fields})
        for key, value in fields.items():
            acc[key] = None if acc[key] is None or value is None else acc[key] + value
    return tuple(
        ModelUsage("mistral", model, acc["input"], acc["output"], acc["cache_read"], rates_for(model), acc["cache_write"])
        for model, acc in sorted(totals.items())
    )


# external-constraint: Mistral list rates, USD per million tokens (input, output), https://mistral.ai/pricing;
# first matching prefix wins, so devstral-small precedes devstral.
ESTIMATED_RATES = {
    "mistral-large": (0.5, 1.5),
    "mistral-medium": (0.4, 2.0),
    "mistral-small": (0.1, 0.3),
    "devstral-small": (0.1, 0.3),
    "devstral": (0.4, 2.0),
}


def estimated_rates(model: str) -> object | None:
    """The stand-in EffectiveRates for a model family Vibe's config leaves unpriced, else None.

    trap: an estimate, not a quote; a `[[models]]` price always wins, and only a family named in ESTIMATED_RATES matches.
    """
    from coordinator_core.tui_status.session_status import EffectiveRates

    for prefix, (inp, out) in ESTIMATED_RATES.items():
        if model.startswith(prefix):
            return EffectiveRates(f"estimate: {prefix} list rate, no [[models]] price in config.toml", inp, out, inp)
    return None


def rates_from_config(home: Path) -> "Callable[[str], object | None]":
    """A resolver model-name -> EffectiveRates from `[[models]]` price keys (USD per million tokens), else the
    family estimate, else None when unpriced.

    `cached_input_price` unset bills cache reads at `input_price`, as Vibe's schema declares; no
    cache-write price exists, so a nonzero cache-write count leaves the model's cost unknown.
    """
    from coordinator_core.tui_status.session_status import EffectiveRates

    try:
        models = tomllib.loads((home / "config.toml").read_text(encoding="utf-8")).get("models") or []
    except (OSError, tomllib.TOMLDecodeError):
        models = []

    def resolve(model: str) -> object | None:
        for entry in models:
            if isinstance(entry, dict) and model in (entry.get("name"), entry.get("alias")):
                inp, out = entry.get("input_price"), entry.get("output_price")
                cached = entry.get("cached_input_price", inp)
                nums = [v for v in (inp, out, cached) if type(v) in (int, float)]
                if len(nums) != 3:
                    return None
                return EffectiveRates(f"{home / 'config.toml'} [[models]] {model}", float(inp), float(out), float(cached))
        return estimated_rates(model)

    return resolve


def _threshold(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def compact_threshold(home: Path, model: str | None) -> int | None:
    """Tokens at which Vibe compacts `model`: its `[[models]]` entry in config.toml, else the id or alias in
    the newest `model_catalog_cache.json` entry; None when neither names a positive int. Never raises.

    trap: no fallback to another model's threshold; a wrong denominator reads as a true gauge.
    """
    if not model:
        return None
    try:
        models = tomllib.loads((home / "config.toml").read_text(encoding="utf-8")).get("models") or []
    except (OSError, tomllib.TOMLDecodeError):
        models = []
    for entry in models:
        if isinstance(entry, dict) and model in (entry.get("name"), entry.get("alias")):
            found = _threshold(entry.get("auto_compact_threshold"))
            if found is not None:
                return found
    try:
        cache = json.loads((home / "model_catalog_cache.json").read_text(encoding="utf-8"))
        entries = [e for e in cache.values() if isinstance(e, dict)]
        newest = max(entries, key=lambda e: e.get("stored_at_timestamp") if type(e.get("stored_at_timestamp")) in (int, float) else -1)
        for m in newest["payload"]["models"]:
            if isinstance(m, dict) and (m.get("id") == model or model in (m.get("aliases") or [])):
                return _threshold((m.get("parameters") or {}).get("auto_compact_threshold"))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def context_pct(calls: list[dict] | None, default_model: str | None, home: Path) -> float | None:
    """Percent of the compaction threshold used (100 at compaction), from the newest completed call."""
    if not calls:
        return None
    newest = calls[-1]
    used_in, used_out = _count(newest["usage"].get("input_tokens")), _count(newest["usage"].get("output_tokens"))
    limit = compact_threshold(home, newest["model"] or default_model)
    if used_in is None or used_out is None or limit is None:
        return None
    return max(0.0, 100.0 * (used_in + used_out) / limit)


def usage_usd(usages: tuple) -> tuple[float | None, bool]:
    """(USD, partial): the sum over models whose counts and rates are all known; partial when some model is not.

    An empty tuple (a session with no completed call) is $0.00; no priced model at all is None.
    """
    total, priced, unpriced = 0.0, 0, 0
    for u in usages:
        r = u.rates
        counts = (u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens)
        write_ok = u.cache_write_tokens == 0 or (u.cache_write_tokens is not None and r is not None
                                                  and r.cache_write_per_million is not None)
        if r is None or None in counts or None in (r.input_per_million, r.output_per_million, r.cache_read_per_million) \
                or not write_ok:
            unpriced += 1
            continue
        total += (u.input_tokens * r.input_per_million + u.output_tokens * r.output_per_million
                  + u.cache_read_tokens * r.cache_read_per_million
                  + u.cache_write_tokens * (r.cache_write_per_million or 0.0)) / 1_000_000
        priced += 1
    if not usages:
        return 0.0, False
    return (total if priced else None), bool(priced and unpriced)


def workflow_token(sid: str, store=None, *, compact: bool = False) -> str | None:
    """Project the workflow state for this exact registration."""
    if not _engine_ready():
        return None
    from coordinator_core.tui_status.session_status import SessionStatusStore

    try:
        status = (store or SessionStatusStore()).read(sid)
    except Exception:
        return None
    run = status.run if status is not None else None
    if run is None:
        return None
    from coordinator_core.tui_status.fields import footer, run_label

    if compact:
        return footer(run, compact=True, label=True)
    token = f"wf {run_label(run.run_id)} {run.terminal_outcome or run.stage or 'unknown'}"
    return token + (f" exit {run.exit_code}" if run.exit_code not in (None, 0) else "")


def unread_badge(sid: str) -> str:
    """`✉N ` when the session's spool holds N queued messages, else ''; an unreadable spool shows nothing."""
    try:
        from _unimatrix.adapters import vibe as vibe_adapter

        depth = vibe_adapter.spool_depth(sid)
    except Exception:
        return ""
    return f"✉{depth} " if isinstance(depth, int) and depth > 0 else ""


def status_line(sid: str, home: Path | None = None, *, resolve_owner=None, store=None,
                compact: bool = False) -> str:
    """Render one exact native session, using the router's published name in the visible footer.

    invariant: the unread badge is computed before the engine check, so an unstamped or absent engine still shows it;
    an unstamped root is named as `(engine root unstamped: <root>)`.
    """
    badge = unread_badge(sid)
    unstamped = _unstamped_root()
    note = f" (engine root unstamped: {unstamped})" if unstamped else ""
    if not _engine_ready():
        fields = "unknown · unknown" if compact else "unknown"
        return f"{badge}{fields}{note}"
    from coordinator_core.tui_status.fields import resolve_name, terminal_columns
    from coordinator_core.tui_status.model import StatusModel, render

    home = home or vibe_home()
    meta = session_meta(home, sid)
    model = meta_model(meta)
    calls = journal_calls(home, sid)
    if calls is None and meta and not (home / "logs" / "session" / "unified" / sid / "journal").exists():
        calls = []
    usd, partial = (None, False)
    if calls is not None:
        usd, partial = usage_usd(model_usages(calls, model, rates_from_config(home)))
    run = None
    try:
        status = (store or _session_store()).read(sid)
        run = status.run if status is not None else None
    except Exception:
        run = None
    status_model = StatusModel(
        name=routing_name(sid, resolve_owner) or resolve_name("mistral", [sid]),
        context_pct=context_pct(calls, model, home), usd=usd, partial=partial, run=run, model=model,
        effort=session_effort(meta, home, model))
    # The relay's marker and the unread badge both occupy terminal columns.
    line = render(status_model, family="vibe", columns=terminal_columns(), reserve=len(badge) + 1)
    return f"{badge}{line}{note}"


def _session_store() -> object:
    from coordinator_core.tui_status.session_status import SessionStatusStore

    return SessionStatusStore()


def render_line(status: object, columns: int | None = None, reserve: int = 0) -> str:
    """The shared styled status line for conformance and single-line renders."""
    from coordinator_core.tui_status.model import render

    return render(status, family="vibe", columns=columns, reserve=reserve, styled=True)


def reference_model() -> object:
    """The conformance reference status, built the way `status_line` builds a session's model."""
    from coordinator_core.tui_status.model import REFERENCE, StatusModel

    return StatusModel(**{field: getattr(REFERENCE, field) for field in REFERENCE.__dataclass_fields__})


def _spool_rows(sid: str) -> list[dict]:
    """The session's queued (unread) messages, oldest first; [] for a missing or unreadable spool. Never writes."""
    from _unimatrix.adapters import vibe as vibe_adapter

    try:
        raw = vibe_adapter.spool_path(sid).read_bytes()
    except (OSError, ValueError):
        return []
    rows = []
    for line in raw.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            rows.append(rec)
    return rows


def messages(sid: str) -> dict[str, list[dict]]:
    """{"read": drained-journal rows, "unread": still-spooled rows} for one session; empty lists when neither file exists."""
    from _unimatrix.adapters import vibe as vibe_adapter

    try:
        read = vibe_adapter.journal_rows(sid)
    except ValueError:
        read = []
    return {"read": read, "unread": _spool_rows(sid)}


def session_live(home: Path, sid: str) -> bool:
    """True while Vibe's active lock for exactly this session names a live process."""
    try:
        rec = json.loads((home / "logs" / "session" / "active" / f"{sid}.lock.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(rec, dict) and pid_alive(rec.get("process_id"))


def follow(sid: str, emit, *, home: Path | None = None, interval: float = 0.5, iterations: int | None = None,
           sleep=time.sleep, resolve_owner=None, store=None, alive=None) -> None:
    """Emit the status line now and again each time it changes; stop once `alive()` goes false after being true."""
    last = None
    count = 0
    seen_live = False
    while iterations is None or count < iterations:
        line = status_line(sid, home, resolve_owner=resolve_owner, store=store)
        if line != last:
            emit(line)
            last = line
        if alive is not None:
            if alive():
                seen_live = True
            elif seen_live:
                return
        count += 1
        if iterations is None or count < iterations:
            sleep(interval)


def owner_tree(pid: int) -> set[int]:
    """`pid` and its descendants (Windows: the launcher's Vibe child); just `pid` without psutil."""
    found = {pid}
    try:
        import psutil

        found.update(c.pid for c in psutil.Process(pid).children(recursive=True))
    except Exception:
        pass
    return found


def owned_session(home: Path, owner_pid: int, tree: set[int] | None = None) -> str | None:
    """The newest live session whose active lock names `owner_pid` or a descendant; None when there is none."""
    pids = tree if tree is not None else owner_tree(owner_pid)
    best: tuple[float, str] | None = None
    try:
        locks = list((home / "logs" / "session" / "active").glob("*.lock.json"))
    except OSError:
        return None
    for lock in locks:
        try:
            rec = json.loads(lock.read_text(encoding="utf-8"))
            stamp = lock.stat().st_mtime
        except (OSError, ValueError):
            continue
        sid = rec.get("session_id") if isinstance(rec, dict) else None
        if isinstance(sid, str) and sid and rec.get("process_id") in pids and pid_alive(rec["process_id"]):
            if best is None or stamp > best[0]:
                best = (stamp, sid)
    return best[1] if best else None


def open_terminal() -> int:
    """Write handle on the session's terminal: /dev/tty, or CONOUT$ with VT processing on win32."""
    if sys.platform != "win32":
        return os.open("/dev/tty", os.O_WRONLY | os.O_NOCTTY)
    fd = os.open("CONOUT$", os.O_WRONLY)
    try:
        import ctypes
        import msvcrt

        handle, mode = msvcrt.get_osfhandle(fd), ctypes.c_uint32()
        if ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            ctypes.windll.kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass
    return fd


def follow_tty(owner_pid: int, fd: int, *, home: Path | None = None, interval: float = 2.0, iterations: int | None = None,
               sleep=time.sleep, size=None, alive=None, line_for=None, session_for=None) -> str:
    """Repaint the status row and title for the owner's current session every `interval`; `ended` once the owner is
    gone, `tty-lost` when the terminal cannot be written. A resume in the same process switches session id.

    invariant: liveness is checked before each paint, so nothing is drawn after Vibe has left the screen.
    """
    home = home or vibe_home()
    alive = alive or (lambda: pid_alive(owner_pid))
    size = size or (lambda: tuple(os.get_terminal_size(fd)))
    line_for = line_for or (lambda sid: status_line(sid, home))
    session_for = session_for or (lambda: owned_session(home, owner_pid))
    count = 0
    while iterations is None or count < iterations:
        count += 1
        if not alive():
            return "ended"
        sid = session_for()
        if sid:
            try:
                cols, rows = size()
                line = line_for(sid)
                os.write(fd, f"\x1b]0;{line}\x07".encode("utf-8"))
                paint_row(fd, line, rows, cols)
            except OSError:
                return "tty-lost"
        sleep(interval)
    return "running"


def run_tty_follower(owner_pid: int) -> int:
    """`--owner-pid PID --follow-tty`: open the controlling terminal and follow; exits quietly when it has none."""
    try:
        fd = open_terminal()
    except OSError:
        return 0
    try:
        follow_tty(owner_pid, fd)
    except Exception:
        pass
    finally:
        os.close(fd)
    return 0


def claim_follower(sid: str, directory: Path) -> Path | None:
    """Take the one follower slot for this session; None when a live follower already holds it.

    invariant: the pid file is the only thing a follower writes, and a dead holder's file is replaced.
    """
    path = directory / f"{sid}.follower.pid"
    try:
        held = int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        held = None
    if held is not None and held != os.getpid() and pid_alive(held):
        return None
    directory.mkdir(parents=True, exist_ok=True)
    path.write_text(str(os.getpid()), encoding="utf-8")
    return path


def live_sessions(home: Path | None = None, env: dict[str, str] | None = None) -> list[dict]:
    """One inventory row per session Vibe's active locks report live; never the owner selector."""
    home = home or vibe_home(env)
    active = home / "logs" / "session" / "active"
    rows: list[dict] = []
    try:
        locks = sorted(active.glob("*.lock.json"))
    except OSError:
        return []
    for lock in locks:
        try:
            rec = json.loads(lock.read_text(encoding="utf-8"))
            sid = rec.get("session_id") or lock.name.removesuffix(".lock.json")
            pid = rec.get("process_id")
        except (OSError, ValueError):
            continue
        if not isinstance(sid, str) or not pid_alive(pid):
            continue
        sdir = _session_dir(home, sid)
        row: dict = {"session_id": sid, "pid": pid}
        if sdir is not None:
            try:
                meta = json.loads((sdir / "meta.json").read_text(encoding="utf-8"))
                row.update({
                    "title": meta.get("title"),
                    "model": meta_model(meta),
                    "cwd": (meta.get("environment") or {}).get("working_directory"),
                    "start_time": meta.get("start_time"),
                    "bumped_at": meta.get("bumped_at"),
                })
            except (OSError, ValueError, AttributeError):
                pass
        entry = _index_entry(home, sid)
        status = (entry.get("session") or {}).get("status") or entry.get("status")
        if isinstance(status, dict) and status.get("type"):
            row["status"] = status["type"]
        name = routing_name(sid)
        if name:
            row["routing_name"] = name
        rows.append(row)
    return rows


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if any(a in ("-h", "--help") for a in args):
        print("usage: vibe-status-companion [--json] | --session UUID [--follow | --messages [--json]] | --owner-pid PID --follow-tty\n"
              "Live Mistral (Vibe) sessions from Vibe's own session files, or one session's address, spend and workflow;\n"
              "--messages lists the session's read (drained) then unread (queued) Unimatrix messages; read-only.")
        return 0
    if "--owner-pid" in args[:-1] and "--follow-tty" in args:
        owner = args[args.index("--owner-pid") + 1]
        return run_tty_follower(int(owner)) if owner.isdigit() else 2
    if "--session" in args[:-1]:
        sid = args[args.index("--session") + 1]
        if "--messages" in args:
            listing = messages(sid)
            if "--json" in args:
                print(json.dumps(listing, indent=2, ensure_ascii=False))
                return 0
            for tag in ("read", "unread"):
                for rec in listing[tag]:
                    text = " ".join(str(rec.get("text", "")).split())
                    print(f"[{tag}]  {rec.get('ts') or '?'}  from {rec.get('from') or 'unknown'}  {text}")
            if not listing["read"] and not listing["unread"]:
                print("no messages")
            return 0
        if "--follow" in args:
            home = vibe_home()
            base = Path(os.environ.get("CLAUDE_HOME") or Path.home())
            new, legacy = base / ".agent-coordinator-settings", base / ".coordinator-claude-settings"
            override = os.environ.get("COORDINATOR_SETTINGS_HOME")
            if override and not (new.exists() and os.path.normcase(os.path.normpath(override)) == os.path.normcase(os.path.normpath(str(legacy)))):
                settings_root = Path(override)
            else:
                settings_root = legacy if legacy.exists() and not new.exists() else new
            slot = claim_follower(sid, settings_root / "unimatrix" / "vibe-follow")
            if slot is None:
                return 0
            try:
                follow(sid, lambda line: print(line, flush=True), home=home, interval=2.0, alive=lambda: session_live(home, sid))
            finally:
                slot.unlink(missing_ok=True)
        else:
            print(status_line(sid))
        return 0
    rows = live_sessions()
    if "--json" in args:
        print(json.dumps({"sessions": rows}, indent=2))
        return 0
    for row in rows:
        title = row.get("title") or "untitled"
        model = row.get("model") or "model not yet observed"
        name = row.get("routing_name") or "unregistered"
        print(f"{row['session_id'][:8]}  {name}  {model}  {title}  {row.get('cwd') or '?'}  [{row.get('status', 'unknown')}]")
    if not rows:
        print("no live vibe sessions")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
