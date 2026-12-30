"""Engine-owned Codex thread bindings, independent of the caller's repository.
Claude EMs get a parallel row under host-sessions/claude (`--provider claude` command hook).

PID plus birth time confirms the observed host process, not an individual thread.
SessionEnd retains an ended tombstone; a crashed host fails the birth-time check.
Never write synthetic records into the Claude harness's own session registry.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import socket
from pathlib import Path
import sys
import threading
import time
import uuid
from collections.abc import Generator, Iterable, Mapping

from coordinator_core._settings_home import settings_home
from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.locked_write import held_lock
from coordinator_core.session.host_session_registry import (
    allocate_codex_address, archived_row, codex_address_lock, drop_archived_copy, prior_row_text,
    valid_codex_address,
)

_RMW_TIMEOUT = 0.25
PROVIDERS = ("codex", "agy", "grok", "mistral", "muse")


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


_AGY_ADDRESS = re.compile(r"[a-z0-9][a-z0-9-]{0,19}-agy-[a-z0-9][a-z0-9-]{0,11}-([1-9][0-9]{0,18})")
_AGY_FLEET_ADDRESS = re.compile(r"[a-z0-9][a-z0-9-]{0,19}-agy-([0-9]{2,19})-[a-z0-9][a-z0-9-]{0,11}")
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


def _valid_address_name(name: object, provider: str) -> bool:
    if not isinstance(name, str) or len(name) > 64:
        return False
    if provider == "codex":
        return valid_codex_address(name)
    if provider == "agy":
        return (_AGY_FLEET_ADDRESS.fullmatch(name) is not None or _AGY_ADDRESS.fullmatch(name) is not None
                or _AGY_ROUTER_NAME.fullmatch(name) is not None)
    if provider == "grok":
        return _GROK_ADDRESS.fullmatch(name) is not None or _GROK_ROUTER_NAME.fullmatch(name) is not None
    if provider == "mistral":
        return _MISTRAL_ADDRESS.fullmatch(name) is not None or _MISTRAL_ROUTER_NAME.fullmatch(name) is not None
    if provider == "muse":
        return (_MUSE_FLEET_ADDRESS.fullmatch(name) is not None or _MUSE_ADDRESS.fullmatch(name) is not None
                or _MUSE_ROUTER_NAME.fullmatch(name) is not None)
    return False


def _fleet_sequence(name: object, fleet_re: re.Pattern[str], legacy_re: re.Pattern[str]) -> int | None:
    """Sequence of a fleet-shaped address: the fleet shape wins where the legacy shape also matches."""
    if not isinstance(name, str):
        return None
    match = fleet_re.fullmatch(name) or legacy_re.fullmatch(name)
    return int(match[1]) if match else None


def _muse_sequence(name: object) -> int | None:
    """Sequence of a Muse address: the fleet shape wins where the legacy shape also matches."""
    return _fleet_sequence(name, _MUSE_FLEET_ADDRESS, _MUSE_ADDRESS)


def _agy_sequence(name: object) -> int | None:
    """Sequence of an Agy address: the fleet shape wins where the legacy shape also matches."""
    return _fleet_sequence(name, _AGY_FLEET_ADDRESS, _AGY_ADDRESS)


def _retained_address(row, sid, provider: str = "codex"):
    return (isinstance(row, dict) and type(row.get("address_version")) is int and
            row.get("address_version") == 1 and row.get("schema_version") == 1 and row.get("provider") == provider and
            row.get("session_id") == sid and isinstance(row.get("box"), str) and bool(row["box"]) and
            _valid_address_name(row.get("name"), provider))


def _allocate_address(directory: Path, cwd: str, *, provider: str = "codex", preferred_name: str | None = None) -> dict:
    """Caller holds the row lock and, for Codex, the namespace lock."""
    if provider == "codex":
        return allocate_codex_address(directory, cwd)
    box = socket.gethostname()
    if provider == "muse":
        honored = isinstance(preferred_name, str) and len(preferred_name) <= 64 \
            and _MUSE_FLEET_ADDRESS.fullmatch(preferred_name) is not None
    elif provider == "agy":
        honored = isinstance(preferred_name, str) and len(preferred_name) <= 64 \
            and _AGY_FLEET_ADDRESS.fullmatch(preferred_name) is not None
    else:
        honored = provider in ("grok", "mistral") and _valid_address_name(preferred_name, provider)
    if honored:
        return {"address_version": 1, "name": preferred_name, "box": box}
    pattern = (_AGY_ADDRESS if provider == "agy"
               else _GROK_ADDRESS if provider == "grok"
               else _MISTRAL_ADDRESS if provider == "mistral" else _MUSE_ADDRESS)
    counter = directory / ".alias-sequence"
    with held_lock(counter, timeout=_RMW_TIMEOUT, holder_label="external-registry-alias-sequence"):
        try:
            sequence = int(counter.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            sequence = 0
        sequence = max(sequence, 0)
        # Surviving rows prevent reuse even if the sequence file was reset.
        scan_paths = list(directory.glob("*.json"))
        if provider == "agy":
            idle_dir = directory / ".idle-seats"
            if idle_dir.is_dir():
                scan_paths.extend(idle_dir.glob("*.json"))
        for path in scan_paths:
            try:
                name = json.loads(path.read_text(encoding="utf-8")).get("name")
                if provider == "muse":
                    found = _muse_sequence(name)
                    if found is not None:
                        sequence = max(sequence, found)
                    continue
                if provider == "agy":
                    found = _agy_sequence(name)
                    if found is not None:
                        sequence = max(sequence, found)
                    continue
                match = pattern.fullmatch(name) if isinstance(name, str) else None
                if match:
                    sequence = max(sequence, int(match[1]))
            except (OSError, ValueError, AttributeError):
                continue
        if sequence >= _MAX_SEQUENCE:
            raise ValueError("external session alias sequence exhausted")
        sequence += 1
        repo_path = Path(cwd)
        if repo_path.is_absolute():
            try:
                repo_path = next((p for p in (repo_path, *repo_path.parents) if (p / ".git").exists()), repo_path)
            except OSError:
                pass
        repo = _slug(repo_path.name, 20, 'repo')
        if provider in ("muse", "agy"):
            name = f"{repo}-{provider}-{sequence:02d}-{_slug(box.split('.')[0], 12, 'box')}"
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
                     host_process=None) -> dict:
    """The sole external binding constructor; only observed Codex, Agy, Grok, Vibe, or Muse ancestors qualify.

    `host_pid` is the process whose ancestors are searched (default: this process) and
    `env` the environment classified against (default: `os.environ`); the warm engine
    passes its caller's, since its own describe the server. `host_process` names an already
    observed Agy, Grok, or Vibe CLI process and replaces the ancestor search.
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
    parents = [] if host_process is not None else list(
        psutil.Process(os.getpid() if host_pid is None else host_pid).parents())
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
    with (held_lock(path, timeout=_RMW_TIMEOUT, holder_label="external-registry-register"),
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
        claimed_seat_path: Path | None = None
        if record["role"] not in ("worker", "reviewer", "workflow-agent") and not record.get("parent_session_id"):
            if _retained_address(prior, sid, provider=provider):
                record.update({field:prior[field] for field in ("address_version", "name", "box")})
            else:
                preferred = payload.get("name") if provider in ("agy", "grok", "mistral", "muse") else None
                if provider == "agy" and record.get("role") == "em" and not (
                    isinstance(preferred, str) and len(preferred) <= 64
                    and _AGY_FLEET_ADDRESS.fullmatch(preferred) is not None
                ):
                    seat_path = destination / ".idle-seats" / f"{host.pid}-{epoch}.json"
                    if seat_path.is_file():
                        try:
                            seat_row = json.loads(seat_path.read_text(encoding="utf-8"))
                            seat_name = seat_row.get("name") if isinstance(seat_row, dict) else None
                            if (isinstance(seat_row, dict)
                                    and seat_row.get("pid") == host.pid
                                    and seat_row.get("start_epoch") == epoch
                                    and isinstance(seat_name, str) and len(seat_name) <= 64
                                    and _AGY_FLEET_ADDRESS.fullmatch(seat_name) is not None):
                                preferred = seat_name
                                claimed_seat_path = seat_path
                        except (OSError, ValueError, AttributeError):
                            pass
                record.update(_allocate_address(destination, cwd, provider=provider, preferred_name=preferred))
        atomic_write_bytes(destination / f"{sid}.json", (json.dumps(record) + "\n").encode("utf-8"))
        _invalidate_row(path)
        drop_archived_copy(sid, provider, directory)
        if claimed_seat_path is not None:
            try:
                claimed_seat_path.unlink(missing_ok=True)
            except OSError:
                pass
    # The same constructor that all other session writers use remains the only
    # constructor of repository-local coordinator session metadata.
    from coordinator_core.session import core
    try:
        core.ensure_session(sid, cwd=cwd)
    except (OSError, ValueError):
        pass  # Non-git working directories still have valid host bindings.
    return record


_AGY_ANCESTOR_HOPS = 24


def _resolve_agy_root(environ: Mapping[str, str]) -> Path:
    app_data = environ.get("ANTIGRAVITY_APP_DATA_DIR")
    if isinstance(app_data, str) and app_data.strip():
        return Path(app_data.strip())
    brain = environ.get("AGY_BRAIN_DIR")
    if isinstance(brain, str) and brain.strip():
        return Path(brain.strip()).parent
    return Path.home() / ".gemini" / "antigravity-cli"


def _agy_summaries_db(root: Path) -> Path | None:
    for candidate in (root / "conversation_summaries.db", root / "conversations" / "conversation_summaries.db"):
        if candidate.is_file():
            return candidate
    return None


def _agy_summary_row(root: Path, sid: str) -> tuple | None:
    import sqlite3

    summaries_db = _agy_summaries_db(root)
    if summaries_db is None:
        return None
    try:
        con = sqlite3.connect(f"{summaries_db.as_uri()}?mode=ro", uri=True, timeout=0.25)
        try:
            return con.execute(
                "SELECT parent_conversation_id, nesting_depth, agent_name, workspace_uris "
                "FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                (sid,),
            ).fetchone()
        finally:
            con.close()
    except (sqlite3.Error, ValueError, OSError):
        return None


def _agy_conversation_is_child(root: Path, sid: str) -> bool:
    import sqlite3

    db = root / "conversations" / f"{sid}.db"
    if db.is_file():
        try:
            con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0.25)
            try:
                row = con.execute("SELECT data FROM gen_metadata ORDER BY idx LIMIT 1").fetchone()
            finally:
                con.close()
            if row and row[0]:
                data = row[0] if isinstance(row[0], bytes) else str(row[0]).encode("utf-8", "replace")
                if b"parent_cascade_id" in data:
                    return True
        except (sqlite3.Error, ValueError, OSError):
            pass
    summary = _agy_summary_row(root, sid)
    if summary is None:
        return False
    parent_conv, depth, agent_name, _uris = summary
    return (
        (isinstance(parent_conv, str) and bool(parent_conv.strip()))
        or (isinstance(depth, int) and not isinstance(depth, bool) and depth > 0)
        or (isinstance(agent_name, str) and bool(agent_name.strip()))
    )


