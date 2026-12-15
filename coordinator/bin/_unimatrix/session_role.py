"""One session-role classifier for every Unimatrix family: an EM (top-level session launched by the human with a TUI) or an agent.

Subagents never register (DR-605 item 3), so an enrollment path asks `classify` and enrolls only an `em`.
Stdlib-only, spawns nothing, inert on import. Positive EM evidence is required: a family whose host gave no
evidence is an `agent`, never an assumed EM.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Literal

Role = Literal["em", "agent"]

FAMILIES = ("claude", "codex", "agy", "grok", "vibe", "muse")
SUBAGENT_KINDS = ("subagent", "subagent_fork", "subagent_resume")
WORKER_MARKS = ("parent_session_id", "agent_id", "agent_worker", "agent_role", "parent_cascade_id", "spawned_child")
AGY_CONVERSATIONS_ENV = "UNIMATRIX_AGY_CONVERSATIONS_DIR"
_TRUTHY = ("1", "true", "yes")


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _worker_marks(payload, env) -> dict:
    """Evidence every family shares: a parent session, a worker flag, a non-EM role, or a subagent id."""
    marks = {}
    parent = _text(payload.get("parent_session_id")) or _text(env.get("COORDINATOR_PARENT_SESSION_ID"))
    if parent:
        marks["parent_session_id"] = parent
    agent_id = _text(payload.get("agent_id")) or _text(payload.get("agentId"))
    if agent_id:
        marks["agent_id"] = agent_id
    if _text(env.get("COORDINATOR_AGENT_WORKER")).lower() in _TRUTHY:
        marks["agent_worker"] = True
    role = _text(env.get("COORDINATOR_AGENT_ROLE"))
    if role and role != "em":
        marks["agent_role"] = role
    return marks


def _agy_store_evidence(conversation, env) -> dict:
    """{"gen_metadata_readable", "parent_cascade_id"} from agy's per-conversation sqlite store; a missing, locked or empty store is unreadable."""
    base = _text(env.get(AGY_CONVERSATIONS_ENV))
    root = Path(base) if base else Path.home() / ".gemini" / "antigravity-cli" / "conversations"
    unreadable = {"gen_metadata_readable": False}
    if not conversation or "/" in conversation or "\\" in conversation or ".." in conversation:
        return unreadable
    db = root / f"{conversation}.db"
    if not db.is_file():
        return unreadable
    try:
        con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0.25)
        try:
            row = con.execute("SELECT data FROM gen_metadata ORDER BY idx LIMIT 1").fetchone()
        finally:
            con.close()
    except (sqlite3.Error, ValueError):
        return unreadable
    if not row or not isinstance(row[0], (bytes, str)):
        return unreadable
    data = row[0] if isinstance(row[0], bytes) else row[0].encode("utf-8", "replace")
    return {"gen_metadata_readable": True, "parent_cascade_id": b"parent_cascade_id" in data}


def _codex_source(payload) -> str:
    """The thread's launch source as a string; a spawned child's dict source (`{"subagent": ...}`) reads "subagent"."""
    source = payload.get("thread_source", payload.get("source"))
    if isinstance(source, dict):
        return "subagent" if any("subagent" in str(k).lower() or "spawn" in str(k).lower() for k in source) else ""
    text = _text(source).lower()
    if text in _LIFECYCLE_SOURCES:
        return _codex_meta_source(payload) or text
    return text


_LIFECYCLE_SOURCES = ("", "startup", "resume", "clear")


def _codex_meta_source(payload) -> str:
    """The launch source recorded in the first `session_meta` row of the payload's transcript, else "".

    A SessionStart hook's own `source` names the lifecycle event (startup, resume), not how the thread was launched."""
    path = _text(payload.get("transcript_path"))
    if not path:
        return ""
    try:
        import json
        with open(path, "rb") as stream:
            row = json.loads(stream.readline(1024 * 1024))
    except (OSError, ValueError):
        return ""
    meta = row.get("payload") if isinstance(row, dict) else None
    if not isinstance(meta, dict):
        return ""
    if isinstance(meta.get("source"), dict):
        return _codex_source({"source": meta["source"]})
    return _text(meta.get("thread_source") or meta.get("source")).lower()


