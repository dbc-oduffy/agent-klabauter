"""Engine-owned Codex thread bindings, independent of the caller's repository.
Claude EMs get a parallel row under host-sessions/claude (`--provider claude` command hook).

PID plus birth time confirms the observed host process, not an individual thread.
SessionEnd retains an ended tombstone; a crashed host fails the birth-time check.
Never write synthetic records into the Claude harness's own session registry.
"""
from __future__ import annotations

import argparse
import contextlib
import contextvars
import copy
import json
import math
import os
import random
import re
import socket
import stat as _stat
import string
from pathlib import Path
import sys
import threading
import time
import uuid
from collections.abc import Generator, Iterable, Mapping
from typing import NamedTuple

from coordinator_core._settings_home import settings_home
from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.locked_write import LockTimeout, held_lock

_RMW_TIMEOUT = 0.25
PROVIDERS = ("codex", "agy", "grok", "mistral", "muse")
ARCHIVE_FOLDER = "ended"
_ARCHIVE_AFTER_S = 14 * 24 * 3600.0
_ARCHIVE_BATCH = 64
_ARCHIVE_LOCK_TIMEOUT = 0.01


def registry_dir(directory: Path | None = None, *, provider: str = "codex") -> Path:
    if directory is not None:
        return Path(directory)
    if provider not in PROVIDERS:
        raise ValueError(f"unsupported provider: {provider!r}")
    return settings_home() / "host-sessions" / provider


def _search_dirs(directory: Path | None = None) -> list[Path]:
    if directory is not None:
        return [Path(directory)]
    return [settings_home() / "host-sessions" / provider for provider in PROVIDERS]


def archive_dir() -> Path:
    """Folder of ended rows moved out of the provider folders; outside PROVIDERS so no live-row search lists it."""
    return settings_home() / "host-sessions" / ARCHIVE_FOLDER


def archived_text(session_id: str) -> str | None:
    """The raw text of `session_id`'s archived row when it is a well-formed host binding for that sid, else None.

    Readers consult it only after no provider folder holds the sid, so a resumed session's live row always wins.
    """
    try:
        sid = _sid(session_id)
        text = (archive_dir() / f"{sid}.json").read_text(encoding="utf-8")
        row = json.loads(text)
    except (OSError, ValueError, TypeError):
        return None
    if isinstance(row, dict) and row.get("schema_version") == 1 and row.get("provider") in PROVIDERS \
            and row.get("session_id") == sid:
        return text
    return None


def archived_row(session_id: str) -> dict | None:
    """`session_id`'s archived row, or None when it was never archived or the copy is malformed."""
    text = archived_text(session_id)
    return json.loads(text) if text is not None else None


def prior_row_text(destination: Path, sid: str, provider: str, directory: Path | None) -> str:
    """The text of `destination/<sid>.json`; under the default dirs a missing live file falls back to this provider's archived copy.

    Raises FileNotFoundError when neither exists.
    """
    try:
        return (destination / f"{sid}.json").read_text(encoding="utf-8")
    except FileNotFoundError:
        if directory is None:
            text = archived_text(sid)
            if text is not None and json.loads(text).get("provider") == provider:
                return text
        raise


def drop_archived_copy(sid: str, provider: str, directory: Path | None) -> None:
    """Remove `provider`'s archived copy of a session whose live row was just rewritten; never raises."""
    if directory is not None:
        return
    try:
        row = archived_row(sid)
        if row is not None and row.get("provider") == provider:
            (archive_dir() / f"{sid}.json").unlink()
    except (OSError, ValueError, TypeError):
        pass


def _require_thread_lifecycle(payload: dict | None) -> None:
    """Subagent lifecycle payloads carry their parent's SID, not a new thread binding."""
    if payload is not None and (
        payload.get("agent_id") or payload.get("hook_event_name") in ("SubagentStart", "SubagentStop")
    ):
        raise ValueError("subagent lifecycle events cannot register or end a parent thread binding")


_TICK = threading.local()


@contextlib.contextmanager
def tick_scope() -> Generator[None]:
    """Memoise row-file text and folder listings for this thread until the outermost scope exits."""
    if getattr(_TICK, "texts", None) is not None:
        yield
        return
    _TICK.texts, _TICK.lists = {}, {}
    try:
        yield
    finally:
        _TICK.texts = _TICK.lists = None


def _read_row_text(path: Path, *, live: bool = False) -> str:
    """invariant: a held-lock read-modify-write passes live=True so it never writes from memoised text."""
    texts = getattr(_TICK, "texts", None)
    if texts is None or live:
        return path.read_text(encoding="utf-8")
    key = str(path)
    if key in texts:
        text = texts[key]
        if text is None:
            raise FileNotFoundError(key)
        return text
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        texts[key] = None
        raise
    texts[key] = text
    return text


def _list_rows(folder: Path) -> Iterable[Path]:
    lists = getattr(_TICK, "lists", None)
    if lists is None:
        return folder.glob("*.json")
    key = str(folder)
    if key not in lists:
        lists[key] = list(folder.glob("*.json"))
    return lists[key]


def _invalidate_row(path: Path) -> None:
    texts = getattr(_TICK, "texts", None)
    if texts is not None:
        texts.pop(str(path), None)
        _TICK.lists.pop(str(path.parent), None)


def _sid(value) -> str:
    if not isinstance(value, str) or str(uuid.UUID(value)) != value.lower():
        raise ValueError("session_id must be a canonical UUID")
    return value.lower()


_ADDRESS = re.compile(r"[a-z0-9][a-z0-9-]{0,19}-codex-[a-z0-9][a-z0-9-]{0,11}-([1-9][0-9]{0,18})")
_CODEX_OWNED_ADDRESS = re.compile(
    r"[a-z0-9][a-z0-9-]{0,19}-codex-[a-z0-9][a-z0-9-]{0,11}-(?:[a-z0-9]{3}|(?P<legacy>[1-9][0-9]{0,18}))"
)
_AGY_ADDRESS = re.compile(r"[a-z0-9][a-z0-9-]{0,19}-agy-[a-z0-9][a-z0-9-]{0,11}-([1-9][0-9]{0,18})")
_AGY_ROUTER_NAME = re.compile(r"agy-[A-Za-z0-9._-]{1,60}")
_GROK_ADDRESS = re.compile(r"[a-z0-9][a-z0-9-]{0,19}-grok-[a-z0-9][a-z0-9-]{0,11}-([1-9][0-9]{0,18})")
_GROK_ROUTER_NAME = re.compile(r"grok-[A-Za-z0-9._-]{1,60}")
_MISTRAL_ADDRESS = re.compile(r"[a-z0-9][a-z0-9-]{0,19}-mistral-[a-z0-9][a-z0-9-]{0,11}-([1-9][0-9]{0,18})")
_MISTRAL_ROUTER_NAME = re.compile(r"mistral-[A-Za-z0-9._-]{1,60}")
_MUSE_ADDRESS = re.compile(r"[a-z0-9][a-z0-9-]{0,19}-muse-[a-z0-9][a-z0-9-]{0,11}-([1-9][0-9]{0,18})")
_MUSE_FLEET_ADDRESS = re.compile(r"[a-z0-9][a-z0-9-]{0,19}-muse-([0-9]{2,19})-[a-z0-9][a-z0-9-]{0,11}")
_MUSE_ROUTER_NAME = re.compile(r"muse-[A-Za-z0-9._-]{1,60}")
_MAX_SEQUENCE = (1 << 63) - 1


def _slug(value: str, cap: int, fallback: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:cap].rstrip("-") or fallback


def valid_codex_address(name: str) -> bool:
    """Match the names accepted by Unimatrix's owned-address projection."""
    match = _CODEX_OWNED_ADDRESS.fullmatch(name)
    return bool(match and (match["legacy"] is None or int(match["legacy"]) <= (1 << 63) - 1))


def _valid_address_name(name: object, provider: str) -> bool:
    if not isinstance(name, str) or len(name) > 64:
        return False
    if provider == "codex":
        return valid_codex_address(name)
    if provider == "agy":
        return _AGY_ADDRESS.fullmatch(name) is not None or _AGY_ROUTER_NAME.fullmatch(name) is not None
    if provider == "grok":
        return _GROK_ADDRESS.fullmatch(name) is not None or _GROK_ROUTER_NAME.fullmatch(name) is not None
    if provider == "mistral":
        return _MISTRAL_ADDRESS.fullmatch(name) is not None or _MISTRAL_ROUTER_NAME.fullmatch(name) is not None
    if provider == "muse":
        return (_MUSE_FLEET_ADDRESS.fullmatch(name) is not None or _MUSE_ADDRESS.fullmatch(name) is not None
                or _MUSE_ROUTER_NAME.fullmatch(name) is not None)
    return False


def _muse_sequence(name: object) -> int | None:
    """Sequence of a Muse address: the fleet shape wins where the legacy shape also matches."""
    if not isinstance(name, str):
        return None
    match = _MUSE_FLEET_ADDRESS.fullmatch(name) or _MUSE_ADDRESS.fullmatch(name)
    return int(match[1]) if match else None


def _retained_address(row, sid, provider: str = "codex"):
    return (isinstance(row, dict) and type(row.get("address_version")) is int and
            row.get("address_version") == 1 and row.get("schema_version") == 1 and row.get("provider") == provider and
            row.get("session_id") == sid and isinstance(row.get("box"), str) and bool(row["box"]) and
            _valid_address_name(row.get("name"), provider))


_ALIAS_NAME_CACHE: dict[str, dict[str, tuple[int, int, object]]] = {}
_ALIAS_NAME_CACHE_LOCK = threading.Lock()


_ALIAS_INDEX_FILE = ".alias-index"
_ALIAS_INDEX_REBUILD_ROWS = 32


