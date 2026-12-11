"""PostToolUseFailure op: a `command not found` tool error under a non-path PATH, plus the WebSearch spend ledger and SendMessage delivery-reason legs."""

from __future__ import annotations

import importlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, Optional

from coordinator_core._hook_envelope import context_only, no_advisory, payload_of
from coordinator_core.ipc import register_op
from coordinator_core.warm.caller_context import resolve_caller_context

_ERROR_RE = re.compile(r"command not found|Executable not found in \$PATH")
_RECEIPT_RE = re.compile(r"Failed to send|Not sent|No agent named .* is reachable")
_WEBSEARCH_LEDGER_REL = ("state", "websearch-ledger.jsonl")

ADVISORY = "[path-fault] PATH holds a non-path element ({bad}): environment fault. Report it; pin `env.PATH` in ~/.claude/settings.json."


def bad_path_elements(path_value: str) -> list[str]:
    """PATH elements that are unexpanded placeholders (`<dir>`, `$VAR`); empty and relative elements are legitimate."""
    bad = []
    for el in path_value.split(os.pathsep):
        if el and re.search(r"[<>$]", el):
            bad.append(el)
    return bad


def _settings_home() -> Path:
    env = os.environ.get("COORDINATOR_SETTINGS_HOME")
    return Path(env) if env else Path.home() / ".coordinator-claude-settings"


def record_websearch_failure(payload: dict) -> None:
    """Append one `failure` row to the machine-local WebSearch spend ledger; never raises."""
    try:
        session_id = payload.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return
        row = {
            "v": 1,
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "session_id": session_id,
            "agent_id": payload.get("agent_id"),
            "outcome": "failure",
            "cwd": payload.get("cwd"),
        }
        line = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
        path = _settings_home().joinpath(*_WEBSEARCH_LEDGER_REL)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except Exception:
        return


def _unimatrix(bin_dir: Path, name: str) -> ModuleType:
    if str(bin_dir) not in sys.path:
        sys.path.insert(0, str(bin_dir))
    return importlib.import_module(f"_unimatrix.{name}")


def _texts(node: Any, out: list) -> list:
    if isinstance(node, str):
        out.append(node)
    elif isinstance(node, dict):
        for value in node.values():
            _texts(value, out)
    elif isinstance(node, list):
        for value in node:
            _texts(value, out)
    return out


def _receipt_text(payload: dict) -> str:
    parts: list = []
    for key in ("error", "tool_response", "tool_result"):
        _texts(payload.get(key), parts)
    return "\n".join(parts)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _peer_row(um: Any, to: str, state: Path, grok_home: Optional[Path]) -> Optional[tuple]:
    peers = _read_json(state / "peers.json")
    peers = peers.get("peers") if isinstance(peers, dict) else peers
    for row in peers if isinstance(peers, list) else []:
        if isinstance(row, dict) and row.get("name") == to and isinstance(row.get("target"), str) and row["target"]:
            if row.get("vendor") in ("grok", "agy"):
                return row["vendor"], row["target"]
    grok = um("adapters.grok")
    rows = _read_json((grok_home or grok.grok_home()) / "active_sessions.json")
    for row in rows if isinstance(rows, list) else []:
        sid, cwd = (row.get("session_id"), row.get("cwd")) if isinstance(row, dict) else (None, None)
        if isinstance(sid, str) and sid and isinstance(cwd, str) and cwd and grok.peer_name(sid, cwd) == to:
            return "grok", sid
    return None


def _grok(um: Any, target: str, grok_home: Optional[Path], live: Any) -> Optional[tuple]:
    grok = um("adapters.grok")
    home = grok_home or grok.grok_home()
    rows = _read_json(home / "active_sessions.json")
    row = next((r for r in rows if isinstance(r, dict) and r.get("session_id") == target), None) \
        if isinstance(rows, list) else None
    if row is None:
        return None
    if not live(row):
        return "session_gone", f"grok session {target[:8]} pid {row.get('pid')} is gone or replaced"
    root = grok.inbox_root(home, target)
    if root is not None and grok._listener_info(root) is None:
        return "no_leg_listening", f"grok session {target[:8]} is live with no agent-mail listener"
    return None


