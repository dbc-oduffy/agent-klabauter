"""The door starts guard-runaway-spawn for every command the installed guard refuses or rewrites.

`door_starts` is a Python copy of the door's two guard-runaway-spawn rows and their `python-launch`
probe; the parity file runs `TABLE` through the C code and requires the same answers. The guard is loaded
from CLAUDE_PLUGIN_ROOT when readable; `REFUSED` holds pinned refusals that are asserted either way.
"""

from __future__ import annotations

import base64
import importlib.util
import os
import re
import sys
from pathlib import Path

import pytest

from coordinator_core.hooks.production_leg_ledger import PRODUCTION_LEG_RULES

_ROWS = [r for r in PRODUCTION_LEG_RULES if r.leg == "guard-runaway-spawn"]
_CUTS = re.compile(r"[;\n|&()`]")
_ESCAPED = set(" \t\"';&|()<>$`")
_HEADS = {
    "env", "command", "exec", "nohup", "setsid", "time", "export", "bash", "sh", "pwsh", "powershell",
    "eval", "start", "start-process",
}
_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_PYTHON = re.compile(r"python(?:3(?:\.[0-9]+)?)?w?")


def _first_word(piece: str) -> tuple[str, bool]:
    """(the piece's first word read through quotes, whether a quote in it is left open)."""
    i, n, quote, word = 0, len(piece), "", []
    while i < n and piece[i] <= " ":
        i += 1
    while i < n:
        char = piece[i]
        i += 1
        if quote:
            if char == quote:
                quote = ""
                continue
            if char == "\\" and quote == '"' and i < n and piece[i] in '"\\$`':
                char = piece[i]
                i += 1
        elif char in "\"'":
            quote = char
            continue
        elif char in " \t\r":
            break
        elif char == "\\" and i < n and piece[i] in _ESCAPED:
            char = piece[i]
            i += 1
        word.append(char)
    return "".join(word), bool(quote)


def _may_launch(word: str) -> bool:
    if "$" in word or "%" in word or _ASSIGN.match(word):
        return True
    name = re.split(r"[\\/]", word)[-1]
    if not name.isascii():
        return True
    name = name.lower().removesuffix(".exe")
    return name in _HEADS or bool(_PYTHON.fullmatch(name))


def python_launch(command: str) -> bool:
    """True when a python launch could head a piece of `command`."""
    for piece in _CUTS.split(command):
        word, open_quote = _first_word(piece)
        if open_quote or _may_launch(word):
            return True
    return False


def door_starts(command: str) -> bool:
    """The door's answer for a Bash or PowerShell `command` on the guard-runaway-spawn leg."""
    for text in (command, re.sub(r"[\"'\\`^\n\r]", "", command)):
        low = text.lower()
        if "-enc" in low or "base64" in low:
            return True
        for row in _ROWS:
            hit = any(all(part in low for part in alt.split("&")) for alt in row.needles.lower().split("|"))
            if hit and (row.probe != "python-launch" or python_launch(command)):
                return True
    return False


#: Commands that only mention python and .py.
MENTIONS: list[tuple[str, str]] = [
    ("Bash", "grep -n python notes.py"),
    ("Bash", "ls python/foo.py"),
    ("Bash", 'git commit -m "python x.py"'),
    ("Bash", "cat docs/python.md x.py"),
    ("Bash", "echo 'run python x.py'"),
    ("Bash", "rg -n \"python\" coordinator_core/hooks/foo.py"),
    ("PowerShell", "Get-Content C:\\python\\notes.py"),
]

#: Commands the guard refuses or rewrites.
REFUSED: list[tuple[str, str]] = [
    ("Bash", "python x.py"),
    ("Bash", "python3 x.py"),
    ("Bash", "python3.12 -u x.py"),
    ("Bash", "A=1 python x.py"),
    ("Bash", "A='x;y' python x.py"),
    ("Bash", "env A=1 python x.py"),
    ("Bash", "command python x.py"),
    ("Bash", "exec python x.py"),
    ("Bash", "time python x.py"),
    ("Bash", "nohup python x.py &"),
    ("Bash", "cd /tmp && python x.py"),
    ("Bash", "true | python x.py"),
    ("Bash", "(python x.py)"),
    ("Bash", "echo $(python x.py)"),
    ("Bash", "# c\npython x.py"),
    ("Bash", "C:\\tools\\Python.exe x.py"),
    ("Bash", "C:/Program\\ Files/python.exe x.py"),
    ("Bash", '"C:\\Program Files (x86)\\Python\\python.exe" x.py'),
    ("Bash", 'bash -c "python x.py"'),
    ("Bash", "sh -c 'python x.py'"),
    ("Bash", "eval python x.py"),
    ("PowerShell", "python x.py"),
    ("PowerShell", "& python x.py"),
    ("PowerShell", "$env:A='1'; python x.py"),
    ("PowerShell", "$out = python x.py"),
    ("PowerShell", "$s=@'\nx\n'@\npython x.py"),
    ("PowerShell", 'powershell -Command "python x.py"'),
]