def _load_alias_index(directory: Path) -> dict[str, tuple[int, int, object]]:
    """The persisted (mtime, size, name) rows of `directory`; empty when absent or unreadable."""
    try:
        document = json.loads((directory / _ALIAS_INDEX_FILE).read_text(encoding="utf-8"))
        return {name: (row[0], row[1], row[2]) for name, row in document["rows"].items()
                if isinstance(row, list) and len(row) == 3 and type(row[0]) is int and type(row[1]) is int}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _alias_names(directory: Path, *, strict: bool = False) -> list:
    """The `name` field of every `*.json` row in `directory`.

    Rows are re-read only when their (mtime, size) changed since the last call, so the stat of an
    unchanged row replaces its read and JSON parse. A process with no cache for `directory` starts from the
    persisted `.alias-index`, and a pass that re-reads more than `_ALIAS_INDEX_REBUILD_ROWS` rows rewrites it,
    so a restarted engine does not re-read the whole directory. Nothing is trusted past its file stats.
    invariant: callers hold the directory's allocation lock, which serialises the index write.
    """
    key = str(directory)
    names: list = []
    try:
        entries = [e for e in os.scandir(directory) if e.name.endswith(".json")]
    except FileNotFoundError:
        return names
    except OSError:
        if strict:
            raise
        return names
    with _ALIAS_NAME_CACHE_LOCK:
        previous = _ALIAS_NAME_CACHE.get(key)
        if previous is None:
            previous = _load_alias_index(directory)
        current: dict[str, tuple[int, int, object]] = {}
        reread = 0
        for entry in entries:
            try:
                st = entry.stat()
                cached = previous.get(entry.name)
                if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                    current[entry.name] = cached
                    names.append(cached[2])
                    continue
                reread += 1
                name = json.loads(Path(entry.path).read_text(encoding="utf-8")).get("name")
            except (FileNotFoundError, ValueError, AttributeError):
                continue
            except OSError:
                if strict:
                    raise
                continue
            current[entry.name] = (st.st_mtime_ns, st.st_size, name)
            names.append(name)
        _ALIAS_NAME_CACHE[key] = current
        if reread > _ALIAS_INDEX_REBUILD_ROWS:
            try:
                atomic_write_bytes(directory / _ALIAS_INDEX_FILE,
                                   json.dumps({"rows": {n: list(r) for n, r in current.items()}}).encode("utf-8"))
            except (OSError, TypeError, ValueError):
                pass  # the index only speeds a cold start; the next pass rebuilds it
    return names


class CodexAddressExhausted(ValueError):
    """All bounded draws collided with an existing Codex address."""


def codex_address_lock(directory: Path, provider: str, *, timeout: float = _RMW_TIMEOUT):
    """Take the Codex namespace lock after the session row lock."""
    if provider != "codex":
        return contextlib.nullcontext()
    return held_lock(directory / ".codex-addresses", timeout=timeout,
                     holder_label="codex-address-publication")


def _draw_codex_suffix() -> str:
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=3))


def _configured_peer_addresses() -> Iterable[str]:
    try:
        data = json.loads((settings_home() / "unimatrix" / "peers.json").read_bytes())
    except FileNotFoundError:
        return
    rows = data.get("peers") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        for key in ("name", "target"):
            address = row.get(key)
            if isinstance(address, str):
                yield address
        aliases = row.get("aliases")
        if isinstance(aliases, list):
            yield from (alias for alias in aliases if isinstance(alias, str))


def allocate_codex_address(directory: Path, cwd: str) -> dict:
    """Draw an unused address while the caller holds the lock through publication."""
    occupied = {name for name in _alias_names(directory, strict=True) if isinstance(name, str)}
    if directory.resolve() == registry_dir().resolve():
        # Archived bindings can return with their original address on resume.
        occupied.update(name for name in _alias_names(archive_dir(), strict=True) if isinstance(name, str))
        occupied.update(_configured_peer_addresses())
    box = socket.gethostname()
    prefix = f"{_slug(Path(cwd).name, 20, 'repo')}-codex-{_slug(box, 12, 'box')}"
    for _ in range(32):
        name = f"{prefix}-{_draw_codex_suffix()}"
        if name not in occupied:
            return {"address_version": 1, "name": name, "box": box}
    raise CodexAddressExhausted(f"unable to allocate an unused address for {prefix} after 32 draws")