def _agy(um: Any, target: str, state: Path, live: Any) -> Optional[tuple]:
    proc = um("proc")
    rec = _read_json(state / "agy-legs" / f"{target}.json")
    if not isinstance(rec, dict):
        return None
    agy_pid = rec.get("agy_pid")
    has_agy_pid = isinstance(agy_pid, int) and not isinstance(agy_pid, bool)
    if has_agy_pid:
        probe = {"pid": agy_pid}
        if isinstance(rec.get("agy_proc_start"), str) and rec["agy_proc_start"]:
            probe["procStart"] = rec["agy_proc_start"]
        session_live = live(probe)
    else:
        session_live = proc.agy_presence_held(target)
    leg_pid = rec.get("pid")
    has_leg_pid = isinstance(leg_pid, int) and not isinstance(leg_pid, bool)
    leg_live = live({k: v for k, v in rec.items() if k in ("pid", "procStart")}) if has_leg_pid else False
    if not session_live and not leg_live and (has_leg_pid or has_agy_pid):
        return "session_gone", f"agy conversation {target[:8]} leg and session are gone or replaced"
    if rec.get("mode", "live") != "live" or (has_leg_pid and not leg_live):
        return "no_leg_listening", f"agy conversation {target[:8]} is live with no leg serving it"
    return None


def diagnose_delivery(
    payload: Any,
    *,
    bin_dir: Optional[Path],
    sessions_dir: Any = None,
    pid_alive_fn: Any = None,
    proc_start_fn: Any = None,
    platform: Optional[str] = None,
    grok_home_dir: Any = None,
) -> Optional[dict]:
    """`{"reason", "evidence"}` for a bare SendMessage failure receipt, else None; `bin_dir` holds `_unimatrix`."""
    if not isinstance(payload, dict) or payload.get("tool_name") != "SendMessage" or bin_dir is None:
        return None

    def um(name: str) -> ModuleType:
        return _unimatrix(bin_dir, name)

    text = _receipt_text(payload)
    delivery = um("delivery_reason")
    if not _RECEIPT_RE.search(text) or "delivery_reason" in text or any(r in text for r in delivery.REASONS):
        return None
    tool_input = payload.get("tool_input")
    to = tool_input.get("to") if isinstance(tool_input, dict) else None
    if not isinstance(to, str) or not to:
        return None
    proc = um("proc")
    start_fn = proc_start_fn or (lambda pid: proc.proc_start(pid, platform))

    def live(row: dict) -> bool:
        return proc.entry_live(row, pid_alive_fn, start_fn)

    state = Path(sessions_dir) if sessions_dir is not None else um("paths").state_dir()
    grok_home = Path(grok_home_dir) if grok_home_dir is not None else None
    peer = _peer_row(um, to, state, grok_home)
    if peer is None:
        return None
    vendor, target = peer
    found = _grok(um, target, grok_home, live) if vendor == "grok" else _agy(um, target, state, live)
    if found is None:
        return None
    reason, evidence = found
    if reason not in delivery.REASONS:
        return None
    return {"reason": reason, "evidence": evidence}


def _caller_path(payload: dict) -> str:
    env = payload.get("env")
    if isinstance(env, dict) and isinstance(env.get("PATH"), str):
        return env["PATH"]
    return os.environ.get("PATH", "")


@register_op("hooks.postusefailure_path_fault_advisory")
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    try:
        if payload.get("tool_name") == "WebSearch":
            record_websearch_failure(payload)
        parts = []
        if payload.get("tool_name") == "SendMessage":
            try:
                plugin_root = resolve_caller_context(payload).plugin_root
                result = diagnose_delivery(payload, bin_dir=Path(plugin_root) / "bin" if plugin_root else None)
                if result:
                    parts.append(f"[delivery_reason] {result['reason']}: {result['evidence']}")
            except Exception:
                pass
        error = payload.get("error")
        if isinstance(error, str) and _ERROR_RE.search(error):
            bad = bad_path_elements(_caller_path(payload))
            if bad:
                parts.append(ADVISORY.format(bad=", ".join(bad[:3])))
        if parts:
            return context_only("PostToolUseFailure", "\n".join(parts))
    except Exception:
        pass
    return no_advisory()
