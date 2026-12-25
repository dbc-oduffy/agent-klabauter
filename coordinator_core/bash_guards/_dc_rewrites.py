"""Bash command rewrites and checks for unbounded find."""

from __future__ import annotations

import posixpath
import re
import shlex
from typing import Any, Dict, List, Optional
from coordinator_core.bash_guards._command_tokenizer import (
    exceeds_tokenizable_ceiling,
    segments_from_tokens_with_pipe_flag as _bt_segments_from_tokens_with_pipe_flag,
    token_matches_binary as _bt_token_matches_binary,
)
from coordinator_core.bash_guards._dialect import Dialect, dialect_from_tool_name
from coordinator_core.bash_guards._dc_shell_text import (
    _join_backslash_newlines,
    _shell_c_unwrap_payloads,
    _strip_q,
    _word_present,
)
from coordinator_core.bash_guards._dc_blanket_add import _awk_quote_aware_split
from coordinator_core.bash_guards._rewrite_support import (
    _GREP_FAMILY_BINARIES_BT,
    _alt_record,
    _bt_grep_flags_and_operands,
    _bt_grep_python_rewrite,
    _bt_python3_invocation,
    _crlf_strip,
    _offer,
    _override,
    _example_retrieval_repo_hint,
)
from coordinator_core.bash_guards._shape_classifier import (
    Shape as _BT_Shape,
    classify_command as _bt_classify_command,
)
from coordinator_core import request_cwd
from coordinator_core.bash_guards.destructive_rm_support import protected_find_start


# ---------------------------------------------------------------------------
# 12-16. BX-16 -- rewrite seam generalised from cd-over-git to bash-over-op
# (docs/plans/2026-07-29-windows-viability-stop-the-spawn-storms.md).
#
# Each check here only returns an auto-rewrite (allow + updatedInput), an
# advisory (allow + additionalContext), or None -- never `_deny`. Detection is
# tokenizer-based (`_shape_classifier.classify_command`;
# `_command_tokenizer.tokenize_full_command` for cat-heredoc),
# never regex over raw command text.
# ---------------------------------------------------------------------------