def _allocate_address(directory: Path, cwd: str, *, provider: str = "codex", preferred_name: str | None = None) -> dict:
    """Caller holds the row lock and, for Codex, the namespace lock."""
    if provider == "codex":
        return allocate_codex_address(directory, cwd)
    box = socket.gethostname()
    if provider == "muse":
        honored = isinstance(preferred_name, str) and len(preferred_name) <= 64 \
            and _MUSE_FLEET_ADDRESS.fullmatch(preferred_name) is not None
    else:
        honored = provider in ("agy", "grok", "mistral") and _valid_address_name(preferred_name, provider)
    if honored:
        return {"address_version": 1, "name": preferred_name, "box": box}
    pattern = (_AGY_ADDRESS if provider == "agy"
               else _GROK_ADDRESS if provider == "grok"
               else _MISTRAL_ADDRESS if provider == "mistral" else _MUSE_ADDRESS)
    counter = directory / ".alias-sequence"
    with held_lock(counter, timeout=_RMW_TIMEOUT, holder_label="host-session-registry-alias-sequence"):
        try:
            sequence = int(counter.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            sequence = 0
        sequence = max(sequence, 0)
        # Surviving rows prevent reuse even if the sequence file was reset.
        for name in _alias_names(directory):
            try:
                if provider == "muse":
                    found = _muse_sequence(name)
                    if found is not None:
                        sequence = max(sequence, found)
                    continue
                match = pattern.fullmatch(name) if isinstance(name, str) else None
                if match:
                    sequence = max(sequence, int(match[1]))
            except (ValueError, AttributeError):
                continue
        if sequence >= _MAX_SEQUENCE:
            raise ValueError("host session alias sequence exhausted")
        sequence += 1
        repo = _slug(Path(cwd).name, 20, 'repo')
        if provider == "muse":
            name = f"{repo}-muse-{sequence:02d}-{_slug(box.split('.')[0], 12, 'box')}"
        else:
            name = f"{repo}-{provider}-{_slug(box, 12, 'box')}-{sequence}"
        atomic_write_bytes(counter, f"{sequence}\n".encode("ascii"))
        return {"address_version": 1, "name": name, "box": box}


_NATIVE_CODEX = re.compile(
    r"codex(-(aarch64|arm64|x86_64|x64)-(apple-darwin|unknown-linux-(musl|gnu)|pc-windows-msvc))?")


def _is_codex_host(process) -> bool:
    """True for the Codex host: the native binary (bare or target-triple suffixed) or
    `node .../codex.js`. Never a name prefix match, never arbitrary node."""
    try:
        stem = process.name().lower().removesuffix(".exe")
        if _NATIVE_CODEX.fullmatch(stem):
            return True
        if stem != "node":
            return False
        argv = process.cmdline()
    except Exception:
        return False
    return len(argv) > 1 and Path(str(argv[1]).replace("\\", "/")).name.lower() == "codex.js"


def _caller_shares_codex_host(caller_pid: int, binding: dict) -> bool:
    import psutil

    host = next((p for p in psutil.Process(caller_pid).parents() if _is_codex_host(p)), None)
    return host is not None and (host.pid, int(host.create_time())) == (binding["pid"], int(binding["start_epoch"]))


def _is_agy_host(process) -> bool:
    """True for the Agy CLI exe or its daemon (`agy`, `agy-*`, `agy_*`, `antigravity*`)."""
    try:
        stem = process.name().lower().removesuffix(".exe")
    except Exception:
        return False
    return stem == "agy" or stem.startswith(("agy-", "agy_", "antigravity"))


def _find_agy_host(parents):
    """Nearest Agy CLI ancestor, falling back to the nearest Agy daemon ancestor."""
    daemon = None
    for process in parents:
        if _is_agy_host(process):
            try:
                stem = process.name().lower().removesuffix(".exe")
            except Exception:
                stem = ""
            if stem == "agy":
                return process
            if daemon is None:
                daemon = process
    return daemon


def _is_grok_host(process) -> bool:
    """True for the Grok CLI exe (`grok`, `grok.exe`, the versioned binary the symlink targets, or `node .../grok*`)."""
    try:
        stem = process.name().lower().removesuffix(".exe")
        if stem == "grok" or stem.startswith("grok-"):
            return True
        if stem != "node":
            return False
        argv = process.cmdline()
    except Exception:
        return False
    return len(argv) > 1 and "grok" in Path(str(argv[1]).replace("\\", "/")).name.lower()


def _is_muse_host(process) -> bool:
    """True for the Muse CLI: the `muse` launcher or the versioned `muse-bin-*` binary it execs."""
    try:
        stem = process.name().lower().removesuffix(".exe")
    except Exception:
        return False
    return stem == "muse" or stem.startswith("muse-bin")


_PYTHON_STEM = re.compile(r"python(?:[\d.]+)?(?:w)?")


def _python_like_stem(stem: str) -> bool:
    return _PYTHON_STEM.fullmatch(stem) is not None


def _is_vibe_host(process) -> bool:
    """True for the Vibe CLI: the `vibe` console script, the `vibe-rs` binary it execs, or a python-like
    launcher whose argv names a `vibe` entry script. Never a bare python without a vibe argv element."""
    try:
        stem = process.name().lower().removesuffix(".exe")
        if stem in ("vibe", "vibe-rs"):
            return True
        if not _python_like_stem(stem):
            return False
        argv = process.cmdline()
    except Exception:
        return False
    return any(Path(str(arg).replace("\\", "/")).name.lower() in ("vibe", "vibe.exe") for arg in argv[:2])


def _vibe_host_at(process):
    """The nearest Vibe host at or above `process` (the active lock names the `vibe-app-server` child), else None."""
    if not process.is_running():
        return None
    return next((p for p in (process, *process.parents()) if _is_vibe_host(p)), None)


def _vibe_host_from_active_lock(sid: str, environ: "Mapping[str, str]") -> "psutil.Process | None":
    """invariant: the process is named by the session's own lock file and still classifies as a Vibe host."""
    import psutil
    home = environ.get("VIBE_HOME")
    path = (Path(home) if home else Path.home() / ".vibe") / "logs" / "session" / "active" / f"{sid}.lock.json"
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
        pid = row.get("process_id") if isinstance(row, dict) and row.get("session_id") == sid else None
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            return None
        return _vibe_host_at(psutil.Process(pid))
    except (OSError, ValueError, psutil.Error):
        return None


def _vibe_cli_argv(argv: list[str]) -> list[str]:
    """Drop a python launcher argv[0] so the vibe entry script stands in for the CLI."""
    if argv and _python_like_stem(Path(argv[0].replace("\\", "/")).stem.lower()):
        return argv[1:]
    return argv


def _live_interactive_prior(prior: dict) -> dict | None:
    """The prior agy row when it holds a non-unknown role on a still-live pid, else None."""
    role, pid, epoch = prior.get("role"), prior.get("pid"), prior.get("start_epoch")
    if role in (None, "unknown") or "ended_at" in prior:
        return None
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    if isinstance(epoch, bool) or not isinstance(epoch, (int, float)) or not math.isfinite(epoch) or epoch <= 0:
        return None
    from coordinator_core.session import core
    return prior if core.stable_pid_alive(pid, stored_start_epoch=str(int(epoch))) else None


def _heal_agy_role(row: dict) -> dict:
    """An agy row clobbered to `unknown` reads back `em` when its live host is an interactive agy CLI."""
    if row.get("provider") != "agy" or row.get("role") != "unknown":
        return row
    import psutil
    try:
        from coordinator_core.session.agent_role import observed_agy_audience
        host = psutil.Process(row["pid"])
        if _is_agy_host(host) and observed_agy_audience(host.cmdline()) == "em":
            return {**row, "role": "em"}
    except (ImportError, OSError, ValueError, KeyError, TypeError, psutil.Error):
        pass
    return row


def _generation_of(row, sid: str, provider: str) -> str | None:
    if (isinstance(row, dict) and row.get("schema_version") == 1 and row.get("provider") == provider
            and row.get("session_id") == sid):
        token = row.get("registration_generation")
        if isinstance(token, str) and token:
            return token
    return None


def _retired_callback(prior, payload: dict | None, sid: str, provider: str) -> bool:
    """invariant: a payload without the field is a pre-field caller and is never retired."""
    claimed = payload.get("registration_generation") if isinstance(payload, dict) else None
    current = _generation_of(prior, sid, provider)
    return isinstance(claimed, str) and current is not None and (claimed != current or "ended_at" in prior)


def _stamp_generation(prior, record: dict, sid: str, provider: str) -> None:
    """invariant: the token is random per incarnation and survives only while the same host
    process stays bound and un-ended; end, a rebound host or a legacy row without one mints anew
    (a still-ended stale start keeps the prior token and mints none)."""
    kept = _generation_of(prior, sid, provider)
    if "ended_at" in record:
        if kept is not None:
            record["registration_generation"] = kept
        return
    if (kept is not None and "ended_at" not in prior
            and prior.get("pid") == record["pid"] and prior.get("start_epoch") == record["start_epoch"]):
        record["registration_generation"] = kept
    else:
        record["registration_generation"] = uuid.uuid4().hex


def register_current(payload: dict, directory: Path | None = None, *,
                     host_pid: int | None = None, env: "Mapping[str, str] | None" = None,
                     host_process=None, ancestors: "list | None" = None) -> dict:
    """The sole host binding constructor; only observed Codex, Agy, Grok, Vibe, or Muse ancestors qualify.

    `host_pid` is the process whose ancestors are searched (default: this process) and
    `env` the environment classified against (default: `os.environ`); the warm engine
    passes its caller's, since its own describe the server. `host_process` names an already
    observed Agy, Grok, or Vibe CLI process and replaces the ancestor search. `ancestors` is one
    request's already-walked `psutil.Process(host_pid).parents()` snapshot; it replaces the walk and is
    never retained.
    """
    _require_thread_lifecycle(payload)
    import psutil
    environ: Mapping[str, str] = os.environ if env is None else env

    provider = payload.get("provider") or "codex"
    if provider not in PROVIDERS:
        raise ValueError(f"unsupported provider: {provider!r}")
    raw_sid = payload.get("session_id")
    if raw_sid is None and provider == "agy":
        raw_sid = payload.get("conversationId")
    sid = _sid(raw_sid)
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
        raise ValueError("cwd must be absolute")
    if host_process is not None and provider not in ("agy", "grok", "mistral", "muse"):
        raise ValueError("host_process is only accepted for provider agy, grok, mistral or muse")
    if host_process is not None:
        parents = []
    elif ancestors is not None:
        parents = list(ancestors)
    else:
        parents = list(psutil.Process(os.getpid() if host_pid is None else host_pid).parents())
    if provider == "agy":
        host = host_process if host_process is not None else _find_agy_host(parents)
        if host is None:
            raise ValueError("no observed Agy ancestor")
    elif provider == "grok":
        host = host_process if host_process is not None else next((p for p in parents if _is_grok_host(p)), None)
        if host is None:
            raise ValueError("no observed Grok ancestor")
    elif provider == "mistral":
        host = host_process if host_process is not None else next((p for p in parents if _is_vibe_host(p)), None)
        if host is None and host_process is None:
            host = _vibe_host_from_active_lock(sid, environ)
        if host is None:
            raise ValueError("no observed Vibe ancestor")
    elif provider == "muse":
        host = host_process if host_process is not None else next((p for p in parents if _is_muse_host(p)), None)
        if host is None:
            raise ValueError("no observed Muse ancestor")
    else:
        host = None
        for process in parents:
            if _is_codex_host(process):
                host = process
                break
        if host is None:
            raise ValueError("no observed Codex ancestor")
    epoch = int(host.create_time())
    record = {"schema_version": 1, "session_id": sid, "provider": provider, "pid": host.pid,
              "start_epoch": epoch, "cwd": str(Path(cwd).resolve()),
              "name": f"{provider}-{Path(cwd).name}-{sid[:8]}", "observed_at": time.time()}
    # This records supplied SessionStart payload evidence, not proof that a
    # native hook fired. Never substitute requested/env/argv model settings.
    model = payload.get("model")
    if payload.get("hook_event_name") == "SessionStart" and isinstance(model, str) and model.strip():
        record["session_start_model"] = model
        evidence = {"source":"session_start_payload", "observed_at":record["observed_at"]}
        session_source = payload.get("source")
        if isinstance(session_source, str) and session_source.strip():
            evidence["session_source"] = session_source
        turn = payload.get("turn_id")
        if isinstance(turn, str) and turn.strip():
            evidence["turn_id"] = turn
        record["session_start_model_evidence"] = evidence
    from coordinator_core.session.agent_role import (
        classify, observed_agy_launch, observed_cli_launch, observed_grok_launch, observed_muse_launch,
        observed_vibe_launch)
    try:
        argv = host.cmdline()
    except (AttributeError, psutil.Error):
        argv = []
    if provider == "agy":
        classify_payload = {**payload, "session_id": sid}
        record["role"] = classify(classify_payload, environ, **observed_agy_launch(argv))
    elif provider == "grok":
        classify_payload = {**payload, "session_id": sid}
        record["role"] = classify(classify_payload, environ, **observed_grok_launch(argv))
    elif provider == "mistral":
        record["role"] = classify(payload, environ, **observed_vibe_launch(_vibe_cli_argv(argv)))
    elif provider == "muse":
        record["role"] = classify(payload, environ, **observed_muse_launch(argv))
    else:
        if argv and Path(argv[0].replace("\\", "/")).stem.lower() == "node":
            argv = argv[1:]  # the launcher script stands in for the codex binary at argv[0]
        record["role"] = classify(payload, environ, **observed_cli_launch(argv))
    transcript = payload.get("transcript_path")
    if isinstance(transcript, str) and Path(transcript).is_absolute():
        record["transcript_path"] = str(Path(transcript))
    parent = payload.get("parent_session_id") or environ.get("COORDINATOR_PARENT_SESSION_ID")
    if parent:
        try:
            record["parent_session_id"] = _sid(parent)
        except (ValueError, TypeError, AttributeError):
            pass
    title = payload.get("title")
    if isinstance(title, str) and title.strip():
        record["reported_task_title"] = title
    destination = registry_dir(directory, provider=provider)
    destination.mkdir(parents=True, exist_ok=True)
    path = destination / f"{sid}.json"
    with (held_lock(path, timeout=_RMW_TIMEOUT, holder_label="host-session-registry-register"),
          codex_address_lock(destination, provider)):
        observed_now = time.time()
        record["observed_at"] = observed_now
        if isinstance(record.get("session_start_model_evidence"), dict):
            record["session_start_model_evidence"]["observed_at"] = observed_now
        prior = None
        # Missing resume fields do not erase previously observed parent/transcript/title evidence.
        try:
            prior = json.loads(prior_row_text(destination, sid, provider, directory))
            if isinstance(prior, dict) and prior.get("provider") == provider and prior.get("session_id") == sid:
                if prior.get("schema_version") == 1:
                    initial = prior.get("session_start_model_initial") or prior.get("session_start_model")
                    if isinstance(initial, str) and initial.strip():
                        # Historical only: missing resume data never promotes it
                        # back into the fresh observation or its evidence.
                        record["session_start_model_initial"] = initial
                        current = record.get("session_start_model")
                        if current is not None and current != initial:
                            record["session_start_model_conflict"] = True
                    if prior.get("session_start_model_conflict") is True:
                        record["session_start_model_conflict"] = True
                ended = prior.get("ended_at")
                if isinstance(ended, (int, float)) and not isinstance(ended, bool) and math.isfinite(ended):
                    retired_row = prior.get("ended_reason") == "codex-thread-retired"
                    if (ended > record["observed_at"]) if retired_row else (ended >= record["observed_at"]):
                        record["ended_at"] = ended
                for field in ("transcript_path", "parent_session_id", "reported_task_title", "original_task_title"):
                    if field not in record and field in prior:
                        value = prior[field]
                        valid = (isinstance(value, str) and Path(value).is_absolute()) if field == "transcript_path" else isinstance(value, str)
                        if field == "original_task_title" and value is None:
                            valid = True
                        if field == "parent_session_id":
                            try:
                                value = _sid(value)
                            except (ValueError, TypeError, AttributeError):
                                valid = False
                        if valid:
                            record[field] = value
                if provider == "agy" and record.get("role") == "unknown":
                    kept = _live_interactive_prior(prior)
                    if kept is not None:
                        record.update({"role": kept["role"], "pid": kept["pid"], "start_epoch": kept["start_epoch"]})
                if record["role"] == "unknown" and prior.get("role") in ("worker", "reviewer", "workflow-agent"):
                    record["role"] = prior["role"]
        except (OSError, ValueError):
            pass
        if _retired_callback(prior, payload, sid, provider):
            return prior
        _stamp_generation(prior, record, sid, provider)
        if "session_start_model" in record and "session_start_model_initial" not in record:
            record["session_start_model_initial"] = record["session_start_model"]
        if record["role"] not in ("worker", "reviewer", "workflow-agent") and not record.get("parent_session_id"):
            if _retained_address(prior, sid, provider=provider):
                record.update({field:prior[field] for field in ("address_version", "name", "box")})
            else:
                preferred = payload.get("name") if provider in ("agy", "grok", "mistral", "muse") else None
                record.update(_allocate_address(destination, cwd, provider=provider, preferred_name=preferred))
        atomic_write_bytes(destination / f"{sid}.json", (json.dumps(record) + "\n").encode("utf-8"))
        _invalidate_row(path)
        drop_archived_copy(sid, provider, directory)
    # The same constructor that all other session writers use remains the only
    # constructor of repository-local coordinator session metadata.
    from coordinator_core.session import core
    try:
        core.ensure_session(sid, cwd=cwd)
    except (OSError, ValueError):
        pass  # Non-git working directories still have valid host bindings.
    return record


def adopt_agy_leg(session_id: str, env: "Mapping[str, str] | None" = None, directory: Path | None = None,
                  *, legs_dir: Path | None = None) -> dict | None:
    """Bind an Agy conversation whose SessionStart registration never landed, from observed evidence.

    The evidence is the conversation's leg record (written by the SessionStart hook from the
    agy.exe ancestor it observed) plus that pid still being a live `agy` CLI that predates the
    record. The role is classified from the process's own argv, so a headless `-p` run stays
    `unknown`. Returns the row, or None when the evidence does not hold.
    """
    import psutil
    try:
        sid = _sid(session_id)
        path = (legs_dir if legs_dir is not None else settings_home() / "unimatrix" / "agy-legs") / f"{sid}.json"
        leg = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(leg, dict):
            return None
        pid, cwd = leg.get("agy_pid"), leg.get("cwd")
        if (leg.get("conversation") != sid or isinstance(pid, bool)
                or not isinstance(pid, int) or pid <= 0 or not isinstance(cwd, str) or not Path(cwd).is_absolute()):
            return None
        host = psutil.Process(pid)
        if host.name().lower().removesuffix(".exe") != "agy" or host.create_time() > path.stat().st_mtime:
            return None
        payload = {"session_id": sid, "cwd": cwd, "provider": "agy", "hook_event_name": "SessionStart",
                   "source": "startup"}
        return register_current(payload, directory, env=dict(env or {}), host_process=host)
    except (psutil.Error, OSError, ValueError, TypeError, AttributeError):
        return None


def adopt_grok_session(session_id: str, env: "Mapping[str, str] | None" = None, directory: Path | None = None,
                       *, grok_home_dir: Path | None = None) -> dict | None:
    """Bind an interactive Grok session whose SessionStart registration never landed, from observed evidence.

    The evidence is the session's live row in Grok's own `active_sessions.json` plus that pid still
    being a Grok host whose argv classifies `em`. A headless `-p` run, a utility subcommand or a dead
    pid leaves no row. Returns the row, or None when the evidence does not hold.
    """
    import psutil
    try:
        from coordinator_core.session import core
        from coordinator_core.session.agent_role import observed_grok_audience
        sid = _sid(session_id)
        home = grok_home_dir if grok_home_dir is not None else Path(os.environ.get("GROK_HOME") or Path.home() / ".grok")
        rows = json.loads((home / "active_sessions.json").read_text(encoding="utf-8"))
        if not isinstance(rows, list):
            return None
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("session_id"), str):
                continue
            if core.canonical_session_env_value("GROK_SESSION_ID", row["session_id"]) != sid:
                continue
            pid, cwd = row.get("pid"), row.get("cwd")
            if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or not isinstance(cwd, str) \
                    or not Path(cwd).is_absolute():
                return None
            host = psutil.Process(pid)
            if not host.is_running() or not _is_grok_host(host) or observed_grok_audience(host.cmdline()) != "em":
                return None
            payload = {"session_id": sid, "cwd": cwd, "provider": "grok", "hook_event_name": "SessionStart",
                       "source": "startup"}
            return register_current(payload, directory, env=dict(env or {}), host_process=host)
        return None
    except (psutil.Error, OSError, ValueError, TypeError, AttributeError, ImportError):
        return None