def _presence_lock_held(lock_path: Path) -> bool:
    try:
        fh = open(lock_path, "r+b" if sys.platform == "win32" else "rb")
    except PermissionError:
        return True
    except OSError:
        return False
    with fh:
        try:
            if sys.platform == "win32":
                import msvcrt

                fh.seek(0)
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    return True
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                return False
            import fcntl

            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            return False
        except (OSError, ImportError):
            return False


def _is_under_gemini(path: Path) -> bool:
    try:
        resolved = path.resolve()
        gemini = (Path.home() / ".gemini").resolve()
        return resolved == gemini or gemini in resolved.parents
    except OSError:
        return False


def _valid_agy_cwd(candidate: object) -> str | None:
    if not isinstance(candidate, str) or not candidate.strip():
        return None
    p = Path(candidate)
    if not p.is_absolute() or _is_under_gemini(p):
        return None
    return str(p)


def _agy_summary_cwd(root: Path, sid: str) -> str | None:
    import urllib.parse
    import urllib.request

    summary = _agy_summary_row(root, sid)
    if not summary or not isinstance(summary[3], str) or not summary[3].strip():
        return None
    try:
        uris = json.loads(summary[3])
    except ValueError:
        return None
    if not isinstance(uris, list):
        return None
    for uri in uris:
        if not isinstance(uri, str) or not uri:
            continue
        parsed = urllib.parse.urlparse(uri)
        if parsed.scheme == "file":
            local = urllib.request.url2pathname(parsed.path)
            if (valid := _valid_agy_cwd(local)) is not None:
                return valid
        elif (valid := _valid_agy_cwd(uri)) is not None:
            return valid
    return None


