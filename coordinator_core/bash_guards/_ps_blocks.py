"""PowerShell deletes in the spelling the recursive-delete walker already judges.

`local_spelling` opens the script blocks that run here and writes a delete fed by `Get-ChildItem P -Recurse` as the
recursive delete it is. `remote_spelling` writes a block for another computer as the ssh command it equals.
Text only: a quoted or commented form stays quoted or commented, so it is still no command."""

from __future__ import annotations

import re
from typing import Iterator, List, Optional, Tuple

from coordinator_core.protected_rm_target import (
    _MAX_COMMAND, _PS_HOSTS, _narrows, _nested_command, _ps_recurse_flag, _quoted_segments,
    _verb_and_args,
)

_HEAD = r"(?<![\w.$/\\-])"
_KEYWORD_BLOCK_RE = re.compile(
    _HEAD + r"(?:try|finally|else|do|begin|process|end|(?:catch|trap)(?:\s*\[[^\]\n]*\],?)*|function\s+[\w:-]+)\s*\{", re.I)
_COMMAND_BLOCK_RE = re.compile(
    _HEAD + r"(?P<verb>invoke-command|icm|start-job|sajb|start-threadjob|measure-command)\b"
    r"(?P<options>(?:`\r?\n|[^;|&{}\n])*)\{", re.I)
_FED_DELETE_RE = re.compile(
    _HEAD + r"(?P<list>get-childitem|gci|dir|ls)\b(?P<options>[^|;&\n{}]*)\|\s*"
    r"(?P<verb>remove-item|ri|rmdir|rd|rm|del|erase)\b(?P<rest>[^|;&\n{})]*)", re.I)
_REMOTE_PARAMS = ("-computername", "-session", "-hostname", "-vmname", "-vmid", "-containerid", "-connectionuri", "-sshconnection")
_SWITCHES = ("-asjob", "-hidecomputername", "-nonewscope", "-indisconnectedsession", "-enablenetworkaccess",
             "-runasadministrator", "-remotedebug", "-usessl", "-sshtransport", "-allowredirection", "-scriptblock")
_NARROWING = ("-filter", "-include", "-exclude")
_TAG = "COORDINATOR_PS_BLOCK"


def open_blocks(cmd: str) -> str:
    """`cmd` with the head of each script block that runs at once, here, turned into a command separator."""
    if "{" not in cmd:
        return cmd
    cmd = _COMMAND_BLOCK_RE.sub(lambda m: m[0] if _other_computer(m) else " ; ", cmd)
    return _KEYWORD_BLOCK_RE.sub(" ; ", cmd)


def _words(text: str) -> List[str]:
    return [word for segment in _quoted_segments(text) for word in segment]


def _host(options: str) -> Optional[str]:
    """The other computer that `Invoke-Command` options name, else None."""
    words, at = _words(options), 0
    while at < len(words):
        word = words[at]
        name, colon, value = word.partition(":")
        name = name.lower()
        at += 1
        if not name.startswith("-"):
            return re.sub(r"[^\w.-]", "", word) or "computer"
        if name == "-cn" or (len(name) > 2 and any(p.startswith(name) for p in _REMOTE_PARAMS)):
            return re.sub(r"[^\w.-]", "", value if colon else "".join(words[at : at + 1])) or "computer"
        if not colon and not any(s.startswith(name) for s in _SWITCHES):
            at += 1
    return None


def _block_end(cmd: str, at: int) -> int:
    """The index of the brace that closes the block whose text starts at `at`; the end of `cmd` when none does."""
    depth, quote = 1, ""
    for i in range(at, len(cmd)):
        c = cmd[i]
        if quote:
            quote = "" if c == quote else quote
        elif c in "\"'":
            quote = c
        elif c in "{}":
            depth += 1 if c == "{" else -1
            if not depth:
                return i
    return len(cmd)


def _other_computer(match: "re.Match[str]") -> Optional[Tuple[str, int]]:
    """(host, end of the block) when the block runs on another computer. Its options may follow the block."""
    if match["verb"].lower() not in ("invoke-command", "icm"):
        return None
    cmd, end = match.string, _block_end(match.string, match.end())
    after = re.match(r"[^;|&{}()\n\"]*", cmd[end + 1 :])
    host = _host(match["options"]) or _host(after[0] if after else "")
    return (host, end) if host else None


def _deletes_all(match: "re.Match[str]") -> bool:
    """The listing recurses, no name test narrows it, and what it feeds is a delete."""
    listed = _words(match["options"])
    shortest = 2 if match["list"].lower() in ("get-childitem", "gci") else 4
    recursive = False
    for at, word in enumerate(listed):
        name, colon, value = word.lower().partition(":")
        if value != "$false" and len(name) >= shortest and "-recurse".startswith(name):
            recursive = True
        param = next((p for p in _NARROWING if len(name) > 2 and p.startswith(name)), "")
        if param and (param == "-exclude" or _narrows(param, value if colon else "".join(listed[at + 1 : at + 2]))):
            return False
    return recursive


def _as_recursive(match: "re.Match[str]") -> str:
    # A closing brace is no operand of the delete.
    end = " ; " if match.string.startswith("}", match.end()) else ""
    if _ps_recurse_flag(match["rest"].split()) or not _deletes_all(match):
        return match[0] + end
    at = match.end("verb") - match.start()
    return match[0][:at] + " -Recurse" + match[0][at:] + end


def _written_out(match: "re.Match[str]") -> str:
    """The same delete with the listed folder as its operand: the judge of another box reads no pipeline."""
    if not (_ps_recurse_flag(match["rest"].split()) or _deletes_all(match)):
        return match[0]
    return f"Remove-Item -Recurse {match['options']} {match['rest']} ; "


def local_spelling(cmd: str) -> Optional[str]:
    """`cmd` as the delete walker reads it, None when it already reads it so."""
    if len(cmd) > _MAX_COMMAND:
        return None
    opened = open_blocks(cmd)
    if "|" in opened:
        opened = _FED_DELETE_RE.sub(_as_recursive, opened)
    return opened if opened != cmd else None


def _command_starts(cmd: str) -> Iterator["re.Match[str]"]:
    """The command blocks outside quotes and comments."""
    blocks = list(_COMMAND_BLOCK_RE.finditer(cmd))
    quote, at = "", 0
    for match in blocks:
        while at < match.start():
            c = cmd[at]
            if quote:
                quote = "" if c == quote else quote
            elif c in "\"'":
                quote = c
            elif c == "#" and (not at or cmd[at - 1] in " \t\r\n;|&(){}"):
                at = cmd.find("\n", at)
                if at < 0:
                    return
                continue
            at += 1
        if not quote and at == match.start():
            yield match


def remote_spelling(cmd: str, depth: int = 0) -> Optional[str]:
    """The ssh commands that the `Invoke-Command` blocks for another computer in `cmd` equal, None without one."""
    if len(cmd) > _MAX_COMMAND or depth > 3 or not _COMMAND_BLOCK_RE.search(cmd):
        return None
    found: List[str] = []
    for match in _command_starts(cmd):
        other = _other_computer(match)
        if other:
            body = open_blocks(cmd[match.end() : other[1]])
            found.append(f"ssh {other[0]} powershell <<'{_TAG}'\n{_FED_DELETE_RE.sub(_written_out, body)}\n{_TAG}")
    for words in _quoted_segments(cmd):
        verb, args = _verb_and_args(words)
        nested = _nested_command(verb, args) if verb in _PS_HOSTS else None
        inner = remote_spelling(nested, depth + 1) if nested else None
        if inner:
            found.append(inner)
    return "\n".join(found) or None