_MUSE_ANCESTOR_HOPS = 24


def adopt_muse_session(session_id: str, env: "Mapping[str, str] | None" = None, directory: Path | None = None) -> dict | None:
    """Bind a Muse session whose registration is `unknown` or never landed, from observed evidence.

    Two evidence forms. With a muse row: its recorded pid is still a live Muse host whose argv
    classifies `em`. With no row: `env` carries `MUSE_SESSION_ID` equal to the session id and the
    nearest Muse host among this process's ancestors (at most `_MUSE_ANCESTOR_HOPS` hops; a process whose attributes
    are denied is skipped) classifies `em`; its cwd becomes the row's. A headless or `exec` host
    (never walking past it to an outer one), a dead pid or a pid reused by another program binds
    nothing. Returns the row, or None.
    """
    import psutil
    try:
        from coordinator_core.session.agent_role import observed_muse_audience
        sid = _sid(session_id)
        row = lookup(sid, directory)
        if row is None:
            from coordinator_core.session import core
            raw = (env or {}).get("MUSE_SESSION_ID")
            if not raw or core.canonical_session_env_value("MUSE_SESSION_ID", raw) != sid:
                return None
            host, node = None, psutil.Process(os.getpid())
            for _ in range(_MUSE_ANCESTOR_HOPS):
                try:
                    node = node.parent()
                except (psutil.AccessDenied, psutil.NoSuchProcess):
                    break
                if node is None:
                    break
                if _is_muse_host(node):
                    host = node
                    break
            if host is None or observed_muse_audience(host.cmdline()) != "em":
                return None
            cwd = host.cwd()
            if not isinstance(cwd, str) or not Path(cwd).is_absolute():
                return None
            payload = {"session_id": sid, "cwd": cwd, "provider": "muse", "hook_event_name": "SessionStart",
                       "source": "startup"}
            return register_current(payload, directory, env=dict(env), host_process=host)
        if not isinstance(row, dict) or row.get("session_id") != sid or row.get("provider") != "muse":
            return None
        pid, cwd = row.get("pid"), row.get("cwd")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or not isinstance(cwd, str) \
                or not Path(cwd).is_absolute():
            return None
        host = psutil.Process(pid)
        if not host.is_running() or not _is_muse_host(host) or observed_muse_audience(host.cmdline()) != "em":
            return None
        payload = {"session_id": sid, "cwd": cwd, "provider": "muse", "hook_event_name": "SessionStart",
                   "source": "startup"}
        return register_current(payload, directory, env=dict(env or {}), host_process=host)
    except (psutil.Error, OSError, ValueError, TypeError, AttributeError, ImportError):
        return None


