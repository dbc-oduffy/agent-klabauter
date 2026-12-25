#!/usr/bin/env python3
"""Launch muse as a coordinator EM via a fail-closed rung ladder; bare `muse` is unchanged.

A session starts with `--yolo` when the handbrake is off (`_launch_defaults.handbrake_off`) and `--approval-mode never`
(no prompts, sandbox kept) otherwise, at medium effort; a flag of the caller's or an effort in Muse's settings wins.
"""

from __future__ import annotations

INSTALL_CLASS = False

import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Mapping, NamedTuple, Optional

def _python() -> str:
    """A console python for a child process (lib/python_interp), never a forwarder exe."""
    import os

    lib_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib")
    if lib_dir not in sys.path:
        sys.path.append(lib_dir)
    from python_interp import resolve_console_python

    return resolve_console_python() or sys.executable


def _bind_unimatrix() -> None:
    """Import the sibling `_unimatrix` package on first use (not at import); absent binds None and disables the bar."""
    g = globals()
    if "pty_bar" in g:
        return
    bin_dir = str(Path(__file__).resolve().parent)
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
    try:
        from _unimatrix import pty_bar as _pb, status_bar_line as _sbl
        from _unimatrix.pty_bar import clear_row as _cr, paint_row as _pr
    except ImportError:
        _pb = _sbl = _cr = _pr = None
    g.update(pty_bar=_pb, status_bar_line=_sbl, clear_row=_cr, paint_row=_pr)


def __getattr__(name: str):
    """Module attribute access (`mc.pty_bar`) binds the lazy `_unimatrix` names on first read."""
    if name in ("pty_bar", "status_bar_line", "clear_row", "paint_row"):
        _bind_unimatrix()
        return globals()[name]
    raise AttributeError(name)


PROVIDER_ENV = "COORDINATOR_AGENT_PROVIDER"
CONTRIBUTOR_FLAG = "--contributor-mode"
DRY_RUN_FLAGS = frozenset({"--dry-run", "--print-config"})
FALLBACK_BINARIES = ("muse", "muse.exe", "muse.cmd")
STATUS_ROW_FLAG = "--status-row"
WORKFLOW_HOOK_FLAG = "--workflow-hook"
FOLLOW_RUN_FLAG = "--follow-run"
ROW_START_FLAG = "--status-row-start"
ROW_FOLLOW_FLAG = "--status-follow"
UNKNOWN = "unknown"
SAFE_ID = re.compile(r"[A-Za-z0-9._-]+")
FOLLOW_WAIT_SECONDS = 90.0
ROW_POLL_SECONDS = 1.0
ROW_REPAINT_SECONDS = 1.0
ROW_REGISTRATION_GRACE_SECONDS = 30.0


def _safe_id(value) -> bool:
    """True for a string that is one safe path component: SAFE_ID in full, and not a dot-only name."""
    return isinstance(value, str) and SAFE_ID.fullmatch(value) is not None and bool(value.strip("."))


class Resolution(NamedTuple):
    binary: Optional[str]
    rung: Optional[str]
    tried: tuple[str, ...]


def _muse_binaries() -> tuple[str, ...]:
    """host_registry's muse binaries from beside this script, else the engine tree, else the built-in names."""
    here = Path(__file__).resolve().parent
    for path in (here / "lib" / "host_registry.py", here.parents[1] / "coordinator_core" / "install" / "host_registry.py"):
        if not path.is_file():
            continue
        try:
            name = "muse_coordinator_host_registry"
            spec = importlib.util.spec_from_file_location(name, path)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            return tuple(mod.spec("muse").binaries)
        except Exception:
            continue
    return FALLBACK_BINARIES


def _path_walk(binaries: tuple[str, ...], environ: Mapping[str, str], platform: str) -> Optional[str]:
    """PATH order, one directory at a time, bare name and PATHEXT names per directory; never shutil.which."""
    pathext = [e for e in environ.get("PATHEXT", "").split(os.pathsep) if e] if platform == "win32" else []
    for directory in environ.get("PATH", "").split(os.pathsep):
        if not directory:
            continue
        for name in binaries:
            candidates = [os.path.join(directory, name + ext) for ext in pathext]
            candidates.append(os.path.join(directory, name))
            for candidate in candidates:
                if os.path.isfile(candidate):
                    return candidate
    return None


