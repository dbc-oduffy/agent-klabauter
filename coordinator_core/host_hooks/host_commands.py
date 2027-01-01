"""The host's last check when a warm command verdict is missing."""
from __future__ import annotations

import re

from coordinator_core.hooks._irreversible_shapes import _forms


def _sources(command: str):
    """Keep stdin for a shell, and the expansions of an unquoted data heredoc."""
    if "<<" not in command:
        yield command
        return
    from coordinator_core.bash_guards._dc_shell_text import (
        _HEREDOC_OPEN_RE, _classify_heredoc_intro, _closed_substitutions, _heredoc_body_has_spawn_indicator,
    )
    from coordinator_core.protected_rm_target import _POSIX_SHELLS, _PS_HOSTS, _quoted_segments, _verb_and_args

    lines = iter(command.replace("\r\n", "\n").replace("\\\n", " ").split("\n"))
    script = []
    for line in lines:
        script.append(line)
        match = _HEREDOC_OPEN_RE.search(line)
        if not match:
            continue
        if _HEREDOC_OPEN_RE.search(line, match.end()):
            raise ValueError("ambiguous heredoc")
        tag = match[2]
        end = tag.strip("'\"\\")
        body = []
        for part in lines:
            if (part.lstrip("\t") if match[1] else part) == end:
                break
            body.append(part)
        else:
            raise ValueError("missing heredoc delimiter")
        text = "\n".join(body)
        prefix = line[:match.start()]
        kind = _classify_heredoc_intro(prefix, line)
        # Trap: in 'cd dir && ssh host <<EOF', ssh is the consumer, not cd.
        consumer, _ = _verb_and_args(_quoted_segments(prefix)[-1])
        if kind == "shell" or consumer in _POSIX_SHELLS | _PS_HOSTS | {"ssh"}:
            yield text
        elif (not consumer or consumer.startswith("$") or kind == "unknown" or "|" in line
              or (kind == "scriptable" and _heredoc_body_has_spawn_indicator(body, consumer))):
            raise ValueError("unknown heredoc consumer")
        elif tag[0] not in "'\"\\":
            yield from _closed_substitutions(text, body=True)
    yield "\n".join(script)


# Only compare escapes in command words. Paths and option values still use the
# shared tokenizer's original Windows spelling.
_BASH_ESCAPE = re.compile(r"""'[^']*'|"(?:[^"\\]|\\.)*"|\\(.)""")
_PS_ESCAPE = re.compile(r"'(?:[^']|'')*'|`(.)")


def _git_index(args):
    from coordinator_core.hooks._unjudged_work_loss import _GIT_VALUE_OPTIONS

    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in _GIT_VALUE_OPTIONS else 1
    return i


def _compare_git(raw, compared):
    if len(raw) != len(compared):
        return raw
    i = _git_index(compared)
    if i >= len(raw) or compared[i] not in ("push", "branch", "stash"):
        return raw
    from coordinator_core.hooks._unjudged_work_loss import _GIT_VALUE_OPTIONS

    result = raw[:]
    j = 0
    while j < i:
        # A global flag can itself be escaped. Never normalize its argument.
        flag, sep, _ = compared[j].partition("=")
        result[j] = flag + sep + raw[j].partition("=")[2]
        j += 2 if flag in _GIT_VALUE_OPTIONS and not sep else 1
    result[i] = compared[i]
    if result[i] == "stash":
        if i + 1 < len(raw) and compared[i + 1] in ("drop", "clear"):
            result[i + 1] = compared[i + 1]
        return result
    remote = True
    for j in range(i + 1, len(raw)):
        word = compared[j]
        if word.startswith("-"):
            result[j] = word
        elif result[i] == "push":
            if remote:
                remote = False
            else:
                result[j] = word
    return result


