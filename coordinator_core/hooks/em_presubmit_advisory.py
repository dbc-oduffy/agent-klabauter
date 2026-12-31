"""hooks.em_presubmit_advisory: count EM probes made before the turn reaches the engine.

Port of the coordinator plugin's `em-presubmit-advisory.py` and the parts of `_em_turn_state.py` it
calls. Telemetry only: always silent. Under `<session hub>/<session_id>/` it reads
`em-turn-state.json` and writes `em-presubmit-probes.jsonl` and `em-turn-submitted-<turn_id>`;
it also records the hub in `<temp>/coordinator-em-probe-hubs-<uid>/<session_id>` for the count CLI.
A call made while the engine is down is not counted.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path

from coordinator_core._hook_envelope import no_advisory, payload_of
from coordinator_core.hooks.support.git_common_dir import resolve_session_hub
from coordinator_core.ipc import register_op

#: Empty: every file written is untracked session state, which the generator census does not cover.
GENERATES: list = []

_STATE_NAME = "em-turn-state.json"
_PROBES_NAME = "em-presubmit-probes.jsonl"
_SUBMITTED_PREFIX = "em-turn-submitted-"
_ID_CHARSET_RE = re.compile(r"^[A-Za-z0-9_@-]+$")
_WORKFLOW_SUBMISSION_RE = re.compile(r"^(?:[^:]*:)?(?:engine-ask|bug-blitz)$")
_ENGINE_SUBMIT_RE = re.compile(
    r"(?:^|[;&|\n`(])\s*(?:\w+=\S*\s+)*(?:python3?\s+)?"
    r"[^\s;&|]*coordinator-invoke\S*\s+[\"']?(?:engine_ask\.submit|workflow\.fire)\b"
)


def _read_state(sdir: Path) -> "dict | None":
    try:
        data = json.loads((sdir / _STATE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _mark_submitted(sdir: Path) -> None:
    state = _read_state(sdir)
    if state is None or not state.get("turn_id"):
        return
    os.close(os.open(sdir / f"{_SUBMITTED_PREFIX}{state['turn_id']}", os.O_CREAT | os.O_WRONLY, 0o644))
    state["submitted"] = True
    tmp = sdir / f"{_STATE_NAME}.{os.urandom(16).hex()}.tmp"
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, sdir / _STATE_NAME)


def _record_probe(sdir: Path, tool: str) -> bool:
    state = _read_state(sdir)
    if not state or not state.get("task") or state.get("submitted"):
        return False
    if (sdir / f"{_SUBMITTED_PREFIX}{state.get('turn_id')}").exists():
        return False
    line = json.dumps({"ts": time.time(), "turn_id": state.get("turn_id"), "tool": tool})
    with (sdir / _PROBES_NAME).open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    return True


def _hub_index_dir(env: dict) -> Path:
    override = env.get("COORDINATOR_EM_PROBE_HUBS_DIR")
    if override:
        return Path(override)
    uid = os.getuid() if hasattr(os, "getuid") else 0
    base = next(
        (env[k] for k in ("TMPDIR", "TEMP", "TMP") if env.get(k) and os.path.isdir(env[k])),
        None,
    )
    return Path(base or tempfile.gettempdir()) / f"coordinator-em-probe-hubs-{uid}"


def _remember_hub(env: dict, hub: Path, session_id: str) -> None:
    if Path(session_id).name != session_id or session_id in ("", ".", ".."):
        return
    index = _hub_index_dir(env)
    index.mkdir(mode=0o700, parents=True, exist_ok=True)
    if hasattr(os, "getuid") and index.stat().st_uid != os.getuid():
        return
    entry = index / session_id
    if entry.is_file() and entry.read_text(encoding="utf-8") == str(hub):
        return
    entry.write_text(str(hub), encoding="utf-8")


def _find_git_root(cwd: str) -> "Path | None":
    base = Path(cwd).resolve()
    for candidate in (base, *base.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _count(payload: dict) -> None:
    env = payload.get("env")
    env = env if isinstance(env, dict) else {}
    role = env.get("COORDINATOR_AGENT_ROLE")
    if role and role != "em":
        return
    if str(env.get("COORDINATOR_AGENT_WORKER") or "").lower() in ("1", "true", "yes"):
        return
    if payload.get("agent_id"):
        return

    session_id = payload.get("session_id")
    tool = payload.get("tool_name")
    if not isinstance(session_id, str) or not _ID_CHARSET_RE.match(session_id):
        return
    if not isinstance(tool, str) or not tool:
        return
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return
    root = _find_git_root(cwd)
    hub_path = resolve_session_hub(str(root)) if root else ""
    if not hub_path:
        return
    hub = Path(hub_path)
    if (hub / ".agents" / session_id / "em-session-id.txt").is_file():
        return

    sdir = hub / session_id
    tool_input = payload.get("tool_input")
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    if tool == "Workflow":
        name = tool_input.get("name")
        if isinstance(name, str) and _WORKFLOW_SUBMISSION_RE.match(name):
            _mark_submitted(sdir)
        return
    if tool in ("Bash", "PowerShell"):
        command = tool_input.get("command")
        if isinstance(command, str) and _ENGINE_SUBMIT_RE.search(command):
            _mark_submitted(sdir)
            return

    if _record_probe(sdir, tool):
        _remember_hub(env, hub, session_id)


@register_op("hooks.em_presubmit_advisory")
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    try:
        _count(payload)
    except Exception:
        pass
    return no_advisory()
