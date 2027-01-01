#!/usr/bin/env python3
"""Vibe (Mistral) SessionStart hook: bind this Vibe session to a stable peer name in peers.json.

Mirrors unimatrix-codex-hook-sessionstart.py: register_peer() is the shared registration helper
(loaded from the codex hook module), and this vendor's hook differs only in payload field names,
vendor and reply shape. Vibe 3.1.5 payloads carry {"session_id": <uuid>, "cwd": ..., "source":
"startup|resume|clear|fork", "model": ...} and fire on every session start/resume/clear/fork, so
each one rebinds the session's peer name to the current session id; the router rescans peers.json,
so no Vibe restart is needed and nothing depends on the id staying put.

Versioned addresses are allocated only by the engine's external session registry (registry dir
settings_home()/host-sessions/mistral) and projected unchanged here. The registry-engine sibling
is adding "mistral" to external_registry.PROVIDERS in parallel: the register_current() call below
passes provider "mistral" and is guarded so this hook still works while PROVIDERS lags. A Vibe
session whose engine address is absent is reported unbound, never guessed at.

Vibe reads structured JSON stdout: {"decision": "allow", "system_message": ...} (note the
snake_case field, unlike the codex hook's systemMessage) — session_start hooks in Vibe cannot
block, so decision is always "allow" and only hook_specific_output.additional_context and
system_message are read.
Startup-model verification is deliberately not ported from the codex hook: Vibe reports the
selected model natively in the payload and there is no launch-expectation env contract for it.

register_peer() is the shared registration helper: it takes the vendor and target, so another
vendor's SessionStart hook differs only in payload field names and vendor.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import ModuleType

HERE = Path(__file__).resolve().parent
VENDOR = "mistral"
HOOK = "unimatrix-vibe-hook-sessionstart"
STARTED: "float | None" = None
OPTIONAL_STEP_DEADLINE_S = 5.0


def _python() -> str:
    """A console python for a child process (lib/python_interp), never a forwarder exe."""
    import os

    lib_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib")
    if lib_dir not in sys.path:
        sys.path.append(lib_dir)
    from python_interp import resolve_console_python

    return resolve_console_python() or sys.executable


def past_deadline(now=None) -> bool:
    """True once this hook process has spent OPTIONAL_STEP_DEADLINE_S, half the installed 10s hook timeout; the status line and the drain skip then, and the pre_agent row drains next turn. STARTED is stamped by main(); before that nothing has elapsed."""
    if STARTED is None:
        return False
    return (time.monotonic() if now is None else now) - STARTED > OPTIONAL_STEP_DEADLINE_S


_SIBLINGS: dict = {}


def load_sibling(name) -> "ModuleType":
    cached = _SIBLINGS.get(name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _SIBLINGS[name] = mod
    return mod


def read_mistral_address(directory, target):
    """Read the engine's binding for the canonical session id from <directory>/<target>.json.

    Returns the projected {schema_version, provider, session_id, address_version, name, box} when
    the row names provider "mistral" for this target; None when the file is absent. Anything else
    (unparseable JSON, an ended binding, a row for another provider/target) raises ValueError —
    the caller reports degraded rather than guessing a peer name.
    """
    directory = Path(directory)
    try:
        row = json.loads((directory / f"{target}.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read engine address for {target}: {exc}") from exc
    if not isinstance(row, dict):
        raise ValueError(f"engine Mistral binding for {target!r} is not an object")
    if "ended_at" in row:
        raise ValueError(f"engine Mistral binding is ended: {target}")
    if not (row.get("provider") == VENDOR and row.get("session_id") == target
            and row.get("schema_version") == 1 and row.get("address_version") == 1
            and isinstance(row.get("name"), str) and row["name"].strip()
            and isinstance(row.get("box"), str) and row["box"].strip()):
        raise ValueError(f"invalid engine-owned Mistral address for {target!r}")
    return {key: row[key] for key in ("schema_version", "provider", "session_id",
                                      "address_version", "name", "box")}


def resolve_engine_root(explicit) -> tuple:
    """(engine root, None): an old --engine-root while it exists, else registry repos.agent_klabauter; (None, error text) on a miss."""
    try:
        from _unimatrix.hook_roots import effective_engine_root
        return str(effective_engine_root(__file__, explicit)), None
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def settings_home_here() -> Path:
    """The settings home this hook runs under: $COORDINATOR_SETTINGS_HOME, else its own installed location."""
    from _unimatrix.hook_roots import hook_settings_home
    return hook_settings_home(__file__)


def _not_em(payload) -> bool:
    """True unless session_role proves the payload an EM root; a subagent or an evidence-less payload never enrolls."""
    try:
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        from _unimatrix.session_role import may_enroll
        return not may_enroll("vibe", payload)
    except Exception:
        return True


def _peer_role(payload) -> str:
    """The peers-row role for `payload` from session_role; "agent" when the module cannot be read."""
    try:
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        from _unimatrix import session_role
        return session_role.peer_role("vibe", payload)
    except (ImportError, OSError):
        return "agent"


def allocate_engine_address(payload, engine_root) -> "str | None":
    """Run the published engine's registration for a root session so its address exists before publishing.

    Idempotent: a session with a retained address keeps it. Never raises; returns the exception type
    and message when registration failed, else None (also for a subagent start, which is skipped).
    """
    try:
        root = Path(engine_root)
        if _not_em(payload):
            return None
        if not root.is_absolute() or not (root / "coordinator_core" / "_engine_stamp").read_bytes():
            return f"engine root {engine_root} is not a stamped engine checkout"
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from coordinator_core.session import external_registry
        cwd = payload.get("cwd")
        external_registry.register_current(
            {**payload, "cwd": cwd if isinstance(cwd, str) and Path(cwd).is_absolute() else os.getcwd(),
             "provider": VENDOR, "hook_event_name": "SessionStart"})
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def run(payload, peers_file=None, registry_dir=None, engine_root=None, engine_error=None) -> "dict | None":
    """Register the payload's session; return the hook's stdout object, or None when nothing applies.

    A set worker env marker adds the doctrine pointer as hook_specific_output.additional_context
    (Vibe's session_start parser drops a top-level additional_context; it cannot block). With
    engine_root the engine allocates the session's address first, so publishing is never unbound.
    engine_error (an unresolved engine) and a failed allocation are named in the degraded output.
    """
    pointer = load_sibling("unimatrix-codex-hook-sessionstart").worker_pointer()
    if pointer:
        return _with_drained({"decision": "allow", "hook_specific_output": {"additional_context": pointer}}, payload)
    failure = engine_error
    bound = None
    if isinstance(payload, dict):
        if _not_em(payload):
            return None
        if engine_root:
            if _has_retained_address(payload, registry_dir):
                bound = _register(payload, peers_file, registry_dir, failure)
            failure = allocate_engine_address(payload, engine_root) or failure
    out = bound if bound is not None else _register(payload, peers_file, registry_dir, failure)
    out = _with_status(out, payload, engine_root) if not past_deadline() else out
    return _with_drained(out, payload) if not past_deadline() else out


def _has_retained_address(payload, registry_dir=None) -> bool:
    """True when the engine already holds a readable Mistral binding for the payload's session, so the name can bind before the slow engine import."""
    session = payload.get("session_id")
    if not isinstance(session, str) or not session.strip():
        return False
    try:
        folder = Path(registry_dir) if registry_dir else settings_home_here() / "host-sessions" / VENDOR
        return read_mistral_address(folder, session) is not None
    except Exception:
        return False


def drain_context(payload) -> "str | None":
    """The session's queued unimatrix messages as the preagent hook's blocks, drained and journaled.

    None for a subagent payload, a payload without a session id or an empty spool. An adapter
    failure is logged through log_hook_error and yields None, so the spool is left for the next turn.
    """
    if not isinstance(payload, dict) or payload.get("agent_id") or payload.get("parent_session_id"):
        return None
    session = payload.get("session_id")
    if not isinstance(session, str) or not session.strip():
        return None
    try:
        from _unimatrix.adapters import vibe
        messages = vibe.drain(session)
        return load_sibling("unimatrix-vibe-hook-preagent-drain").render(messages) if messages else None
    except Exception as exc:
        log_error(exc)
        return None


def _with_drained(out, payload) -> "dict | None":
    """Append the drained messages to out's additional_context, keeping what is already there."""
    text = drain_context(payload)
    if not text:
        return out
    out = out if out is not None else {"decision": "allow"}
    hso = out.setdefault("hook_specific_output", {})
    prior = hso.get("additional_context")
    hso["additional_context"] = f"{prior}\n\n{text}" if prior else text
    return out


def log_error(exc) -> None:
    """Record exc through the adapter's log_hook_error (jsonl row + one stderr line); never raises."""
    try:
        from _unimatrix.adapters import vibe
        vibe.log_hook_error(HOOK, exc)
    except BaseException:
        try:
            print(f"[unimatrix] {HOOK}: {type(exc).__name__}: {exc}", file=sys.stderr)
        except BaseException:
            pass


def status_line_for(payload, engine_root=None) -> "str | None":
    """The companion's status line for the payload's exact native UUID; None without a session id, `unknown` when it cannot load."""
    session = payload.get("session_id") if isinstance(payload, dict) else None
    if not isinstance(session, str) or not session.strip():
        return None
    try:
        companion = load_sibling("vibe-status-companion")
        companion.use_engine_root(engine_root)
        return companion.status_line(session)
    except Exception:
        return "unknown"


def _with_status(out, payload, engine_root) -> "dict | None":
    """Put the status line first in out's system_message, keeping any binding outcome after it."""
    line = status_line_for(payload, engine_root) if out is not None and not os.environ.get(BAR_OWNED_ENV) else None
    if line:
        prior = out.get("system_message")
        out["system_message"] = f"{line} | {prior}" if prior else line
    return out


def status_only(payload, engine_root=None, registry_dir=None) -> "dict | None":
    """The pre_agent row's output: the status line as system_message and no context.

    A session with no engine row yet is registered here, so a missed SessionStart heals on its next turn."""
    if isinstance(payload, dict) and (payload.get("agent_id") or payload.get("parent_session_id")):
        return None
    session = payload.get("session_id") if isinstance(payload, dict) else None
    if engine_root and isinstance(session, str) and session.strip():
        folder = Path(registry_dir) if registry_dir else settings_home_here() / "host-sessions" / VENDOR
        if not (folder / f"{session}.json").exists():
            allocate_engine_address(payload, engine_root)
    if os.environ.get(BAR_OWNED_ENV):
        return None
    line = status_line_for(payload, engine_root)
    return {"decision": "allow", "system_message": line} if line else None


def _identity(name, degraded=None) -> dict:
    """hook_specific_output carrying the session's address and send command; the model reads additional_context only."""
    from _unimatrix.adapters.vibe import identity_context
    return {"additional_context": identity_context(name, degraded)}


def _with_prior_names_as_aliases(codex_hook, name, session) -> "Callable[[list], str]":
    """A name callable for register_peer: under the peers lock it moves the session's other names onto the `name` row as aliases.

    invariant: register_peer drops a same-target row of another name, so the alias must be on the row before it runs.
    """
    def choose(rows) -> str:
        mine = [r for r in rows if isinstance(r, dict) and r.get("vendor") == VENDOR and r.get("target") == session]
        prior = [r for r in mine if r.get("name") != name]
        if not prior:
            return name
        owned_elsewhere = {n for r in rows if isinstance(r, dict) and r not in mine
                           for n in (r.get("name"), *r.get("aliases", []))}
        safe = codex_hook._peer_contract().safe_alias
        held = next((r for r in mine if r.get("name") == name), None)
        if held is None:
            held = {"name": name, "vendor": VENDOR, "target": session}
            rows.append(held)
        names = [*held.get("aliases", []), *(n for r in prior for n in (r.get("name"), *r.get("aliases", [])))]
        aliases = list(dict.fromkeys(n for n in names if n != name and n not in owned_elsewhere and safe(n)))
        if aliases:
            held["aliases"] = aliases
        return name
    return choose


def _register(payload, peers_file=None, registry_dir=None, failure=None) -> "dict | None":
    """Register the payload's session; return the hook's stdout object, or None when nothing applies."""
    session = payload.get("session_id") if isinstance(payload, dict) else None
    if not isinstance(session, str) or not session.strip():
        return None
    codex_hook = load_sibling("unimatrix-codex-hook-sessionstart")
    if peers_file is None:
        peers_file = load_sibling("unimatrix-peer-router").default_peers_file()
    if registry_dir is None:
        registry_dir = settings_home_here() / "host-sessions" / VENDOR
    address = read_mistral_address(registry_dir, session)
    if not address:
        reason = f" ({failure})" if failure else ""
        return {"decision": "allow",
                "system_message": f"{HOOK}: degraded: Unbound: Vibe session {session} is unbound: no engine address{reason}",
                "hook_specific_output": _identity(f"vibe-{session}", failure or "no engine address")}
    name = address["name"]
    status = codex_hook.register_peer(peers_file, _with_prior_names_as_aliases(codex_hook, name, session), VENDOR,
                                      session, holder=codex_hook.codex_holder(), role=_peer_role(payload))
    return {"decision": "allow",
            "system_message": f"unimatrix: peer {name} bound to Vibe session {session} ({status})",
            "hook_specific_output": _identity(name)}


BAR_OWNED_ENV = "COORDINATOR_STATUS_BAR_OWNED"


def start_companion(payload, owner_pid=None, directory=None, popen=None) -> "str | None":
    """Detach the companion's terminal follower for a root session: "started", or why not; never waits, never raises."""
    if os.environ.get(BAR_OWNED_ENV):
        return "bar-owned"
    if not isinstance(payload, dict) or payload.get("agent_id") or payload.get("parent_session_id"):
        return "subagent"
    session = payload.get("session_id")
    if not isinstance(session, str) or not session.strip():
        return "no-session"
    try:
        import subprocess
        directory = Path(directory) if directory else settings_home_here() / "unimatrix" / "vibe-follow"
        marker = directory / f"{session}.tty-follower.pid"
        from _unimatrix.proc import pid_alive
        directory.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                try:
                    held = int(marker.read_text(encoding="utf-8").strip())
                except (OSError, ValueError):
                    held = None
                if held is not None and pid_alive(held):
                    return "running"
                try:
                    marker.unlink()
                except FileNotFoundError:
                    pass
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as claim:
                claim.write(str(os.getpid()))
            break
        else:
            return "running"
        owner = owner_pid if owner_pid is not None else os.getppid()
        from _unimatrix import spawn_admission
        admission = spawn_admission.admit_before_spawn("unimatrix-vibe-status-follower", 0.25)
        if not admission.admitted:
            marker.unlink(missing_ok=True)
            return f"not admitted: {admission.reason}"
        kwargs: dict = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)  # popup-intentional-last-resort: the follower shares Vibe's console
        else:
            kwargs["start_new_session"] = True
        try:
            proc = (popen or subprocess.Popen)(
                [_python(), str(HERE / "vibe-status-companion.py"), "--owner-pid", str(owner), "--follow-tty"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                close_fds=True, **kwargs)
        except BaseException:
            marker.unlink(missing_ok=True)
            raise
        spawn_admission.register_spawn(admission, proc)
        staged = marker.with_name(marker.name + ".tmp")
        staged.write_text(str(proc.pid), encoding="utf-8")
        os.replace(staged, marker)
        return "started"
    except Exception as exc:
        log_error(exc)
        return None


def main() -> int:
    global STARTED
    STARTED = time.monotonic()
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    try:
        payload = json.load(sys.stdin)
        argv = sys.argv[1:]
        explicit = argv[argv.index("--engine-root") + 1] if "--engine-root" in argv[:-1] else None
        os.environ.setdefault("COORDINATOR_SETTINGS_HOME", str(settings_home_here()))
        root, root_error = resolve_engine_root(explicit)
        if not isinstance(payload, dict):
            raise ValueError("hook payload must be an object")
        if "--status" in argv:
            out = status_only(payload, root)
        else:
            out = run(payload, engine_root=root, **({"engine_error": root_error} if root_error else {}))
        if out:
            print(json.dumps(out), flush=True)
        if "--status" not in argv:
            start_companion(payload)
    except BaseException as exc:  # a hook must never break the session (and Vibe cannot block anyway)
        log_error(exc)
        try:
            print(json.dumps({"decision": "allow",
                              "system_message": f"{HOOK}: degraded: {type(exc).__name__}: {exc}"}))
        except BaseException:
            pass
    return 0


if __name__ == "__main__":
    from _unimatrix.off_switch import is_off as _unimatrix_off
    if _unimatrix_off() and not any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        raise SystemExit(0)
    if any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        print("usage: unimatrix-vibe-hook-sessionstart [-h]\nVibe (Mistral) SessionStart hook body; reads hook JSON on stdin, emits JSON")
        raise SystemExit(0)
    sys.exit(main())