def resolve_muse_binary(environ: Mapping[str, str], platform: str,
                        binaries: Optional[tuple[str, ...]] = None) -> Resolution:
    """Walk the rungs in order; the first existing file wins. `tried` names every rung visited."""
    names = _muse_binaries() if binaries is None else binaries
    tried: list[str] = []

    explicit = environ.get("MUSE_BIN", "")
    if explicit and os.path.isfile(explicit):
        return Resolution(explicit, "MUSE_BIN", tuple(tried))
    tried.append(f"MUSE_BIN env var ({explicit!r})" if explicit else "MUSE_BIN env var (unset)")

    found = _path_walk(names, environ, platform)
    if found:
        return Resolution(found, "PATH", tuple(tried))
    tried.append(f"PATH walk for {', '.join(names)}")

    if platform == "win32":
        local = environ.get("LOCALAPPDATA", "")
        target = os.path.join(local, "Programs", "muse", "muse.cmd") if local else ""
        if target and os.path.isfile(target):
            return Resolution(target, "LOCALAPPDATA", tuple(tried))
        tried.append(f"%LOCALAPPDATA%\\Programs\\muse\\muse.cmd ({target or 'LOCALAPPDATA unset'})")
    else:
        home = environ.get("HOME") or os.path.expanduser("~")
        target = os.path.join(home, ".local", "bin", "muse")
        if os.path.isfile(target):
            return Resolution(target, "~/.local/bin", tuple(tried))
        tried.append(f"~/.local/bin/muse ({target})")
    return Resolution(None, None, tuple(tried))


def untrusted_workspace_line(cwd: str, environ: Mapping[str, str], platform: str) -> Optional[str]:
    """One stderr line for a cwd (or ancestor) without a `trusted` decision in Muse's trust.json, else None.
    Reads the file beside Muse's settings.json and never writes it."""
    def norm(path) -> str:
        return os.path.normcase(os.path.realpath(str(path)))

    trusted = False
    try:
        _engine_root()
        from coordinator_core.install import host_install_muse

        doc = json.loads(host_install_muse.settings_path(env=environ, platform=platform).with_name("trust.json")
                         .read_text(encoding="utf-8"))
        projects = doc.get("projects") if isinstance(doc, dict) else None
        granted = {norm(key) for key, row in (projects or {}).items()
                   if isinstance(row, dict) and row.get("decision") == "trusted"}
        here = Path(norm(cwd))
        trusted = any(norm(folder) in granted for folder in (here, *here.parents))
    except Exception:
        trusted = False
    if trusted:
        return None
    return (f"muse-coordinator: {cwd} is not trusted by Muse; Muse will ask, and trusting it loads this "
            f"repository's rules file (user-level rules and skills load either way).")


def strip_coordinator(argv: list[str]) -> list[str]:
    """Drop `--coordinator`. The real muse binary does not know that flag."""
    return [arg for arg in argv if arg != "--coordinator"]


def _handbrake_off() -> bool:
    """The installer's handbrake answer; a copy of this file without `_launch_defaults.py` beside it reads as handbrake on."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    try:
        from _launch_defaults import handbrake_off
    except ImportError:
        return False
    return handbrake_off()


# external-constraint: muse 1.4.25 commands that start no agent session (`muse --help`)
_PLAIN_COMMANDS = frozenset({
    "config", "export", "trace", "model-profile", "skills", "voice", "plugins", "sandbox", "schema", "attach",
    "session-message", "sessions", "mcp", "auth", "login", "logout", "usage", "init",
})
_ANSWER_FLAGS = frozenset({"-h", "--help", "-V", "--version"})


def _launch_flags(extra: list[str]) -> list[str]:
    """The permission and effort flags this launch adds; [] for a command that starts no session."""
    options = extra[:extra.index("--")] if "--" in extra else extra
    names = {a.split("=", 1)[0] for a in options if a.startswith("-")}
    if extra[:1] and extra[0] in _PLAIN_COMMANDS or names & _ANSWER_FLAGS:
        return []
    flags: list[str] = []
    if not any(n in ("--approval-mode", "--disable-approval", "--yolo", "--permission-profile") or n.startswith("--sandbox")
               for n in names):
        flags += ["--yolo"] if _handbrake_off() else ["--approval-mode", "never"]
    if extra[:1] not in (["resume"], ["exec"]) and names.isdisjoint({"--reasoning-effort", "--effort"}):
        settings = _muse_settings()
        if not settings.get("reasoning_effort") and not settings.get("model_reasoning_efforts"):
            flags += ["--reasoning-effort", "medium"]
    return flags


def launch_argv(binary: str, extra: list[str]) -> list[str]:
    """`interactive_argv` with the launch's default permission and effort flags behind the contributor flag."""
    base = interactive_argv(binary, extra)
    at = base.index(CONTRIBUTOR_FLAG) + 2
    return [*base[:at], *_launch_flags([*base[1:at - 2], *base[at:]]), *base[at:]]


def interactive_argv(binary: str, extra: list[str]) -> list[str]:
    """Force contributor mode off; a caller's own value is dropped, never stacked."""
    option_end = extra.index("--") if "--" in extra else len(extra)
    kept: list[str] = []
    skip = False
    for i, arg in enumerate(extra):
        if skip:
            skip = False
            continue
        if i < option_end and arg == CONTRIBUTOR_FLAG:
            skip = True
            continue
        if i < option_end and arg.startswith(CONTRIBUTOR_FLAG + "="):
            continue
        kept.append(arg)
    if kept[:1] == ["exec"]:
        return [binary, "exec", CONTRIBUTOR_FLAG, "off", *kept[1:]]
    return [binary, CONTRIBUTOR_FLAG, "off", *kept]


