"""hooks.em_engine_nag: UserPromptSubmit advisory telling an interactive EM to use the engine.

Port of the coordinator plugin's `em-engine-nag.py`. Writes, under `<session hub>/<session_id>/`,
`em-turn-state.json` (every accepted prompt) and `em-engine-nag-barked.txt` (once per session).
The marker path matches the script's so the two copies suppress each other while both are live.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from coordinator_core._hook_envelope import no_advisory, payload_of
from coordinator_core.hooks.support.git_common_dir import resolve_session_hub
from coordinator_core.hooks.support.session_hub import ensure_session_dir
from coordinator_core.ipc import register_op
from coordinator_core.session.skill_engine_role import prompt_invokes_engine_free_skill

#: Empty: every file written is untracked session state, which the generator census does not cover.
GENERATES: list = []

_ID_CHARSET_RE = re.compile(r"^[A-Za-z0-9_@-]+$")
_BARK_MARKER_NAME = "em-engine-nag-barked.txt"
_STATE_NAME = "em-turn-state.json"
_SUBMITTED_PREFIX = "em-turn-submitted-"

_NOVEL_VERBS = (
    "add", "build", "implement", "create", "write", "make", "refactor",
    "migrate", "integrate", "extend", "introduce", "wire", "design",
)
_SCOPE_CUES = (
    "not sure", "unsure", "uncertain", "how big", "multiple files",
    "several files", "many files", "across", "subsystem", "pipeline",
    "end-to-end", "nightly", "cadence", "whole", "entire", "everywhere",
    "lots of", "and hook", "plus", "then also",
)
_LONG_PROMPT_CHARS = 240

REMINDER_TEXT = (
    "EM nag: this prompt reads like novel work of uncertain size (above the "
    "XS stop-rule). Dispatch is the default: submit it through the engine "
    "(Workflow engine-ask; engine_ask.submit via coordinator-invoke / workflow.fire) rather than "
    "hand-doing it -- see the sizing skill's dispatch-is-the-default rule."
)


def _is_em(payload: dict) -> bool:
    env = payload.get("env")
    env = env if isinstance(env, dict) else {}
    role = env.get("COORDINATOR_AGENT_ROLE")
    if role and role != "em":
        return False
    return str(env.get("COORDINATOR_AGENT_WORKER") or "").lower() not in ("1", "true", "yes")


def _git_root(cwd: str) -> str:
    start = Path(cwd).resolve()
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return str(candidate)
    return ""


def _is_novel_work(prompt: str) -> bool:
    lowered = prompt.lower()
    words = set(re.findall(r"[a-z']+", lowered))
    if not any(verb in words for verb in _NOVEL_VERBS):
        return False
    if any(cue in lowered for cue in _SCOPE_CUES):
        return True
    return len(prompt) >= _LONG_PROMPT_CHARS


def _open_turn(sdir: Path, engine_free: bool) -> None:
    """Start a new task turn and reap earlier turns' submitted markers."""
    turn_id = os.urandom(16).hex()
    sdir.mkdir(parents=True, exist_ok=True)
    tmp = sdir / f"{_STATE_NAME}.{os.urandom(16).hex()}.tmp"
    tmp.write_text(
        json.dumps({"turn_id": turn_id, "task": True, "submitted": False, "engine_free": engine_free}),
        encoding="utf-8",
    )
    os.replace(tmp, sdir / _STATE_NAME)
    for marker in sdir.glob(f"{_SUBMITTED_PREFIX}*"):
        if not marker.name.endswith(turn_id):
            marker.unlink(missing_ok=True)


def _evaluate(payload: dict) -> dict:
    if not _is_em(payload):
        return no_advisory()
    agent_id = payload.get("agent_id")
    if isinstance(agent_id, str):
        if agent_id.strip():
            return no_advisory()
    elif agent_id:
        return no_advisory()

    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return no_advisory()
    if prompt.lstrip().startswith(("WORKER ROLE", "<")):
        return no_advisory()

    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not _ID_CHARSET_RE.match(session_id):
        return no_advisory()
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return no_advisory()
    root = _git_root(cwd)
    hub_path = resolve_session_hub(root) if root else ""
    if not hub_path:
        return no_advisory()
    hub = Path(hub_path)
    if (hub / ".agents" / session_id / "em-session-id.txt").is_file():
        return no_advisory()

    sdir = hub / session_id
    engine_free = prompt_invokes_engine_free_skill(prompt)
    try:
        _open_turn(sdir, engine_free)
    except OSError:
        pass
    if engine_free or (sdir / _BARK_MARKER_NAME).is_file() or not _is_novel_work(prompt):
        return no_advisory()

    try:
        if ensure_session_dir(sdir, session_id):
            (sdir / _BARK_MARKER_NAME).write_text("1\n", encoding="utf-8")
    except OSError:
        pass
    # Built by hand: context_only() would add a stamp the script's text does not carry.
    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": REMINDER_TEXT,
        }
    }


@register_op("hooks.em_engine_nag")
def _handler(params: dict, repo_root=None) -> dict:
    try:
        return _evaluate(payload_of(params))
    except Exception:
        return no_advisory()