def adopt_vibe_session(session_id: str, env: "Mapping[str, str] | None" = None, directory: Path | None = None,
                       *, vibe_home_dir: Path | None = None) -> dict | None:
    """Bind an interactive Vibe session whose SessionStart registration never landed, from observed evidence.

    The evidence is Vibe's own `<vibe home>/logs/session/unified/<sid>/meta.json` (session id plus
    working directory) and `<vibe home>/logs/session/active/<sid>.lock.json` (the host pid), plus that
    pid still being a Vibe host whose argv classifies `em`. meta.json carries no pid, so the lock
    record is the only live-host evidence; a missing or stale lock leaves no binding. Returns the
    row, or None when the evidence does not hold.
    """
    import psutil
    try:
        from coordinator_core.session import core
        from coordinator_core.session.agent_role import observed_vibe_audience
        sid = _sid(session_id)
        home = vibe_home_dir if vibe_home_dir is not None else Path(os.environ.get("VIBE_HOME") or Path.home() / ".vibe")
        meta = json.loads((home / "logs" / "session" / "unified" / sid / "meta.json").read_text(encoding="utf-8"))
        if not isinstance(meta, dict) or meta.get("session_id") != sid:
            return None
        cwd = (meta.get("environment") or {}).get("working_directory") or meta.get("origin_directory")
        if not isinstance(cwd, str) or not Path(cwd).is_absolute():
            return None
        lock = json.loads((home / "logs" / "session" / "active" / f"{sid}.lock.json").read_text(encoding="utf-8"))
        if not isinstance(lock, dict) or core.canonical_session_env_value("VIBE_SESSION_ID", lock.get("session_id", "")) != sid:
            return None
        pid = lock.get("process_id")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            return None
        host = _vibe_host_at(psutil.Process(pid))
        if host is None or observed_vibe_audience(_vibe_cli_argv(host.cmdline())) != "em":
            return None
        payload = {"session_id": sid, "cwd": cwd, "provider": "mistral", "hook_event_name": "SessionStart",
                   "source": "startup"}
        return register_current(payload, directory, env=dict(env or {}), host_process=host)
    except (psutil.Error, OSError, ValueError, TypeError, AttributeError, ImportError):
        return None


def unregister(session_id: str, directory: Path | None = None, *, payload: dict | None = None) -> None:
    _require_thread_lifecycle(payload)
    sid = _sid(session_id)
    stamped = False
    for folder in _search_dirs(directory):
        path = folder / f"{sid}.json"
        if not path.is_file():
            continue
        with held_lock(path, timeout=_RMW_TIMEOUT, holder_label="host-session-registry-end"):
            try:
                row = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(row, dict) or row.get("schema_version") != 1 or row.get("provider") not in PROVIDERS or row.get("session_id") != sid:
                continue
            if _retired_callback(row, payload, sid, row["provider"]):
                return
            row["ended_at"] = time.time()
            atomic_write_bytes(path, (json.dumps(row) + "\n").encode("utf-8"))
            _invalidate_row(path)
            stamped = True
            break
    if stamped and directory is None:
        try:
            _archive_long_ended()
        except Exception:
            pass  # pruning never fails a session end


def _ended_stamp(row, sid: str, providers=PROVIDERS) -> float | None:
    """The finite positive `ended_at` of a well-formed host binding for `sid`, else None."""
    if not isinstance(row, dict) or row.get("schema_version") != 1 or row.get("provider") not in providers \
            or row.get("session_id") != sid:
        return None
    stamp = row.get("ended_at")
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and math.isfinite(stamp) and stamp > 0:
        return stamp
    return None


def is_ended(session_id: str, directory: Path | None = None) -> bool:
    """Explicit thread terminal evidence overrides a surviving shared host PID.

    invariant: under the default dirs the archive is read only after no provider folder holds the sid, and a row
    that vanishes between the folder check and its read counts as absent, so a concurrent archive move never reads False.
    """
    try:
        sid = _sid(session_id)
        held = False
        for folder in _search_dirs(directory):
            path = folder / f"{sid}.json"
            if not path.is_file():
                continue
            try:
                row = json.loads(_read_row_text(path))
            except FileNotFoundError:
                continue
            held = True
            if _ended_stamp(row, sid) is not None:
                return True
        if directory is None and not held:
            return _ended_stamp(archived_row(sid), sid) is not None
        return False
    except Exception:
        return False


def _codex_app_server_argv(pid: int, start_epoch: float) -> list[str] | None:
    """Normalized argv when `pid` at `start_epoch` is a live `codex app-server`, else None."""
    import psutil
    try:
        host = psutil.Process(pid)
        if not host.is_running() or not _is_codex_host(host) or int(host.create_time()) != int(start_epoch):
            return None
        argv = list(host.cmdline())
    except Exception:
        return None
    if argv and Path(argv[0].replace("\\", "/")).stem.lower() == "node":
        argv = argv[1:]
    return argv if len(argv) > 1 and "app-server" in argv[1:] else None


def _codex_shared_thread_live(
    sid: str, row: dict, *, codex_home: Path | None = None
) -> bool | None:
    """Per-thread liveness for a Codex row bound to a shared `codex app-server` PID.

    True when attached/loaded, False when proven unloaded/detached, None when indeterminate
    or bound to a dedicated non-app-server Codex CLI process.
    """
    try:
        if _codex_app_server_argv(row["pid"], row["start_epoch"]) is None:
            return None
        home = Path(codex_home) if codex_home is not None else Path(
            os.environ.get("CODEX_HOME") or Path.home() / ".codex"
        )
        if not (home / "thread-writer-locks").is_dir():
            return None
        from coordinator_core.session.harness_registry import _unimatrix_router_module
        proc = _unimatrix_router_module()._liveness()
        probe = {
            "vendor": "codex",
            "target": sid,
            "codexPid": row["pid"],
            "codexProcStart": proc.proc_start(row["pid"]),
        }
        verdict = proc.codex_holder_live(probe)
        if verdict is True or verdict is None:
            return verdict
        peers_rows = proc._codex_peer_rows(settings_home())
        peer_row = None
        for candidate in peers_rows or ():
            if isinstance(candidate, dict) and candidate.get("vendor") == "codex" and candidate.get("target") == sid:
                peer_row = candidate
                if proc.codex_holder_live(candidate) is True:
                    return True
        if proc._logged_holder_live(sid, peer_row, peers_rows):
            return True
        return False
    except Exception:
        return None


@contextlib.contextmanager
def _hold_codex_writer_lock_if_unheld(sid: str, codex_home: Path | None) -> Generator[bool, None, None]:
    """Acquire Codex's own `<codex_home>/thread-writer-locks/<sid>.lock` non-blockingly when unheld.

    Orders native `thread/resume` strictly after the atomic row write when the thread lock is free;
    yields True when this process holds `<sid>.lock` across the write, False when another process
    (e.g. a disconnected daemon retaining the lock) holds it so the caller must re-verify liveness.
    """
    home = Path(codex_home) if codex_home is not None else Path(
        os.environ.get("CODEX_HOME") or Path.home() / ".codex"
    )
    lock_path = home / "thread-writer-locks" / f"{sid}.lock"
    if not lock_path.parent.is_dir():
        yield False
        return
    fh = None
    locked = False
    transport = None
    try:
        from coordinator_core.session.harness_registry import _unimatrix_router_module
        transport = _unimatrix_router_module()._liveness()._transport()
        fh = open(lock_path, "a+b")
        locked = bool(transport.lock_file(fh))
    except Exception:
        locked = False
    try:
        yield locked
    finally:
        if fh is not None:
            if locked and transport is not None:
                with contextlib.suppress(Exception):
                    transport.unlock_file(fh)
            with contextlib.suppress(Exception):
                fh.close()


def retire_unloaded_codex_thread(
    session_id: str,
    justification: str,
    directory: Path | None = None,
    *,
    codex_home: Path | None = None,
) -> tuple[bool, str]:
    """Explicitly retire a dead/unloaded Codex thread on a shared `app-server` PID.

    invariant: bare `notLoaded` is never auto-retired by background liveness probes; retirement
    requires an explicit non-empty `justification`, verifies no live attached Codex holder on Read 1
    and again under the row lock (Read 2) with `(pid, start_epoch, registration_generation,
    observed_at)` unchanged, holds Codex's own `<sid>.lock` writer lock across the atomic row write
    whenever the writer lock is unheld (ordering native `thread/resume` strictly after retirement),
    and stamps `retired_at` sampled before Read 2 while `register_current` samples `observed_at`
    inside `held_lock(path)` (ordering any reconnecting `SessionStart` strictly after retirement).
    """
    if not isinstance(justification, str) or not justification.strip():
        return (False, "missing-justification")
    try:
        sid = _sid(session_id)
    except Exception:
        return (False, "malformed-sid")
    codex_dir = registry_dir(directory, provider="codex")
    path = codex_dir / f"{sid}.json"
    if not path.is_file():
        if directory is None:
            for folder in _search_dirs(None):
                if folder != codex_dir and (folder / f"{sid}.json").is_file():
                    return (False, "not-codex")
        return (False, "not-found")
    try:
        row = json.loads(_read_row_text(path, live=True))
    except Exception:
        return (False, "malformed-row")
    if not isinstance(row, dict) or row.get("schema_version") != 1 or row.get("provider") != "codex" or row.get("session_id") != sid:
        return (False, "malformed-row")
    stamp = row.get("ended_at")
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and math.isfinite(stamp) and stamp > 0:
        return (True, "already-ended")
    if not _row_shape_ok(row, sid, ("codex",)):
        return (False, "malformed-row")
    from coordinator_core.session import core
    if not core.stable_pid_alive(row["pid"], stored_start_epoch=str(int(row["start_epoch"]))):
        return (True, "host-gone")
    verdict = _codex_shared_thread_live(sid, row, codex_home=codex_home)
    if verdict is True:
        return (False, "thread-live")
    if verdict is None:
        return (False, "indeterminate")
    fence = (
        row.get("pid"),
        row.get("start_epoch"),
        row.get("registration_generation"),
        row.get("observed_at"),
    )
    with held_lock(path, timeout=_RMW_TIMEOUT, holder_label="host-session-registry-retire-codex"):
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return (False, "malformed-row")
        if not isinstance(current, dict) or current.get("session_id") != sid or current.get("provider") != "codex":
            return (False, "malformed-row")
        if "ended_at" in current:
            return (True, "already-ended")
        if (
            current.get("pid"),
            current.get("start_epoch"),
            current.get("registration_generation"),
            current.get("observed_at"),
        ) != fence:
            return (False, "rebound")
        retired_at = time.time()
        recheck = _codex_shared_thread_live(sid, current, codex_home=codex_home)
        if recheck is True:
            return (False, "thread-live")
        if recheck is None:
            return (False, "indeterminate")
        with _hold_codex_writer_lock_if_unheld(sid, codex_home) as writer_locked:
            if not writer_locked:
                after_lock = _codex_shared_thread_live(sid, current, codex_home=codex_home)
                if after_lock is True:
                    return (False, "thread-live")
                if after_lock is None:
                    return (False, "indeterminate")
            current["ended_at"] = retired_at
            current["ended_reason"] = "codex-thread-retired"
            current["retired_justification"] = justification.strip()
            atomic_write_bytes(path, (json.dumps(current) + "\n").encode("utf-8"))
            _invalidate_row(path)
    return (True, "retired")


