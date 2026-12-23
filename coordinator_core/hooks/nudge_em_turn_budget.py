"""
coordinator_core.hooks.nudge_em_turn_budget — advisory op: EM turns before the first engine-ask
fire. Nothing fires after a landing: the completion notification carries the receipt.

Purpose: ``advisory_text(params)`` is the leg every dispatcher calls: "" means no signal; a
non-empty string is the advisory AND has already been recorded as delivered, so a caller that does
not emit it must not call it. The pre-fire advisory fires once per session. Main thread only;
never denies; any failure is silent. Once-only is
best-effort: state is an unlocked read-modify-write, so concurrent hooks may both deliver.
"""

from __future__ import annotations

import json
import os
import re

from coordinator_core._hook_envelope import context_only, no_advisory, payload_of
from coordinator_core.hooks._payload import field
from coordinator_core.ipc import register_op
from coordinator_core.warp_fire import NAG_REPEAT_PREFIX, fire_step, is_submit_name, nag_text

GENERATES: list = []

_KILL_SWITCH = "COORDINATOR_HOOK_NUDGE_EM_TURN_BUDGET_DISABLED"


def pre_fire_text(turns: int, bar: int, session_id: str = "", host: str | None = None) -> str:
    """Full text on the session's first nag, "" once another caller has spent it. No session id: full."""
    nag = nag_text(session_id, host=host) if session_id else fire_step(host=host)
    if not nag:
        return ""
    return f"[em-turn-budget] {turns} turns before the first engine-ask, bar {bar}. " + nag


def _is_submit_payload(payload: dict) -> bool:
    """True when this event is the engine-ask submit call itself (the transcript has not caught up)."""
    if payload.get("tool_name") != "Workflow":
        return False
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except ValueError:
            return False
    return isinstance(tool_input, dict) and is_submit_name(tool_input.get("name"))


_REASON_LINE = re.compile(
    r"^\W*named reason(?:\s*\([^)]*\))?\s*[:–—-]\s*(\S.*)$", re.IGNORECASE | re.MULTILINE
)
_REASON_MIN_WORDS = 4


def _reason_named(text: str) -> bool:
    """True when `text` carries a `Named reason: <work-specific words>` line; a bare or nag-restating one is not a reason."""
    for m in _REASON_LINE.finditer(text):
        reason = m.group(1).strip()
        if len(reason.split()) >= _REASON_MIN_WORDS and NAG_REPEAT_PREFIX not in reason and "engine-ask nag" not in reason.lower():
            return True
    return False


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
    )


def _genuine_user_turn(rec: dict) -> bool:
    """A user-role record that is typed prose: not a tool_result, meta, sidechain, or harness-injected `<...>` block."""
    if rec.get("isSidechain") is True or rec.get("isMeta") is True:
        return False
    msg = rec.get("message")
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    text = _text_of(msg.get("content")).strip()
    return bool(text) and not text.startswith("<")


def _window_flag(transcript, start: int, end: int, flag: bool, cap: int) -> bool:
    """The "a reason was named" flag after the transcript bytes [start, end): set by an EM prose
    reason, cleared by a genuine user-role turn. Reads only the delta `advance` just consumed."""
    if end <= start or end - start > cap:
        return flag
    try:
        with open(transcript, "rb") as fh:
            fh.seek(start)
            data = fh.read(end - start)
    except OSError:
        return flag
    for line in data.split(b"\n"):
        user = b'"role":"user"' in line
        assistant = b'"role":"assistant"' in line and b"named reason" in line.lower()
        if not (user or assistant):
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        if user and _genuine_user_turn(rec):
            flag = False
        elif assistant and rec.get("isSidechain") is not True:
            msg = rec.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant" and _reason_named(_text_of(msg.get("content"))):
                flag = True
    return flag


_SKILL_FLOW_OPS = ("new-project-scaffold", "new_project_scaffold", "repo.setup", "repo_setup")
_SKILL_FLOW_NEEDLES = (b'"Skill"',) + tuple(s.encode() for s in _SKILL_FLOW_OPS)


def _skill_flow_block(block) -> bool:
    """A tool_use block that loads a skill declaring `engine-role: none` or runs a scaffold op."""
    if not isinstance(block, dict) or block.get("type") != "tool_use":
        return False
    inp = block.get("input")
    if not isinstance(inp, dict):
        return False
    if block.get("name") == "Skill":
        from coordinator_core.session.skill_engine_role import is_engine_free_skill

        return is_engine_free_skill(inp.get("skill"))
    cmd = inp.get("command")
    return isinstance(cmd, str) and any(op in cmd for op in _SKILL_FLOW_OPS)


