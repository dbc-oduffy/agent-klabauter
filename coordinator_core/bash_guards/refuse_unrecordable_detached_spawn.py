"""coordinator_core.bash_guards.refuse_unrecordable_detached_spawn -- PreToolUse(Bash,
PowerShell) deny: no detached launch whose command the spawn ledger cannot name.

A detached job (`nohup`, `setsid`, `disown`, trailing `&`, `Start-Process`, and in PowerShell `start`
or a job cmdlet) outlives its shell and is
reparented out of the session's process tree; the ledger recorder attributes it by corroborating
the launch text against the new process's argv. A detached stage headed by `eval`, a `$VAR` or
`$(...)` expansion, or a non-literal `-c` body gives it nothing to corroborate, so the job could
never be stopped by its owner. `_spawn_ledger.detach_shape` decides; only "opaque" denies. A
Codex-hosted command on Windows that names no Bash-family shell is read under both grammars.

In-process, no spawn: `_prefilter` returns at once on text naming no detach word. Any internal
error allows.
"""

from __future__ import annotations

import re
from typing import Any, Dict

from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES, POWERSHELL_TOOL_NAMES

CLASS = "hard-deny"
MATCHERS = COMMAND_TOOL_NAMES
PRIORITY = 44

GUARD_NAME = "refuse-unrecordable-detached-spawn"
ANCHOR = "REFUSE-UNRECORDABLE-DETACHED-SPAWN"

#: Lowercase substrings a command must contain for this guard to possibly fire;
#: the crash-path trigger table reads them.
COMMAND_WORDS = ("&", "nohup", "setsid", "disown", "start-process", "saps", "start", "sajb", "-asjob")

_PREFILTER_WORDS = COMMAND_WORDS


def _prefilter(command: str) -> bool:
    low = command.lower()
    return any(word in low for word in _PREFILTER_WORDS)


def _deny_record() -> Any:
    from coordinator_core.bash_guards._rewrite_support import _deny_record as _build
    from coordinator_core.guard_messages.alternative_record import AdaptableOffer

    text = (
        f"BLOCKED {ANCHOR}: a non-literal detached launch cannot be ledgered. "
        "Instead: `nohup <program> <args> &` (no $VAR, eval), "
        "or `coordinator-invoke proc.stop_own_child '{\"pid\":<pid>,\"record\":true}'`."
    )
    return _build(
        GUARD_NAME,
        text,
        em_text=text,
        members=(
            AdaptableOffer(
                template="nohup <program> <args> &",
                what_to_adapt="<program> <args>, the literal command to detach",
            ),
        ),
    )


_BASH_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "ash"})
_PS_DETACH_RE = re.compile(
    r"\b(?:nohup|setsid|disown|start-process|saps|start-job|sajb|start-threadjob)\b|(?<![\w-])-asjob\b"
    # `start` is a Start-Process alias, matched in command position only.
    r"|(?:^|[;|&{}(=\n])[ \t]*start(?=[ \t])",
    re.IGNORECASE,
)


# Quoted text and comments are matched first so their backslashes are left alone.
_BASH_ESCAPE_RE = re.compile(
    r"""(?P<data>'[^']*'|"(?:\\.|[^"\\])*"|(?<![^\s;&|(])#[^\n]*)|\\(?P<char>\r?\n|.)""",
    re.DOTALL,
)


def _fold_bash_escapes(command: str) -> str:
    """`command` with line continuations joined and escaped shell punctuation made a plain word character."""

    def _fold(m: "re.Match[str]") -> str:
        char = m.group("char")
        if char is None:
            text = m.group()
            return text.replace('\\"', "__") if text.startswith('"') else text
        if char.endswith("\n"):
            return " "
        return "_" if char in "|{;'\"" else m.group()

    return _BASH_ESCAPE_RE.sub(_fold, command)


def _backgrounds_brace_argument(command: str) -> bool:
    """Whether Bash backgrounds an unnameable command whose last argument is a literal `{`."""
    from coordinator_core.ops._spawn_ledger import _stage_is_opaque, command_stages

    for stage, sep in command_stages(command) or []:
        if stage[-1] != "{" or "&" not in sep.replace("&&", ""):
            continue
        words = stage[:-1]
        # trap: the command starts after the last block brace (`} catch {` is headed by `catch`); `${x}` is no brace.
        edge = max(
            (i for i, word in enumerate(words) if word.endswith("{") or (word.endswith("}") and "{" not in word)),
            default=-1,
        )
        words = words[edge + 1 :]
        # trap: a `{` after `=`, `(` or `)` opens a PowerShell block, not an argument.
        if words and not words[-1].endswith(("=", "(", ")", "@")) and _stage_is_opaque(words):
            return True
    return False


# trap: the PowerShell reading misses some real detaches, so a Bash-reading deny of such text is never lifted.
def _may_detach(command: str) -> bool:
    """Whether a Bash-reading deny rests on more than call-operator ampersands."""
    from coordinator_core.ops._spawn_ledger import (
        _PS_LEXEME_RE,
        _mark_ps_call_operators,
        _strip_here_string_bodies,
        _strip_heredoc_bodies,
    )

    command = _strip_heredoc_bodies(_strip_here_string_bodies(command))
    # PowerShell has no `eval`, so such text is Bash and its reading stands.
    if _PS_DETACH_RE.search(command) or re.search(r"(?<![\w.$-])eval(?=\s)", command):
        return True
    # trap: an escaped newline, `|`, `{` or `;` would otherwise make a Bash background `&` look like a call operator.
    folded = _fold_bash_escapes(command)
    if _backgrounds_brace_argument(folded):
        return True
    marked = _mark_ps_call_operators(folded)
    # trap: a string holding `$(` expands, so its `&` still counts.
    # trap: a `#` inside a word (Bash `${#a[@]}`) opens no comment.
    code = "".join(
        " "
        if (m.group().startswith(("#", "<#")) and (m.start() == 0 or marked[m.start() - 1] in " \t\r\n;"))
        or (m.lastgroup == "string" and "$(" not in m.group())
        else m.group()
        for m in _PS_LEXEME_RE.finditer(marked)
    )
    return "&" in code.replace("&&", "").replace(">&", "")


def _codex_shell_may_be_powershell(payload: Dict[str, Any], tool_input: Dict[str, Any]) -> bool:
    # trap: Codex names its shell tools `Bash` even when PowerShell runs the command.
    if payload.get("host") != "codex":
        return False
    shell = tool_input.get("shell")
    if not isinstance(shell, str):
        return True
    name = shell.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name.removesuffix(".exe") not in _BASH_SHELLS


def check(payload: Dict[str, Any]) -> Any:
    """The chain verdict for one PreToolUse payload: a deny record, or None to allow."""
    try:
        if (payload.get("tool_name") or "") not in MATCHERS:
            return None
        tool_input = payload.get("tool_input") or {}
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        if not isinstance(command, str) or not _prefilter(command):
            return None
        from coordinator_core.ops._spawn_ledger import detach_shape

        powershell = payload.get("tool_name") in POWERSHELL_TOOL_NAMES
        opaque = detach_shape(command, powershell=powershell) == "opaque"
        if not powershell and _codex_shell_may_be_powershell(payload, tool_input):
            either = detach_shape(command, powershell=True) == "opaque" or (opaque and _may_detach(command))
            if either != opaque:
                # trap: the platform seam reads a settings file, so it is asked only when the verdict can change.
                from coordinator_core.bash_guards._platform_verdict import resolve_host_is_windows

                if resolve_host_is_windows(None):
                    opaque = either
        return _deny_record() if opaque else None
    except Exception:
        return None