_LAUNCHES = (
    "python x.py", "'python' x.py", 'py"th"on x.py', "python3w x.py", "PYTHON.EXE x.py", "/usr/bin/python x.py",
    "C:\\tools\\Python.exe x.py", "C:/Program\\ Files/python.exe x.py", '"C:/a (b)/python" x.py',
    "C:/a\\;b/python x.py", "\u00a0python x.py",
)
_PREFIXES = (
    "", "A=1 ", 'A="x y" ', "A='p|q' ", "env ", "env -i ", "env -u A ", "command ", "exec ", "time ", "setsid ",
    "export A=1; ", "echo hi; ", "echo hi && ", "false || ", "true | ", "echo \"a;b\"; ", "(", "echo `",
    "echo $(", "# don't\n", "true # x\n", "A=1 \\\n", "if true; then ", ">out ", "sudo ",
)


def _nest(shell: str, body: str) -> str:
    quoted = body.replace("\\", "\\\\").replace('"', '\\"')
    return f'{shell} "{quoted}"'


def _generated() -> list[tuple[str, str]]:
    out = [("Bash", prefix + launch) for prefix in _PREFIXES for launch in _LAUNCHES]
    for shells in (("bash -c",), ("bash -c", "sh -c"), ("bash -c", "sh -c", "bash -c"),
                   ("eval", "bash -c"), ("powershell -Command",), ("pwsh -c",)):
        for launch in ("python x.py", "A=1 python x.py"):
            body = launch
            for shell in reversed(shells):
                body = _nest(shell, body)
            out.append(("Bash", body))
    for lead in ("", "$env:A='1'\n", "$env:A = 'x;y'; ", "# c\n", "$h=@\"\n'\n\"@\n", "& "):
        out += [("PowerShell", lead + launch) for launch in _LAUNCHES]
    return out


TABLE: list[tuple[str, str]] = MENTIONS + REFUSED + _generated() + [
    ("Bash", "ls -la"),
    ("Bash", "python -m pytest x"),
    ("Bash", "git gc"),
    ("Bash", "nohup ./a &"),
    ("Bash", 'echo "a; b" python x.py'),
    ("Bash", "%PY% x.py python"),
    ("PowerShell", "powershell -enc " + base64.b64encode(b"python x.py").decode()),
    ("PowerShell", "start /b python x.py"),
    ("PowerShell", "Start-Process python x.py"),
]


@pytest.fixture(scope="module")
def guard():
    root = os.environ.get("CLAUDE_PLUGIN_ROOT")
    path = Path(root or "") / "hooks" / "scripts" / "guard-runaway-spawn.py"
    if not root or not path.is_file():
        pytest.skip("no installed guard under CLAUDE_PLUGIN_ROOT")
    sys.path.insert(0, str(path.parent))
    try:
        spec = importlib.util.spec_from_file_location("_installed_runaway_guard", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.path.remove(str(path.parent))


@pytest.mark.parametrize("tool,command", MENTIONS)
def test_a_command_that_only_mentions_python_starts_nothing(tool, command):
    assert not door_starts(command)


@pytest.mark.parametrize("tool,command", REFUSED)
def test_every_pinned_refusal_starts_the_guard(tool, command):
    assert door_starts(command)


def test_every_command_the_installed_guard_acts_on_is_a_start(guard, tmp_path):
    acted, missed = 0, []
    for tool, command in TABLE:
        reason, capped = guard.inspect(command, str(tmp_path), "session-1", tool)
        if reason or capped:
            acted += 1
            if not door_starts(command):
                missed.append((tool, command))
    assert not missed
    assert acted > len(REFUSED)


def test_the_installed_guard_acts_on_every_pinned_refusal(guard, tmp_path):
    passed = [c for c in REFUSED if guard.inspect(c[1], str(tmp_path), "session-1", c[0]) == (None, None)]
    assert not passed
