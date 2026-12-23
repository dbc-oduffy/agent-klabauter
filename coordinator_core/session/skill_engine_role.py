"""The one reader of a skill's `engine-role: none` declaration (`skills/<name>/SKILL.md` frontmatter).

Every answer is False on doubt and no function raises. Nothing here spawns a process.

Negative-spec:
  - No list of engine-free skill names: the frontmatter is the only source.
  - No full-transcript read: at most `em_turn_count.READ_CAP` bytes, from a stored offset.
  - Imports nothing from `session.fleet_mode`, `session.mode_resolution` or `hooks.nudge_em_code_dispatch`:
    `hooks._em_write_budget` imports this module.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Optional

from coordinator_core.session import em_turn_count as etc
from coordinator_core.subagent_sandbox.plugin_root import resolve_plugin_root

# Invocation and declaration grammar, mirrored from DoE's `em-engine-nag.py`.
_SKILL_TOKEN_RE = re.compile(
    r"(?<![\w./\\~])(?:/coordinator:|coordinator:|/|\$)"
    r"([a-z0-9][a-z0-9-]*)(?![\w/\\-]|\.\w)"
)
_ENGINE_ROLE_NONE_RE = re.compile(r"""^engine-role:\s*(["']?)none\1\s*(?:#.*)?$""")
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*\Z")
_SID_RE = re.compile(r"[A-Za-z0-9_@-]+\Z")

_TURN_STATE_NAME = "em-turn-state.json"
_SCAN_STATE_NAME = "em-skill-role.json"
_USER_MARK = b'"role":"user"'
_HOST_PROMPT_MARKS = (b'"prompt_index"', b'"USER_EXPLICIT"')
#: A peer's or the bridge's message arrives as a user prompt that opens with its sender in brackets.
#: A bracket alone proves nothing: Grok writes a pasted picture as `[Image #1]`.
_RELAYED_RE = re.compile(
    r"(?:\[[^\]\n]*\]\s*)?\[(?:from [^\]\n]*\]|[^\]\n]* via (?:bridge|Unimatrix transport)\]"
    r"|\d+ (?:Unimatrix )?messages? arrived)"
    r"|\[[\w.-]+-(?:[0-9a-f]{2}|(?=[a-f]*\d)[0-9a-f]{3,}|on-[\w.-]+)\]\s"
    r"|\[[^\]\n]+\].*not the PM\. Never answer them",
    re.DOTALL,
)

#: SKILL.md path -> ((mtime_ns, size), declares none); the stat key honours an edit without a restart.
_MEMO: dict = {}


def _declares_none(path: str) -> bool:
    try:
        st = os.stat(path)
        stamp = (st.st_mtime_ns, st.st_size)
        held = _MEMO.get(path)
        if held is not None and held[0] == stamp:
            return held[1]
        with open(path, encoding="utf-8-sig") as fh:
            lines = fh.read().splitlines()
    except (OSError, UnicodeError):
        return False
    found = False
    if lines and lines[0].strip() == "---":
        for line in lines[1:]:
            if line.strip() == "---":
                break
            if _ENGINE_ROLE_NONE_RE.match(line):
                found = True
                break
    _MEMO[path] = (stamp, found)
    return found


def is_engine_free_skill(name: object) -> bool:
    """True when the shipped skill `name` (bare, `/`- or `coordinator:`-prefixed) declares `engine-role: none`."""
    try:
        if not isinstance(name, str):
            return False
        bare = name.removeprefix("/").removeprefix("coordinator:")
        if not _NAME_RE.match(bare):
            return False
        root = resolve_plugin_root()
        return bool(root) and _declares_none(os.path.join(root, "skills", bare, "SKILL.md"))
    except Exception:
        return False


def prompt_invokes_engine_free_skill(prompt: object) -> bool:
    """True when `prompt` invokes, anywhere in its text, a skill declaring `engine-role: none`."""
    if not isinstance(prompt, str):
        return False
    return any(is_engine_free_skill(name) for name in set(_SKILL_TOKEN_RE.findall(prompt)))


def is_harness_block(text: str) -> bool:
    """True for a harness `<...>` record, which is not a PM turn; a slash command's record is one."""
    return text.lstrip().startswith("<") and "<command-name>" not in text


def engine_free_in_force(repo_root, sid: object, transcript_path: object = None) -> bool:
    """True when an engine-free skill is in force for this session's current PM turn.

    Either the turn-state flag written at the PM prompt says so, or the transcript shows one named
    in the latest PM record or loaded by the Skill tool since it. A Grok or Agy session has no hook
    that writes the flag; its own conversation file, found by session id, is read instead.
    """
    try:
        if not repo_root or not isinstance(sid, str) or not _SID_RE.match(sid):
            return False
        # Without a `.git` entry the hub resolver falls back to spawning git.
        start = Path(repo_root)
        if not any((p / ".git").exists() for p in (start, *start.parents)):
            return False
        turns_path = etc.state_path(repo_root, sid)
        flag = _read_json(turns_path.with_name(_TURN_STATE_NAME))
        if flag is not None and flag.get("engine_free") is True:
            return True
        if not isinstance(transcript_path, str) or Path(transcript_path).stem != sid:
            transcript_path = _host_transcript(sid) or transcript_path
        if not isinstance(transcript_path, str) or not transcript_path:
            return False
        turn_id = flag.get("turn_id") if flag is not None else None
        return _scan(turns_path.with_name(_SCAN_STATE_NAME), transcript_path, turn_id)
    except Exception:
        return False


def _host_transcript(sid: str) -> Optional[str]:
    """The Grok or Agy conversation file of session `sid`, or None."""
    env = os.environ
    brain = env.get("AGY_BRAIN_DIR") or os.path.join(
        env.get("ANTIGRAVITY_APP_DATA_DIR") or Path.home() / ".gemini" / "antigravity-cli", "brain"
    )
    agy = os.path.join(brain, sid, ".system_generated", "logs", "transcript_full.jsonl")
    if os.path.isfile(agy):
        return agy
    try:
        with os.scandir(os.path.join(env.get("GROK_HOME") or Path.home() / ".grok", "sessions")) as it:
            for folder in it:
                grok = os.path.join(folder.path, sid, "chat_history.jsonl")
                if os.path.isfile(grok):
                    return grok
    except OSError:
        pass
    return None


def _host_prompt(rec: dict) -> Optional[str]:
    """The words of a Grok or Agy prompt record without what the host adds; None for any other record."""
    if rec.get("type") == "user" and "prompt_index" in rec and "synthetic_reason" not in rec:
        text, tag = _text_of(rec.get("content")), "user_query"
    elif rec.get("source") == "USER_EXPLICIT" and rec.get("type") == "USER_INPUT":
        text, tag = _text_of(rec.get("content")), "USER_REQUEST"
    else:
        return None
    found = re.search(rf"<{tag}>\s*(.*?)\s*(?:</{tag}>|\Z)", text, re.DOTALL)
    return found.group(1) if found else ""


def _read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _scan(state_path: Path, transcript_path: str, turn_id: object = None) -> bool:
    """Fold the transcript bytes appended since the stored offset into the current turn's flag."""
    held = _read_json(state_path) or {}
    offset = held.get("offset")
    if held.get("transcript") != transcript_path or type(offset) is not int or offset < 0:
        offset, flag = 0, False
    else:
        flag = held.get("in_force") is True
    with open(transcript_path, "rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        if offset > size:
            offset, flag = 0, False
        start = offset
        if size - start > etc.READ_CAP:
            # The skipped bytes may hold a newer PM turn; only an unchanged DoE turn id rules that out.
            start = size - etc.READ_CAP
            flag = flag and turn_id is not None and held.get("turn_id") == turn_id
        fh.seek(start)
        data = fh.read(size - start)
    end = data.rfind(b"\n")
    if end >= 0:
        for line in data[:end].split(b"\n"):
            flag = _fold(line, flag)
        new_offset = start + end + 1
    else:
        new_offset = start
    record = {"transcript": transcript_path, "offset": new_offset, "in_force": flag, "turn_id": turn_id}
    if record != held:
        etc.save_state(state_path, record)
    return flag


def _fold(line: bytes, flag: bool) -> bool:
    """One transcript line: a PM record restarts the turn, a Skill load of an engine-free skill sets it."""
    host = any(mark in line for mark in _HOST_PROMPT_MARKS)
    if not host and _USER_MARK not in line and not (b'"tool_use"' in line and b'"Skill"' in line):
        return flag
    try:
        rec = json.loads(line)
    except ValueError:
        return flag
    if not isinstance(rec, dict) or rec.get("isSidechain") is True:
        return flag
    words = _host_prompt(rec) if host else None
    if words is not None:
        if not words or is_harness_block(words) or _RELAYED_RE.match(words):
            return flag
        return prompt_invokes_engine_free_skill(words)
    msg = rec.get("message")
    if not isinstance(msg, dict):
        return flag
    content = msg.get("content")
    if msg.get("role") == "user":
        if rec.get("isMeta") is True or rec.get("isCompactSummary") is True:
            return flag
        text = _text_of(content).strip()
        if not text or text.startswith("[Request interrupted") or is_harness_block(text):
            return flag
        return prompt_invokes_engine_free_skill(text)
    if msg.get("role") == "assistant" and isinstance(content, list):
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("name") == "Skill"
                and isinstance(block.get("input"), dict)
                and is_engine_free_skill(block["input"].get("skill"))
            ):
                return True
    return flag


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
    )