def _window_skill_flow(transcript, start: int, end: int, flag: bool, cap: int) -> bool:
    """The "session is inside an engine-free skill flow" flag after bytes [start, end): set when an
    assistant record in the delta loads such a skill or runs a scaffold op. Sticky for the session,
    since the flow's inline steps span many turns."""
    if flag or end <= start or end - start > cap:
        return flag
    try:
        with open(transcript, "rb") as fh:
            fh.seek(start)
            data = fh.read(end - start)
    except OSError:
        return flag
    for line in data.split(b"\n"):
        if b'"tool_use"' not in line or not any(n in line for n in _SKILL_FLOW_NEEDLES):
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        msg = rec.get("message") if isinstance(rec, dict) else None
        if not isinstance(msg, dict) or msg.get("role") != "assistant" or rec.get("isSidechain") is True:
            continue
        content = msg.get("content")
        if isinstance(content, list) and any(_skill_flow_block(b) for b in content):
            return True
    return flag


def _in_general_work_root(payload: dict) -> bool:
    """cwd at or under `coordinator.general_work_root`; any failure or unset root is False (nag stands)."""
    try:
        from coordinator_core.session import general_work_scope

        return bool(general_work_scope.in_general_work_session(field(payload, "cwd")))
    except Exception:
        return False


def _engine_free_turn(root: str, sid: str, transcript: str) -> bool:
    """True when an engine-free skill is in force for the current PM turn."""
    from coordinator_core.session.skill_engine_role import engine_free_in_force

    return engine_free_in_force(root, sid, transcript)


def _is_live_gem(sid: str, root: str) -> bool:
    """True for the live Group EM session: it makes no asks, so it is never nudged to fire one.
    Trap: any failure reads as not-the-G-EM, so the nudge stands."""
    from coordinator_core.bash_guards import _gem_cross_repo_commit

    return bool(_gem_cross_repo_commit.session_holds_live_gem_standing(sid, root))


def _advisory(params: dict) -> str:
    from coordinator_core.hooks._repo_root_walk import repo_root as _repo_root
    from coordinator_core.session import em_turn_count as etc
    from coordinator_core.session import engine_route_state as ers

    payload = payload_of(params)
    if field(payload, "agent_id"):
        return ""
    env = payload.get("env")
    env = env if isinstance(env, dict) else {}
    if (env.get(_KILL_SWITCH) or os.environ.get(_KILL_SWITCH)) == "1":
        return ""
    sid = field(payload, "session_id")
    transcript = field(payload, "transcript_path")
    if not sid or not transcript:
        return ""
    root = _repo_root(payload)
    if root is None:
        return ""
    from coordinator_core.hooks.support.turn_intent import headless_session

    if headless_session(payload) or _is_live_gem(sid, root):
        return ""
    path = etc.state_path(root, sid)
    before = etc.load_state(path, transcript)
    state = etc.advance(transcript, before)
    state["reason_named"] = _window_flag(
        transcript, int(before.get("offset") or 0), int(state.get("offset") or 0),
        bool(before.get("reason_named")), etc.READ_CAP,
    )
    state["skill_flow"] = _window_skill_flow(
        transcript, int(before.get("offset") or 0), int(state.get("offset") or 0),
        bool(before.get("skill_flow")), etc.READ_CAP,
    )
    turns = state["turns"]
    if _is_submit_payload(payload):
        if state.get("fire_turn") is None:
            state["fire_turn"] = max(turns, 1)
        etc.save_state(path, state)
        return ""
    text = ""
    fired = state.get("fire_turn") is not None
    if fired or (turns > etc.PRE_FIRE_TURNS_MAX and not state.get("pre_fire_signalled")):
        phase = ers.session_route_phase(root, sid, state.get("last_engine_run_id"))
        if phase == ers.PHASE_UNFIRED and not fired:
            if (
                turns > etc.PRE_FIRE_TURNS_MAX
                and not state.get("pre_fire_signalled")
                and not state["reason_named"]
                and not state["skill_flow"]
                and not _in_general_work_root(payload)
                and not _engine_free_turn(root, sid, transcript)
            ):
                state["pre_fire_signalled"] = True
                from coordinator_core.hooks._em_write_budget import arm_advised

                arm_advised(root, sid)
                text = pre_fire_text(turns, etc.PRE_FIRE_TURNS_MAX, sid, field(payload, "host") or None)
        elif phase == ers.PHASE_IN_FLIGHT and phase.run_id:
            state["last_engine_run_id"] = phase.run_id
    etc.save_state(path, state)
    return text


def advisory_text(params: dict) -> str:
    try:
        return _advisory(params)
    except Exception:
        return ""


@register_op("hooks.nudge_em_turn_budget")
async def _handler(params: dict, repo_root=None) -> dict:
    import asyncio  # in-function: the cold Bash chain imports this module for `advisory_text` and has no loop

    payload = payload_of(params)
    text = await asyncio.to_thread(advisory_text, params)
    if not text:
        return no_advisory()
    event = field(payload, "hook_event_name") or "PostToolUse"
    return context_only(event, text)