def _row_shape_ok(row, sid: str, allowed: tuple[str, ...]) -> bool:
    """True when `row` is a well-formed, un-ended host binding for `sid` (pid and start_epoch valid)."""
    if not isinstance(row, dict) or row.get("schema_version") != 1 or row.get("provider") not in allowed or row.get("session_id") != sid:
        return False
    if "ended_at" in row:
        return False
    pid, epoch = row.get("pid"), row.get("start_epoch")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if isinstance(epoch, bool) or not isinstance(epoch, (int, float)) or not math.isfinite(epoch) or epoch <= 0:
        return False
    return True


def host_gone(session_id: str, directory: Path | None = None) -> bool:
    """invariant: True only when a well-formed un-ended binding exists and none for the sid has a live pid+start_epoch; every other case is False."""
    try:
        sid = _sid(session_id)
    except ValueError:
        return False
    try:
        from coordinator_core.session import core
        dead = False
        for folder in _search_dirs(directory):
            path = folder / f"{sid}.json"
            if not path.is_file():
                continue
            row = json.loads(_read_row_text(path))
            if not _row_shape_ok(row, sid, tuple(PROVIDERS)):
                continue
            if core.stable_pid_alive(row["pid"], stored_start_epoch=str(int(row["start_epoch"]))):
                return False
            dead = True
        return dead
    except Exception as exc:
        print(f"host_session_registry: host_gone failed open for {session_id}: {exc!r}", file=sys.stderr)
        return False


def terminal_receipt_dir(directory: Path | None = None) -> Path:
    """Folder of terminal process receipts; deliberately outside PROVIDERS so no row search reads it."""
    if directory is not None:
        return Path(directory)
    return settings_home() / "host-sessions" / "codex-terminal"


def _receipt_values_ok(pid, start_epoch, exit_code) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if isinstance(start_epoch, bool) or not isinstance(start_epoch, (int, float)) or not math.isfinite(start_epoch) or start_epoch <= 0:
        return False
    return not isinstance(exit_code, bool) and isinstance(exit_code, int)


def record_terminal_receipt(session_id: str, *, pid: int, start_epoch: float, exit_code: int,
                            directory: Path | None = None) -> bool:
    """Write the exact worker's terminal receipt for `session_id`; True when written, False (no write) on invalid pid/start_epoch/exit_code."""
    sid = _sid(session_id)
    if not _receipt_values_ok(pid, start_epoch, exit_code):
        return False
    folder = terminal_receipt_dir(directory)
    folder.mkdir(parents=True, exist_ok=True)
    row = {"schema_version": 1, "session_id": sid, "pid": pid, "start_epoch": start_epoch,
           "exit_code": exit_code, "recorded_at": time.time()}
    atomic_write_bytes(folder / f"{sid}.json", (json.dumps(row) + "\n").encode("utf-8"))
    return True


def terminal_receipt_dead(session_id: str, directory: Path | None = None, *,
                          host_directory: Path | None = None) -> bool:
    """invariant: True only when this sid's receipt records an int exit for a pid+birth that is gone and no un-ended host row for the sid has a live pid+birth; every other case, errors included, is False."""
    try:
        sid = _sid(session_id)
    except ValueError:
        return False
    try:
        from coordinator_core.session import core
        path = terminal_receipt_dir(directory) / f"{sid}.json"
        if not path.is_file():
            return False
        row = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(row, dict) or row.get("schema_version") != 1 or row.get("session_id") != sid:
            return False
        pid, epoch, code = row.get("pid"), row.get("start_epoch"), row.get("exit_code")
        if not _receipt_values_ok(pid, epoch, code):
            return False
        if core.stable_pid_alive(pid, stored_start_epoch=str(int(epoch))):
            return False
        for folder in _search_dirs(host_directory):
            host_path = folder / f"{sid}.json"
            if not host_path.is_file():
                continue
            host_row = json.loads(_read_row_text(host_path))
            if not _row_shape_ok(host_row, sid, tuple(PROVIDERS)):
                continue
            if core.stable_pid_alive(host_row["pid"], stored_start_epoch=str(int(host_row["start_epoch"]))):
                return False
        return True
    except Exception as exc:
        print(f"host_session_registry: terminal_receipt_dead failed open for {session_id}: {exc!r}", file=sys.stderr)
        return False


def _verified_row(session_id, directory: Path, provider: str | tuple[str, ...], *, live: bool = False, text: str | None = None) -> dict | None:
    try:
        sid = _sid(session_id)
        allowed = (provider,) if isinstance(provider, str) else tuple(provider)
        row = json.loads(text if text is not None else _read_row_text(directory / f"{sid}.json", live=live))
        if not _row_shape_ok(row, sid, allowed):
            return None
        if not isinstance(row.get("cwd"), str) or not Path(row["cwd"]).is_absolute():
            return None
        from coordinator_core.session import core
        if not core.stable_pid_alive(row["pid"], stored_start_epoch=str(int(row["start_epoch"]))):
            return None
        return row
    except Exception:
        return None


_CODEX_TEAMMATE_ROLES = {
    "coordinator:fleet-watch": "fleet-watch",
    "fleet-watch": "fleet-watch",
    "fleetwatch": "fleet-watch",
    "coordinator:group-em-assistant": "group-em-assistant",
    "group-em-assistant": "group-em-assistant",
    "gem-assistant": "group-em-assistant",
}


def register_codex_teammate(payload: dict, *, host_pid: int) -> None:
    """Bind a named native child to the exact parent in its first rollout record."""
    name = payload.get("agent_type")
    transcript = payload.get("transcript_path")
    cwd = payload.get("cwd")
    if not isinstance(name, str) or name not in _CODEX_TEAMMATE_ROLES:
        return
    if not isinstance(transcript, str) or not Path(transcript).is_absolute():
        return
    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
        return
    try:
        child = _sid(payload.get("agent_id"))
        folder = registry_dir()
        path = folder / f"{child}.json"
        rollout = Path(transcript)
        if path.exists() or not rollout.is_file():
            return
        with rollout.open("rb") as handle:
            header = handle.readline(64 * 1024)
        if not header.endswith(b"\n"):
            return
        event = json.loads(header)
        metadata = event["payload"]
        if event["type"] != "session_meta" or _sid(metadata.get("id")) != child:
            return
        rollout_cwd = metadata.get("cwd")
        if not isinstance(rollout_cwd, str) or not Path(rollout_cwd).is_absolute():
            return
        bound_cwd = Path(rollout_cwd).resolve()
        if bound_cwd != Path(cwd).resolve():
            return
        spawn = metadata["source"]["subagent"]["thread_spawn"]
        parent = _sid(spawn.get("parent_thread_id"))
        if _sid(payload.get("session_id")) not in (child, parent):
            return
        if _CODEX_TEAMMATE_ROLES.get(spawn.get("agent_role")) != _CODEX_TEAMMATE_ROLES[name]:
            return
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return
    if child == parent:
        return

    owner = _verified_row(parent, folder, "codex")
    if owner is None or not _caller_shares_codex_host(host_pid, owner):
        return
    with held_lock(path, timeout=_RMW_TIMEOUT, holder_label="host-session-registry-codex-teammate"):
        if path.exists():
            return
        row = {"schema_version": 1, "provider": "codex", "session_id": child,
               "agent_id": child, "parent_session_id": parent, "name": name, "role": "worker",
               "pid": owner["pid"], "start_epoch": owner["start_epoch"], "cwd": str(bound_cwd),
               "observed_at": time.time(), "transcript_path": transcript}
        atomic_write_bytes(path, (json.dumps(row) + "\n").encode("utf-8"))
        _invalidate_row(path)


def close_codex_teammate(payload: dict, *, host_pid: int) -> None:
    """Retire a direct child after a successful native close by its parent."""
    if payload.get("agent_id") or payload.get("tool_name") not in ("close_agent", "multi_agent_v1close_agent"):
        return
    try:
        args, result = payload["tool_input"], payload["tool_response"]
        if isinstance(result, str):
            result = json.loads(result)
        if not isinstance(result, dict) or "previous_status" not in result:
            return
        child = _sid(args.get("target") or args.get("id"))
        parent = _sid(payload.get("session_id"))
    except (ValueError, AttributeError, KeyError):
        return
    folder = registry_dir()
    row = _verified_row(child, folder, "codex")
    if (row is not None and row.get("agent_id") == child and row.get("parent_session_id") == parent
            and _caller_shares_codex_host(host_pid, row)):
        unregister(child, folder)


def lookup(session_id: str, directory: Path | None = None) -> dict | None:
    """Return one birth-verified binding; malformed/dead/reused PIDs are absent."""
    try:
        for folder in _search_dirs(directory):
            row = _verified_row(session_id, folder, PROVIDERS)
            if row is not None:
                return _heal_agy_role(row)
        return None
    except Exception:
        return None