def env_delta(environ: Mapping[str, str]) -> dict[str, str]:
    """What `setdefault` would add."""
    return {} if PROVIDER_ENV in environ else {PROVIDER_ENV: "muse"}


def usage_usd(usage) -> Optional[float]:
    """USD for per-model usage: each independently observed count (uncached input, output, cache read,
    cache write) times its per-million rate, so a cached token is never also priced as input.

    None (unknown) when usage is absent or empty, a count is missing or invalid, or a nonzero count has no rate.
    """
    if not usage:
        return None
    total = 0.0
    for model in usage:
        rates = model.rates
        for count, rate in (
            (model.input_tokens, getattr(rates, "input_per_million", None)),
            (model.output_tokens, getattr(rates, "output_per_million", None)),
            (model.cache_read_tokens, getattr(rates, "cache_read_per_million", None)),
            (model.cache_write_tokens, getattr(rates, "cache_write_per_million", None)),
        ):
            if type(count) is not int or count < 0:
                return None
            if count == 0:
                continue
            if type(rate) not in (int, float) or rate < 0:
                return None
            total += count * rate / 1_000_000
    return total


def _registered_name(session_id: str) -> str:
    try:
        if not _safe_id(session_id):
            return UNKNOWN
        _engine_root()
        from coordinator_core.tui_status.session_status import registered_session_owner

        owner = registered_session_owner(session_id)
        return owner.alias if owner is not None and owner.alias else UNKNOWN
    except Exception:
        return UNKNOWN


def _display_name(session_id: str) -> Optional[str]:
    """Muse's own name for the session when the roster would show it, else None."""
    try:
        if not _safe_id(session_id):
            return None
        bin_dir = str(Path(__file__).resolve().parent)
        if bin_dir not in sys.path:
            sys.path.insert(0, bin_dir)
        from _unimatrix.adapters import muse

        shown = muse.display_names([*muse._live_sids(), session_id])
        name = shown[session_id]
        return name if name and muse.roster_row(session_id, shown)["name"] == name else None
    except Exception:
        return None


_LOG_TAILS: dict = {}


def _read_model_events(log: Path):
    """(model, newest prompt tokens, summed usage) of one log, reading only what was appended since the last call."""
    offset, model, prompt, totals = _LOG_TAILS.get(log, (0, None, None, {}))
    if log.stat().st_size < offset:
        offset, model, prompt, totals = 0, None, None, {}
    with log.open("rb") as handle:
        handle.seek(offset)
        chunk = handle.read()
    chunk = chunk[:chunk.rfind(b"\n") + 1]
    totals = dict(totals)
    for line in chunk.splitlines():
        if b"model_completed" not in line:
            continue
        try:
            event = (json.loads(line).get("payload") or {}).get("event") or {}
        except (ValueError, AttributeError):
            continue
        if not isinstance(event, dict) or event.get("kind") != "model_completed":
            continue
        model = event.get("model") or model
        if type(event.get("estimated_prompt_tokens")) is int:
            prompt = event["estimated_prompt_tokens"]
        for key, value in (event.get("usage") or {}).items():
            if type(value) is int:
                totals[key] = totals.get(key, 0) + value
    _LOG_TAILS[log] = (offset + len(chunk), model, prompt, totals)
    return model, prompt, totals


def _muse_session_facts(session_id: str) -> tuple[str | None, float | None, float | None]:
    """Model, compaction headroom, and estimated USD from Muse's session log and model catalog.

    Muse publishes no SessionStatus usage for itself, so the follower reads the native log:
    the newest `model_completed` event's `estimated_prompt_tokens` and an observed compaction
    threshold (the catalog row's `auto_compact_threshold`; a row with only `context_limit` reads
    as unknown) give the context gauge, and its summed usage priced by the catalog's `cost`
    (when the catalog prices the model at all) is the estimated spend. Unobserved is None.
    """
    try:
        data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
        logs = sorted((data_home / "muse" / "sessions").glob(f"*/*/*/{session_id}/session.jsonl"))
        if not logs:
            return None, None, None
        model, latest_prompt, totals = _read_model_events(logs[-1])
        if model is None:
            return None, None, None
        limit, cost = None, None
        for catalog in (data_home / "muse" / "model-catalog").glob("*.json"):
            try:
                rows = json.loads(catalog.read_text(encoding="utf-8")).get("rows") or []
            except (OSError, ValueError):
                continue
            for row in rows:
                if isinstance(row, dict) and row.get("model_id") == model:
                    limit, cost = row.get("auto_compact_threshold"), row.get("cost")
        pct = None
        if latest_prompt is not None and type(limit) is int and limit > 0:
            pct = max(0.0, 100.0 * latest_prompt / limit)
        # external-constraint: Muse's catalog prices no model, so these are the published API rates (2026-11-30).
        fallback = {"muse-wonder-1.0": (4.0, 20.0, 0.20, 4.0)}
        rates = None
        if isinstance(cost, dict):
            rates = [cost.get(k) for k in ("input_per_million", "output_per_million",
                                            "cache_read_per_million", "cache_write_per_million")]
        if rates is None or not all(type(v) in (int, float) for v in rates):
            rates = list(fallback.get(model, ()))
        usd = None
        # input_tokens includes cache reads, so price only the uncached remainder as input.
        counts = [max(totals.get("input_tokens", 0) - totals.get("cache_read_tokens", 0), 0),
                  totals.get("output_tokens"), totals.get("cache_read_tokens"),
                  totals.get("cache_write_tokens")]
        if len(rates) == 4 and all(type(v) is int for v in counts):
            usd = sum(c * r for c, r in zip(counts, rates)) / 1_000_000
        return model, pct, usd
    except Exception:
        return None, None, None


