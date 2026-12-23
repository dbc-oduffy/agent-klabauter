"""coordinator_core.hooks.preuse_python_thread_caps -- add missing BLAS thread caps to a `python x.py` launch.

Port of the rewrite half of coordinator-content-repo `coordinator/hooks/scripts/guard-runaway-spawn.py` (`inspect`).
It never denies: wherever the script refuses a command, this op answers nothing and the script denies it.
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path
from typing import Iterator

from coordinator_core._hook_envelope import no_advisory, payload_of, rewrite_input
from coordinator_core.bash_guards.guard_msys_ps_wait import _norm, _segments as _token_segments
from coordinator_core.engine_root import coordinator_engine_root_with_class
from coordinator_core.hooks.session_start_thread_caps import THREAD_CAP_ENV_KEYS, thread_cap
from coordinator_core.ipc import register_op

_INTEREST = re.compile(
    r"\b(?:python(?:3(?:\.\d+)?)?|nohup|setsid|disown|start-process|git)\b|\bstart\s+/b\b",
    re.I,
)
_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
_PS_ASSIGN = re.compile(r"^\$env:([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", re.I | re.S)
_PS_VAR_ASSIGN = re.compile(
    r"^\$(?!env:)(?:\w+:)?[A-Za-z_]\w*\s*(?:[-+*/%]|\?\?)?=\s*(.*)$", re.I | re.S)
_PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?w?$")
_MAX_SOURCE = 256 * 1024
_WORD = re.compile(r"""(?:'[^']*'|"(?:\\.|[^"\\])*"|\\.|[^\s'"\\])+""", re.S)
_WRAPPERS = {"env", "command", "exec", "nohup", "setsid", "time"}
_CHDIR = {"cd", "pushd", "chdir", "set-location", "sl"}
_PLAIN_SUBSTITUTION = re.compile(r"""\$\([^()"']*\)|\$\{[^{}"']*\}""")
_PS_HERE_PYTHON = re.compile(r"""@(['"])[ \t\r]*\n(?:(?!\n\1@).)*?python""", re.I | re.S)
_PS_CONTINUES = re.compile(r"(?:=|,|\s-(?:and|or|f|join))$", re.I)
_DETACH_WRAPPERS = {"env", "command", "exec", "sudo", "time", "nice", "&"}


def _name(value: str) -> str:
    return value.replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")


def _here_string_end(command: str, i: int) -> int:
    """Index just past a PowerShell here-string opening at command[i-1:i+1], else -1."""
    if i == 0 or command[i - 1] != "@":
        return -1
    line_end = command.find("\n", i + 1)
    if line_end < 0 or command[i + 1:line_end].strip():
        return -1
    close = command.find("\n" + command[i] + "@", line_end)
    return len(command) if close < 0 else close + 3


def _piece(command: str, start: int, end: int, sep: str) -> tuple[str, str, int]:
    text = command[start:end]
    return text.strip(), sep, start + len(text) - len(text.lstrip())


def _segments(command: str, powershell: bool) -> Iterator[tuple[str, str, int]]:
    """Yield (stripped segment, following separator, segment offset in ``command``)."""
    quote = ""
    start = 0
    i = 0
    while i < len(command):
        char = command[i]
        if quote:
            if char == quote:
                quote = ""
            elif char == "\\" and quote == '"':
                i += 1
        elif char in "'\"":
            end = _here_string_end(command, i) if powershell else -1
            if end >= 0:
                i = end
                continue
            quote = char
        elif char == "#" and (i == 0 or command[i - 1].isspace()):
            end = command.find("\n", i)
            end = len(command) if end < 0 else end
            yield _piece(command, start, i, "\n")
            start = end + 1
            i = end
        elif char in ";\n|&()`":
            # PowerShell's call operator is not a shell command boundary.
            if char == "&" and not command[start:i].strip():
                start = i + 1
            else:
                sep = char
                if command[i:i + 2] in ("&&", "||"):
                    sep = command[i:i + 2]
                    i += 1
                yield _piece(command, start, i + 1 - len(sep), sep)
                start = i + 1
        elif char == "\\" and i + 1 < len(command) and command[i + 1] in ";&|()":
            i += 1
        i += 1
    yield _piece(command, start, len(command), "")