def codex_thread_for_session(session_id: str, caller_pid: int, directory: Path | None = None) -> str | None:
    """Canonical sid of the live, birth-verified Codex row named by `session_id` whose host is an
    ancestor of `caller_pid`; any miss, mismatch or error is None."""
    try:
        sid = _sid(session_id)
        for folder in _search_dirs(directory):
            row = _verified_row(sid, folder, "codex")
            if row is not None and _caller_shares_codex_host(caller_pid, row):
                return sid
        return None
    except Exception:
        return None


def claude_registry_dir(directory: Path | None = None) -> Path:
    return Path(directory) if directory is not None else settings_home() / "host-sessions" / "claude"


_CLAUDE_NODE_ENTRY = frozenset({"cli.js", "claude.js", "claude"})


def _is_claude_host(process) -> bool:
    """The Claude Code host: native `claude(.exe)`, or `node .../cli.js` under a `claude` path.
    Never a name-prefix match, never arbitrary node."""
    try:
        stem = process.name().lower().removesuffix(".exe")
        if stem == "claude":
            return True
        if stem != "node":
            return False
        argv = process.cmdline()
    except Exception:
        return False
    if len(argv) < 2:
        return False
    entry = str(argv[1]).replace("\\", "/").lower()
    return Path(entry).name in _CLAUDE_NODE_ENTRY and "claude" in entry


def _claude_host():
    import psutil
    for process in psutil.Process(os.getpid()).parents():
        if _is_claude_host(process):
            return process
    return None


def register_claude_current(payload: dict, directory: Path | None = None) -> dict:
    """Claude twin of `register_current`: a row only for an observed Claude ancestor, role from the
    SessionStart payload plus env. Subagent lifecycle payloads never write a parent binding."""
    _require_thread_lifecycle(payload)
    sid = _sid(payload.get("session_id"))
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
        raise ValueError("cwd must be absolute")
    host = _claude_host()
    if host is None:
        raise ValueError("no observed Claude ancestor")
    from coordinator_core.session.agent_role import classify, headless_claude_entrypoint
    role = classify({**payload, "hook_event_name": "SessionStart"}, os.environ, native_main=True)
    if role == "em" and headless_claude_entrypoint(os.environ):
        role = "worker"
    record = {"schema_version": 1, "session_id": sid, "provider": "claude", "pid": host.pid,
              "start_epoch": int(host.create_time()), "cwd": str(Path(cwd).resolve()),
              "role": role, "observed_at": time.time()}
    destination = claude_registry_dir(directory)
    destination.mkdir(parents=True, exist_ok=True)
    path = destination / f"{sid}.json"
    with held_lock(path, timeout=_RMW_TIMEOUT, holder_label="host-session-registry-register-claude"):
        atomic_write_bytes(path, (json.dumps(record) + "\n").encode("utf-8"))
        _invalidate_row(path)
    return record


def lookup_claude(session_id: str, directory: Path | None = None) -> dict | None:
    """One live, birth-verified Claude row; ended, malformed, dead or reused-PID rows are absent."""
    return _verified_row(session_id, claude_registry_dir(directory), "claude")


def unregister_claude(session_id: str, directory: Path | None = None, *, payload: dict | None = None) -> None:
    _require_thread_lifecycle(payload)
    sid = _sid(session_id)
    path = claude_registry_dir(directory) / f"{sid}.json"
    with held_lock(path, timeout=_RMW_TIMEOUT, holder_label="host-session-registry-end-claude"):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(row, dict) or row.get("schema_version") != 1 or row.get("provider") != "claude" or row.get("session_id") != sid:
            return
        row["ended_at"] = time.time()
        atomic_write_bytes(path, (json.dumps(row) + "\n").encode("utf-8"))
        _invalidate_row(path)


def preserve_task_title(session_id: str, title: str | None, directory: Path | None = None) -> dict | None:
    """Preserve first observed task title for one live, birth-verified binding.

    A displayed cost/alias title must never replace the actual original task.
    No record is constructed here and no alias/name allocation is performed.
    """
    sid = _sid(session_id)
    if title is not None and (not isinstance(title, str) or not title.strip()):
        raise ValueError("title must be null or a non-empty string")
    for folder in _search_dirs(directory):
        path = folder / f"{sid}.json"
        if not path.is_file():
            continue
        with held_lock(path, timeout=_RMW_TIMEOUT, holder_label="host-session-registry-task-title"):
            row = _verified_row(sid, folder, PROVIDERS, live=True)
            if row is None:
                continue
            original = row.get("original_task_title")
            if "original_task_title" in row and (original is None or isinstance(original, str) and original.strip()):
                return row
            row["original_task_title"] = title
            atomic_write_bytes(path, (json.dumps(row) + "\n").encode("utf-8"))
            _invalidate_row(path)
            return row
    return None


# invariant: a rejected row (ended, malformed, or a dead pid at its birth epoch) stays rejected until its file
# changes, so snapshot skips it by (mtime_ns, size) instead of re-reading thousands of dead rows per idle tick.
_REJECTED: dict[str, tuple[int, int, float]] = {}
_REJECTED_TTL_S = 300.0


def _ended_digest_path(folder: Path) -> Path:
    return settings_home() / "cache" / f"host-session-ended-{folder.name}.json"


def _load_ended_digest(path: Path) -> dict[str, list]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        names = data["ended"] if data.get("v") == 1 else None
        return names if isinstance(names, dict) else {}
    except Exception:
        return {}


def _read_ended(path: str) -> tuple[bool, str | None]:
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        row = json.loads(text)
        return isinstance(row, dict) and "ended_at" in row, text
    except Exception:
        return False, None


def _visit_row(folder: Path, name: str, path: str, st, now: float, result: dict, ended: dict | None,
               prior: dict | None = None) -> bool:
    """Weigh one row file; True when it is ended, its stat key then held in `ended` (None: ended rows are not tracked).

    `prior` is the earlier ended map to hit against when `ended` is being rebuilt from scratch.
    trap: a digest hit is keyed by (mtime_ns, size) taken before the read, so a rewrite never hits.
    """
    key = [st.st_mtime_ns, st.st_size]
    text = None
    known = ended if prior is None else prior
    if known is not None and known.get(name) == key:
        ended[name] = key
        return True
    seen = _REJECTED.get(path)
    if seen is not None and seen[:2] == (st.st_mtime_ns, st.st_size) and now - seen[2] < _REJECTED_TTL_S:
        return False
    if ended is not None:
        is_ended, text = _read_ended(path)
        if is_ended:
            ended[name] = key
            return True
    row = _verified_row(name[:-5], folder, PROVIDERS, text=text)
    if row is None:
        _REJECTED[path] = (st.st_mtime_ns, st.st_size, now)
        return False
    _REJECTED.pop(path, None)
    result[row["session_id"]] = row
    return False


def _scan_folder(folder: Path, result: dict, now: float, digest: dict | None, others: list | None = None) -> bool:
    """Lists `folder`; returns True when `digest` (the prior ended map, rebuilt in place) changed, and appends the names of the rows not known ended to `others`."""
    kept: dict[str, list] = {}
    with os.scandir(folder) as entries:
        for entry in entries:
            name = entry.name
            if not name.endswith(".json"):
                continue
            ended = _visit_row(folder, name, entry.path, entry.stat(), now, result,
                               None if digest is None else kept, digest)
            if not ended and others is not None:
                others.append(name)
    if digest is None:
        return False
    changed = kept != digest
    if changed:
        digest.clear()
        digest.update(kept)
    return changed


class _FolderState(NamedTuple):
    """What a provider folder held when `mtime_ns` was read: the ended rows' stat keys and the other rows' names. Never mutated."""

    mtime_ns: int
    settled: bool
    ended: dict
    others: tuple


_FOLDER_SETTLE_NS = 50_000_000
_FOLDER_STATE: dict[str, _FolderState] = {}
_FOLDER_LOCK = threading.Lock()
_ONE_SNAPSHOT: contextvars.ContextVar = contextvars.ContextVar("host_session_one_snapshot", default=None)


def _folder_state_path(folder: Path) -> Path:
    return settings_home() / "cache" / f"host-session-folder-state-{folder.name}.json"


def _load_folder_state(folder: Path) -> _FolderState | None:
    try:
        data = json.loads(_folder_state_path(folder).read_text(encoding="utf-8"))
        ended, others = data["ended"], data["others"]
        if data.get("v") != 1 or type(data["mtime_ns"]) is not int or not isinstance(ended, dict) \
                or not isinstance(others, list) or not isinstance(data["settled"], bool):
            return None
        return _FolderState(data["mtime_ns"], data["settled"], ended, tuple(others))
    except Exception:
        return None


def _persist_folder_state(folder: Path, state: _FolderState) -> None:
    try:
        path = _folder_state_path(folder)
        path.parent.mkdir(parents=True, exist_ok=True)
        body = {"v": 1, "mtime_ns": state.mtime_ns, "settled": state.settled, "ended": state.ended, "others": list(state.others)}
        atomic_write_bytes(path, json.dumps(body, separators=(",", ":")).encode("utf-8"), preserve_mode=False, sweep=False)
    except Exception:
        pass


def _known_folder_state(folder: Path) -> _FolderState | None:
    """The in-process state of `folder`, else the persisted one (published for later calls); never lists the folder."""
    key = str(folder)
    state = _FOLDER_STATE.get(key)
    if state is None:
        state = _load_folder_state(folder)
        if state is not None:
            with _FOLDER_LOCK:
                state = _FOLDER_STATE.setdefault(key, state)
    return state


def _publish_folder_state(folder: Path, state: _FolderState, previous: _FolderState | None) -> None:
    with _FOLDER_LOCK:
        _FOLDER_STATE[str(folder)] = state
    if previous is None or previous != state:
        _persist_folder_state(folder, state)


