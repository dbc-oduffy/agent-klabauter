"""Launcher-written grant that lets a headless codex|agy|grok|claude|mistral|muse session be admitted as an EM.

The launcher calls `write_headless_em_grant` before spawning the session and hands the returned
token to that session's env under `HEADLESS_EM_TOKEN_ENV`. Only the token's digest is stored,
bound to the session id and family, so reading the grant yields no usable token and an env
variable alone proves nothing. The verifier reads exactly one file, derived from the session id.

Writer consumer: the headless codex|agy|grok|claude|mistral|muse launcher (`coordinator/bin/headless-em-launch.py`), which must call `write_headless_em_grant`
for the grant to exist; until it does, no session is admitted by this route.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path
from time import time_ns as _now_ns
from uuid import UUID

from coordinator_core._settings_home import default_settings_home
from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.locked_write import LockTimeout, held_lock

#: Name carries the `COORDINATOR_ALLOW_` prefix of `warm.env_forwarding.CALLER_PREFIXES`, so it
#: reaches the guard's `params["env"]` without wiring; a name outside the prefixes is dropped.
HEADLESS_EM_TOKEN_ENV = "COORDINATOR_ALLOW_HEADLESS_EM_TOKEN"
HEADLESS_EM_FAMILIES = ("codex", "agy", "grok", "claude", "mistral", "muse")  # claude: launched via `claude --bg`; mistral: native `vibe`; muse: native `muse`
SETTINGS_HOME_KEY = "COORDINATOR_SETTINGS_HOME"


class HeadlessEmGrantError(ValueError):
    """The launcher-facing writer was given an input it must refuse."""


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _binding_digest(token: str, session_id: str, family: str) -> str:
    """Digest over (session, family, token): editing the stored family invalidates the grant."""
    material = "\x00".join((session_id, family, token))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _settings_home() -> Path:
    override = os.environ.get(SETTINGS_HOME_KEY)
    if override:
        return Path(override)
    try:
        return default_settings_home(Path.home())
    except (RuntimeError, KeyError) as exc:
        raise HeadlessEmGrantError(
            f"settings home unresolved: set {SETTINGS_HOME_KEY}"
        ) from exc


def grant_path(session_id: str, *, env: Mapping | None = None) -> Path:
    """`<settings home>/state/headless-em-grants/<sha256(session_id)>.json`; one file per session."""
    stem = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    override = env.get(SETTINGS_HOME_KEY) if env is not None else None
    root = Path(override) if override else _settings_home()
    return root / "state" / "headless-em-grants" / f"{stem}.json"


def muse_native_session_id(argv: list[str]) -> str | None:
    """Resolve an unambiguous canonical native session flag in the launch argv."""
    values = set()
    for index, arg in enumerate(argv):
        if arg == "--":
            break
        if arg == "--session-id":
            values.add(argv[index + 1] if index + 1 < len(argv) else "")
        elif arg.startswith("--session-id="):
            values.add(arg.partition("=")[2])
    if len(values) != 1:
        return None
    value = values.pop()
    try:
        return value.lower() if str(UUID(value)) == value.lower() else None
    except ValueError:
        return None


def _grant_lock(path: Path):
    return held_lock(path.resolve(), timeout=0.25, holder_label="headless-em-grant",
                     lock_dir=path.parent.resolve() / "locks")


def _store_grant(path: Path, record: dict) -> None:
    atomic_write_bytes(path, (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8"),
                       sweep=False)


_MUSE_STARTUP_TTL_NS = 120 * 1_000_000_000


def _startup_file(path: Path) -> Path:
    return path.with_suffix(".muse-startup")


def _retire_legacy_claims(path: Path) -> None:
    prefix = path.stem + "."
    try:
        for candidate in path.parent.glob(prefix + "*.muse-startup"):
            digest = candidate.name[len(prefix):-len(".muse-startup")]
            if len(digest) == 64 and not set(digest).difference("0123456789abcdef"):
                candidate.unlink(missing_ok=True)
    except OSError:
        pass


def _startup_digest(token: str, native_id: str, record: dict) -> str:
    return _binding_digest(token, f"{native_id}:{record['muse_issued_ns']}", record["binding_sha256"])


def _startup_state(path, sid, token, native_id=None):
    record = json.loads(path.read_bytes())
    if not _record_matches(record, token, sid, "muse"):
        return None
    issued = record.get("muse_issued_ns")
    startup = record.get("muse_startup_sha256")
    if type(issued) is not int or not isinstance(startup, str) or len(startup) != 64:
        return None
    if native_id is not None and startup != _startup_digest(token, native_id, record):
        return None
    marker = _startup_file(path)
    state = json.loads(marker.read_bytes())
    if not isinstance(state, dict) or state.get("startup") != startup:
        return None
    if not 0 <= _now_ns() - issued < _MUSE_STARTUP_TTL_NS:
        # Invalidate before retirement so clock rollback cannot revive the launch.
        _store_grant(marker, {})
        marker.unlink(missing_ok=True)
        return None
    return state


def write_headless_em_grant(session_id: str, family: str, *, muse_session_id: str | None = None) -> str:
    """Mint a token for (`session_id`, `family`), store its digest, and return the token.

    The returned token is the only copy: the launcher passes it to the session's env under
    `HEADLESS_EM_TOKEN_ENV` and keeps nothing. A repeat call replaces the earlier grant.
    """
    if not isinstance(session_id, str) or not session_id.strip():
        raise HeadlessEmGrantError("session_id must be a non-empty string")
    if family not in HEADLESS_EM_FAMILIES:
        raise HeadlessEmGrantError(f"family must be one of {', '.join(HEADLESS_EM_FAMILIES)}")
    token = secrets.token_hex(32)
    path = grant_path(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "session_id": session_id,
        "family": family,
        "token_sha256": token_digest(token),
        "binding_sha256": _binding_digest(token, session_id, family),
    }
    if family != "muse":
        _store_grant(path, record)
        return token
    if muse_session_id is not None:
        record["muse_issued_ns"] = _now_ns()
        record["muse_startup_sha256"] = _startup_digest(token, muse_session_id, record)
    try:
        with _grant_lock(path):
            replacing = path.is_file()
            _store_grant(path, record)
            if replacing:
                _retire_legacy_claims(path)
            try:
                if muse_session_id is not None:
                    _store_grant(_startup_file(path), {"startup": record["muse_startup_sha256"]})
                else:
                    _startup_file(path).unlink(missing_ok=True)
            except OSError:
                pass
    except LockTimeout as exc:
        raise HeadlessEmGrantError("grant is being replaced or claimed") from exc
    return token


def headless_em_grant_matches(env: object, session_id: str, family: str | None = None) -> bool:
    """True when `env` carries the token whose digest the grant for `session_id` holds.

    `family`, when given, must equal the granted family. Any absent, unreadable, malformed or
    mismatched grant is False; this never raises.
    """
    if not isinstance(env, Mapping) or not isinstance(session_id, str) or not session_id:
        return False
    token = env.get(HEADLESS_EM_TOKEN_ENV)
    if not (isinstance(token, str) and token):
        return False
    try:
        record = json.loads(grant_path(session_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return _record_matches(record, token, session_id, family)


def _record_matches(record, token, session_id, family) -> bool:
    if not isinstance(record, dict):
        return False
    recorded = record.get("token_sha256")
    granted = record.get("family")
    if not (isinstance(recorded, str) and recorded and recorded.isascii()):
        return False
    if record.get("session_id") != session_id or granted not in HEADLESS_EM_FAMILIES:
        return False
    if family is not None and family != granted:
        return False
    binding = record.get("binding_sha256")
    if not (isinstance(binding, str) and binding and binding.isascii()):
        return False
    try:
        return hmac.compare_digest(token_digest(token), recorded) and hmac.compare_digest(
            _binding_digest(token, session_id, granted), binding
        )
    except UnicodeError:
        return False


def _muse_host_digest(token: str, startup: str, pid: int, start_time: float) -> str:
    return _binding_digest(token, f"{pid}:{start_time!r}", startup)


def start_muse_granted_child(env: Mapping, start):
    """Start the supervised native child and pin its generation before a hook can claim."""
    import psutil

    sid = env.get("COORDINATOR_SESSION_ID")
    token = env.get(HEADLESS_EM_TOKEN_ENV)
    if not isinstance(sid, str) or not sid or not isinstance(token, str) or not token:
        return start()
    with ExitStack() as stack:
        state = None
        try:
            path = grant_path(sid, env=env)
            if path.is_file():
                stack.enter_context(_grant_lock(path))
                pending = _startup_state(path, sid, token)
                if pending and set(pending) == {"startup"}:
                    # Consume before Popen so a failed launch cannot donate its grant to another child.
                    _startup_file(path).unlink()
                    state = pending
        except (LockTimeout, OSError, ValueError, TypeError):
            pass
        child = start()
        if state is not None:
            try:
                birth = psutil.Process(child.pid).create_time()
                state.update(pid=child.pid, birth=birth, host=_muse_host_digest(token, state["startup"], child.pid, birth))
                _store_grant(_startup_file(path), state)
            except (psutil.Error, OSError, ValueError, TypeError):
                pass
        return child


def muse_worker_context(env: Mapping) -> bool:
    from coordinator_core.session.agent_role import WORKER_MARKER_ENV, explicit_worker_marker

    # trap: agent-worker-launch puts the agent name in the marker.
    marker = str(env.get(WORKER_MARKER_ENV) or "").strip().lower()
    return marker not in ("", "0", "false", "no") or explicit_worker_marker(env)


def claim_muse_startup_card(env: Mapping, native_session_id: str, *, host_pid: int, host_start_time: float,
                            on_pid_mismatch=None) -> bool:
    """Consume the live launch marker once. The ordinary EM grant is independent."""
    sid = env.get("COORDINATOR_SESSION_ID")
    token = env.get(HEADLESS_EM_TOKEN_ENV)
    if (muse_worker_context(env) or not isinstance(sid, str) or not sid or not isinstance(token, str) or not token
            or not isinstance(native_session_id, str) or not native_session_id):
        return False
    try:
        path = grant_path(sid, env=env)
        if not path.is_file():
            return False
        with _grant_lock(path):
            state = _startup_state(path, sid, token, native_session_id)
            if not state or not {"pid", "birth", "host"} <= state.keys():
                return False
            expected = _muse_host_digest(token, state["startup"], state["pid"], state["birth"])
            if state["host"] != expected:
                return False
            if state["pid"] == host_pid:
                if state["birth"] != host_start_time:
                    return False
                _startup_file(path).unlink()
                return True
    except (LockTimeout, OSError, ValueError, TypeError):
        return False
    if on_pid_mismatch is not None:
        on_pid_mismatch()
    return False


def _native_observation_path(env, sid):
    return grant_path(sid).with_suffix(f".{token_digest(env[HEADLESS_EM_TOKEN_ENV])}.native")


def observe_codex_registration(env: Mapping, native_id: str, child_pid: int, cwd: str) -> Path | None:
    """Pin the first native thread announced by this direct child, before SessionStart can race it."""
    import psutil
    from uuid import UUID
    from coordinator_core.session.agent_role import explicit_worker_marker

    sid = env.get("COORDINATOR_SESSION_ID")
    if explicit_worker_marker(env) or not headless_em_grant_matches(env, sid, "codex"):
        return None
    try:
        if str(UUID(native_id)) != native_id:
            return None
        path = _native_observation_path(env, sid)
        record = dict(launcher_session_id=sid, native_session_id=native_id, pid=child_pid,
                      start_epoch=int(psutil.Process(child_pid).create_time()), cwd=os.path.realpath(cwd))
        with path.open("x", encoding="utf-8") as stream:
            json.dump(record, stream)
        return path
    except (OSError, ValueError, psutil.Error):
        return None


def registered_launch_observation(env: Mapping, sid: str, cwd: str) -> dict | None:
    """Correlate launch provenance; this result conveys no host dispatch authority."""
    from coordinator_core.session.agent_role import explicit_worker_marker
    from coordinator_core.session.host_session_registry import lookup

    if not env.get("CODEX_THREAD_ID") or env.get("COORDINATOR_SESSION_ID") != sid:
        return None
    if explicit_worker_marker(env) or not headless_em_grant_matches(env, sid, "codex"):
        return None
    try:
        bound = json.loads(_native_observation_path(env, sid).read_bytes())
        native_id = env.get("CODEX_THREAD_ID")
        if not native_id or bound["native_session_id"] != native_id or bound["launcher_session_id"] != sid:
            return None
        row = lookup(native_id)
        if (row and row.get("role") == "em" and row.get("provider") == "codex"
                and row.get("session_id") == native_id and row.get("pid") == bound["pid"]
                and row.get("start_epoch") == bound["start_epoch"]
                and os.path.samefile(row["cwd"], cwd) and os.path.samefile(bound["cwd"], cwd)):
            return {key: bound[key] for key in ("launcher_session_id", "native_session_id", "pid", "start_epoch", "cwd")}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def registered_launch_thread(env: Mapping, sid: str, cwd: str) -> str | None:
    observation = registered_launch_observation(env, sid, cwd)
    return observation["native_session_id"] if observation else None
