"""coordinator_core.bash_guards.guard_ue_automation_nullrhi -- PreToolUse(Bash, PowerShell)
hard-deny: an Unreal automation-test launch without `-nullrhi` and without `--render-reason <text>`.

A GPU editor for a test that never renders degrades the shared box. Applies to every session
(main loop and subagents; `guard-subagent-heavy-ue-launch` still denies subagents first).
Detection reuses `headless_contract.is_automation_launch` over the heavy guard's `_segments`
tokens and over `resolve_command_positions` rows (which peel wrappers and `bash -c`).

KNOWN GAP (fails open): a wrapper script that itself launches the editor (`python red_rig.py`)
is invisible to an argv check; the host headless leg (`verify.host_test_leg` with a `ue:` target)
is the structural fix for that case, not this guard. Fails open on a malformed payload or any
exception (DR-402): the allow is logged to stderr.
"""

from __future__ import annotations

import sys
from typing import Any, Callable, Dict, List, Optional

from coordinator_core.bash_guards._command_tokenizer import _strip_heredocs, resolve_command_positions
from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES
from coordinator_core.bash_guards.guard_subagent_heavy_ue_launch import _segments
from coordinator_core.ue_automation.headless_contract import (
    has_nullrhi,
    is_automation_launch,
    render_reason,
)

CLASS = "hard-deny"
MATCHERS = COMMAND_TOOL_NAMES
GENERATES: List[str] = []
GUARD_NAME = "guard-ue-automation-nullrhi"

_PREFILTER = "unrealeditor"

_REASON = (
    "BLOCKED: an Unreal automation-test launch needs `-nullrhi` unless it names a render reason "
    "with `--render-reason <text>`."
)


def _token_lists(cmd: str) -> List[List[str]]:
    lists = [list(seg) for seg in _segments(cmd)]
    lists.extend(list(row.tokens) for row in resolve_command_positions(cmd.replace("\r", "")))
    return lists


def _offending(cmd: str) -> bool:
    if _PREFILTER not in cmd.lower():
        return False
    cmd = _strip_heredocs(cmd)
    for tokens in _token_lists(cmd):
        if not tokens or not is_automation_launch(tokens):
            continue
        if has_nullrhi(tokens) or render_reason(tokens):
            continue
        return True
    return False


def check(
    payload: Dict[str, Any],
    resolve_wiki_citation: Optional[Callable[[str], str]] = None,
) -> Any:
    """`None` (allow) or the hard-deny record. `resolve_wiki_citation` is accepted for the chain's
    call signature and unused."""
    del resolve_wiki_citation
    try:
        if not isinstance(payload, dict) or payload.get("tool_name") not in MATCHERS:
            return None
        tool_input = payload.get("tool_input")
        cmd = tool_input.get("command") if isinstance(tool_input, dict) else None
        if not isinstance(cmd, str) or not cmd.strip():
            return None
        if not _offending(cmd):
            return None
    except Exception as exc:
        print(f"{GUARD_NAME}: failed open: {exc!r}", file=sys.stderr)
        return None
    from coordinator_core.bash_guards._rewrite_support import _deny_record, _em_stamped
    from coordinator_core.guard_messages.alternative_record import AdaptableOffer, EscalationRoute

    return _deny_record(
        GUARD_NAME,
        _REASON,
        (
            AdaptableOffer(template="-nullrhi", what_to_adapt="the same launch command with this flag added"),
            EscalationRoute(
                report_what="the automation run as a headless leg (`ue:<uproject>::<filter>` test target)",
                authorize_what="a named render reason passed as `--render-reason <text>`",
            ),
        ),
        em_text=_em_stamped(_REASON + " Add -nullrhi, or name why the test renders."),
    )