def _tokens(text: str) -> list[str]:
    segments = _token_segments(text)
    return segments[0] if len(segments) == 1 else []


def _positive(value: str | None, cap: int) -> bool:
    return bool(value and re.fullmatch(r"[0-9]+", value) and 0 < int(value) <= cap)


def _command(tokens: list[str], inherited: dict[str, str]) -> tuple[str, list[str], dict[str, str]]:
    env = dict(inherited)
    index = 0
    while index < len(tokens):
        token = tokens[index]
        assignment = _ASSIGN.fullmatch(token)
        if assignment:
            env[assignment[1].upper()] = assignment[2]
            index += 1
            continue
        name = _name(token)
        if name in _WRAPPERS:
            index += 1
            if name == "env":
                while index < len(tokens) and tokens[index].startswith("-"):
                    option = tokens[index]
                    if option in ("-i", "--ignore-environment"):
                        env.clear()
                    elif option in ("-u", "--unset") and index + 1 < len(tokens):
                        index += 1
                        env.pop(tokens[index].upper(), None)
                    elif option.startswith("--unset="):
                        env.pop(option.split("=", 1)[1].upper(), None)
                    elif option in ("-C", "--chdir"):
                        index += 1  # its value is a directory, not the executable
                    elif option != "--":
                        env.clear()
                    index += 1
            continue
        return name, tokens[index + 1:], env
    return "", [], env


def _script(args: list[str]) -> str | None:
    for token in args:
        if token in ("-c", "-m", "-"):
            return None
        if not token.startswith("-"):
            return token if token.lower().endswith(".py") else None
    return None


def _detached_target(name: str, args: list[str]) -> tuple[str, list[str]]:
    if name == "start" and args and args[0].lower() == "/b":
        tail = args[1:]
        if tail and tail[0] == "":
            tail = tail[1:]
        return (_name(tail[0]), tail[1:]) if tail else ("", [])
    if name != "start-process":
        return name, args
    target = ""
    argv: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        option = token.lower()
        if option in ("-filepath", "-argumentlist", "-windowstyle", "-workingdirectory"):
            if index + 1 >= len(args):
                return "", []
            if option == "-filepath":
                target = args[index + 1]
            elif option == "-argumentlist":
                argv = _tokens(args[index + 1])
            index += 2
        elif option in ("-passthru", "-wait", "-nonewwindow"):
            index += 1
        elif not target and not option.startswith("-"):
            target = token
            index += 1
        else:
            return "", []
    return _name(target), argv


def _detached_spawn(tokens: list[str]) -> bool:
    for index, token in enumerate(tokens):
        command = _name(token)
        if command in _DETACH_WRAPPERS or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", token):
            continue
        if command in {"nohup", "setsid", "disown", "start-process"}:
            return True
        return command == "start" and any(part.lower() == "/b" for part in tokens[index + 1:])
    return False


def _source(script: str, cwd: str) -> tuple[Path, str | None]:
    path = Path(_norm(script))
    if not path.is_absolute():
        path = Path(cwd) / path
    try:
        with path.open("rb") as handle:
            raw = handle.read(_MAX_SOURCE + 1)
        return path, raw.decode("utf-8-sig") if len(raw) <= _MAX_SOURCE else None
    except (OSError, ValueError, UnicodeError):
        return path, None


def _engine(name: str, args: list[str], cwd: str) -> bool:
    """True for an engine entry point, which the caps do not apply to."""
    if name in {"coordinator-invoke", "gem-save-box"}:
        return True
    if not _PYTHON.fullmatch(name):
        return False
    found, _ = coordinator_engine_root_with_class()
    if not found:
        return False
    root = Path(found).resolve()
    if "-m" in args:
        index = args.index("-m") + 1
        if index < len(args) and re.fullmatch(r"coordinator_core(?:\.[A-Za-z_][\w]*)*", args[index]):
            module = root.joinpath(*args[index].split("."))
            return module.with_suffix(".py").is_file() or (module / "__main__.py").is_file()
        return False
    script = _script(args)
    if not script:
        return False
    path = _source(script, cwd)[0].resolve()
    return path.is_file() and any(path.is_relative_to(root / part)
                                 for part in ("coordinator/bin", "coordinator_core"))