def _muse_settings() -> dict:
    """Muse's own `settings.json` as a dict; `{}` when absent, unreadable or over 1 MiB. One bounded read, no spawn."""
    try:
        _engine_root()
        from coordinator_core.install import host_install_muse

        with host_install_muse.settings_path().open("rb") as stream:
            doc = json.loads(stream.read(1 << 20))
        return doc if isinstance(doc, dict) else {}
    except Exception:
        return {}


def _muse_effort(settings: dict, model: str | None) -> str | None:
    """The reasoning effort Muse's settings give `model` (`model_reasoning_efforts.<model>`), else the session default `reasoning_effort`."""
    per_model = settings.get("model_reasoning_efforts")
    for value in ((per_model.get(model) if isinstance(per_model, dict) and model else None),
                  settings.get("reasoning_effort")):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def status_row(session_id: str, store=None, facts=None, *, compact: bool = False) -> str:
    """Render one exact native session, using the router's published name in the visible footer.

    Never raises: any render failure yields the all-unknown row."""
    try:
        return _status_row(session_id, store, facts, compact=compact)
    except Exception:
        return " · ".join((UNKNOWN, UNKNOWN, UNKNOWN))


def _status_row(session_id: str, store=None, facts=None, *, compact: bool = False) -> str:
    status = None
    try:
        if not _safe_id(session_id):
            raise ValueError("unsafe session id")
        if store is None:
            _engine_root()
            from coordinator_core.tui_status.session_status import SessionStatusStore

            store = SessionStatusStore()
        status = store.read(session_id)
    except Exception:
        status = None
    usd = usage_usd(status.usage) if status is not None else None
    model, pct, log_usd = (facts or _muse_session_facts)(session_id) if _safe_id(session_id) else (None, None, None)
    if usd is None:
        usd = log_usd
    _engine_root()
    from coordinator_core.tui_status.fields import resolve_name, terminal_columns
    from coordinator_core.tui_status.model import StatusModel, render

    name = None
    if _safe_id(session_id):
        name = status.owner.alias if status is not None and status.owner.alias else None
        name = name or _registered_name(session_id)
        if name == UNKNOWN:
            name = _display_name(session_id) or resolve_name("muse", [session_id])
    settings = _muse_settings()
    model = model or (settings.get("model") if isinstance(settings.get("model"), str) else None)
    effort = _muse_effort(settings, model)
    status_model = StatusModel(name=name, context_pct=pct, usd=usd, run=status.run if status is not None else None,
                               model=model, effort=effort)
    # The relay paints a marker in the first terminal column.
    return render(status_model, family="muse", columns=terminal_columns(), reserve=1)


def render_line(status: object, columns: int | None = None, reserve: int = 0) -> str:
    """The shared styled status line for conformance and single-line renders."""
    _engine_root()
    from coordinator_core.tui_status.model import render

    return render(status, family="muse", columns=columns, reserve=reserve, styled=True)


def reference_model() -> object:
    """The conformance reference status, built the way `_status_row` builds a session's model."""
    _engine_root()
    from coordinator_core.tui_status.model import REFERENCE, StatusModel

    return StatusModel(**{field: getattr(REFERENCE, field) for field in REFERENCE.__dataclass_fields__})


def _engine_root() -> str:
    import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
    import cc_invoke

    return cc_invoke.ensure_engine_on_path(__file__) or ""


ENROLL_ATTEMPTS = 180
_ENROLLING: set = set()


def _register_launched(session_id: str, pid: int) -> None:
    """Write the registry row for the root this launcher spawned as `pid`, as the SessionStart hook would."""
    import psutil

    _engine_root()
    from coordinator_core.session import external_registry

    external_registry.register_current(
        {"session_id": session_id, "cwd": os.getcwd(), "provider": "muse", "hook_event_name": "SessionStart"},
        host_process=psutil.Process(pid))


def enroll_at_start(pid: int, *, enroll=None, register=None, sleep=time.sleep, attempts: int = ENROLL_ATTEMPTS) -> Optional[str]:
    """Enroll and register the root spawned as `pid` once its native record exists; the session id, or None."""
    if enroll is None:
        _bind_unimatrix()
        from _unimatrix.adapters import muse

        enroll = muse.enroll_launched
    for _ in range(attempts):
        try:
            session_id = enroll(pid)
            if session_id:
                (register or _register_launched)(session_id, pid)
                return session_id
            if not _pid_exists(pid):
                return None
        except Exception:
            return None
        sleep(1.0)
    return None


