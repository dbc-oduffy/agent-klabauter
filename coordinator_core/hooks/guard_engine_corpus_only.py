"""PreToolUse guard: withholds repo-reaching example-retrieval-repo calls and commands from a worker whose prompt carries
the engine-corpus-only mark, and every example-retrieval-repo call from any subagent in a repo that opts its workers out."""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Optional

from coordinator_core._hook_envelope import deny, no_advisory, payload_of
from coordinator_core.ipc import register_op
from coordinator_core.machine_profile import apply_guard_level
from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan
from coordinator_core.ops.dispatch_emit.code_lookup import (
    CODE_LOOKUP_MARK,
    ENGINE_CORPUS_ONLY,
    marked_commit,
    resolve,
    withheld_reason,
)
from coordinator_core.ops.workflow_fire.rag_tools import SETTING, repo_opts_out
from coordinator_core.rag_servers import RAG_SERVER, split_tool

GUARD_NAME = "guard-engine-corpus-only"

_SHELL_TOOLS = frozenset({"Bash", "PowerShell"})
_CLI_NAMES = frozenset({RAG_SERVER, f"{RAG_SERVER}-cli"})
_MODULE_PREFIXES = ("project_rag",)
_PYTHON = re.compile(r"(?:python[0-9.]*|py)")
_SHELLS = frozenset({"bash", "sh", "zsh", "pwsh", "powershell", "cmd"})
_COMMAND_FLAG = re.compile(r"-[a-z]*c|-command|/c")
_EXEC_FLAGS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_WRAPPERS = frozenset({
    "env", "exec", "nohup", "time", "timeout", "command", "sudo", "nice", "xargs", "uv", "uvx", "poetry", "pipx",
    "stdbuf", "setsid", "ionice", "caffeinate", "doas", "run", "then", "do", "else", "if", "while", "!", "{",
})
_WRAPPER_VALUE_FLAGS = frozenset({"-u", "-s", "-k", "-g", "--with", "--from", "--python", "--directory", "--project"})
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")
_NUMBER = re.compile(r"[0-9]+(?:\.[0-9]+)*[smhd]?")
_NAMED = re.compile(r"project[-_]rag", re.IGNORECASE)
_UNPARSED = re.compile(rf"{RAG_SERVER}|-m\s*{_MODULE_PREFIXES[0]}")


def _program(token: str) -> str:
    name = token.rsplit("/", 1)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _segment_reaches(tokens: list[str]) -> bool:
    for i, token in enumerate(tokens):
        program = _program(token)
        if _PYTHON.fullmatch(program):
            rest = tokens[i + 1:]
            for j, arg in enumerate(rest):
                if arg == "-m":
                    module = rest[j + 1] if j + 1 < len(rest) else ""
                elif arg.startswith("-m"):
                    module = arg[2:]
                else:
                    continue
                if module.startswith(_MODULE_PREFIXES):
                    return True
                break
        if program in _SHELLS:
            for j in range(i + 1, len(tokens) - 1):
                if _COMMAND_FLAG.fullmatch(tokens[j].lower()) and _command_reaches(" ".join(tokens[j + 1:j + 2])):
                    return True
        if program == "eval" and _command_reaches(" ".join(tokens[i + 1:])):
            return True
        if token in _EXEC_FLAGS and _segment_reaches(tokens[i + 1:]):
            return True
        # A quoted token can still hold a command substitution, which the shell runs.
        if any(_command_reaches(part) for part in token.split("$(")[1:]):
            return True
    wrapped = skip_value = False
    for token in tokens:
        if skip_value:
            skip_value = False
            continue
        if wrapped and token in _WRAPPER_VALUE_FLAGS:
            skip_value = True
            continue
        if _ASSIGNMENT.fullmatch(token) or _NUMBER.fullmatch(token) or token.startswith("-"):
            continue
        if _program(token) in _WRAPPERS:
            wrapped = True
            continue
        return _program(token) in _CLI_NAMES
    return False


def _command_reaches(command: str) -> bool:
    """True when a shell command runs a example-retrieval-repo CLI or module; naming one as an argument does not count."""
    text = command.replace("\\\n", " ").replace("\\", "/").replace("\n", " ; ").replace("`", " $( ")
    try:
        lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return bool(_UNPARSED.search(text))
    segment: list[str] = []
    for token in [*tokens, ";"]:
        if token and set(token) <= set("();&|<>"):
            if segment and _segment_reaches(segment):
                return True
            segment = []
        else:
            segment.append(token)
    return False


def spawn_prompt(payload: dict) -> Optional[str]:
    """The calling worker's own spawn prompt, or None when it cannot be read."""
    return chan.read_spawn_prompt(chan.spawn_transcript_path(payload))


def is_marked(payload: dict) -> bool:
    """True when the calling worker's spawn prompt carries the engine-corpus-only mark."""
    return marked_commit(spawn_prompt(payload) or "") is not None


def _root(cwd: object) -> Optional[Path]:
    if not isinstance(cwd, str) or not cwd:
        return None
    start = Path(cwd)
    return next((d for d in (start, *start.parents) if (d / ".git").exists()), start)


def _repo_setting_is_engine_only(cwd: object) -> bool:
    root = _root(cwd)
    if root is None:
        return False
    try:
        return resolve(root, None).mode == ENGINE_CORPUS_ONLY
    except ValueError:
        return True


def _refusal(payload: dict) -> Optional[str]:
    tool_name = payload.get("tool_name")
    if not isinstance(tool_name, str):
        return None
    tool_input = payload.get("tool_input")
    names_rag = split_tool(tool_name) is not None or (
        tool_name in _SHELL_TOOLS and isinstance(tool_input, dict)
        and bool(_NAMED.search(str(tool_input.get("command") or "").replace("\\\n", ""))))
    if names_rag and payload.get("agent_id") and repo_opts_out(_root(payload.get("cwd"))):
        if tool_name not in _SHELL_TOOLS or _command_reaches(tool_input["command"]):
            return f"This repo gives its workers no code index ({SETTING}). Use git grep and Read."
        return None
    if tool_name in _SHELL_TOOLS:
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        if not (isinstance(command, str) and _NAMED.search(command.replace("\\\n", ""))):
            return None
        reason = "This command runs the code index, which can reach this repo's code."
    elif split_tool(tool_name) is not None:
        reason = withheld_reason(tool_name, tool_input)
        if reason is None:
            return None
    else:
        return None

    prompt = spawn_prompt(payload)
    if prompt is None:
        if not (payload.get("agent_id") and _repo_setting_is_engine_only(payload.get("cwd"))):
            return None
        commit = "the pinned commit"
    else:
        commit = marked_commit(prompt)
        if commit is None:
            return None
    # invariant: parsed last; a large command costs hundreds of milliseconds and only a marked worker owes it.
    if tool_name in _SHELL_TOOLS and not _command_reaches(tool_input["command"]):
        return None
    return f"{CODE_LOOKUP_MARK} {reason} Use git grep and git show at {commit}."


@register_op("hooks.guard_engine_corpus_only")
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    reason = _refusal(payload)
    if reason is None:
        return no_advisory()
    return apply_guard_level(GUARD_NAME, deny("PreToolUse", reason)) or no_advisory()
