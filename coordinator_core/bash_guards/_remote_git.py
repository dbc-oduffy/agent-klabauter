"""Git argv sent through ssh. The remote cwd and refs are never local evidence."""

from __future__ import annotations

import re
from collections.abc import Iterator

from coordinator_core.bash_guards._ps_blocks import open_blocks
from coordinator_core.bash_guards.block_subagent_destructive_action import _real_git_subcommand
from coordinator_core.protected_rm_target import (
    _MAX_COMMAND, _POSIX_SHELLS, _PS_HOSTS, _nested_command, _quoted_segments, _verb_and_args,
)
from coordinator_core.remote_rm_target import _MAX_DEPTH, _heredocs, _reads_script, _ssh, _SSH_RE

_PIPED_HERE_STRING_RE = re.compile(r"@(['\"])\r?\n(.*?)\r?\n\1@\s*\|\s*([^\n]*)", re.DOTALL)


def _command(words: list[str]) -> tuple[str, list[str]]:
    return _verb_and_args(words[1:] if words[:1] in (["("], [")"]) else words)


def local_segment(segment: str) -> str:
    """Keep local lines after an ssh call, even when the local splitter kept a newline."""
    if len(segment) > _MAX_COMMAND or not _SSH_RE.search(segment):
        return segment
    return "\n".join(
        line for line in segment.split("\n")
        if _command(_quoted_segments(line)[0])[0] != "ssh"
    )


def _here_strings(text: str) -> tuple[str, list[tuple[str, str]]]:
    """`text` without the PowerShell here-strings piped into a command, and (that command, body) for each."""
    found: list[tuple[str, str]] = []

    def take(match: re.Match[str]) -> str:
        found.append((match[3], match[2]))
        return "echo | " + match[3]

    return _PIPED_HERE_STRING_RE.sub(take, text), found


def remote_git_commands(cmd: str, *, remote: bool = False, depth: int = 0) -> Iterator[tuple[str, list[str]]]:
    """Read only executable positions. Unknown command strings stay unknown."""
    if depth > _MAX_DEPTH or len(cmd) > _MAX_COMMAND or (not remote and not _SSH_RE.search(cmd)):
        return
    if remote:
        cmd = open_blocks(cmd)
    text, docs = _heredocs(cmd)
    if not remote:
        text, piped = _here_strings(text)
        docs += piped
    for intro, body in docs:
        for words in _quoted_segments(intro):
            verb, args = _command(words)
            if verb == "ssh":
                target = _ssh(args)
                if target and _reads_script(target.words):
                    yield from remote_git_commands(body, remote=True, depth=depth + 1)
                    break
            elif remote and verb in _POSIX_SHELLS | _PS_HOSTS and _reads_script(words):
                yield from remote_git_commands(body, remote=True, depth=depth + 1)
                break

    previous = ""
    separators: list[tuple[str, int]] = []
    segments = _quoted_segments(text, separators=separators)
    for words, (separator, _) in zip(segments, separators):
        verb, args = _command([w.replace("\x00$", "$") for w in words])
        if verb == "ssh":
            target = _ssh(args)
            if target:
                sent = " ".join(target.words)
                script = target.script if target.script is not None else previous if separator == "|" else ""
                if script and _reads_script(target.words):
                    sent += "\n" + script
                yield from remote_git_commands(sent, remote=True, depth=depth + 1)
        elif verb in _POSIX_SHELLS or verb in _PS_HOSTS:
            nested = _nested_command(verb, args)
            if nested:
                yield from remote_git_commands(nested, remote=remote, depth=depth + 1)
        elif remote and verb == "git":
            subcommand, ambiguous, rest = _real_git_subcommand(args)
            if subcommand and not ambiguous:
                yield subcommand, rest
        previous = ""
        if verb == "echo":
            previous = " ".join(args)
        elif verb == "printf" and args:
            if args[0] in ("%s", r"%s\n"):
                previous = ("\n" if args[0].endswith("n") else "").join(args[1:])
            elif len(args) == 1:
                previous = args[0]