def _launched_line(pid: int) -> str:
    """The relay's status line for the muse child `pid`; the first call starts its one background enrollment."""
    if pid not in _ENROLLING:
        _ENROLLING.add(pid)
        import threading

        threading.Thread(target=enroll_at_start, args=(pid,), daemon=True, name="muse-enroll").start()
    _bind_unimatrix()
    return status_bar_line.line_for_pid("muse", pid, render=status_row)


def engine_submit(params: dict) -> dict:
    """Submit one ask through the installed `coordinator-invoke engine_ask.submit`; the reply's `result`,
    or {"refused": <reason>} when the engine answers an error or nothing parseable."""
    _engine_root()
    from coordinator_core._settings_home import settings_home

    launcher = settings_home() / "bin" / "coordinator-invoke"
    try:
        proc = subprocess.run(
            [str(launcher), "engine_ask.submit", "--params-file", "-"], input=json.dumps(params),
            capture_output=True, text=True, timeout=60, cwd=params.get("cwd") or None,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        reply = json.loads(proc.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        from coordinator_core import engine_failure

        not_run = isinstance(exc, OSError)
        return {"refused": engine_failure.message(
            "engine_ask.submit",
            exc,
            effect=engine_failure.EFFECT_NOT_RUN if not_run else engine_failure.EFFECT_MAY_HAVE_COMPLETED,
            cause=engine_failure.NOT_FOUND if isinstance(exc, FileNotFoundError) else None,
        )}
    result = reply.get("result") if isinstance(reply, dict) else None
    if isinstance(result, dict):
        return result
    error = reply.get("error") if isinstance(reply, dict) else None
    return {"refused": str(error.get("message") if isinstance(error, dict) else "no result")}


def _workflow_args(tool_input: dict) -> dict:
    args = tool_input.get("args", tool_input.get("arguments"))
    return args if isinstance(args, dict) else {}


def _call_ident(payload: dict) -> str:
    return payload.get("tool_call_id") or payload.get("tool_use_id") or payload.get("turn_id") or ""


def launch_key(payload: dict) -> str:
    """Stable identity of one native workflow launch: a retried hook for the same call maps to the same key."""
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    args = {k: v for k, v in _workflow_args(tool_input).items() if k not in ("engine_run_id", "native_session_id")}
    ident = _call_ident(payload)
    blob = json.dumps([payload.get("session_id"), ident, tool_input.get("name"), args], sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _correlation_file(session_id: str, key: str, directory: Optional[Path]) -> Path:
    if directory is None:
        _engine_root()
        from coordinator_core._settings_home import settings_home

        directory = settings_home() / "muse-workflow"
    return Path(directory) / session_id / f"{key}.json"


def _read_correlation(path: Path) -> Optional[dict]:
    try:
        row = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    return row if isinstance(row, dict) and isinstance(row.get("run_id"), str) and row["run_id"] else None


_CONTEXT_CAP_BYTES = 300


def _context(text: str, **extra) -> dict:
    """The PreToolUse envelope; `text` is clipped to the thin-pointer byte cap."""
    raw = text.encode("utf-8")
    if len(raw) > _CONTEXT_CAP_BYTES:
        text = raw[: _CONTEXT_CAP_BYTES - 3].decode("utf-8", "ignore") + "..."
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text, **extra}}


def workflow_hook(event: str, payload: dict, *, submit=None, directory: Optional[Path] = None,
                  lookup=None, store=None) -> Optional[dict]:
    """The native workflow trigger and terminal callback for the saved coordinator workflow.

    PreToolUse on the muse `workflow` tool submits the launch's `ask` through engine_ask.submit as the
    registered session, persists native-to-engine correlation under the launch key before returning,
    binds the run to the session's status, and hands the engine run id to the script through
    args.engine_run_id. A retried hook for the same launch returns the stored run id and submits nothing.
    PostToolUse stamps the correlation record with the end of the native launch. Advisory only: it
    never denies the tool call, and any launch that is not the saved workflow is left alone (None).
    """
    session_id = payload.get("session_id")
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    if payload.get("tool_name") != "workflow" or not _safe_id(session_id):
        return None
    _engine_root()
    from coordinator_core.install.host_install_muse import WORKFLOW_NAME

    if tool_input.get("name") != WORKFLOW_NAME or event not in ("PreToolUse", "PostToolUse"):
        return None
    key = launch_key(payload)
    path = _correlation_file(session_id, key, directory)
    stored = _read_correlation(path)
    if event == "PostToolUse":
        if stored is not None:
            response = payload.get("tool_response")
            failed = isinstance(response, dict) and bool(response.get("is_error") or response.get("error"))
            native = _native_run_id(response)
            _write_correlation(path, {**stored, "native_terminal": "failed" if failed else "completed",
                                      **({"native_run_id": native} if native else {})})
        return None
    if stored is not None and not (stored.get("native_terminal") and not _call_ident(payload)):
        return _rewrite(payload, tool_input, stored["run_id"])
    ask = _workflow_args(tool_input).get("ask")
    if not isinstance(ask, str) or not ask.strip():
        return _context("coordinator engine run not started: the launch carries no args.ask")
    if lookup is None:
        from coordinator_core.session import external_registry

        lookup = external_registry.lookup
    row = lookup(session_id)
    alias = row.get("name") if isinstance(row, dict) and row.get("address_version") == 1 else None
    if not isinstance(alias, str) or not alias:
        return _context("coordinator engine run not started: this muse session has no registered address")
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else os.getcwd()
    reply = (submit or engine_submit)({
        "ask": ask, "ask_source": "relayed", "session_id": session_id, "caller": alias,
        "cwd": cwd, "backend": "muse",
    })
    run_id = reply.get("run_id") if isinstance(reply, dict) else None
    if not isinstance(run_id, str) or not run_id:
        reason = str(reply.get("refused", "no run id")) if isinstance(reply, dict) else "no run id"
        return _context(f"coordinator engine run not started: {reason[:200]}")
    _write_correlation(path, {"session_id": session_id, "key": key, "run_id": run_id, "alias": alias,
                              "cwd": cwd, "started_at": time.time()})
    _bind_status(session_id, Path(cwd), run_id, store)
    return _rewrite(payload, tool_input, run_id)


def _native_run_id(response: object) -> Optional[str]:
    """The opaque native `workflowRunId` in a workflow tool result (top level or under result), else None."""
    if isinstance(response, str):
        try:
            response = json.loads(response)
        except ValueError:
            return None
    for node in (response, response.get("result") if isinstance(response, dict) else None):
        if isinstance(node, dict):
            for key in ("workflowRunId", "workflow_run_id"):
                if isinstance(node.get(key), str) and node[key]:
                    return node[key]
    return None


def _rewrite(payload: dict, tool_input: dict, run_id: str) -> dict:
    args = {**_workflow_args(tool_input), "engine_run_id": run_id, "native_session_id": payload.get("session_id")}
    return _context(f"coordinator engine run {run_id}", updatedInput={**tool_input, "args": args})


def _write_correlation(path: Path, row: dict) -> None:
    from coordinator_core.atomic_replace import atomic_write_bytes

    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, json.dumps(row, allow_nan=False).encode("utf-8"))