def _snapshot_folder(folder: Path, result: dict, now: float) -> None:
    """invariant: a folder whose mtime equals the one its last scan began under, outside the settle window, is not listed.

    Every row writer replaces its file by rename, which moves the folder mtime; only the names not known ended are visited.
    """
    try:
        st = os.stat(folder)
    except OSError:
        return
    if not _stat.S_ISDIR(st.st_mode):
        return
    key = str(folder)
    state = _known_folder_state(folder)
    if state is not None and state.settled and state.mtime_ns == st.st_mtime_ns:
        ended = dict(state.ended)
        remaining = []
        for name in state.others:
            path = os.path.join(key, name)
            try:
                row_st = os.stat(path)
            except OSError:
                continue
            if _visit_row(folder, name, path, row_st, now, result, ended):
                continue
            remaining.append(name)
        if len(remaining) != len(state.others) or len(ended) != len(state.ended):
            _publish_folder_state(folder, state._replace(ended=ended, others=tuple(remaining)), state)
        return
    started_ns = time.time_ns()
    digest = dict(state.ended) if state is not None else _load_ended_digest(_ended_digest_path(folder))
    others: list[str] = []
    _scan_folder(folder, result, now, digest, others)
    fresh = _FolderState(st.st_mtime_ns, started_ns - st.st_mtime_ns > _FOLDER_SETTLE_NS, digest, tuple(others))
    _publish_folder_state(folder, fresh, state)


def snapshot(directory: Path | None = None) -> dict[str, dict]:
    """The un-ended rows whose host pid is alive at its recorded birth, keyed by session id.

    Inside `one_snapshot()` the first call scans and every call returns its own copy of that scan.
    """
    scope = _ONE_SNAPSHOT.get()
    scope_key = None if directory is None else str(directory)
    if scope is not None and scope_key in scope:
        return copy.deepcopy(scope[scope_key])
    result: dict[str, dict] = {}
    now = time.monotonic()
    try:
        for folder in _search_dirs(directory):
            if directory is None:
                _snapshot_folder(folder, result, now)
            elif folder.is_dir():
                _scan_folder(folder, result, now, None)
    except Exception:
        pass
    if scope is not None:
        scope[scope_key] = result
        return copy.deepcopy(result)
    return result


@contextlib.contextmanager
def one_snapshot() -> Generator[None]:
    """Inside the scope `snapshot()` scans once per directory argument and hands each caller its own copy.

    Re-entrant and context-local: a nested scope joins the outer one, and another thread's calls are unaffected.
    """
    if _ONE_SNAPSHOT.get() is not None:
        yield
        return
    token = _ONE_SNAPSHOT.set({})
    try:
        yield
    finally:
        _ONE_SNAPSHOT.reset(token)


def _alias_number(row: dict, provider: str) -> int | None:
    """The alias sequence number `row`'s engine-allocated name carries, else None."""
    name = row.get("name")
    if not isinstance(name, str):
        return None
    try:
        if provider == "muse":
            return _muse_sequence(name)
        pattern = (_AGY_ADDRESS if provider == "agy" else _GROK_ADDRESS if provider == "grok"
                   else _MISTRAL_ADDRESS if provider == "mistral" else _ADDRESS)
        match = pattern.fullmatch(name)
        return int(match[1]) if match else None
    except (ValueError, AttributeError):
        return None


def _raise_alias_sequence(folder: Path, number: int) -> None:
    """Raise `folder`'s `.alias-sequence` to at least `number`; caller holds the row's record lock (record first, sequence second)."""
    counter = folder / ".alias-sequence"
    with held_lock(counter, timeout=_ARCHIVE_LOCK_TIMEOUT, holder_label="host-session-registry-alias-sequence"):
        try:
            current = int(counter.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            current = 0
        if current < number:
            atomic_write_bytes(counter, f"{number}\n".encode("ascii"))


def _peer_targets() -> set[str] | None:
    """Lower-cased `target` of every `unimatrix/peers.json` row (empty when the file is absent); None when it exists but cannot be read."""
    try:
        data = json.loads((settings_home() / "unimatrix" / "peers.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        return None
    rows = data.get("peers") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return None
    return {row["target"].lower() for row in rows if isinstance(row, dict) and isinstance(row.get("target"), str)}


def _archive_row(folder: Path, name: str, cutoff: float) -> bool:
    """Move one long-ended row from `folder` to the archive; True when the live row was removed.

    A row whose archive copy already exists has only its live file unlinked, so it never recurs as a candidate.

    invariant: the archive copy is written before the live file is unlinked, so a reader sees the live row only, both,
    or the archive only, never neither. Raises LockTimeout when the row's lock is held.
    """
    sid = _sid(name[:-5])
    path = folder / name
    target = archive_dir() / name
    with (held_lock(path, timeout=_ARCHIVE_LOCK_TIMEOUT, holder_label="host-session-registry-archive"),
          codex_address_lock(folder, folder.name, timeout=_ARCHIVE_LOCK_TIMEOUT)):
        try:
            text = path.read_text(encoding="utf-8")
            row = json.loads(text)
        except (OSError, ValueError):
            return False
        stamp = _ended_stamp(row, sid)
        if stamp is None or stamp >= cutoff or row["provider"] != folder.name:
            return False
        number = _alias_number(row, row["provider"])
        if number is not None:
            _raise_alias_sequence(folder, number)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(target, text.encode("utf-8"), preserve_mode=False, sweep=False)
        path.unlink()
        _invalidate_row(path)
    return True


def _archive_long_ended() -> int:
    """Move up to `_ARCHIVE_BATCH` rows ended over 14 days ago from the provider folders to the archive; returns the count moved.

    Candidates come from the folder states' ended maps by file mtime, never from a listing, and every row is re-read
    under its lock. A row without a finite `ended_at` is never moved. Only the default dirs are archived.
    """
    cutoff = time.time() - _ARCHIVE_AFTER_S
    candidates = []
    for folder in _search_dirs(None):
        state = _known_folder_state(folder)
        if state is None:
            continue
        candidates.extend((entry[0], folder, name) for name, entry in state.ended.items()
                          if entry[0] / 1e9 < cutoff)
    if not candidates:
        return 0
    protected = _peer_targets()
    if protected is None:
        return 0
    candidates.sort(key=lambda item: item[0])
    moved: dict[Path, set[str]] = {}
    attempts = 0
    for _mtime_ns, folder, name in candidates:
        if attempts >= _ARCHIVE_BATCH:
            break
        if name[:-5] in protected:
            continue
        attempts += 1
        try:
            if _archive_row(folder, name, cutoff):
                moved.setdefault(folder, set()).add(name)
        except LockTimeout:
            break
        except Exception:
            continue
    for folder, names in moved.items():
        state = _FOLDER_STATE.get(str(folder))
        if state is not None:
            with _FOLDER_LOCK:
                _FOLDER_STATE[str(folder)] = state._replace(
                    ended={n: v for n, v in state.ended.items() if n not in names})
    return sum(len(names) for names in moved.values())


def _muse_startup_response(payload: dict, record: dict | None) -> dict:
    from coordinator_core.ops.workflow_fire.headless_em_grant import (
        claim_muse_startup_card, muse_native_session_id, muse_worker_context)
    import psutil

    if (payload.get("source") != "startup" or payload.get("hook_event_name") != "SessionStart"
            or not record or record.get("ended_at") or muse_worker_context(os.environ)
            or (payload.get("registration_generation") is not None
                and payload["registration_generation"] != record.get("registration_generation"))):
        return {}
    try:
        host = psutil.Process(record["pid"])
        birth = host.create_time()
        if (int(birth) != record["start_epoch"]
                or not _is_muse_host(host)
                or muse_native_session_id(host.cmdline()) != record["session_id"]):
            return {}
        # Muse sanitizes the hook environment; authenticate against the observed native child.
        env = host.environ()
    except (psutil.Error, OSError, ValueError, KeyError, TypeError):
        return {}

    card_session = env.get("COORDINATOR_MUSE_STARTUP_CARD_SESSION")
    if not card_session or card_session != env.get("COORDINATOR_SESSION_ID"):
        return {}

    def changed_pid():
        from coordinator_core.hooks.support.friction_log import record_friction

        record_friction("muse-launch-grant", "Muse startup skipped the card because the launcher and host PIDs differ",
                        "SessionStart", record.get("cwd"))

    if not claim_muse_startup_card(env, record["session_id"], host_pid=host.pid, host_start_time=birth,
                                   on_pid_mismatch=changed_pid):
        return {}
    return {"hookSpecificOutput": {"hookEventName": "SessionStart",
                                   "additionalContext": "Granted headless EM; submit PM asks first;"}}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", choices=("SessionStart", "SessionEnd"), required=True)
    parser.add_argument("--provider", choices=("codex", "claude", "grok", "mistral", "muse"), default="codex")
    args = parser.parse_args(argv)
    response = {}
    cwd = None
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise ValueError("hook payload must be an object")
        cwd = payload.get("cwd")
        if args.provider in ("grok", "mistral", "muse"):
            payload = {**payload, "provider": args.provider}
        claude = args.provider == "claude"
        if args.event == "SessionStart":
            record = (register_claude_current if claude else register_current)(payload)
            if args.provider == "muse":
                response = _muse_startup_response(payload, record)
        else:
            (unregister_claude if claude else unregister)(payload.get("session_id"), payload=payload)
    except Exception as exc:
        if args.provider != "muse" or args.event != "SessionStart":
            print(f"host-session: {type(exc).__name__}: {exc}", file=sys.stderr)
        else:
            # invariant: the kind alone; the error's text can hold launch details and is never logged.
            with contextlib.suppress(Exception):
                from coordinator_core.hooks.support.friction_log import record_friction

                record_friction("host-session", f"Muse startup failed: {type(exc).__name__}", args.event, cwd)
    print(json.dumps(response))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
