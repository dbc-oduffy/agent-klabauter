"""Git argument, path and branch resolution for the push checks."""

from __future__ import annotations
import os
import re
from typing import List, Optional
from coordinator_core.bash_guards._command_tokenizer import token_matches_binary
from coordinator_core.bash_guards._rewrite_support import _GIT_GLOBAL_OPT_WITH_ARG
from coordinator_core import request_cwd

_PUSH_OPT_WITH_ARG = frozenset({"-o", "--push-option", "--repo", "--receive-pack", "--exec"})
_PUSH_DELETE_FLAGS = frozenset({"-d", "--delete"})


def _git_argv(tokens: List[str]) -> Optional[tuple]:
    """`(subcommand, args, c_dirs)` past git's global options, else None."""
    if len(tokens) < 2 or not token_matches_binary(tokens[0], "git"):
        return None
    i = 1
    c_dirs: List[str] = []
    while i < len(tokens) and tokens[i].startswith("-"):
        opt = tokens[i]
        if opt == "-C" and i + 1 < len(tokens):
            c_dirs.append(tokens[i + 1])
            i += 2
        elif opt in _GIT_GLOBAL_OPT_WITH_ARG:
            i += 2
        else:
            i += 1
    if i >= len(tokens):
        return None
    return tokens[i], tokens[i + 1:], c_dirs


_COMMAND_ENDS = frozenset({"|", "||", "&&", ";", "&"})
_QUOTED_RE = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"", re.S)
_REDIRECT_RE = re.compile(r"^(?:\d*|&)(?:>>?|<)&?")


def _push_positional(args: List[str]) -> List[str]:
    positional: List[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok in _COMMAND_ENDS:
            break
        redirect = _REDIRECT_RE.match(tok)
        if redirect is not None:
            # A bare operator (`>`, `2>`) takes the next token as its target.
            i += 2 if redirect.end() == len(tok) else 1
            continue
        if tok in _PUSH_OPT_WITH_ARG:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        positional.append(tok)
        i += 1
    return positional


def _head_branch(git_root: Optional[str]) -> Optional[str]:
    if not git_root:
        return None
    try:
        from coordinator_core.git.git_dir import resolve_git_dir

        with open(os.path.join(str(resolve_git_dir(git_root)), "HEAD"), encoding="utf-8") as fh:
            text = fh.read().strip()
    except Exception:  # noqa: BLE001 -- unreadable HEAD allows
        return None
    m = re.match(r"^ref:\s*refs/heads/(.+)$", text)
    return m.group(1) if m else None


def _git_root(cwd: Optional[str], c_dirs: List[str]) -> Optional[str]:
    from coordinator_core.subagent_sandbox.engine import resolve_git_root_cheap

    from coordinator_core.bash_guards._write_bump_sink_shapes import translate_msys_path

    def _native(p: str) -> str:
        translated = translate_msys_path(p)
        return p if translated is None else translated

    start = _native(cwd or request_cwd.current())
    for d in (_native(d) for d in c_dirs):
        start = d if os.path.isabs(d) else os.path.join(start, d)
    return resolve_git_root_cheap(start)


def _cd_target(cwd: Optional[str], args: List[str]) -> Optional[str]:
    """The directory `cd <args>` enters from `cwd`; `cwd` unchanged when the target is not
    one literal path."""
    positional = [a for a in args if not a.startswith("-")]
    if len(positional) != 1 or "$" in positional[0] or "`" in positional[0] or positional[0] == "~":
        return cwd
    from coordinator_core.bash_guards._write_bump_sink_shapes import translate_msys_path

    target = translate_msys_path(positional[0]) or positional[0]
    return target if os.path.isabs(target) else os.path.join(cwd or request_cwd.current(), target)