def _resolve_agy_idle_cwd(payload: Mapping[str, object] | None, root: Path, sid: str, host) -> str | None:
    if isinstance(payload, Mapping):
        workspace = payload.get("workspace")
        if isinstance(workspace, Mapping):
            for key in ("project_dir", "current_dir"):
                if (valid := _valid_agy_cwd(workspace.get(key))) is not None:
                    return valid
        if (valid := _valid_agy_cwd(payload.get("cwd"))) is not None:
            return valid
    if (valid := _agy_summary_cwd(root, sid)) is not None:
        return valid
    try:
        return _valid_agy_cwd(host.cwd())
    except Exception:
        return None


def adopt_idle_agy_session(
    payload: Mapping[str, object] | None = None,
    directory: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    agy_root: Path | None = None,
) -> dict | None:
    """Discover and enroll an idle interactive Agy root conversation from its held presence lock.

    Zero-spawn, fail-closed: requires an interactive `agy` CLI ancestor (`observed_agy_audience == "em"`),
    no worker/subagent environment markers, no child conversation markers, and exactly one canonical UUID
    `<agy_root>/presence/<uuid>.lock` held by that host. Returns the live row or None.
    """
    import psutil

    environ: Mapping[str, str] = os.environ if env is None else env
    try:
        from coordinator_core.session.agent_role import explicit_worker_marker, observed_agy_audience

        if explicit_worker_marker(environ) or environ.get("COORDINATOR_PARENT_SESSION_ID"):
            return None
        if environ.get("COORDINATOR_JOB_MODE") in ("blitz", "cron"):
            return None
        env_conv = environ.get("ANTIGRAVITY_CONVERSATION_ID")
        env_root_conv = environ.get("ANTIGRAVITY_ROOT_CONVERSATION_ID")
        if env_conv and env_root_conv and env_root_conv != env_conv:
            return None

        parents = list(psutil.Process(os.getpid()).parents())[:_AGY_ANCESTOR_HOPS]
        host = _find_agy_host(parents)
        if host is None or host.name().lower().removesuffix(".exe") != "agy":
            return None
        if observed_agy_audience(host.cmdline()) != "em":
            return None

        root = _resolve_agy_root(environ) if agy_root is None else Path(agy_root)
        if env_conv and _agy_conversation_is_child(root, env_conv):
            return None

        presence_dir = root / "presence"
        held_uuids: set[str] = set()
        if presence_dir.is_dir():
            try:
                presence_resolved = presence_dir.resolve()
            except OSError:
                presence_resolved = presence_dir

            try:
                open_files = host.open_files()
            except (psutil.Error, OSError, AttributeError):
                open_files = ()
            for item in open_files or ():
                raw_path = getattr(item, "path", item)
                if not isinstance(raw_path, (str, os.PathLike)):
                    continue
                p = Path(raw_path)
                if not p.name.endswith(".lock"):
                    continue
                try:
                    p_parent = p.parent.resolve()
                except OSError:
                    p_parent = p.parent
                if p_parent != presence_resolved and p.parent != presence_dir:
                    continue
                try:
                    held_uuids.add(_sid(p.stem))
                except ValueError:
                    continue

            if not held_uuids and (sys.platform == "win32" or not open_files):
                for lock_path in presence_dir.glob("*.lock"):
                    try:
                        sid_cand = _sid(lock_path.stem)
                    except ValueError:
                        continue
                    bound = lookup(sid_cand, directory)
                    if bound is not None and bound.get("pid") not in (None, host.pid):
                        continue
                    if _presence_lock_held(lock_path):
                        held_uuids.add(sid_cand)

        if len(held_uuids) > 1:
            return None

        if len(held_uuids) == 0:
            destination = registry_dir(directory, provider="agy")
            epoch = int(host.create_time())
            live_matches: list[dict] = []
            if destination.is_dir():
                for entry_path in destination.glob("*.json"):
                    row = _verified_row(entry_path.stem, destination, "agy", live=True)
                    if row is None or row.get("ended_at") is not None:
                        continue
                    if row.get("pid") != host.pid or int(row["start_epoch"]) != epoch:
                        continue
                    healed = _heal_agy_role(row)
                    if healed.get("role") in ("worker", "reviewer", "workflow-agent") or healed.get("parent_session_id"):
                        continue
                    live_matches.append(healed)
            if len(live_matches) > 1:
                return None
            if len(live_matches) == 1:
                return live_matches[0]

            resolved_cwd = _resolve_agy_idle_cwd(payload, root, "", host)
            if resolved_cwd is None:
                return None
            seats_dir = destination / ".idle-seats"
            seats_dir.mkdir(parents=True, exist_ok=True)
            seat_path = seats_dir / f"{host.pid}-{epoch}.json"
            with held_lock(seat_path, timeout=_RMW_TIMEOUT, holder_label="external-registry-idle-seat"):
                if seat_path.is_file():
                    try:
                        seat_row = json.loads(seat_path.read_text(encoding="utf-8"))
                        if (isinstance(seat_row, dict)
                                and seat_row.get("provider") == "agy"
                                and seat_row.get("pid") == host.pid
                                and seat_row.get("start_epoch") == epoch
                                and _valid_address_name(seat_row.get("name"), "agy")):
                            return seat_row
                    except (OSError, ValueError):
                        pass
                address = _allocate_address(destination, resolved_cwd, provider="agy")
                seat_row = {
                    "schema_version": 1,
                    "provider": "agy",
                    "pid": host.pid,
                    "start_epoch": epoch,
                    "cwd": str(Path(resolved_cwd).resolve()),
                    "role": "em",
                    "observed_at": time.time(),
                    **address,
                }
                atomic_write_bytes(seat_path, (json.dumps(seat_row) + "\n").encode("utf-8"))
                return seat_row

        sid = held_uuids.pop()
        if _agy_conversation_is_child(root, sid):
            return None

        existing = lookup(sid, directory)
        if existing is not None:
            if (existing.get("provider") != "agy"
                    or existing.get("role") in ("worker", "reviewer", "workflow-agent")
                    or existing.get("parent_session_id")
                    or existing.get("pid") != host.pid):
                return None
            return existing

        resolved_cwd = _resolve_agy_idle_cwd(payload, root, sid, host)
        if resolved_cwd is None:
            return None
        reg_payload = {
            "session_id": sid,
            "cwd": resolved_cwd,
            "provider": "agy",
            "hook_event_name": "SessionStart",
            "source": "startup",
        }
        return register_current(reg_payload, directory, env=dict(environ), host_process=host)
    except (psutil.Error, OSError, ValueError, TypeError, AttributeError, ImportError):
        return None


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
    for folder in _search_dirs(directory):
        path = folder / f"{sid}.json"
        if not path.is_file():
            continue
        with held_lock(path, timeout=_RMW_TIMEOUT, holder_label="external-registry-end"):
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
            return


