"""coordinator_core.bash_guards.block_symlink_escape_bash_write -- hard-deny guard for the Bash
surface against a shell write whose literal target is inside the repo, scratch, build or temp roots
but whose effective target, after following symlinks, lands outside them.

A link is followed when it already exists on disk (the sink or any parent directory; `os.path.realpath`,
lstat only) or when the same command makes it earlier (`ln -s SRC DST`, `ln -s SRC DIR/`, hard links
alike). An `ln` source spelled `$(command -v X)`, `$(which X)` or backticks is resolved in-process with
`shutil.which`; one that stays unresolvable denies only when a later sink writes through the link.
Link-following sinks (cp, tee, install, ditto, `>`) are judged at the link's destination; `mv` and
`cp --remove-destination` replace the link entry itself and are judged on the link's own path.

A literal target already outside the roots is `bump_outside_repo_write`'s concern, not this guard's.
Spawns no process. Never fails closed. Sinks come from the shared parse-only iterator, so a write made
inside a script body or `xargs` is invisible: a speedbump, not a sandbox.
"""

from __future__ import annotations

import os
import re
import shutil
import warnings
from typing import Any, Dict, List, Optional, Set, Tuple

from coordinator_core.bash_guards._command_tokenizer import (
    ResolutionConfidence,
    normalize_executable_basename,
    resolve_command_positions,
)
from coordinator_core.bash_guards._dialect import Dialect, dialect_from_tool_name
from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES
from coordinator_core.bash_guards._verdict import record_silent
from coordinator_core.bash_guards._write_bump_applicability import _all_temp_roots
from coordinator_core.bash_guards._write_bump_sink_shapes import _host_is_windows, resolve_relative
from coordinator_core.bash_guards.bump_outside_repo_write import _is_under, _iter_write_sink_candidates
from coordinator_core.machine_profile import apply_guard_level
from coordinator_core.write_guards._case_fold_path import casefold_path
from coordinator_core import request_cwd

GUARD_NAME = "block-symlink-escape-bash-write"
CLASS = "hard-deny"
MATCHERS = COMMAND_TOOL_NAMES
PRIORITY = 64

_UNRESOLVED = "__UNRESOLVED_LINK_SRC__"
_UNKNOWN = object()
_MAX_HOPS = 8
_NOFOLLOW_HEADS = frozenset({"mv"})
_LN_WORD_RE = re.compile(r"(?<![\w./\\-])ln(?=\s)")
_WHICH_SUBST_RE = re.compile(
    r"""["']?(?:\$\(\s*(?:command\s+-v|which)\s+([\w.+-]+)\s*\)|`\s*(?:command\s+-v|which)\s+([\w.+-]+)\s*`)["']?"""
)


def _key(path: str) -> str:
    return casefold_path(os.path.abspath(path))


def _substitute_which(cmd: str) -> str:
    """`$(command -v X)` / `$(which X)` / backtick forms replaced by the `shutil.which` answer, else an unresolved marker."""

    def repl(m: "re.Match[str]") -> str:
        name = m.group(1) or m.group(2)
        found = shutil.which(name)
        return found if found else "%s/%s" % (_UNRESOLVED, name)

    return _WHICH_SUBST_RE.sub(repl, cmd)


def _is_dir_operand(dst: str) -> bool:
    return dst.endswith(("/", "\\")) or os.path.isdir(dst)


def _ln_links(tokens: List[str], cwd: str) -> Dict[str, Any]:
    """`{abs(DST): abs(SRC) | _UNKNOWN}` for one `ln` segment; the source is read the way the kernel reads a link."""
    flags = [t for t in tokens[1:] if t.startswith("-") and t != "-"]
    symbolic = any(t == "--symbolic" or (not t.startswith("--") and "s" in t) for t in flags)
    operands = [t for t in tokens[1:] if not t.startswith("-") or t == "-"]
    if not operands:
        return {}
    srcs, dst_raw = (operands[:-1], operands[-1]) if len(operands) > 1 else (operands, ".")
    dst = resolve_relative(cwd, dst_raw)
    if dst is None:
        return {}
    pairs: List[Tuple[str, str]] = []
    if len(srcs) == 1 and len(operands) > 1 and not _is_dir_operand(dst):
        pairs.append((dst, srcs[0]))
    else:
        pairs.extend((os.path.join(dst, os.path.basename(s.rstrip("/\\"))), s) for s in srcs)
    out: Dict[str, Any] = {}
    for link, src in pairs:
        if src.startswith(_UNRESOLVED):
            out[link] = _UNKNOWN
            continue
        base = os.path.dirname(link) if symbolic else cwd
        resolved = resolve_relative(base, src)
        if resolved is not None:
            out[link] = resolved
    return out


def _in_command_links(cmd: str, cwd: str) -> Tuple[Dict[str, Any], Set[str]]:
    """Links the command makes (keyed by `_key`), and the raw targets of cp calls that replace rather than follow a link."""
    links: Dict[str, Any] = {}
    nofollow: Set[str] = set()
    eff = cwd
    cwd_known = True
    for rc in resolve_command_positions(cmd, preserve_windows_backslashes=_host_is_windows()):
        if rc.confidence == ResolutionConfidence.UNRESOLVED or not rc.tokens:
            continue
        head = normalize_executable_basename(rc.tokens[0])
        if rc.depth == 0 and head == "cd":
            positional = [t for t in rc.tokens[1:] if not t.startswith("-")]
            if len(positional) == 1 and "$" not in positional[0] and "`" not in positional[0]:
                nxt = resolve_relative(eff, positional[0])
                cwd_known = nxt is not None
                eff = nxt or eff
            else:
                cwd_known = False
        elif head == "ln" and cwd_known:
            for link, src in _ln_links(rc.tokens, eff).items():
                links[_key(link)] = src
        elif head == "cp" and "--remove-destination" in rc.tokens:
            nofollow.add(rc.tokens[-1])
    return links, nofollow


