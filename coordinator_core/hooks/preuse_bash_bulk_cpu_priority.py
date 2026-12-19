"""PreToolUse(Bash|PowerShell): rewrite a python script/module or bulk CPU tool command to run at lowered priority.

Bash gets `nice -n 10 ` after any leading `VAR=value` assignments and before the command word (or before a leading
`env`); leading `cd X &&` segments are skipped and `with-suite-mutex ... --` stays the first word. PowerShell gets the
BelowNormal PriorityClass set on the shell first. UnrealBuildTool, RunUAT, Build.bat/.sh, UnrealEditor-Cmd, cl, clang,
link, msbuild and devenv stay at Normal; a command already carrying `nice` or `PriorityClass` is left alone. When `nice`
is not on PATH the Bash command is unchanged. The answer is an updatedInput envelope holding the full tool_input and no
permissionDecision; every other call, and any failure, is silence.
"""

from __future__ import annotations

import re
import shutil

from coordinator_core._hook_envelope import no_advisory, payload_of, rewrite_input
from coordinator_core.ipc import register_op

NICE_PREFIX = "nice -n 10 "
PS_PREFIX = "[System.Diagnostics.Process]::GetCurrentProcess().PriorityClass='BelowNormal'; "

_WS = re.compile(r"\s*")
_TOKEN = re.compile(r"""'[^']*'|"[^"]*"|\S+""")
_ENV_ASSIGN = re.compile(r"""[A-Za-z_]\w*=(?:'[^']*'|"[^"]*"|\S*)""")
_PS_ENV_ASSIGN = re.compile(r"""\$env:\w+\s*=\s*(?:'[^']*'|"[^"]*"|[^;\s]+)\s*;""", re.IGNORECASE)
_ALREADY = re.compile(r"(?:^|[\s;&|(])nice(?:\s|$)|PriorityClass", re.IGNORECASE)
_NORMAL_PRIORITY = ("unrealbuildtool", "runuat", "build.bat", "build.sh", "unrealeditor-cmd",
                    "cl.exe", "link.exe")
_NORMAL_WORDS = {"cl", "link", "clang", "clang++", "msbuild", "devenv"}
_BULK_TOOLS = {"pytest", "py.test", "ruff", "mypy", "pyright", "tsc", "jest"}
_SKIP_WORDS = {"cd", "pushd", "export", "source", ".", "set-location", "sl"}
_PKG_MANAGERS = {"npm", "pnpm", "yarn"}
_PYTHON = re.compile(r"^(?:python[\d.]*|py)$")


def _first_segment(text: str) -> str:
    """The text up to the first unquoted `;`, `&`, `|` or newline."""
    quote = ""
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch in ";&|\n":
            return text[:i]
    return text


def _word(token: str) -> str:
    base = token.strip("'\"").replace("\\", "/").rsplit("/", 1)[-1].lower()
    return base[:-4] if base.endswith(".exe") else base


def _is_bulk_command(tokens: list[str]) -> bool:
    first = _word(tokens[0])
    if first in _NORMAL_WORDS:
        return False
    if first in _BULK_TOOLS:
        return True
    if _PYTHON.match(first):
        rest = tokens[1:]
        for i, tok in enumerate(rest):
            if tok == "-m":
                return i + 1 < len(rest)
            if tok == "-c":
                return False
            if not tok.startswith("-"):
                return True
        return False
    if first in _PKG_MANAGERS and len(tokens) > 1:
        sub = tokens[1]
        if sub in ("test", "t"):
            return True
        return sub == "run" and len(tokens) > 2 and tokens[2] in ("build", "test")
    if first == "cargo" and len(tokens) > 1:
        return tokens[1] in ("test", "build")
    return False


def _after_separator(command: str, pos: int) -> int | None:
    """Index past the `&&`, `;` or newline ending the segment that starts at ``pos``; None for `|`, `&` or end."""
    end = pos + len(_first_segment(command[pos:]))
    if command.startswith("&&", end):
        return end + 2
    if command[end:end + 1] in (";", "\n"):
        return end + 1
    return None


def _locate(command: str) -> int | None:
    """Index in ``command`` where `nice -n 10 ` goes, or None when it stays as is. Skips leading `cd X &&`-style
    builtin segments, `VAR=value` assignments, the `with-suite-mutex ... --` wrapper and `env` (nice goes before
    `env`); the first command left is the one classified."""
    if not isinstance(command, str) or _ALREADY.search(command):
        return None
    pos, env_at = 0, None
    while True:
        pos = _WS.match(command, pos).end()
        m = _ENV_ASSIGN.match(command, pos) or _PS_ENV_ASSIGN.match(command, pos)
        if m:
            pos = m.end()
            continue
        segment = _first_segment(command[pos:])
        spans = [(t.group(), t.start(), t.end()) for t in _TOKEN.finditer(segment)]
        if not spans:
            return None
        first = _word(spans[0][0])
        if first in _SKIP_WORDS:
            nxt = _after_separator(command, pos)
            if nxt is None:
                return None
            pos = nxt
        elif first == "with-suite-mutex":
            dash = next((e for t, _, e in spans if t == "--"), None)
            if dash is None:
                return None
            pos += dash
        elif first == "env":
            i = 1
            while i < len(spans):
                tok = spans[i][0]
                if tok in ("-u", "-C", "-S", "--unset", "--chdir"):
                    i += 2
                elif tok.startswith("-") or _ENV_ASSIGN.fullmatch(tok):
                    i += 1
                else:
                    break
            if i >= len(spans):
                return None
            env_at = pos if env_at is None else env_at
            pos += spans[i][1]
        else:
            lowered = segment.lower().replace("\\", "/")
            if any(marker in lowered for marker in _NORMAL_PRIORITY):
                return None
            if not _is_bulk_command([t for t, _, _ in spans]):
                return None
            return pos if env_at is None else env_at


def rewrite(tool: object, command: object) -> str | None:
    """The lowered-priority form of ``command``, or None when it stays as is."""
    if tool not in ("Bash", "PowerShell") or not isinstance(command, str):
        return None
    command = command.lstrip()
    at = _locate(command)
    if at is None:
        return None
    if tool == "PowerShell":
        return PS_PREFIX + command
    if shutil.which("nice") is None:
        return None
    return command[:at] + NICE_PREFIX + command[at:]


@register_op("hooks.preuse_bash_bulk_cpu_priority")
def _handler(params: dict, repo_root=None) -> dict:
    """updatedInput with the lowered-priority command for a bulk Bash/PowerShell call; empty for any other call."""
    try:
        payload = payload_of(params)
        tool_input = payload["tool_input"]
        new = rewrite(payload.get("tool_name"), tool_input.get("command"))
        if new is None:
            return no_advisory()
        return rewrite_input("PreToolUse", {**tool_input, "command": new})
    except Exception:
        return no_advisory()