def is_ended(session_id: str, directory: Path | None = None) -> bool:
    """Explicit thread terminal evidence overrides a surviving shared host PID."""
    try:
        sid = _sid(session_id)
        held = False
        for folder, providers in _liveness_dirs(directory):
            path = folder / f"{sid}.json"
            if not path.is_file():
                continue
            try:
                row = json.loads(_read_row_text(path))
            except FileNotFoundError:
                continue
            held = True
            stamp = row.get("ended_at")
            if (row.get("schema_version") == 1 and row.get("provider") in providers and
                    row.get("session_id") == sid and isinstance(stamp, (int, float)) and
                    not isinstance(stamp, bool) and math.isfinite(stamp) and stamp > 0):
                return True
        if directory is None and not held:
            archived = archived_row(sid)
            stamp = archived.get("ended_at") if archived is not None else None
            return isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and math.isfinite(stamp) and stamp > 0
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
    with held_lock(path, timeout=_RMW_TIMEOUT, holder_label="external-registry-retire-codex"):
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


def _liveness_dirs(directory: Path | None):
    for folder in _search_dirs(directory):
        yield folder, (*PROVIDERS, "claude") if directory is not None else PROVIDERS
    if directory is None:
        yield claude_registry_dir(), ("claude",)


def host_gone(session_id: str, directory: Path | None = None) -> bool:
    """invariant: True only when a well-formed un-ended binding exists and none for the sid has a live pid+start_epoch; every other case is False."""
    try:
        sid = _sid(session_id)
    except ValueError:
        return False
    try:
        from coordinator_core.session import core
        dead = False
        for folder, providers in _liveness_dirs(directory):
            path = folder / f"{sid}.json"
            if not path.is_file():
                continue
            row = json.loads(_read_row_text(path))
            if not _row_shape_ok(row, sid, providers):
                continue
            if core.stable_pid_alive(row["pid"], stored_start_epoch=str(int(row["start_epoch"]))):
                return False
            dead = True
        return dead
    except Exception as exc:
        print(f"external_registry: host_gone failed open for {session_id}: {exc!r}", file=sys.stderr)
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
        for folder, providers in _liveness_dirs(host_directory):
            host_path = folder / f"{sid}.json"
            if not host_path.is_file():
                continue
            host_row = json.loads(_read_row_text(host_path))
            if not _row_shape_ok(host_row, sid, providers):
                continue
            if core.stable_pid_alive(host_row["pid"], stored_start_epoch=str(int(host_row["start_epoch"]))):
                return False
        return True
    except Exception as exc:
        print(f"external_registry: terminal_receipt_dead failed open for {session_id}: {exc!r}", file=sys.stderr)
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
    with held_lock(path, timeout=_RMW_TIMEOUT, holder_label="external-registry-codex-teammate"):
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
              "role": role,
              "observed_at": time.time()}
    destination = claude_registry_dir(directory)
    destination.mkdir(parents=True, exist_ok=True)
    path = destination / f"{sid}.json"
    with held_lock(path, timeout=_RMW_TIMEOUT, holder_label="external-registry-register-claude"):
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
    with held_lock(path, timeout=_RMW_TIMEOUT, holder_label="external-registry-end-claude"):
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
        with held_lock(path, timeout=_RMW_TIMEOUT, holder_label="external-registry-task-title"):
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