def _bind_status(session_id: str, repo_root: Path, run_id: str, store=None) -> None:
    try:
        from coordinator_core.tui_status.session_status import SessionStatusStore, registered_session_owner

        owner = registered_session_owner(session_id)
        if owner is not None:
            (store or SessionStatusStore()).bind_run(owner, repo_root, run_id)
    except Exception:
        return


def _status_store(store=None) -> object:
    if store is not None:
        return store
    _engine_root()
    from coordinator_core.tui_status.session_status import SessionStatusStore

    return SessionStatusStore()


def run_state(session_id: str, run_id: str, store=None) -> dict:
    """{run_id, stage, terminal} of the engine run bound to this exact native session; a different or absent
    bound run reads `unknown`, so a superseded run never shows another run's stage."""
    try:
        status = _status_store(store).read(session_id)
    except Exception:
        status = None
    run = status.run if status is not None else None
    if run is None or run.run_id != run_id:
        return {"run_id": run_id, "stage": UNKNOWN, "terminal": ""}
    outcome = run.terminal_outcome or ""
    return {"run_id": run.run_id, "stage": outcome or run.stage, "terminal": outcome}


def follow_run(session_id: str, run_id: str, after: str, *, store=None, sleep=time.sleep, now=time.monotonic,
               wait: float = FOLLOW_WAIT_SECONDS, interval: float = ROW_POLL_SECONDS) -> dict:
    """Block until the run's stage differs from `after`, it is terminal, or `wait` seconds pass; return run_state."""
    deadline = now() + wait
    state = run_state(session_id, run_id, store)
    while state["stage"] == after and not state["terminal"] and now() < deadline:
        sleep(interval)
        state = run_state(session_id, run_id, store)
    return state


def row_follow(session_id: str, fd: int, *, store=None, lookup=None, size=None, sleep=time.sleep,
               now=time.monotonic, interval: float = ROW_POLL_SECONDS, repaint: float = ROW_REPAINT_SECONDS,
               grace: float = ROW_REGISTRATION_GRACE_SECONDS, iterations: Optional[int] = None,
               host_alive=None) -> str:
    """The persistent row for one native session, rendered in this process: repaint when the line or the
    terminal size changes and every `repaint` seconds (so a host repaint is undone); returns `ended` once the
    registration is gone, `tty-lost` when the terminal cannot be written. Spawns nothing. A session that has
    never registered is waited for past `grace` while `host_alive()` holds (Muse registers on its first prompt)."""
    if lookup is None:
        _engine_root()
        from coordinator_core.session import external_registry

        lookup = external_registry.lookup
    store = _status_store(store)
    _bind_unimatrix()
    size = size or (lambda: tuple(os.get_terminal_size(fd)))
    started, seen, gone, last, painted_at, rows = now(), False, 0, None, None, 0
    count = 0
    while iterations is None or count < iterations:
        count += 1
        if lookup(session_id) is not None:
            seen, gone = True, 0
        else:
            gone += 1
            waiting = not seen and host_alive is not None and host_alive()
            if (seen and gone >= 2) or (not seen and not waiting and now() - started > grace):
                try:
                    clear_row(fd, rows or size()[1])
                except OSError:
                    pass
                return "ended"
        try:
            cols, rows = size()
            line = status_row(session_id, store)
            if (line, cols, rows) != last or painted_at is None or now() - painted_at >= repaint:
                paint_row(fd, line, rows, cols)
                last, painted_at = (line, cols, rows), now()
        except OSError:
            return "tty-lost"
        sleep(interval)
    return "running"