def _walk_chain(path: str) -> List[str]:
    """`path` and its ancestors, shallowest first."""
    chain = [path]
    while True:
        parent = os.path.dirname(chain[-1])
        if parent == chain[-1]:
            return chain[::-1]
        chain.append(parent)


def _effective_target(sink: str, follow: bool, links: Dict[str, Any]) -> Any:
    """Where a write to `sink` lands after in-command links, then on-disk links; `_UNKNOWN` when a link source is unresolvable."""
    cur = os.path.abspath(sink)
    for _ in range(_MAX_HOPS):
        for prefix in _walk_chain(cur):
            if prefix == cur and not follow:
                continue
            if _key(prefix) in links:
                src = links[_key(prefix)]
                if src is _UNKNOWN:
                    return _UNKNOWN
                rest = os.path.relpath(cur, prefix)
                cur = os.path.abspath(src if rest == "." else os.path.join(src, rest))
                break
        else:
            break
    if follow:
        return os.path.realpath(cur)
    return os.path.join(os.path.realpath(os.path.dirname(cur)), os.path.basename(cur))


def _git_root(cwd: str) -> Optional[str]:
    """Nearest ancestor of `cwd` holding a `.git` entry (dir or worktree file); stats only."""
    for d in reversed(_walk_chain(os.path.abspath(cwd))):
        if os.path.exists(os.path.join(d, ".git")):
            return d
    return None


def _shared_roots() -> List[str]:
    """scratch_root, build_root and the shared temp-root set."""
    from coordinator_core import temp_layout

    roots: List[str] = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for getter in (temp_layout.scratch_root, temp_layout.build_root):
            try:
                roots.append(str(getter()))
            except Exception:
                continue
    roots.extend(_all_temp_roots())
    return roots


def _root_spellings(roots: List[str]) -> Tuple[List[str], List[str]]:
    """(literal spellings, realpath spellings) of each root, casefolded."""
    literal = [casefold_path(os.path.abspath(r)) for r in roots if r]
    real = [casefold_path(os.path.realpath(r)) for r in roots if r]
    return literal + real, real


def _inside(path_cf: str, roots_cf: List[str]) -> bool:
    return any(_is_under(path_cf, r) for r in roots_cf)


def _deny(literal: str, landing: Any) -> Any:
    """The deny record; a non-strict guard level returns the leveled envelope instead."""
    from coordinator_core.guard_messages.alternative_record import AdaptableOffer, AlternativeRecord, Audience
    from coordinator_core.guard_messages.render import render

    where = "a path it cannot resolve" if landing is _UNKNOWN else landing
    summary = "%s is a symlink path to %s, outside repo/scratch." % (
        literal,
        where,
    )
    offer = "copy it (`shutil.copy2` or `cp` to a new file); never symlink it and write through"
    record = AlternativeRecord(
        verdict_kind="deny",
        guard_name=GUARD_NAME,
        summary=summary,
        em_text=summary + " Instead: " + offer,
        members=(AdaptableOffer(template=offer, what_to_adapt="the file to fake"),),
    )
    envelope = render(record, Audience.EM)
    leveled = apply_guard_level(GUARD_NAME, envelope)
    return record if leveled == envelope else leveled


def check(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    try:
        tool_name = payload.get("tool_name") or ""
        if tool_name not in MATCHERS:
            return None
        if dialect_from_tool_name(tool_name) is Dialect.POWERSHELL:
            record_silent(GUARD_NAME, "PowerShell write sinks and links are not parsed")
            return None
        tool_input = payload.get("tool_input") or {}
        cmd = (tool_input.get("command") if isinstance(tool_input, dict) else None) or ""
        if not cmd:
            return None
        cwd = payload.get("cwd") or request_cwd.current()
        cmd = _substitute_which(cmd.replace("\r", ""))
        candidates = list(_iter_write_sink_candidates(cmd, cwd))
        if not candidates:
            return None
        has_ln = bool(_LN_WORD_RE.search(cmd))
        if not has_ln and all(os.path.realpath(t) == os.path.abspath(t) for t, _h, _r in candidates):
            return None
        needs_walk = has_ln or "--remove-destination" in cmd
        links, nofollow = _in_command_links(cmd, cwd) if needs_walk else ({}, set())
        root = _git_root(cwd)
        literal_roots, real_roots = _root_spellings(([root] if root else []) + _shared_roots())
        for target, head, raw in candidates:
            if not _inside(casefold_path(os.path.abspath(target)), literal_roots):
                continue
            follow = head not in _NOFOLLOW_HEADS and raw not in nofollow
            landing = _effective_target(target, follow, links)
            if landing is _UNKNOWN or not _inside(casefold_path(landing), real_roots):
                return _deny(os.path.abspath(target), landing)
        return None
    except Exception:
        return None