def _scan_folder(folder: Path, result: dict, now: float, digest: dict | None) -> bool:
    """Returns True when `digest` changed. trap: a digest hit is keyed by (mtime_ns, size) taken before the read, so a rewrite never hits."""
    kept: dict[str, list] = {}
    with os.scandir(folder) as entries:
        for entry in entries:
            name = entry.name
            if not name.endswith(".json"):
                continue
            st = entry.stat()
            key = [st.st_mtime_ns, st.st_size]
            text = None
            if digest is not None:
                if digest.get(name) == key:
                    kept[name] = key
                    continue
                ended, text = _read_ended(entry.path)
                if ended:
                    kept[name] = key
                    continue
            seen = _REJECTED.get(entry.path)
            if seen is not None and seen[:2] == (st.st_mtime_ns, st.st_size) and now - seen[2] < _REJECTED_TTL_S:
                continue
            row = _verified_row(name[:-5], folder, PROVIDERS, text=text)
            if row is None:
                _REJECTED[entry.path] = (st.st_mtime_ns, st.st_size, now)
                continue
            _REJECTED.pop(entry.path, None)
            result[row["session_id"]] = row
    if digest is None:
        return False
    changed = kept != digest
    if changed:
        digest.clear()
        digest.update(kept)
    return changed


def snapshot(directory: Path | None = None) -> dict[str, dict]:
    """invariant: under the default dirs, ended rows are skipped from a persisted (mtime_ns, size) digest, so a cold process does not re-parse them."""
    result = {}
    now = time.monotonic()
    try:
        for folder in _search_dirs(directory):
            if not folder.is_dir():
                continue
            digest_path = _ended_digest_path(folder) if directory is None else None
            digest = _load_ended_digest(digest_path) if digest_path is not None else None
            if _scan_folder(folder, result, now, digest) and digest_path is not None:
                try:
                    digest_path.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write_bytes(
                        digest_path,
                        json.dumps({"v": 1, "ended": digest}, separators=(",", ":")).encode("utf-8"),
                        preserve_mode=False,
                        sweep=False,
                    )
                except Exception:
                    pass
    except Exception:
        pass
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", choices=("SessionStart", "SessionEnd"), required=True)
    parser.add_argument("--provider", choices=("codex", "claude", "grok", "mistral", "muse"), default="codex")
    args = parser.parse_args(argv)
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise ValueError("hook payload must be an object")
        if args.provider in ("grok", "mistral", "muse"):
            payload = {**payload, "provider": args.provider}
        claude = args.provider == "claude"
        if args.event == "SessionStart":
            (register_claude_current if claude else register_current)(payload)
        else:
            (unregister_claude if claude else unregister)(payload.get("session_id"), payload=payload)
    except Exception as exc:
        print(f"external-session: {type(exc).__name__}: {exc}", file=sys.stderr)
    print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