def _row_pidfile(session_id: str, directory: Optional[Path] = None) -> Path:
    if directory is None:
        _engine_root()
        from coordinator_core._settings_home import settings_home

        directory = settings_home() / "muse-status-row"
    return Path(directory) / f"{session_id}.pid"


def _follower_alive(pidfile: Path, session_id: str) -> bool:
    """True when the pidfile names a live process running this session's --status-follow."""
    try:
        pid = int(pidfile.read_text().strip())
        if pid == os.getpid():
            return False
        try:
            import psutil
        except ImportError:
            return _pid_exists(pid)
        cmd = psutil.Process(pid).cmdline()
        return ROW_FOLLOW_FLAG in cmd and session_id in cmd
    except Exception:
        return False


def _relay_marker(pid: int, directory: Optional[Path] = None) -> Path:
    return _row_pidfile("relay", directory).with_name(f"relay-{pid}.born")


def _mark_relay(child) -> None:
    """Record that the relay owns the row for the process tree under `child`; the hook's env may not carry OWNED_ENV."""
    import psutil

    try:
        marker = _relay_marker(child.pid)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(repr(psutil.Process(child.pid).create_time()))
    except Exception:
        pass


def _unmark_relay(pid: int) -> None:
    try:
        _relay_marker(pid).unlink(missing_ok=True)
    except Exception:
        pass


def _under_relay(directory: Optional[Path] = None, ancestors=None) -> bool:
    """True when a launcher's relay owns the row for a process above this one (a marker whose recorded start matches)."""
    try:
        if ancestors is None:
            import psutil

            ancestors = psutil.Process().parents()
        for ancestor in ancestors:
            try:
                recorded = float(_relay_marker(ancestor.pid, directory).read_text())
            except (OSError, ValueError):
                continue
            if abs(recorded - ancestor.create_time()) < 0.01:
                return True
    except Exception:
        return False
    return False