def evidence_for(family: str, payload, env=None) -> dict:
    """Lift the host signals `family`'s adapter reads from a hook `payload` and `env` into a `classify` evidence dict.

    An unknown family or a non-dict payload yields only what the environment shows, which classifies `agent`.
    """
    env = os.environ if env is None else env
    payload = payload if isinstance(payload, dict) else {}
    marks = _worker_marks(payload, env)
    if family == "claude":
        sid = _text(payload.get("session_id")) or _text(env.get("CLAUDE_SESSION_ID")) or _text(env.get("CLAUDE_CODE_SESSION_ID"))
        if sid:
            marks["session_id"] = sid
    elif family == "codex":
        tid = _text(payload.get("session_id")) or _text(payload.get("thread_id")) or _text(env.get("CODEX_THREAD_ID"))
        if tid:
            marks["thread_id"] = tid
        source = _codex_source(payload)
        if source:
            marks["thread_source"] = source
    elif family == "agy":
        conv = _text(payload.get("conversationId")) or _text(env.get("ANTIGRAVITY_CONVERSATION_ID"))
        if conv:
            marks["conversation_id"] = conv
            marks.update(_agy_store_evidence(conv, env))
    elif family == "grok":
        sid = _text(payload.get("session_id"))
        if sid:
            marks["session_id"] = sid
        kind = _text(payload.get("session_kind"))
        if kind:
            marks["session_kind"] = kind
        if payload.get("summary_readable") is True:
            marks["summary_readable"] = True
    elif family in ("vibe", "muse"):
        sid = _text(payload.get("session_id"))
        if sid:
            marks["session_id"] = sid
    return marks


def _is_child(evidence: dict) -> bool:
    return bool(evidence.get("parent_session_id") or evidence.get("agent_id") or evidence.get("agent_worker")
                or evidence.get("agent_role") or evidence.get("parent_cascade_id")
                or evidence.get("spawned_child"))


def _positive_em(family: str, evidence: dict) -> bool:
    if family in ("claude", "vibe", "muse"):
        return bool(evidence.get("session_id"))
    if family == "codex":
        return bool(evidence.get("thread_id")) and evidence.get("thread_source") in ("cli", "user")
    if family == "agy":
        return bool(evidence.get("conversation_id")) and evidence.get("gen_metadata_readable") is True
    if family == "grok":
        # external-constraint: grok records session_kind only for headless and subagent sessions; an interactive root's
        # summary.json carries none, so a readable summary with no subagent kind is the root's positive evidence.
        kind = evidence.get("session_kind")
        kind = kind if isinstance(kind, str) else ""
        return (bool(evidence.get("session_id")) and kind not in SUBAGENT_KINDS
                and (bool(kind) or evidence.get("summary_readable") is True))
    return False


def classify(family: str, evidence: dict) -> Role:
    """"em" only on positive top-level evidence for `family` and no child mark; every other case, an empty or unknown-family dict included, is "agent"."""
    if not isinstance(evidence, dict) or family not in FAMILIES:
        return "agent"
    if _is_child(evidence) or evidence.get("session_kind") in SUBAGENT_KINDS:
        return "agent"
    return "em" if _positive_em(family, evidence) else "agent"


def peer_role(family: str, payload, env=None, **extra) -> Role:
    """The role to stamp on a peers row: `classify` over `payload`'s evidence plus host `extra` evidence."""
    return classify(family, {**evidence_for(family, payload, env), **extra})


def may_enroll(family: str, payload, env=None, **extra) -> bool:
    """True only when `payload` (plus host `extra` evidence) classifies as an EM; every enrollment path asks this before it writes a record."""
    return classify(family, {**evidence_for(family, payload, env), **extra}) == "em"