def _call_name(func: ast.expr, aliases: dict[str, str]) -> str:
    if isinstance(func, ast.Name):
        return aliases.get(func.id, func.id)
    return func.attr if isinstance(func, ast.Attribute) else ""


def _uncapped_pool(src: str) -> bool:
    """True for a default/None or cpu_count-sized Pool/executor call. Unparseable source is False."""
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError):
        return False
    aliases = {alias.asname or alias.name: alias.name
               for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names}
    cpu_names: set[str] = set()

    def cpu_sized(node: ast.AST) -> bool:
        return any(
            (isinstance(child, ast.Call) and _call_name(child.func, aliases) == "cpu_count")
            or (isinstance(child, ast.Name) and child.id in cpu_names)
            for child in ast.walk(node)
        )

    for node in sorted(ast.walk(tree), key=lambda item: getattr(item, "lineno", 0)):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    (cpu_names.add if cpu_sized(node.value) else cpu_names.discard)(target.id)
        if not isinstance(node, ast.Call):
            continue
        called = _call_name(node.func, aliases)
        if called not in {"Pool", "ProcessPoolExecutor"}:
            continue
        key = "processes" if called == "Pool" else "max_workers"
        size = next((kw.value for kw in node.keywords if kw.arg == key), None)
        if size is None and node.args:
            size = node.args[0]
        if size is None or (isinstance(size, ast.Constant) and size.value is None) or cpu_sized(size):
            return True
    return False