def _pid_exists(pid: int) -> bool:
    """invariant: used only when psutil is absent, so the pid is unverified; a live pid counts as the follower."""
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True
    import ctypes

    handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_uint32()
        return bool(ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def _claim_pidfile(pidfile: Path, session_id: str) -> bool:
    """Atomically publish this process as the session's follower; False when a live follower holds it."""
    pidfile.parent.mkdir(parents=True, exist_ok=True)
    staged = pidfile.with_name(f"{pidfile.name}.{os.getpid()}.tmp")
    staged.write_text(str(os.getpid()))
    try:
        for _ in range(2):
            try:
                os.link(staged, pidfile)
                return True
            except FileExistsError:
                if _follower_alive(pidfile, session_id):
                    return False
                pidfile.unlink(missing_ok=True)
        return False
    finally:
        staged.unlink(missing_ok=True)


def _has_console() -> bool:
    """win32: True when this process is attached to a console (the hook's own, inherited from muse)."""
    try:
        import ctypes

        return bool(ctypes.windll.kernel32.GetConsoleWindow())
    except Exception:
        return False


def _host_pid() -> Optional[int]:
    try:
        import psutil

        for parent in psutil.Process().parents():
            if parent.name().lower().removesuffix(".exe").startswith("muse"):
                return parent.pid
    except Exception:
        pass
    return None


def _host_alive(pid: int) -> bool:
    try:
        import psutil

        return psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except ImportError:
        return _pid_exists(pid)
    except Exception:
        return False


def _spawn_follower(session_id: str) -> None:
    """Start the follower. posix: no console of its own, it opens /dev/tty. win32: it must inherit the hook's
    console (CREATE_NO_WINDOW would give it a hidden one), so nothing is spawned when the hook has none."""
    _bind_unimatrix()
    flags = 0 if sys.platform == "win32" else getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if sys.platform == "win32" and not _has_console():
        return
    host = _host_pid()
    bin_dir = str(Path(__file__).resolve().parent)
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    from _unimatrix import spawn_admission

    admission = spawn_admission.admit_before_spawn("muse-coordinator-row-follower", 0.25)
    if not admission.admitted:
        print(f"muse-coordinator: row follower not admitted: {admission.reason}", file=sys.stderr)
        return
    follower = subprocess.Popen([_python(), str(Path(__file__).resolve()), ROW_FOLLOW_FLAG, session_id,
                      *([str(host)] if host is not None else [])],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True, creationflags=flags)  # popup-intentional-last-resort: win32 follower must share the muse console
    spawn_admission.register_spawn(admission, follower)


def _open_terminal() -> int:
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


def start_row(payload: dict, *, directory: Optional[Path] = None, spawn=None, platform: Optional[str] = None,
              alive=None, ancestors=None) -> bool:
    """Start the session's follower when no relay or live follower owns the row.

    `platform` is accepted for caller compatibility; the relay-ownership check no longer consults it.
    """
    session_id = payload.get("session_id")
    if not _safe_id(session_id):
        return False
    _bind_unimatrix()
    if pty_bar is not None and (os.environ.get(pty_bar.OWNED_ENV) or _under_relay(directory, ancestors)):
        return False
    if (alive or _follower_alive)(_row_pidfile(session_id, directory), session_id):
        return False
    (spawn or _spawn_follower)(session_id)
    return True


def _run_follower(session_id: str, directory: Optional[Path] = None, host_pid: Optional[int] = None) -> int:
    """--status-follow: claim the session's pidfile, open the controlling terminal, run row_follow, release."""
    if not _safe_id(session_id):
        return 0
    pidfile = _row_pidfile(session_id, directory)
    if _follower_alive(pidfile, session_id):
        return 0
    try:
        fd = _open_terminal()
    except OSError:
        return 0
    claimed = False
    try:
        claimed = _claim_pidfile(pidfile, session_id)
        if claimed:
            row_follow(session_id, fd, host_alive=(lambda: _host_alive(host_pid)) if host_pid else None)
    except Exception:
        pass
    finally:
        if claimed:
            pidfile.unlink(missing_ok=True)
        os.close(fd)
    return 0


def main(argv: Optional[list[str]] = None, environ: Optional[Mapping[str, str]] = None,
         platform: Optional[str] = None) -> int:
    _bind_unimatrix()
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] == [FOLLOW_RUN_FLAG]:
        if len(raw) != 4 or not all(_safe_id(a) for a in raw[1:]):
            print(f"muse-coordinator: {FOLLOW_RUN_FLAG} takes <session> <run> <stage>, each a safe id", file=sys.stderr)
            return 2
        print(json.dumps(follow_run(raw[1], raw[2], raw[3])))
        return 0
    if raw[:1] == [ROW_FOLLOW_FLAG] and len(raw) in (2, 3) and (len(raw) == 2 or raw[2].isdigit()):
        return _run_follower(raw[1], host_pid=int(raw[2]) if len(raw) == 3 else None)
    if raw[:1] == [ROW_START_FLAG] and len(raw) == 1:
        try:
            payload = json.load(sys.stdin)
            if isinstance(payload, dict):
                start_row(payload)
        except Exception:
            pass
        return 0
    if raw[:1] == [STATUS_ROW_FLAG] and len(raw) == 2:
        print(status_row(raw[1]))
        return 0
    if raw[:1] == [WORKFLOW_HOOK_FLAG] and len(raw) == 2:
        try:
            payload = json.load(sys.stdin)
            out = workflow_hook(raw[1], payload) if isinstance(payload, dict) else None
        except Exception:
            out = None
        if out is not None:
            print(json.dumps(out))
        return 0
    args = strip_coordinator(raw)
    env = os.environ if environ is None else environ
    plat = sys.platform if platform is None else platform
    dry = any(a in DRY_RUN_FLAGS for a in args)
    args = [a for a in args if a not in DRY_RUN_FLAGS]

    found = resolve_muse_binary(env, plat)
    if found.binary is None:
        print("muse-coordinator: no muse binary; rungs tried:\n  " + "\n  ".join(found.tried), file=sys.stderr)
        return 2
    command = launch_argv(found.binary, args)
    delta = env_delta(env)
    if dry:
        print(json.dumps({"binary": found.binary, "rung": found.rung, "argv": command, "env_delta": delta}, indent=2))
        return 0
    os.environ.setdefault(PROVIDER_ENV, "muse")
    notice = untrusted_workspace_line(os.getcwd(), env, plat)
    if notice:
        print(notice, file=sys.stderr)
    # The native shim needs the ordinary Windows launch path; ConPTY starts a process image.
    batch_shim = plat == "win32" and os.path.splitext(command[0])[1].lower() in (".bat", ".cmd")
    bar_enabled = pty_bar is not None and command[1:2] != ["exec"]
    if bar_enabled:
        pty_bar.drop_owned()
    if bar_enabled and not batch_shim:
        host = pty_bar
        if plat == "win32":
            from _unimatrix import conpty_bar

            host = conpty_bar
        started = []
        try:
            proxied = host.run_with_bar(command, _launched_line,
                                        on_start=lambda child: (started.append(child.pid), _mark_relay(child)))
        finally:
            for pid in started:
                _unmark_relay(pid)
        if proxied is not None:
            return proxied
    if plat == "win32":
        return subprocess.call(command, creationflags=0)  # popup-intentional-last-resort: Muse shares the invoking console
    os.execv(command[0], command)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
