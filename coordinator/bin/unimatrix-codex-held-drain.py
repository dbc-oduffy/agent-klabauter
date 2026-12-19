#!/usr/bin/env python3
"""Codex PostToolUse: hand this session's held Unimatrix messages to the model mid-turn.

Claims the thread's rows from the held spool (coordinator_core.agent_pipe.codex_held_spool), prints one
PostToolUse additionalContext block, and journals `delivered-hook` per claimed id. Never raises.
"""
import importlib.util
import json
import os
import sys
import time
import types
from pathlib import Path

_BIN_DIR = Path(__file__).resolve().parent


def _spool_module() -> "types.ModuleType":
    """The codex_held_spool module, loaded by file from the repo layout beside this script, else from the registry's engine root.

    Loaded by path, not package import: another checkout's `coordinator_core` may already be importable and lack this module."""
    roots = [_BIN_DIR.parent.parent]
    try:
        from _unimatrix.hook_roots import hook_engine_root
        roots.append(hook_engine_root(__file__))
    except Exception:  # noqa: BLE001 -- an unresolved engine root leaves the next candidate
        pass
    for root in roots:
        path = root / "coordinator_core" / "agent_pipe" / "codex_held_spool.py"
        if path.is_file():
            spec = importlib.util.spec_from_file_location("codex_held_spool", path)
            module = importlib.util.module_from_spec(spec)
            sys.modules["codex_held_spool"] = module
            spec.loader.exec_module(module)
            return module
    raise ImportError("coordinator_core/agent_pipe/codex_held_spool.py not found beside this script or under registry key repos.agent_klabauter")


def _journal_delivered(home, peer_for, records) -> None:
    """Append one `delivered-hook` row per claimed record to codex-outcomes.jsonl (the `_journal_codex` row shape); never raises."""
    try:
        from _unimatrix import journal, message_status
        path = message_status.codex_outcomes_path(home)
        for r in records:
            journal.append(path, {"at": time.time(), "peer": r.peer or peer_for, "msg_id": r.msg_id, "event": "delivered-hook"})
    except Exception:  # noqa: BLE001 -- journaling never breaks a hook
        pass


class HeldClaim:
    """The `.claimed` rows behind one hook answer: call settle() once the answer is written, release() when it is not.

    Calling the claim with the final answer text is the response-receipt hook of the bridges and always accepts."""

    def __init__(self, home, spool, peer_for, records) -> None:
        self.home, self.spool, self.peer_for, self.records = home, spool, peer_for, list(records)
        self.ids = [r.msg_id for r in self.records]
        self._done = False

    def __call__(self, _final_text) -> bool:
        return True

    def settle(self) -> list:
        """Rename the claimed rows to `.hooked` and journal `delivered-hook` for each that settled; the settled ids. A second call is a no-op; never raises."""
        if self._done:
            return []
        self._done = True
        try:
            settled = set(self.spool.settle(self.home, self.ids))
        except Exception:  # noqa: BLE001 -- a hook never breaks on settling
            return []
        _journal_delivered(self.home, self.peer_for, [r for r in self.records if r.msg_id in settled])
        return [i for i in self.ids if i in settled]

    def release(self) -> list:
        """Return the claimed rows to pending `.json` so the next poll or send offers them again; a no-op after settle() or release(); never raises."""
        if self._done:
            return []
        self._done = True
        try:
            return list(self.spool.release(self.home, self.ids))
        except Exception:  # noqa: BLE001
            return []


def drain_for_response(payload, home=None, spool=None) -> tuple:
    """(additionalContext text, HeldClaim or None) for the hook `payload`'s session; ("", None) when nothing is held.

    invariant: the rows are only `.claimed` and nothing is journaled; the caller writes the answer, then settle()s the claim, or release()s it when the answer cannot be written.
    `home` is the settings home (resolved from COORDINATOR_SETTINGS_HOME or this script's install location when None).
    The pending paths are scanned once, before resolving a peer name."""
    if (payload or {}).get("agent_id") or (payload or {}).get("parent_session_id"):
        return "", None
    try:
        payload = payload or {}
        sid = str(payload.get("session_id") or "")
        if not sid or "/" in sid or "\\" in sid or ".." in sid:
            return "", None
        spool = spool or _spool_module()
        home = home or spool.resolve_settings_home(__file__)
        spool.release_stale(home)
        paths = spool.pending_paths(home)
        if not paths:
            return "", None
        name = None
        record_path = Path(home) / "host-sessions" / "codex" / f"{sid}.json"
        try:
            name = json.loads(record_path.read_text(encoding="utf-8")).get("name") or None
        except (OSError, ValueError, AttributeError):
            pass
        records = spool.claim(home, thread_id=sid, peer=name, paths=paths)
        if not records:
            return "", None
        return spool.render_context(records), HeldClaim(home, spool, name, records)
    except Exception as exc:  # noqa: BLE001 -- the drain never breaks a hook
        print(f"unimatrix-codex-held-drain: {type(exc).__name__}: {exc}", file=sys.stderr)
        return "", None


def drain(payload, home=None, spool=None) -> tuple:
    """(additionalContext text, claimed msg ids), settled at once, for a caller with no later point at which its answer is written.

    A caller that writes an answer uses drain_for_response and settles after the write."""
    text, claim = drain_for_response(payload, home, spool)
    if claim is None:
        return "", []
    claim.settle()
    return text, claim.ids


def main() -> None:
    claim = None
    try:
        text, claim = drain_for_response(json.loads(sys.stdin.read() or "{}"))
    except Exception:  # noqa: BLE001
        text = ""
    try:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}) if text else "{}", flush=True)
    except BaseException:
        if claim is not None:
            claim.release()
        raise
    if claim is not None:
        claim.settle()


if __name__ == "__main__":
    main()