def _explicit_pool(source: str) -> bool:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return False
    names = {"Pool", "ProcessPoolExecutor"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update(alias.asname or alias.name for alias in node.names if alias.name in names)
    return any(isinstance(node, ast.Call) and
               ((isinstance(node.func, ast.Name) and node.func.id in names) or
                (isinstance(node.func, ast.Attribute) and node.func.attr in names))
               for node in ast.walk(tree))


def _git_cap(args: list[str], env: dict[str, str], cap: int) -> bool:
    value = None
    count = env.get("GIT_CONFIG_COUNT", "0")
    if count.isdecimal() and int(count) <= 128:
        for index in range(int(count)):
            if env.get(f"GIT_CONFIG_KEY_{index}", "").lower() == "pack.threads":
                value = env.get(f"GIT_CONFIG_VALUE_{index}")
    for index, arg in enumerate(args):
        setting = args[index + 1] if arg == "-c" and index + 1 < len(args) else ""
        if arg.startswith("-c") and arg != "-c":
            setting = arg[2:]
        if arg.startswith("--config-env="):
            key, _, variable = arg[len("--config-env="):].partition("=")
            if key.lower() == "pack.threads":
                value = env.get(variable.upper())
            continue
        if setting.lower().startswith("pack.threads="):
            value = setting.split("=", 1)[1]
    return _positive(value, cap)


def _uncertain(command: str, tool: str) -> bool:
    """True when segment positions in ``command`` cannot be trusted for an in-place rewrite."""
    powershell = tool == "PowerShell"
    if powershell:
        if any(mark in command for mark in ("`", '\\"', "<#", "--%")) or _PS_HERE_PYTHON.search(command):
            return True
    elif "<<" in command or "=(" in command:
        return True
    quote = ""
    i = 0
    while i < len(command):
        char = command[i]
        if quote == "'":
            if char == "'":
                quote = ""
        elif quote == '"':
            if char == '"':
                quote = ""
            elif char == "\\":
                i += 1
            elif command[i:i + 2] in ("$(", "${") and not _PLAIN_SUBSTITUTION.match(command, i):
                return True
        elif char in "'\"":
            end = _here_string_end(command, i) if powershell else -1
            if end >= 0:
                i = end
                continue
            quote = char
        elif not powershell and (command[i:i + 2] in ("\\'", '\\"', "$'")):
            return True
        elif not powershell and char == "\\":
            i += 1
        elif char == "#":
            if i and command[i - 1] in ";&|()<>":
                return True
            if i == 0 or command[i - 1].isspace():
                end = command.find("\n", i)
                i = len(command) if end < 0 else end
        i += 1
    return False


def _cap_offset(raw: str, tokens: list[str], python_at: int) -> int | None:
    """Offset in a Bash segment where cap assignments reach the python word ``tokens[python_at]``."""
    spans = list(_WORD.finditer(raw))[:python_at + 1]
    if len(spans) <= python_at or any(_tokens(span[0]) != [tokens[i]] for i, span in enumerate(spans)):
        return None
    first = 0
    while first < python_at and (_ASSIGN.fullmatch(tokens[first])
                                 # `time` is a keyword only as the first word.
                                 or (tokens[first] == "time" and all(t == "time" for t in tokens[:first]))):
        first += 1
    wrappers = [_name(t) for t in tokens[first:python_at] if _name(t) in _WRAPPERS]
    # `env -C`/`--chdir` moves the script lookup where the pool scan does not follow.
    if "env" in wrappers and any(t.startswith("--ch") or (t[:1] == "-" != t[1:2] and "C" in t)
                                 for t in tokens[first:python_at]):
        return None
    if not wrappers or wrappers[-1] == "env":
        return spans[python_at].start()
    # An earlier `env -i`/`-u` would strip assignments placed in front of it.
    return None if "env" in wrappers else spans[first].start()


def _chdir(tokens: list[str], here: str) -> str:
    """The directory a literal ``cd``-style segment moves to, else ``here``."""
    args = [t for t in tokens[1:] if t.lower() not in ("--", "-l", "-p", "-path", "-literalpath")]
    if len(args) != 1 or args[0].startswith("-") or any(c in args[0] for c in "$`*?["):
        return here
    target = Path(os.path.expanduser(_norm(args[0])))
    return str(target if target.is_absolute() else Path(here) / target)


def _refused(command: str, cwd: str, tool: str, cap: int, depth: int = 0,
             inserts: list[tuple[int, str]] | None = None) -> bool:
    """True when the script refuses ``command``.

    With ``inserts`` given, a missing-cap launch that can be rewritten appends its
    (offset, cap text) there and inspection continues; without it, it is a refusal.
    """
    if depth > 3:
        return True
    if not _INTEREST.search(command):
        return False
    persistent: dict[str, str] = {}
    if inserts is not None and _uncertain(command, tool):
        inserts = None
    here = cwd
    boundary_before, text_before = "", ""
    for raw, boundary, offset in _segments(command, tool == "PowerShell"):
        previous, preceding = boundary_before, text_before
        if raw:
            boundary_before, text_before = boundary, raw
        elif boundary != "\n" or boundary_before == ")":
            boundary_before = boundary
        keeps_env = boundary in (";", "\n", "&&", "")
        if not raw:
            if not keeps_env:
                persistent.clear()
            continue
        assignment = _PS_ASSIGN.fullmatch(raw) if tool == "PowerShell" else None
        if assignment:
            persistent[assignment[1].upper()] = assignment[2].strip().strip("'\"")
            if not keeps_env:
                persistent.clear()
            continue
        variable = _PS_VAR_ASSIGN.fullmatch(raw) if tool == "PowerShell" else None
        statement = offset
        if variable:
            # A plain variable assignment leaves the process environment alone;
            # its right-hand side is still inspected when it could launch.
            if _INTEREST.search(variable[1]):
                raw = variable[1].strip()
            else:
                if not keeps_env:
                    persistent.clear()
                continue
        tokens = _tokens(raw)
        if not tokens:
            persistent.clear()
            continue
        if tool == "Bash" and all(_ASSIGN.fullmatch(token) for token in tokens):
            # Assigning an already-exported variable changes what children see.
            for token in tokens:
                match = _ASSIGN.fullmatch(token)
                if match[1].upper() in persistent:
                    persistent[match[1].upper()] = match[2]
            if not keeps_env:
                persistent.clear()
            continue
        if tool == "Bash" and tokens[0] == "export":
            for token in tokens[1:]:
                match = _ASSIGN.fullmatch(token)
                if match:
                    persistent[match[1].upper()] = match[2]
                else:
                    persistent.pop(token.upper(), None)
            if not keeps_env:
                persistent.clear()
            continue
        name, args, env = _command(tokens, persistent)
        if tokens[0].lower() in _CHDIR:
            here = _chdir(tokens, here)
        if name in ("start-process", "start"):
            target, target_args = _detached_target(name, args)
            if _engine(target, target_args, cwd):
                persistent.clear()
                continue
        # Identity is checked per executable, before ad hoc restrictions.
        if _engine(name, args, cwd):
            persistent.clear()
            continue
        if _detached_spawn(tokens):
            return True
        if name in {"bash", "sh", "pwsh", "powershell", "eval"}:
            body = " ".join(args) if name == "eval" else None
            for index, arg in enumerate(args[:-1]):
                if arg.lower() in ("-c", "-command"):
                    body = args[index + 1]
                    break
            if body and _refused(body, cwd, "PowerShell" if name in {"pwsh", "powershell"} else tool,
                                 cap, depth + 1):
                return True
        if _PYTHON.fullmatch(name):
            script = _script(args)
            explicit = False
            if script:
                # A `cd` may or may not take effect (subshell, `||`): both directories are read.
                sources = [_source(script, directory)[1] for directory in dict.fromkeys((here, cwd))]
                if any(source is not None and _uncapped_pool(source) for source in sources):
                    return True
                explicit = sources[0] is not None and all(
                    _explicit_pool(source) for source in sources if source is not None)
            missing = [key for key in THREAD_CAP_ENV_KEYS if not _positive(env.get(key), cap)]
            if script and not explicit and missing:
                if tool == "PowerShell":
                    at = None
                    if previous in ("", ";", "\n") and not (previous == "\n" and _PS_CONTINUES.search(preceding)):
                        at = statement
                        head = command[:at].rstrip(" \t")
                        if head.endswith("&") and not head.endswith("&&"):
                            at = len(head) - 1
                    prefix = "".join(f"$env:{key}='{cap}'; " for key in missing)
                else:
                    at = _cap_offset(raw, tokens, len(tokens) - len(args) - 1)
                    if at is not None:
                        at += offset
                        if command[:at].rstrip(" \t").endswith(("\\\n", "\\\r\n")):
                            at = None
                    prefix = "".join(f"{key}={cap} " for key in missing)
                if inserts is None or at is None:
                    return True
                inserts.append((at, prefix))
        if name == "git":
            # Skip option values before identifying the actual git subcommand.
            index = 0
            while index < len(args) and args[index].startswith("-"):
                index += 2 if args[index] in ("-c", "-C", "--git-dir", "--work-tree") else 1
            if index < len(args) and args[index] in ("gc", "repack") and not _git_cap(args[:index], env, cap):
                return True
        # Only immediately preceding assignments establish launch evidence.
        persistent.clear()
    return False


def capped_command(command: str, cwd: str, tool: str) -> str | None:
    """``command`` with the missing thread caps added, or None when it needs none or is refused."""
    # An owned-launch template binds its exact text; rewriting it would break that binding.
    if command.startswith("# owned-launch:") or not _INTEREST.search(command):
        return None
    cap = thread_cap()
    inserts: list[tuple[int, str]] = []
    if _refused(command, cwd, tool, cap, inserts=inserts) or not inserts:
        return None
    capped = command
    for at, prefix in sorted(inserts, reverse=True):
        capped = capped[:at] + prefix + capped[at:]
    return None if _refused(capped, cwd, tool, cap) else capped


@register_op("hooks.preuse_python_thread_caps")
def _handler(params: dict, repo_root=None) -> dict:
    """updatedInput with the capped command for an uncapped script launch; empty for any other call."""
    try:
        payload = payload_of(params)
        tool = payload.get("tool_name")
        tool_input = payload.get("tool_input")
        cwd = payload.get("cwd")
        if tool not in ("Bash", "PowerShell") or not isinstance(tool_input, dict):
            return no_advisory()
        command = tool_input.get("command")
        if not isinstance(command, str) or not isinstance(cwd, str) or not cwd:
            return no_advisory()
        capped = capped_command(command, cwd, tool)
        if capped is None:
            return no_advisory()
        return rewrite_input("PreToolUse", {**tool_input, "command": capped})
    except Exception:  # noqa: BLE001 -- fail open: the script leg still judges the command
        return no_advisory()
