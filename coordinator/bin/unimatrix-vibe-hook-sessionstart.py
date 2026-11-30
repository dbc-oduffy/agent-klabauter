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
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

HERE = Path(__file__).resolve().parent
VENDOR = "mistral"
HOOK = "unimatrix-vibe-hook-sessionstart"


def load_sibling(name) -> "ModuleType":
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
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


def allocate_engine_address(payload, engine_root) -> None:
    """Run the published engine's registration for a root session so its address exists before publishing.

    Idempotent: a session with a retained address keeps it. Never raises; the reader then reports
    the session unbound as before. "mistral" is being added to external_registry.PROVIDERS by the
    registry-engine sibling, so this is guarded: until it lands the call raises ValueError and the
    session simply stays unbound instead of breaking the hook. Subagent starts and a missing or
    unstamped engine do nothing.
    """
    try:
        root = Path(engine_root)
        if payload.get("agent_id") or not root.is_absolute():
            return
        if not (root / "coordinator_core" / "_engine_stamp").read_bytes():
            return
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from coordinator_core.session import external_registry
        external_registry.register_current(
            {**payload, "provider": VENDOR, "hook_event_name": "SessionStart"})
    except Exception:  # a hook must never break the session
        pass


def run(payload, peers_file=None, registry_dir=None, engine_root=None) -> "dict | None":
    """Register the payload's session; return the hook's stdout object, or None when nothing applies.

    A set worker env marker adds the doctrine pointer as hook_specific_output.additional_context
    (Vibe's session_start parser drops a top-level additional_context; it cannot block). With
    engine_root the engine allocates the session's address first, so publishing is never unbound.
    """
    pointer = load_sibling("unimatrix-codex-hook-sessionstart").worker_pointer()
    if pointer:
        return {"decision": "allow", "hook_specific_output": {"additional_context": pointer}}
    if isinstance(payload, dict):
        if payload.get("agent_id") or payload.get("parent_session_id"):
            return None
        if engine_root:
            allocate_engine_address(payload, engine_root)
    return _with_status(_register(payload, peers_file, registry_dir), payload, engine_root)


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
    line = status_line_for(payload, engine_root) if out is not None else None
    if line:
        prior = out.get("system_message")
        out["system_message"] = f"{line} | {prior}" if prior else line
    return out


def status_only(payload, engine_root=None) -> "dict | None":
    """The pre_agent row's output: the status line as system_message, no context and no registration."""
    if isinstance(payload, dict) and (payload.get("agent_id") or payload.get("parent_session_id")):
        return None
    line = status_line_for(payload, engine_root)
    return {"decision": "allow", "system_message": line} if line else None


def _register(payload, peers_file=None, registry_dir=None):
    """Register the payload's session; return the hook's stdout object, or None when nothing applies."""
    session = payload.get("session_id") if isinstance(payload, dict) else None
    if not isinstance(session, str) or not session.strip():
        return None
    codex_hook = load_sibling("unimatrix-codex-hook-sessionstart")
    if peers_file is None:
        peers_file = load_sibling("unimatrix-peer-router").default_peers_file()
    if registry_dir is None:
        registry_dir = load_sibling("unimatrix-roster").settings_home() / "host-sessions" / VENDOR
    # No record_binary leg here: the codex hook stamps its binary path for the delivery leg, and
    # no _unimatrix mistral adapter (unimatrix-peer-mistral) exists yet to hand one to.
    address = read_mistral_address(registry_dir, session)
    if not address:
        return {"decision": "allow",
                "system_message": f"{HOOK}: degraded: Unbound: Vibe session {session} is unbound: no engine address"}
    name = address["name"]
    status = codex_hook.register_peer(peers_file, name, VENDOR, session,
                                      holder=codex_hook.codex_holder())
    return {"decision": "allow",
            "system_message": f"unimatrix: peer {name} bound to Vibe session {session} ({status})"}


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        argv = sys.argv[1:]
        root = argv[argv.index("--engine-root") + 1] if "--engine-root" in argv[:-1] else None
        if not isinstance(payload, dict):
            raise ValueError("hook payload must be an object")
        out = status_only(payload, root) if "--status" in argv else run(payload, engine_root=root)
        if out:
            print(json.dumps(out))
    except BaseException as exc:  # a hook must never break the session (and Vibe cannot block anyway)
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