def check_find_exec_rewrite(
    cmd: str,
    session_id: str = "",
    payload: Optional[Dict[str, Any]] = None,
    git_root: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """BX-16 shape 1 (flagship) -- `find ... -exec <binary> {} ;` forks ONE
    CHILD PROCESS PER MATCH, which is the exact mechanism behind the
    founding incident's 879-process stall on Windows (DoE
    ``state/plan-sidecars/2026-07-28-bash-tax-negative-space.md``).

    Two shapes reach this check. The `-exec` family is parsed by
    `_bt_parse_find_exec_segment`, which requires a literal `-exec` token.
    The `for f in $(find ...); do <binary> "$f"; done` sibling carries no
    such token and is parsed separately by `_bt_parse_for_loop_find` (C5)
    -- ONE canonical shape, not a general loop-body parser: general
    command-substitution and loop-body rewriting stays
    `guard_grep_via_bash._substitutable_rewrite`'s job, and this does not
    duplicate it.

    Auto-rewrites to a single `python3 -c` process (zero per-match forks)
    when the exec'd verb is translatable (rm/cat/wc -l); otherwise advises
    with a generic os.walk skeleton rather than guessing at an arbitrary
    binary's semantics. Never denies -- see this section's module comment.

    shell-doc-ok: the spelling above is the real bash command shape this
    check matches; re-rendering it would leave the docstring unable to name
    what it detects.
    """
    from coordinator_core.bash_guards.find_exec_rewrite import (
        check_find_exec_rewrite as _impl,
    )

    return _impl(cmd, session_id, payload, git_root)


_BARE_PY_ENV_ASSIGN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
#: PowerShell text that arrives under the `Bash` name (a host that names every shell so).
_PS_ASSIGN_RE = re.compile(r"\$[A-Za-z_][\w:]*=")
_BARE_PY_KEYWORDS = frozenset(("!", "if", "then", "elif", "else", "while", "until", "do", "time"))
_BARE_PY_WORD_STOPS = " \t\r\n|&;<>()"


def _bare_py_word_end(cmd: str, i: int) -> int:
    """End index of the shell word starting at ``i``: stops at unquoted
    whitespace or an operator character, honouring quotes and backslashes."""
    n = len(cmd)
    j = i
    while j < n:
        c = cmd[j]
        if c in _BARE_PY_WORD_STOPS:
            break
        if c == "\\":
            j += 2
            continue
        if c == "'":
            close = cmd.find(c, j + 1)
            j = n if close < 0 else close + 1
            continue
        if c == '"':
            j += 1
            while j < n and cmd[j] != '"':
                j += 2 if cmd[j] == "\\" else 1
            j += 1
            continue
        j += 1
    return min(j, n)


def _bare_py_past_paren(cmd: str, i: int) -> int:
    """Index after the unquoted `)` that closes the list opened just before ``i``, or the end."""
    n, depth = len(cmd), 1
    while i < n and depth:
        c = cmd[i]
        if c in "()":
            depth += 1 if c == "(" else -1
        if c in _BARE_PY_WORD_STOPS:
            i += 1
        else:
            i = max(_bare_py_word_end(cmd, i), i + 1)
    return i


def _bare_py_past_pattern(cmd: str, i: int) -> int:
    """Index after a `case` pattern and its `)`; after `esac`, when no further pattern follows."""
    n = len(cmd)
    while i < n:
        c = cmd[i]
        if c == ")":
            return i + 1
        if c in _BARE_PY_WORD_STOPS:
            i += 1
            continue
        end = max(_bare_py_word_end(cmd, i), i + 1)
        if cmd[i:end] == "esac":
            return end
        i = end
    return n


def _bare_py_insert_points(cmd: str) -> List[int]:
    """Offsets of every command word that is a bare ``*.py`` path (no
    interpreter ahead of it). Text scan only: a heredoc command is declined
    whole, since a body line is not a command. Array elements (`a=(x.py)`) and
    `case` patterns (`x.py)`) are words, not commands."""
    if "<<" in cmd:
        return []
    n = len(cmd)
    points: List[int] = []
    cmd_pos = True
    skip_word = False
    awaits_in = False
    cases = 0
    i = 0
    while i < n:
        c = cmd[i]
        if cases and c == ";" and cmd[i + 1 : i + 2] in (";", "&"):
            i = _bare_py_past_pattern(cmd, i + 2 + (cmd[i + 2 : i + 3] == "&"))
            if cmd[i - 1 : i] != ")":
                cases -= 1
                cmd_pos = False
            else:
                cmd_pos = True
        elif c == "(" and i and cmd[i - 1] in "=@":
            i = _bare_py_past_paren(cmd, i + 1)
            cmd_pos = False
        elif c in " \t\r":
            i += 1
        elif c == "\\" and i + 1 < n and cmd[i + 1] == "\n":
            i += 2
        elif c == "#":
            nl = cmd.find("\n", i)
            i = n if nl < 0 else nl
        elif c in "|&;\n(":
            cmd_pos = True
            skip_word = False
            i += 1
        elif c == ")":
            cmd_pos = False
            i += 1
        elif c in "<>":
            while i < n and cmd[i] in "<>&":
                i += 1
            skip_word = True
        else:
            end = _bare_py_word_end(cmd, i)
            if end <= i:
                end = i + 1
            word = cmd[i:end]
            if skip_word:
                skip_word = False
            elif awaits_in and word == "in":
                awaits_in = False
                cases += 1
                end = _bare_py_past_pattern(cmd, end)
                cmd_pos = True
            elif cmd_pos and word == "case":
                awaits_in, cmd_pos = True, False
            elif cmd_pos:
                if _PS_ASSIGN_RE.match(word):
                    cmd_pos = False
                elif _BARE_PY_ENV_ASSIGN_RE.match(word) or word in _BARE_PY_KEYWORDS or word == "{":
                    pass
                else:
                    cmd_pos = False
                    if word.rstrip("'\"").lower().endswith(".py") and len(word.strip("'\"")) > 3:
                        points.append(i)
            i = end
    return points


def _bare_py_command_word_rewrite(
    cmd: str, payload: Optional[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """Rewrite a command word that is a bare ``*.py`` path to run under the
    resolved python interpreter, or None. A shebang-less script run directly
    makes bash take the ENOEXEC fallback and read the Python as shell text,
    which under the Claude bash wrapper re-invokes itself without bound.
    Advisory-only (allow + updatedInput), spawns nothing, never denies; a
    segment already led by an interpreter or wrapper word is left alone, and so
    is all PowerShell text: no ENOEXEC fallback there, and a leading `'x.py'` or
    `$s='x.py'` is a value."""
    if dialect_from_tool_name((payload or {}).get("tool_name")) is Dialect.POWERSHELL:
        return None
    points = _bare_py_insert_points(cmd)
    if not points:
        return None
    interp = _bt_python3_invocation()
    out = cmd
    for at in reversed(points):
        out = out[:at] + interp + " " + out[at:]
    if exceeds_tokenizable_ceiling(out):
        return None
    text = (
        "Auto-rewritten: a .py path as the command word runs as shell text "
        "when the file has no shebang. It now runs as '%s <script>'." % interp
    )
    return _alt_record(
        "rewrite", "bare-py-command-word-rewrite", text, (),
        report="the script you need run as written", authorize="the bare script path",
        updated_input={"command": out},
        em_text=text,
    )


def check_grep_via_bash_rewrite(
    cmd: str,
    session_id: str = "",
    payload: Optional[Dict[str, Any]] = None,
    git_root: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """BX-16 shape 2 -- `grep`-via-Bash (50.9% of measured forks, the
    single largest shape). Auto-rewrites a "substitutable residue" grep
    invocation (see `_GREP_SUBSTITUTABLE_SHORT_FLAGS`) into a single
    `python3 -c os.walk`/`re` process; falls through to `None` for anything
    piped, composed, or carrying an unrecognized flag -- BX-6 owns the
    Windows deny policy for THAT residue, this row only owns the rewrite
    target. Never denies.

    Also hosts the bare ``*.py`` command-word rewrite (host-independent,
    registered under this entry's Bash matcher): it runs first and is not
    disarmed by this entry's grep override.
    """
    if not cmd:
        return None
    cmd = _crlf_strip(cmd)
    bare_py = _bare_py_command_word_rewrite(cmd, payload)
    if bare_py is not None:
        return bare_py
    if _override("COORDINATOR_ALLOW_GREP_VIA_BASH", payload=payload):
        return None
    classification = _bt_classify_command(cmd)
    if classification.tokens is None:
        return None
    if not classification.has_shape(_BT_Shape.GREP_VIA_BASH):
        return None
    segments = _bt_segments_from_tokens_with_pipe_flag(classification.tokens)
    if len(segments) != 1:
        return None  # a composed/piped command is left to BX-6, not rewritten here
    tokens, pipe_before = segments[0]
    if pipe_before or not tokens:
        return None  # `... | grep ...` -- the upstream command already did work
    if not any(_bt_token_matches_binary(tokens[0], b) for b in _GREP_FAMILY_BINARIES_BT):
        return None
    rag_hint = _example_retrieval_repo_hint(payload) if (payload or {}).get("cwd") else ""
    if rag_hint:
        return _alt_record(
            "advisory", "grep-via-bash-rewrite",
            rag_hint,
            (_offer("project-rag semantic search ...", "the query"),),
            em_text=rag_hint,
        )
    parsed = _bt_grep_flags_and_operands(tokens)
    if parsed is None:
        return None
    # Decline when the rewrite cannot be re-split into argv or its `python3 -c`
    # script does not compile: it would replace a working command with a broken one.
    try:
        rewrite = _bt_grep_python_rewrite(parsed)
        if exceeds_tokenizable_ceiling(rewrite):
            return None
        compile(shlex.split(rewrite)[-1], "<grep-rewrite>", "exec")
    except (SyntaxError, ValueError, KeyError, TypeError, IndexError):
        return None
    # invariant: the python rewrite is not host-grep-equivalent on anchored
    # alternation, so this one line names that fact. It carries no command
    # instance, so the session dedupe key stays per-shape.
    line = (
        "Auto-rewritten: 'grep' via Bash uses Python re; "
        "GNU and BSD grep differ on anchored alternation."
    )
    return _alt_record(
        "rewrite", "grep-via-bash-rewrite",
        line,
        (), "COORDINATOR_ALLOW_GREP_VIA_BASH",
        report="the grep you need run as written", authorize="the original grep",
        updated_input={"command": rewrite},
        em_text=line,
    )


# ---------------------------------------------------------------------------
# 17-18. BX-7/BX-8's missing rewrite targets -- closing the two-shape gap in
# BX-16's vocabulary. DoE docs/plans/2026-07-29-windows-viability-stop-the-
# spawn-storms.md, row BX-16 (this dispatch's own remit): `_shape_classifier
# .Shape` names FIVE measured fork-tax shapes, and two of them (MULTI_PROBE_
# BANNER at 40.1% of forks, HEAD_TAIL_PLUMBING at 25%) had no rewrite target
# in this section until now -- BX-7 and BX-8 name exactly this gap as the
# reason they are not yet unblocked.
#
# Same three-tier-minus-one shape as every check above: auto-rewrite
# (allow + updatedInput) when every stage of the command is one of this
# function's recognized, translatable forms; advise (allow +
# additionalContext, command unchanged) when any stage is not; NEVER deny --
# see this section's own module comment above (checks 12-16) for why: this
# row owns the rewrite VOCABULARY, Windows deny policy belongs to BX-7/BX-8's
# own platform-gated guards, which consume the targets these two checks name.
# ---------------------------------------------------------------------------

def check_multiprobe_banner_rewrite(
    cmd: str,
    session_id: str = "",
    payload: Optional[Dict[str, Any]] = None,
    git_root: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """BX-16 shape 6: rewrite a multi-probe session-facts banner chain to one
    `python3 -c` process, or None. Body lives in `multiprobe_banner_rewrite`."""
    from coordinator_core.bash_guards.multiprobe_banner_rewrite import (
        check_multiprobe_banner_rewrite as _impl,
    )

    return _impl(cmd, session_id, payload, git_root)


# ---------------------------------------------------------------------------
# 7. check_runaway_find -- block-runaway-find.sh
# ---------------------------------------------------------------------------

def _collapse_dotdot(t: str) -> str:
    """Resolve `.`/`..` segments of an absolute or drive-rooted token lexically
    (`/../..` -> `/`, a drive-rooted `C:/..` -> `C:/`); relative tokens pass through."""
    drive = ""
    rest = t
    if re.match(r"^[A-Za-z]:[/\\]", t):
        drive, rest = t[:2], t[2:].replace("\\", "/")
    if not rest.startswith("/"):
        return t
    norm = posixpath.normpath(rest)
    if norm.startswith("//"):
        norm = "/" + norm.lstrip("/")
    return drive + norm


def _find_is_root_anchor(tok: str) -> bool:
    t = _strip_q(tok)
    if ".." in t:
        t = _collapse_dotdot(t)
    if re.match(r"^/+$", t):
        return True
    if re.match(r"^[A-Za-z]:[/\\]*$", t):
        return True
    s = t
    while s.endswith("/") and len(s) > 1:
        s = s[:-1]
    if re.match(r"^/[A-Za-z]$", s):
        return True
    if re.match(r"^/mnt/[A-Za-z]$", s):
        return True
    if re.match(r"^/cygdrive/[A-Za-z]$", s):
        return True
    # Bare home-directory anchor -- `find ~ -name x` / `find ~/ -name x`
    # (the trailing-slash strip loop above already reduces `~/` to `~`) is a
    # whole-home-directory scan, the identical runaway shape this guard
    # exists to catch for `/`. A DEEPER anchor (`~/subdir`) is deliberately
    # NOT matched here -- only the bare home token is "the whole tree", same
    # asymmetry as `/mnt/<X>` (root of one drive) vs `/mnt/<X>/subdir` (not
    # caught).
    #
    # NOTE: `$HOME` is deliberately NOT handled here, and never will be --
    # `check_runaway_find`'s own caller-side loop already bails (never
    # guesses) on ANY token containing `$` before this function is even
    # reached (the `if any(c in stripped for c in ("$", "*", "?", "[",
    # "`")): break` line), because `$HOME` is a caller-environment variable
    # this guard cannot resolve without expanding it itself -- and `$HOME`
    # can be legitimately overridden to something that is NOT the real home
    # directory. Adding a literal `"$HOME"` string match here would be dead
    # code (unreachable past that earlier bail) AND would contradict this
    # file's own established never-guess-at-expansion precedent for
    # `$`-prefixed tokens.
    if s == "~":
        return True
    return False


_FIND_WRAPPER_WORDS = {"sudo", "command", "time", "env", "nice", "nohup", "exec", "timeout", "stdbuf"}

_ENV_ASSIGN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=\S*")
_WRAPPER_WORD_RE = re.compile(r"(" + "|".join(_FIND_WRAPPER_WORDS) + r")\s+")

#: `nice`'s own niceness argument, sitting between `nice` and the real
#: command it wraps -- the bare-numeric form (`nice -19 <cmd>`), the
#: separate-token `-n`/`--adjustment` form (`nice -n 19 <cmd>`), and the
#: attached-value short-flag form (`nice -n19 <cmd>`). Mirrors
#: `dispatch_checks.py`'s own `_BYPASS_WRAPPER_ARG_FLAGS`/`_skip_wrapper_
#: own_argv` and `_sentinel_creation_guard.py`'s `_NICE_BARE_NUMERIC_RE` --
#: same argument shape, same wrapper, ported to this function's index-based
#: (not token-list-based) walk. Consumed as a WHOLE match including its
#: trailing whitespace, symmetric with how `_WRAPPER_WORD_RE` itself
#: consumes the wrapper word's own trailing whitespace.
_NICE_NICENESS_ARG_RE = re.compile(r"(?:-n\s+\d+|--adjustment\s+\d+|-n\d+|-\d+)\s+")


def _skip_leading_env_and_wrappers_idx(buf: str, i: int) -> int:
    """Advance index `i` into `buf`, past leading whitespace, environment-
    variable assignment tokens (`FOO=bar`), and wrapper words
    (`_FIND_WRAPPER_WORDS`), repeating until nothing more strips. Index-based
    so callers that need a position into the ORIGINAL buffer (not a copied
    suffix) -- e.g. `_offer_awk_parse`'s quote-aware scan -- can use it
    directly. `_strip_leading_env_and_wrappers` is the string-returning
    wrapper for callers that only need the stripped remainder.

    Single shared implementation for what used to be two independently-
    drifting copies of this strip-loop (`_find_is_find_segment` and
    `check_offer_git_c`'s `cd`/`git` detection) -- the divergence between
    those two copies is exactly how a leading `FOO=1 cd ... && git ...`
    evaded `check_offer_git_c` while an equivalent prefix was already
    handled by `_find_is_find_segment`. Don't grow a third copy.
    """
    n = len(buf)
    prev = -1
    while i != prev:
        prev = i
        while i < n and buf[i] in " \t":
            i += 1
        # BRACE-GROUPING FIX (2026-07-29, EM-run second-pass integration,
        # confirmed live): `{ find / -delete; }` was never peeled here,
        # same class as `_seg_has_git_bypass_flag`'s brace-peel fix above --
        # bash requires a space after `{` (a reserved word), so it always
        # surfaces as its own leading token/character run.
        if i < n and buf[i] == "{" and (i + 1 >= n or buf[i + 1] in (" ", "\t")):
            i += 1
            continue
        # PAREN-GROUPING FIX (2026-07-29, EM-run confinement-corpus pass,
        # confirmed live): `( find / -delete )` was never peeled here either
        # -- same class as the brace fix directly above, `(` always
        # surfaces as its own leading token/character run when
        # whitespace-separated (the tested shape), and this function had no
        # tolerance for it.
        if i < n and buf[i] == "(" and (i + 1 >= n or buf[i + 1] in (" ", "\t")):
            i += 1
            continue
        m = _ENV_ASSIGN_RE.match(buf, i)
        if m:
            after = m.end()
            if after < n and buf[after] in (" ", "\t"):
                i = after
                continue
        m2 = _WRAPPER_WORD_RE.match(buf, i)
        if m2:
            i = m2.end()
            # NICE-BARE-NUMERIC FIX (2026-07-29, EM-run confinement-corpus
            # pass, confirmed live -- the Staff Engineer staff-eng review Finding 3):
            # `nice -19 find / -delete` was never recognized as wrapping a
            # `find` invocation -- `_WRAPPER_WORD_RE` only ever consumed the
            # bare word `nice` (plus its trailing whitespace), leaving
            # `-19` sitting at what this function treats as command
            # position; `_find_is_find_segment`'s `^find` anchor then never
            # matched, and the whole-disk `find` sailed through unguarded.
            # This is the single highest-value cell in the corpus: reaching
            # for `nice` is exactly the load-conscious behaviour this guard
            # exists to reward, not punish. Consume nice's own niceness
            # argument here, immediately after its wrapper word, the same
            # way `_skip_wrapper_own_argv` does for the tokenized guards
            # elsewhere in this file.
            if m2.group(1) == "nice":
                m3 = _NICE_NICENESS_ARG_RE.match(buf, i)
                if m3:
                    i = m3.end()
            continue
    return i


def _strip_leading_env_and_wrappers(seg: str) -> str:
    """String-returning wrapper over `_skip_leading_env_and_wrappers_idx` --
    the stripped remainder is always a literal suffix of `seg` (every step
    only drops a prefix), so `seg[len(seg) - len(result):]` recovers the
    exact consumed prefix text when a caller needs it verbatim."""
    return seg[_skip_leading_env_and_wrappers_idx(seg, 0):]


def _find_is_find_segment(seg: str) -> bool:
    s = _strip_leading_env_and_wrappers(seg)
    return bool(re.match(r"^(/\S*/)?find(\s|$)", s))


#: A single-digit `-maxdepth N` (0-9) bounds the walk, so a root-anchored find that
#: carries one warns instead of denying; `-maxdepth 999` is no bound and still denies.
_FIND_MAXDEPTH_RE = re.compile(r"(?:^|\s)-maxdepth\s+['\"]?\d['\"]?(?=\s|$)")


def check_runaway_find(
    cmd: str,
    session_id: str = "",
    payload: Optional[Dict[str, Any]] = None,
    _unwrapped: bool = False,
) -> Optional[Dict[str, Any]]:
    if not cmd:
        return None
    cmd = _crlf_strip(cmd)
    cmd = _join_backslash_newlines(cmd)

    if not _word_present(r"\bfind\b", cmd):
        return None

    find_override = _override("COORDINATOR_ALLOW_FIND_ROOT", payload=payload)
    bounded_advisory: Optional[Dict[str, Any]] = None

    for seg in _awk_quote_aware_split(cmd):
        if not seg.strip():
            continue
        if not _find_is_find_segment(seg):
            continue

        toks = seg.split()
        anchor_tok = ""
        seen_find = False
        skip_next = False
        for tok in toks:
            if skip_next:
                skip_next = False
                continue
            if not seen_find:
                if tok == "find" or tok.endswith("/find"):
                    seen_find = True
                continue
            if tok in ("-H", "-L", "-P"):
                continue
            if tok == "-D":
                skip_next = True
                continue
            if tok.startswith("-O"):
                continue
            if tok.startswith("-") or tok in ("(", "!", ","):
                break
            stripped = _strip_q(tok)
            if any(c in stripped for c in ("$", "*", "?", "[", "`")):
                break
            if _find_is_root_anchor(tok):
                anchor_tok = stripped
            break

        if anchor_tok:
            if find_override:
                continue
            if _FIND_MAXDEPTH_RE.search(seg):
                bounded_advisory = bounded_advisory or _alt_record(
                    "advisory", "runaway-find",
                    "Advisory: 'find' anchored at '%s' is depth-bounded, but a root "
                    "anchor still walks a whole drive to that depth." % anchor_tok,
                    (_offer("find . -maxdepth 3 -name '<pattern>'", "the pattern"),),
                    em_text=(
                        "Advisory: 'find' anchored at '%s' is depth-bounded, but a root "
                        "anchor still walks a whole drive to that depth.\n\n"
                        "Prefer:\n"
                        "  find . -maxdepth 3 -name '<pattern>'" % anchor_tok
                    ),
                )
                continue
            return _alt_record(
                "deny", "runaway-find",
                "BLOCKED: 'find' anchored at '%s' scans the whole disk — "
                "hangs for tens of CPU-minutes and orphans on exit." % anchor_tok,
                (_offer("find . -maxdepth 3 -name '<pattern>'", "the pattern"),),
                report="the find you need", authorize="a find anchored at a filesystem root",
                em_text=(
                    "BLOCKED: 'find' anchored at '%s' scans the whole disk — "
                    "hangs for tens of CPU-minutes and orphans on exit.\n\n"
                    "Use instead:\n"
                    "  find . -maxdepth 3 -name '<pattern>'" % anchor_tok
                ),
            )

    # BX-13: a `sh -c '...'`/`bash -c "..."` (etc.) wrapper's quoted argument
    # is executed, not inert text -- unwrap and re-scan it too.
    #: Same shadowing hazard as `check_destructive_rm`'s unwrap loop -- see the
    #: note there. The loop variable is a command string; the guard payload is
    #: this function's own parameter and is forwarded explicitly (C14c).
    for unwrapped_cmd in _shell_c_unwrap_payloads(cmd):
        result = check_runaway_find(unwrapped_cmd, session_id, payload=payload, _unwrapped=True)
        if result is not None and getattr(result, "verdict_kind", "") != "advisory":
            return result
        bounded_advisory = bounded_advisory or result
    # A `sh -c` text was already followed from the outer command's directory.
    protected = None if find_override or _unwrapped else protected_find_start(
        cmd, (payload or {}).get("cwd") or request_cwd.current())
    if protected:
        return _alt_record(
            "deny", "runaway-find", protected, (),
            report="the delete you need", authorize="a deleting find over a protected directory",
            em_text=protected,
        )
    return bounded_advisory
