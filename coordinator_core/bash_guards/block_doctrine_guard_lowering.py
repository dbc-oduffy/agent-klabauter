"""coordinator_core.bash_guards.block_doctrine_guard_lowering -- PreToolUse (Bash)
hard-deny guard: an agent never changes the doctrine-surface guard level.

The operator lowers or restores the level from their own terminal with
`doctrine-guard-break-glass`; that terminal never passes through this hook. Every
agent caller is refused, the main session included, and no sentinel or env override
exists. Denied shapes, per shell segment after peeling env, subshell and wrapper
prefixes and unwrapping `bash -c` payloads:

  1. An invocation of `doctrine-guard-break-glass` (bare, `.py`, `.cmd`, by path, or
     as the operand of an interpreter), with any arguments.
  2. `machine-local set|unset` naming a `guard-doctrine-surface-*` level key.
  3. A `python -c` payload naming the break-glass script, or naming a doctrine level
     key beside `set`/`unset`.

`machine-local get` of the same key stays allowed. This is a lexical classifier over
command text, like its sibling sentinel guards: it stops the reflexive attempt, not a
deliberately assembled string.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES
from coordinator_core.bash_guards.block_subagent_destructive_action import (
    _segments_from_tokens,
    _strip_heredoc_bodies,
    _strip_leading_subshell_and_env,
    _tokenize_full_command,
)

GUARD_NAME = "block-doctrine-guard-lowering"
CLASS = "hard-deny"
MATCHERS = COMMAND_TOOL_NAMES
PRIORITY = 41

_BREAK_GLASS = "doctrine-guard-break-glass"
_KEY_RE = re.compile(r"guard[-_]doctrine[-_]surface", re.IGNORECASE)
_MENTION_RE = re.compile(r"doctrine[-_]guard[-_]break[-_]glass|guard[-_]doctrine[-_]surface", re.IGNORECASE)
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_EXT_RE = re.compile(r"\.(py|cmd|exe|bat|sh|ps1)$", re.IGNORECASE)
_PY_RE = re.compile(r"^(python|python3|py)(\.\d+)*$")
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "cmd", "pwsh", "powershell"})
_WRAPPERS = frozenset({"command", "exec", "sudo", "nohup", "time", "nice", "builtin", "uv", "poetry", "run"})
_C_FLAGS = frozenset({"-c", "-lc", "-ic", "-command", "/c", "/k", "-cx"})
_WRITE_VERBS = frozenset({"set", "unset"})
_MAX_DEPTH = 4
_MAX_LOOKAHEAD = 4


def _stem(token: str) -> str:
    base = token.replace("\\", "/").rsplit("/", 1)[-1].strip("'\"")
    return _EXT_RE.sub("", base).lower()


def _deny_in_tokens(tokens: List[str], depth: int) -> bool:
    for seg, _pipe in _segments_from_tokens(tokens):
        if _deny_in_segment(_strip_leading_subshell_and_env(seg), depth):
            return True
    return False


def _deny_in_segment(seg: List[str], depth: int) -> bool:
    i = 0
    while i < len(seg) and (_ENV_ASSIGN_RE.match(seg[i]) or _stem(seg[i]) in _WRAPPERS):
        i += 1
    seg = seg[i:]
    if not seg:
        return False
    head = _stem(seg[0])
    program, rest = head, seg[1:]
    if _PY_RE.match(head) or head in _SHELLS:
        payload = _c_payload(seg[1:])
        if payload is not None:
            return _payload_denied(payload, head, depth)
        for k, tok in enumerate(seg[1:1 + _MAX_LOOKAHEAD], start=1):
            if tok.startswith("-") or tok.startswith("/"):
                continue
            program, rest = _stem(tok), seg[k + 1:]
            break
        else:
            return False
    if program.endswith(_BREAK_GLASS):
        return True
    if program.endswith("machine-local"):
        verb_seen = False
        for tok in rest:
            if tok in _WRITE_VERBS:
                verb_seen = True
            elif verb_seen and _KEY_RE.search(tok):
                return True
    return False


def _c_payload(args: List[str]) -> Optional[str]:
    for k, tok in enumerate(args):
        if not tok.startswith(("-", "/")):
            return None
        if tok.lower() in _C_FLAGS and k + 1 < len(args):
            return args[k + 1]
        if re.match(r"^-[a-zA-Z]*c[a-zA-Z]*$", tok) and k + 1 < len(args):
            return args[k + 1]
    return None


def _payload_denied(payload: str, head: str, depth: int) -> bool:
    if _PY_RE.match(head):
        low = payload.lower()
        if _BREAK_GLASS in low.replace("_", "-"):
            return True
        return bool(_KEY_RE.search(payload)) and bool(re.search(r"\b(un)?set\b", low))
    if depth >= _MAX_DEPTH:
        return bool(_MENTION_RE.search(payload))
    tokens = _tokenize_full_command(payload)
    if tokens is None:
        return bool(_MENTION_RE.search(payload))
    return _deny_in_tokens(tokens, depth + 1)


def _denied(cmd: str) -> bool:
    tokens = _tokenize_full_command(cmd)
    if tokens is None:
        return bool(_MENTION_RE.search(cmd))
    return _deny_in_tokens(tokens, 0)


def check(payload: Dict[str, Any]) -> Optional[Any]:
    """Return a deny record when the Bash command changes the doctrine guard level, else None."""
    if (payload.get("tool_name") or "") not in MATCHERS:
        return None
    tool_input = payload.get("tool_input") or {}
    cmd = (tool_input.get("command") if isinstance(tool_input, dict) else None) or ""
    if not cmd or not _MENTION_RE.search(cmd):
        return None
    if not _denied(_strip_heredoc_bodies(cmd.replace("\r", ""))):
        return None

    from coordinator_core.guard_messages.alternative_record import (
        AlternativeRecord,
        EscalationRoute,
    )

    reason = (
        "an agent cannot change the doctrine-surface guard level; the operator runs "
        "doctrine-guard-break-glass from their own terminal. Reading the level "
        "(`machine-local get coordinator.guard_level.guard-doctrine-surface-edits`) is allowed."
    )
    return AlternativeRecord(
        verdict_kind="deny",
        guard_name=GUARD_NAME,
        summary=reason,
        members=(
            EscalationRoute(
                report_what="that a doctrine-file edit is blocked or too frictious",
                authorize_what="the operator running doctrine-guard-break-glass",
            ),
        ),
        em_text=reason,
    )