def _calls(source, powershell):
    from coordinator_core.hooks._unjudged_work_loss import commands

    parsed = list(commands(source, powershell))
    if ("`" if powershell else "\\") not in source:
        return parsed

    def join(match):
        c = match[1]
        if c and (c.isascii() and c.isalnum() or c in "-+./:_") and not (powershell and c in "0abefnrtv"):
            return c
        return match[0]

    comparison = (_PS_ESCAPE if powershell else _BASH_ESCAPE).sub(join, source)
    if comparison != source:
        normal = list(commands(comparison, powershell))
        if len(normal) == len(parsed):
            for i, (verb, args) in enumerate(normal):
                if verb == "git":
                    parsed[i] = verb, _compare_git(parsed[i][1], args)
    return parsed


def calls(command: str, powershell: bool = False):
    """Executable positions only. None means the original closed-list scan must decide."""
    try:
        from coordinator_core.hooks._unjudged_work_loss import _MAX_COMMAND

        if len(command) <= _MAX_COMMAND:
            return [call for source in _sources(command) for call in _calls(source, powershell)]
    except Exception:
        pass
    return None


def stash_questions(payload, command):
    """Keep the raw guard verdict. Ask separately about each split stash verb or action."""
    import shlex
    from coordinator_core.hooks._unjudged_work_loss import commands

    ps = payload.get("tool_name") == "PowerShell"
    parsed = calls(command, ps)
    if not parsed:
        return
    # The tokenizer keeps escapes but joins quote fragments. Mark only joins
    # between word characters on a comparison copy, never on the question.
    marked = re.sub(r"""(?<=\w)(['"]+)(?=\w)""", r"\1_", command)
    spelled = [args for source in _sources(marked) for _, args in commands(source, ps)]
    if len(spelled) != len(parsed):
        return
    for (verb, args), original in zip(parsed, spelled):
        if verb != "git":
            continue
        i = _git_index(args)
        action = args[i:i + 2]
        if action not in (["stash", "drop"], ["stash", "clear"]) or action == original[i:i + 2]:
            continue
        text = shlex.join(["git", *args])
        yield {**payload, "tool_input": {**payload["tool_input"], "command": text}}


def _parsed_forms(invocations):
    from coordinator_core.hooks._unjudged_work_loss import _flags

    for verb, args in invocations:
        if verb == "git":
            i = _git_index(args)
            if i >= len(args):
                continue
            name, tail = args[i], args[i + 1:]
            if name == "push":
                yield "git push"
            elif name == "stash" and tail and tail[0] in ("drop", "clear"):
                yield "git stash " + tail[0]
            elif name == "branch":
                flags, _ = _flags(tail)
                if "D" in flags or (flags & {"d", "--delete"} and flags & {"f", "--force"}):
                    yield "git branch -D"
        elif verb == "gh" and args[:2] in (["pr", "merge"], ["release", "create"]):
            yield "gh " + " ".join(args[:2])
        elif verb == "p4":
            from coordinator_core.bash_guards.p4_verb_fence import _p4_verb_and_args

            call = _p4_verb_and_args(args)
            if call is None:
                raise ValueError("ambiguous p4 arguments")
            if call[0].lower() in ("submit", "shelve"):
                yield "p4 " + call[0].lower()


def forms(command: str, powershell: bool = False):
    invocations = calls(command, powershell)
    if invocations is not None:
        try:
            return tuple(_parsed_forms(invocations))
        except Exception:
            pass
    return tuple(_forms(command))


def host_refusal(forms, env: dict | None, *, push_judged: bool, cold_ran: bool = False) -> str | None:
    """A working local chain still lacks branch reachability. Only the backstop judges a push."""
    for form in forms:
        if form == "git branch -D":
            if isinstance(env, dict) and env.get("COORDINATOR_ALLOW_ORPHAN") == "1":
                continue
            return ("Engine not reachable. Use git branch -d for a merged branch, "
                    "or run it again when the engine answers.")
        if form == "git push":
            if push_judged:
                continue
        elif cold_ran:
            continue
        return f"{form} could not be checked. Run it again."
    return None
