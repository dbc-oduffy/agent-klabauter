"""coordinator_core.bash_guards.block_approval_sentinel_creation -- PreToolUse
(Bash) hard-deny guard over Bash-level doctrine-approval-sentinel creation --
EM included.

WHAT THIS GUARD ACTUALLY BUYS, AND WHAT IT DOES NOT (read this before relying
on it). This is a LEXICAL classifier over command TEXT -- it never executes,
evaluates, or simulates the shell. Three rounds of forge-closure dispatches
(2026-07-28, first 2026-07-30 round, second 2026-07-30 round) have each
closed the shapes they were shown and left a neighbour uncaught; that is the
nature of a lexical approach, not a bug in any one round, and this guard's
own text says so rather than implying a boundary it cannot hold. What it
DOES buy: it stops an agent that reflexively creates the sentinel -- via
`touch`, a redirect, `mkdir`, `cp` from a stashed copy, `python3 -c`, or any
of the other enumerated shapes -- INCLUDING an agent that has just read a
deny message naming one of those shapes and would otherwise try it again the
same way. That is the realistic failure mode this guard exists for, and
closing it is worth having. What it does NOT buy: it is not a barrier
against an agent that deliberately constructs an evasion -- dynamic string
assembly, a glob near-miss, a runtime-computed basename -- see "KNOWN OPEN
GAP" below for the specific shapes known to defeat it. The boundary's real
strength does not live here alone: the Write/Edit tool-call surface is
separately guarded by `_sentinel_write_guard` (a different code path, not a
text classifier over Bash strings) -- that holds regardless of whatever
this classifier misses.

DEFAULT-ON. The doctrine-edit gate is on every profile; this guard
allows only after `machine-local set coordinator.feature.doctrine_edit_gate off`.

WHY THIS EXISTS. The doctrine-edit sentinel file
`.coordinator-doctrine-edit-approved` gates EM CLAUDE.md and rules writes
(DR-502); this guard keeps agent creation denied so the sentinel stays a
human-created route. It closes every shape of creation it can see lexically --
not every conceivable shape, see "KNOWN OPEN GAP" -- and denies CREATION
only; removing the sentinel is always safe and stays allowed.

NOT IDENTITY-GATED -- fires for every caller, EM included, same posture as
`check_raw_pid_liveness.py` and `block_worktree_creation.py`: the anti-
pattern (self-forging approval) is wrong regardless of who types it. An
EM-only gate would defeat the guard's own purpose, since the EM is exactly
who this sentinel exists to constrain.

LEVEL, NOT ENV -- the only way to relax this guard is the operator's
`coordinator.guard_level[.block-approval-sentinel-creation]` registry key
(strict on author boxes, warn on consumer boxes by default). There is no
`COORDINATOR_OVERRIDE_*` env escape: a subagent can set its own process env,
so an env hatch would be reachable by exactly the caller class this guard
constrains. The registry key is an operator setting, like any other.

REGISTRATION ORDERING -- MUST run BEFORE `offer-git-c` in
`coordinator_core.bash_guards.dispatch`. That check rewrites `cd <dir> &&
git <sub>`-shaped commands into `git -C <dir> <sub>` and returns
allow-with-updatedInput, which SHORT-CIRCUITS every later guard in the
chain -- so a guard registered after it never sees `cd /tmp && touch
.coordinator-doctrine-edit-approved`. This exact bug was found and fixed
for `block_worktree_creation.py` (see that module's own docstring "CRITICAL
-- chain ordering" precedent and its registration comment in `dispatch.py`,
which sits just above `offer-git-c`); this guard is registered immediately
adjacent to it for the identical reason.

DETECTION SURFACE. Reuses the shared shell-shape tokenizer/segmenter from
`block_subagent_destructive_action.py` (`_tokenize_full_command`,
`_segments_from_tokens`, `_normalize_executable_basename`) rather than
inventing a second, weaker parser -- so leading env-var assignments,
`&&`/`;`/`|` chaining, and POSIX quoting (including adjacent-quote
concatenation, e.g. `'.coordinator'-'doctrine-edit-approved'`, which shlex
merges into one token) are all handled the same way the sibling guards
already handle them. Within each shell segment, this guard denies when it
finds either:

  1. A shell redirection (`>`, `>>`, optionally fd-prefixed like `2>`, in
     either bare-operator ("> file") or attached ("`>file`") form) whose
     target's basename is the sentinel filename.
  2. An invocation of a command capable of creating/overwriting a named
     file by argument -- `touch`, `cp`, `mv`, `install`, `ln`, `tee` -- where
     any argument's basename is the sentinel filename (source OR
     destination position; default-deny posture, see below).
  3. `sed -i` (any `-i`-prefixed in-place flag spelling) where an argument's
     basename is the sentinel filename.
  4. `python`/`python2`/`python3`(`.NN`) invoked with `-c <code>` (bare or
     attached, `-ccode`) where the code payload contains the sentinel
     filename as a substring -- covers `open(..., 'w')`-style writes without
     needing a full Python-source parser.

DEFAULT POSTURE ON AMBIGUITY IS DENY, DELIBERATELY ASYMMETRIC. This guard
protects an approval boundary, not a convenience default: a false negative
here (a creation slipping through) is a structural failure of the boundary
the sibling DoE hook depends on, while a false positive costs only a
rephrase. Consequently rule 2 above denies on ANY argument position
(source or destination) rather than trying to disambiguate which one is
being written -- e.g. `cp .coordinator-doctrine-edit-approved /tmp/x` reads
the sentinel and is technically harmless, but is denied anyway rather than
risk under-covering the destination case with a positional heuristic. Same
reasoning for rule 4: any substring mention of the filename inside a
`-c` payload denies, without inspecting whether the payload's write mode is
genuinely `'w'`.

ALLOWED, UNCONDITIONALLY: reads (`cat`, `ls`, `stat`) and removal (`rm`,
`test -f ... && rm ...`) of the sentinel. Removing an approval is always
safe -- it re-locks the boundary rather than unlocking it -- so this guard
never inspects `rm`/`test`/`cat`/`ls`/`stat` invocations at all; only the
command classes enumerated above are even considered.

KNOWN OPEN GAP -- DYNAMIC STRING CONSTRUCTION AND GLOB-SHAPED NEAR-MISSES
(documented, not solved; 2026-07-30 round-two and round-three forge-closure
dispatches). This guard, like its shared-engine base class
(`_sentinel_creation_guard.py`, see that module's own "KNOWN OPEN GAP"
entries for brace expansion and pre-existing symlink indirection), is a pure
LEXICAL classifier over the command TEXT -- it never executes, evaluates, or
simulates the shell. A payload that never spells the sentinel basename as a
contiguous substring in the command text defeats it, including after the
2026-07-30 variable-taint fix (and its round-three transitive-closure
extension) above:

  - A script run directly by its shebang (`./bad.py`) or as the payload of
    `bash -c ./bad.py`: no interpreter is named, so no script is read. This
    is an accepted limit; reading it would flag every executable invoked by
    path. `bash -c <path>` is a direct run in the same way, not a script
    operand, so the existing reader does not cover it and no new machinery
    was added for it.
  - A Python `chr()`/string-concatenation construction fed to `python -c`
    (e.g. building the basename byte-by-byte before calling
    `open(..., 'w')`).
  - A shell glob that merely resembles the basename without matching it
    exactly (e.g. `.coordinator-doctrine-edit-approv?d`, a single-character
    wildcard the shell expands at runtime but which this guard sees only as
    literal glob syntax, never as the resolved name).
  - A `$(...)`/backtick command substitution that COMPUTES the basename at
    runtime (as opposed to a plain variable assignment, which the taint fix
    above does track).
  - VARIABLE-ASSEMBLED BASENAMES (round-three finding, confirmed live):
    `S="prefix-"; S2="${S}suffix"; mkdir $S2` where NEITHER `S` nor `S2` is
    ever assigned a value that contains the sentinel basename as a
    contiguous substring -- the basename is only complete once bash
    concatenates the two half-strings at runtime. This is different IN KIND
    from the chained-dereference shapes the round-three taint fix DOES
    close (`B=$A; mkdir $B`, `C="${B}"`, any-length chain of those): those
    all propagate a value that already contains the full basename as a
    substring somewhere in the assignment chain, which is exactly what
    substring-search-based taint can follow. String assembly instead builds
    the substring itself out of fragments that never individually contain
    it -- closing that would mean symbolically evaluating shell string
    concatenation, a fundamentally different (and much heavier) mechanism
    than tracking which variable NAMES carry a tainted VALUE. Not attempted
    here; deliberately left in this same documented-gap class rather than
    chased into a partial, likely-inconsistent fix.

None of the above is closed here, and none can be closed by a smarter regex
alone -- doing so would require actually interpreting the shell (or the
embedded language), which is a different guard shape entirely, not a rule
addition to this one. What DOES still hold regardless: the Write/Edit
tool-call surface stays covered by the separate `_sentinel_write_guard` leg
(a different code path, not a text classifier over Bash strings), and the
sibling DoE-side read gate requires the sentinel to be a REGULAR FILE, so a
forged DIRECTORY at the sentinel's path -- which this guard's `mkdir` rule
(part of the 2026-07-30 first-round fix) already denies outright regardless
of this gap -- is closed on the read side too, independent of whatever a
future lexical bypass might slip past the create side.

Spec: doctrine-approval sentinel un-creatable-by-agent guard (coordinator-content-repo
dispatch, 2026-07-28; round-two variable-taint closure, 2026-07-30) --
companion to the sibling DoE-side hook that reads this sentinel to gate
always-loaded-doctrine edits.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

import os
import re
import shlex

from coordinator_core.bash_guards._commit_route import COMMIT_ROUTE
from coordinator_core.bash_guards._sentinel_creation_guard import (
    REASON_DIRECT,
    REASON_INDIRECTION,
    SentinelCreationDetector,
    indirection_deny_reason,
    leveled_record,
    sentinel_record,
    _DD_OF_RE,
    _FILE_ARG_COMMANDS,
    _REDIR_PREFIX_RE,
)
from coordinator_core.bash_guards.block_subagent_destructive_action import (
    _BUNDLED_C_FLAG_RE,
    _C_FLAG_INTERPRETERS,
    _HEREDOC_OP_RE,
    _LONG_OPT_WITH_VALUE_RE,
    _MAX_INDIRECTION_DEPTH,
    _SHELL_FILE_INTERPRETERS,
    _has_noexec_flag_before_script,
    _has_script_operand,
    _normalize_executable_basename,
    _normalize_interpreter_basename,
    _strip_env_prefix,
    _strip_heredoc_bodies,
    _tokenize_full_command,
)
from coordinator_core.bash_guards._write_bump_sink_shapes import translate_msys_path
from coordinator_core.bash_guards._command_tokenizer import (
    _SEPARATOR_TOKEN_RE,
    exceeds_tokenizable_ceiling,
    tokenize_full_command,
)
from coordinator_core.machine_profile import apply_guard_level, feature_enabled
from coordinator_core.bash_guards._dialect import Dialect, dialect_from_tool_name
from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES

GUARD_NAME = "block-approval-sentinel-creation"

_RISK_DIRECT = (
    "this command creates/modifies the doctrine-edit approval sentinel; "
    "an agent doing so approves its own edit."
)
_RISK_INDIRECTION = (
    "payload behind an interpreter or stdin the guard could not read, so the "
    "doctrine-edit approval sentinel may be created unseen. Use instead: one literal command per Bash call, with a literal script path."
)

CLASS = "hard-deny"
MATCHERS = COMMAND_TOOL_NAMES
PRIORITY = 41

#: The exact basename this guard protects. Never relaxed to a substring/
#: prefix match -- an unrelated file that merely CONTAINS this string in a
#: longer name (e.g. `.coordinator-doctrine-edit-approved.bak`) is a
#: DIFFERENT file and is not the approval sentinel the sibling DoE hook
#: reads; matching it too would be scope creep past what this guard is
#: chartered to protect.
# Split literal: the whole basename in source would match this guard on its own file.
_TARGET_BASENAME = ".coordinator-" + "doctrine-edit-approved"

_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)

_VAR_REF_RE = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")

#: Item 33 (2026-09-26 narrowing) size cap for the readable-script override
#: below. WHY 256 KiB and a named constant rather than an inline literal:
#: the allow path performs exactly one bounded file read on the guard's
#: PreToolUse hot path (fires for every Bash call), so the cap bounds that
#: read's cost independent of whatever the caller's script actually
#: contains -- an unbounded read here would let an oversized file turn a
#: cheap classifier into an expensive one. Measured: the mention scan of a
#: 740 KB script costs ~0.8 ms, so 4 MiB stays a few ms; 256 KB denied real
#: read-only probes (example-game-repo doctor_probes.py) as unexamined.
_MAX_SCRIPT_READ_BYTES = 4 * 1024 * 1024

#: Every python interpreter basename (`python`, `python2`, `python2.7`,
#: `python3.15`); the same shape the shared `-c` rule matches.
_PYTHON_NAME_RE = re.compile(r"^python[0-9.]*$")


def _script_reader(norm_head: str) -> Optional[str]:
    """The reader this guard applies to `<norm_head> <path>`: `python3` for
    any python name, `bash`/`sh` as written, `None` (not read; `zsh`
    included) otherwise."""
    if _PYTHON_NAME_RE.match(norm_head):
        return "python3"
    return norm_head if norm_head in ("bash", "sh") else None


def _segments_with_background(tokens: List[str]) -> "list[tuple[list[str], bool, bool]]":
    """Item 33: like the shared engine's `_segments_from_tokens`, but each
    segment also carries whether IT ITSELF was launched backgrounded --
    terminated by a bare `&`, never `&&` (`_SEPARATOR_TOKEN_RE` matches
    both, so the separator token's exact text, not just its membership, is
    what distinguishes them; a newline after `&` tokenizes as `&;`). Needed only by this override's readable-
    script branch ("no earlier segment is backgrounded" -- see class
    docstring "ITEM 33 NARROWING"); every other rule in this module uses
    the shared engine's own `pipe_before`-only segmenter unchanged."""
    segments: "list[tuple[list[str], bool, bool]]" = []
    current: List[str] = []
    pipe_before = False
    for tok in tokens:
        if _SEPARATOR_TOKEN_RE.match(tok):
            if current:
                segments.append((current, pipe_before, tok.rstrip(";") == "&"))
            current = []
            pipe_before = "|" in tok
            continue
        current.append(tok)
    if current:
        segments.append((current, pipe_before, False))
    return segments


_PYTHON_OPTS_WITH_SEPARATE_VALUE = frozenset({"-W", "-X"})


def _drop_python_option_values(interpreter_args: List[str]) -> List[str]:
    """`python3 -W ignore s.py` / `-X utf8`: the separate value of `-W`/`-X`
    is not the script operand. Stops at the first operand or `--`."""
    out: List[str] = []
    i = 0
    n = len(interpreter_args)
    while i < n:
        tok = interpreter_args[i]
        if tok in _PYTHON_OPTS_WITH_SEPARATE_VALUE and i + 1 < n:
            out.append(tok)
            i += 2
            continue
        if tok == "--" or not tok.startswith("-") or tok == "-":
            out.extend(interpreter_args[i:])
            break
        out.append(tok)
        i += 1
    return out


def _first_operand_token(interpreter_args: List[str]) -> Optional[str]:
    """Item 33: the actual OPERAND token `_has_script_operand` (shared
    engine) only ever reports the presence of, as a boolean -- this
    override needs the path itself to read. Mirrors that function's own
    option-scanning exactly (see its docstring for the option-value edge
    cases), returning the operand token instead of `True`."""
    n = len(interpreter_args)
    for idx, tok in enumerate(interpreter_args):
        if tok == "--":
            return interpreter_args[idx + 1] if idx + 1 < n else None
        if _LONG_OPT_WITH_VALUE_RE.match(tok):
            return tok.split("=", 1)[1]
        if tok.startswith("-") and tok != "-":
            continue
        return tok
    return None


#: This guard reads a literal script path and allows it when clean; a path
#: it cannot resolve (`$VAR` unset or assigned in-command) stays denied.
#: Opens `_advisory_dedupe._CUE_WINDOW_RE`'s cue window (see
#: `_sentinel_creation_guard.INDIRECTION_REMEDY`).
_LITERAL_PATH_REMEDY = (
    "Use instead: `python3 /abs/path/to/script.py` (literal path, no `$VAR`)."
)


#: `_script_file_verdict` deny reasons for a script written earlier in the same
#: command; a literal path is denied for each, so they take `_SEPARATE_CALLS_REMEDY`.
_WHY_SEVERAL_WRITERS = "several earlier segments write that script path"
_WHY_WRITER_CONTEXT_CHANGES = (
    "the script path may change between its heredoc write and its run"
)
_WHY_WRITER_NOT_BARE_HEREDOC = (
    "an earlier segment writes the script without a bare cat heredoc"
)
_WRITER_REASONS = (
    _WHY_SEVERAL_WRITERS,
    _WHY_WRITER_CONTEXT_CHANGES,
    _WHY_WRITER_NOT_BARE_HEREDOC,
)
_SEPARATE_CALLS_REMEDY = "Run the edit and the script in separate Bash calls."


def _extract_heredoc_bodies(cmd: str) -> "list[str]":
    """Item 33 (F3, GH #71 follow-up): mirror of the shared engine's
    `_strip_heredoc_bodies` walk, except it COLLECTS each heredoc's body
    text (joined with newlines) instead of discarding it. Bodies are
    returned in the order their opening `<<DELIM` operator appears in the
    raw command text -- the same order `_script_file_verdict` consumes them
    in via `_next_heredoc_body`, since a single command string's heredocs
    and the script invocations that read them from stdin appear in that
    same left-to-right order."""
    lines = cmd.split("\n")
    bodies: "list[str]" = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        i += 1
        for delim in [m.group(2) for m in _HEREDOC_OP_RE.finditer(line)]:
            body_lines: List[str] = []
            while i < n and lines[i].strip() != delim:
                body_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            bodies.append("\n".join(body_lines))
    return bodies


def _has_module_flag(interpreter_args: List[str]) -> bool:
    """Item 33: `python3 -m <module>` names a MODULE, not a script path --
    `_has_script_operand` (shared engine) does not distinguish the two, so
    without this check `python3 -m pytest` would be misread as `python3
    <path=pytest>` and routed into the readable-script branch (regression
    caught by the pre-existing `test_python_dash_m_allows` pin). True only
    when `-m`/an attached `-m<module>` precedes the first positional
    operand -- mirrors `_has_script_operand`'s own option-scanning walk."""
    for tok in interpreter_args:
        if tok == "--":
            return False
        if tok == "-m" or (tok.startswith("-m") and len(tok) > 2 and "=" not in tok):
            return True
        if tok.startswith("-"):
            continue
        return False
    return False


#: Tokens that let a python script write a file, spawn a process, or execute
#: dynamic code. A mention-positive `python3 <script>` with none of them only
#: inspects the sentinel (`.exists()`, `.stat()`); lexical like the rest of
#: this module, so string assembly and the documented open gaps still apply.
_PY_WRITE_HINT_RE = re.compile(
    r"open\s*\(|write|touch|mkdir|makedirs|copy|move|rename|replace|link|"
    r"subprocess|os\.system|os\.exec|os\.spawn|popen|shutil|exec\s*\(|eval\s*\(|"
    r"compile\s*\(|__import__|importlib|ctypes|\.save|dump|truncate|utime|chmod|"
    r"fdopen|os\.open",
    re.IGNORECASE,
)

_PARAM_EXPANSION_RE = re.compile(
    r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?-([^}]*))?\}|\$([A-Za-z_][A-Za-z0-9_]*)"
)

_UNRESOLVED_CWD = object()

#: Heads allowed between a heredoc writer and the run of the file it wrote.
#: None of them can alter a file or the working directory.
_HARMLESS_BETWEEN_HEADS = frozenset(
    {"echo", "printf", "true", "false", ":", "pwd", "ls", "sleep", "date"}
)

_STDIN_REDIRECT_RE = re.compile(r"^0?<(?![<(&])(.*)$")


def _expand_from_env(
    token: str, assigned: "set[str]", known: Optional["dict[str, str]"] = None
) -> Optional[str]:
    """Expand `$VAR`, `${VAR}`, `${VAR:-default}` and a leading `~` in `token`
    against the guard process's environment and the inline default. Returns
    None when any reference stays unresolved or names a variable assigned
    earlier in the same command (its shell value is not this process's env),
    unless `known` holds that variable's literal in-command value."""
    unresolved = False

    def _sub(m: "re.Match[str]") -> str:
        nonlocal unresolved
        name = m.group(1) or m.group(3)
        default = m.group(2)
        if name in assigned:
            if known is not None and name in known:
                return known[name]
            unresolved = True
            return m.group(0)
        value = os.environ.get(name)
        if value:
            return value
        if default is not None:
            return default
        unresolved = True
        return m.group(0)

    expanded = _PARAM_EXPANSION_RE.sub(_sub, token)
    if unresolved or "$" in expanded or "`" in expanded:
        return None
    if expanded.startswith("~"):
        expanded = os.path.expanduser(expanded)
    return expanded


def _split_stdin_redirect(tokens: List[str]) -> "Tuple[List[str], Optional[str]]":
    """Remove output redirects and plain `< file` / `<file` redirects (not
    heredoc, here-string, process substitution or fd duplication) from
    `tokens`; return the remaining tokens and the last stdin-redirect
    target, if any. Output-redirect targets are judged by `_segment_denies`."""
    kept: List[str] = []
    target: Optional[str] = None
    i = 0
    n = len(tokens)
    while i < n:
        out_m = _REDIR_PREFIX_RE.match(tokens[i])
        if out_m:
            attached = tokens[i][out_m.end() :]
            i += 1 if attached or "&" in out_m.group(0) else 2
            continue
        m = _STDIN_REDIRECT_RE.match(tokens[i])
        if not m:
            kept.append(tokens[i])
            i += 1
            continue
        if m.group(1):
            target = m.group(1)
            i += 1
        elif i + 1 < n:
            target = tokens[i + 1]
            i += 2
        else:
            i += 1
    return kept, target


def _segment_writes_target_path(seg_tokens: List[str], path_token: str) -> bool:
    """Item 33: "no earlier segment of the same command writes or
    redirects to that path" -- an exact-token compare (the same spelling
    the interpreter invocation itself used, not a resolved/normalized
    path; a same-command writer that spells the path differently is the
    module's own documented lexical-classifier limit, same class as every
    other exact-token compare in this package) against a redirect target
    or a file-creating command's argument, mirroring the shared engine's
    own `_redirect_target_denies`/`_file_arg_command_denies`/`_dd_of_arg_
    denies` shapes but against an arbitrary path instead of the sentinel
    basename."""
    n = len(seg_tokens)
    for i, tok in enumerate(seg_tokens):
        m = _REDIR_PREFIX_RE.match(tok)
        if not m:
            continue
        remainder = tok[m.end() :]
        candidate = remainder if remainder else (seg_tokens[i + 1] if i + 1 < n else None)
        if candidate == path_token:
            return True

    argv0_idx = 0
    while argv0_idx < n and _ASSIGN_RE.match(seg_tokens[argv0_idx]):
        argv0_idx += 1
    if argv0_idx >= n:
        return False
    base = _normalize_executable_basename(seg_tokens[argv0_idx])
    rest = seg_tokens[argv0_idx + 1 :]
    if base in _FILE_ARG_COMMANDS or base == "sed":
        return any(tok == path_token for tok in rest)
    if base == "dd":
        for tok in rest:
            m2 = _DD_OF_RE.match(tok)
            if m2 and m2.group(1) == path_token:
                return True
    return False


class _ApprovalSentinelDetector(SentinelCreationDetector):
    """Default-deny variant of the shared detector, scoped to THIS guard
    only (2026-07-30 forge-closure fix).

    WHY A SUBCLASS, NOT AN EDIT TO THE SHARED ENGINE. `SentinelCreationDetector`
    (`_sentinel_creation_guard.py`) is shared by three concrete guards --
    this one, `block_worktree_sentinel_creation.py`, and
    `block_disarm_marker_sentinel_creation.py`. The confirmed forge (an
    allowlist of file-creating commands -- `touch`/`cp`/`mv`/`install`/`ln`/
    `tee`/`sed -i`/`python -c`/`dd of=` -- that a live probe walked straight
    around via `mkdir`, `curl -o`, `wget -O`, `rsync`, `git checkout HEAD --`,
    and `unzip -d`, none of which are file-arg commands the base rule set
    even considers) is a defect specific to the approval-sentinel dispatch
    brief. Editing the shared class would silently change behavior for the
    other two sentinels without their own brief, their own review, or their
    own adversarial test pass -- out of scope here. Overriding only
    `_segment_denies` on a subclass keeps every other guard on the shared
    engine's existing (allowlist) posture untouched, while this guard gets
    the inverted (default-deny) posture. The parent's redirect-target check,
    env/wrapper-skip, indirection-unwrap pass (`_evaluate_segment_indirection`
    / `_classify_payload`), heredoc-stripping, and legacy unparseable-command
    fallback are all inherited unchanged -- the indirection pass in
    particular already denies outright for bare-interpreter-invoked scripts
    and heredoc-fed interpreters regardless of content (an existing DENY this
    override must never turn into an ALLOW -- "the inversion is a widening of
    what denies, never a narrowing"), and it recurses into THIS subclass's
    own overridden `_segment_denies` for `-c`-unwrapped payloads, so a nested
    `bash -c "mkdir <sentinel>"` gets the same default-deny treatment as a
    top-level one for free.

    THE INVERSION ITSELF. Rather than enumerating file-creating commands
    (which cannot be completed -- the next omitted tool is the next forge),
    a segment that MENTIONS the sentinel basename anywhere in its tokens
    (bare argument, substring inside a quoted code payload, a `key=value`
    operand such as `dd`'s `of=`) DENIES unless its head command is one of a
    narrow, explicitly-enumerated set of provably harmless operations:

      - `rm` -- removal is always sanctioned; it only re-locks the boundary.
      - Read-only inspection: `cat`, `ls`, `stat`, `test`, `head`, `tail`,
        `wc`, `file`, `grep`, plus `echo` (writes only to stdout, never a
        named file -- see `_SAFE_ARGV0`).
      - Read-only `git` subcommands: `status`, `diff`, `log`, `show`,
        `ls-files`, `rev-parse`, `describe`, `check-ignore`, `check-attr`,
        `grep` (closed flag set). Leading `-C <dir>`, `--no-pager`, `-P` are
        skipped; `--out*` tokens make the segment unsafe.
        Any other `git` subcommand (`checkout`, `restore`, `stash` (`pop`
        included), or anything else) falls through to the mention-based deny
        like any other command, since those subcommands DO write. The set is
        an allowlist that grows one demonstrated entry at a time, NOT
        "read-only git subcommands" as a category -- see
        `_SAFE_GIT_SUBCOMMANDS` for why, and keep the deny message's
        enumeration in sync with it, since a message that gestures at the
        category rather than naming the members reads as broader than the
        code is.

    A shell redirection into the sentinel (rule 1, OVERRIDDEN below --
    `_redirect_target_denies` -- see "VARIABLE TAINT" for why) is checked
    FIRST and denies regardless of the head command's safety -- `cat
    /etc/passwd > <sentinel>` must not read as safe merely because `cat` is
    on the read-only list; the redirect is what writes the file, not `cat`.

    VARIABLE TAINT (2026-07-30, round-two forge-closure fix). The rules
    above are all PER-SEGMENT with no cross-segment data flow, so a variable
    assigned in one segment and dereferenced in the next evaded every one of
    them while working perfectly at runtime (bash resolves the variable
    within the same invocation): `S=<sentinel>; mkdir $S`,
    `S=<sentinel>; touch $S`, `L=<sentinel>; ln -s /tmp/x $L`, and
    `S=<sentinel>; cat /etc/hostname > $S` all created/overwrote the
    sentinel while this guard allowed. Closed by tracking which variable
    NAMES were assigned a value containing the sentinel basename anywhere in
    the command string (`_collect_tainted_vars`, scanning ALL top-level
    tokens once per `evaluate()` call, not per segment -- taint flows
    forward across `;`/`&&`/`||`/`|` segment boundaries within one command
    string, which is exactly the gap), then treating `$VAR`/`${VAR}` for any
    tainted VAR as a mention of the target wherever this detector already
    checks for a mention: `_segment_mentions_target` (the default-deny
    mention scan) and `_redirect_target_denies` (the redirect-target check,
    overridden here for that reason -- the parent class's version only knows
    the literal-basename compare `_is_target`, not variable taint). This is
    NOT "any segment whose head is unsafe AND the basename appears anywhere
    in the text denies" -- that broader rule was considered and rejected: it
    would wrongly deny `S=<sentinel>; cat /etc/hostname > $S` for the wrong
    reason (segment head `cat` IS safe) while still needing the redirect
    check to catch the actual write, and would wrongly ALLOW nothing extra
    over the taint approach while being harder to reason about. Taint is
    scoped to variable NAMES, not blanket text presence.

    TRANSITIVE TAINT (2026-07-30, round-three forge-closure fix). The
    round-two taint above only ever tainted a variable whose OWN assignment
    value directly contained the sentinel basename as a substring -- a
    single hop. A variable assigned from ANOTHER already-tainted variable
    (`B=$A` where `A=<sentinel>`, or the brace/quoted spellings `B="${A}"`/
    `B="$A"`) never itself contained the basename as a substring, so it
    stayed untainted, and a chain of any length (`C=$B; D=$C; mkdir $D`)
    evaded round two entirely while still resolving to the real sentinel at
    runtime. `_collect_tainted_vars` now runs to a FIXED POINT over the
    command's assignment list: each pass taints any variable whose value
    either (a) contains the basename directly, or (b) dereferences a
    variable name already in the tainted set, and passes repeat until a
    pass adds nothing new -- so a chain propagates however many hops it
    takes, in either assignment order (`B=$A; A=<sentinel>` would need a
    second pass to resolve too, which the fixed-point loop provides for
    free, though the confirmed live shapes all assign the root first). This
    is STILL substring-based taint, not string-construction evaluation --
    see the module docstring "KNOWN OPEN GAP" for why a variable-ASSEMBLED
    basename (`S="prefix-"; S2="${S}approved"` where neither value alone
    contains the full basename) is explicitly NOT closed by this and is not
    the same class of gap.

    shell-doc-ok: every quoted span above is a real shell command this
    detector exists to deny, transcribed from a confirmed-live evasion --
    the taint rules are unexplainable without the assignment-and-dereference
    spelling they match.

    ITEM 33 NARROWING (2026-09-26, bounded forge-closure fix -- reported
    false positive: `machine-local`, coordinator-content-repo
    `coordinator/templates/bin/machine-local`, a forwarder that names
    `python3`/`exec`/`bash` in its own text and was denied outright by the
    inherited "interpreter-invoked script, content unexamined" branch this
    override narrows). For a bare `bash|sh|python* <path>` invocation (any
    python name, `python`, `python2.7` and `python3.15` alike), ONE
    level deep (never inside a `-c`/`env`-unwrapped payload), this override
    reads `<path>` and applies THIS detector's own mention/taint scan to
    its text instead of denying unconditionally -- denying on a mention,
    allowing otherwise. This is a NARROWING of a deny, which this class's
    own "THE INVERSION ITSELF" default-deny posture does not otherwise
    permit; it is scoped to this one branch only and every other rule in
    this class stays a pure widening. The inherited unconditional deny
    still stands, unchanged, whenever any of the following holds -- this
    override never trusts a script it cannot cheaply and safely account
    for:

      - the path does not resolve to an existing, readable REGULAR file
        (missing, unreadable, or a directory);
      - the path is a symlink (a pre-existing link could point anywhere by
        the time the command actually runs -- same read-time-vs-exec-time
        concern as the residual gap below, just caught earlier here);
      - the file exceeds `_MAX_SCRIPT_READ_BYTES`;
      - an EARLIER segment of the same command writes or redirects to that
        same path (the guard would be reading content it cannot trust was
        the content that runs);
      - an EARLIER segment of the same command is backgrounded (`&`) --
        `bash writer.sh & bash s.sh` could have `writer.sh` rewrite `s.sh`
        concurrently with this guard's read.

    Three residual gaps are accepted, not closed, and documented rather
    than solved by a token deny on interpreter/indirection shapes (a token
    deny would re-deny exactly the command this item exists to allow):

      1. RUNTIME BASENAME ASSEMBLY -- a script whose own text assembles the
         sentinel basename at runtime (string concatenation, `chr()`, a
         computed `$()`), never spelling it as a contiguous substring, is
         the same class as this module's own "KNOWN OPEN GAP" above and is
         not newly closed by reading the file -- reading only lets the
         EXISTING mention/taint scan run over more text, it does not add
         string-construction evaluation.
      2. THE SCRIPT CHAIN -- this scan reads only the script named on the
         command line; a clean script that itself runs `bash other.sh` or
         `python -c ...` is allowed without `other.sh` (or the `-c`
         payload) ever being read.
      3. READ-TIME VS EXEC-TIME (TOCTOU) -- the guard reads `<path>` at
         PreToolUse; a separate, concurrent process outside this command
         can still swap the file's content between that read and the
         command's actual run. Same-command writers and backgrounded
         segments are denied (see above); a writer outside the command is
         not visible to this guard at all.
    """

    _SAFE_ARGV0 = frozenset(
        {"rm", "cat", "ls", "stat", "test", "head", "tail", "wc", "file", "grep", "echo", "printf"}
    )

    #: `git` subcommands that only read repo state. Anything else under
    #: `git` (`checkout`, `restore`, `stash`, or an unrecognized subcommand)
    #: is NOT presumed safe and falls through to the mention-based deny.
    #:
    #: `check-ignore` and `check-attr` are pure path QUERIES -- they resolve a
    #: pathname against `.gitignore` / `.gitattributes` and report, touching
    #: no file and no index. Both were missing until 2026-07-31, when a
    #: `git check-ignore .coordinator-doctrine-edit-approved` -- the exact
    #: command that verifies the sentinel is ignored, i.e. that the
    #: checkout-materialises-a-fresh-sentinel hole is closed -- was denied as
    #: a write. That is the guard refusing the very check that confirms its
    #: own boundary holds. Since approvals live under the git dir, the root
    #: file no longer approves, so this check is hygiene, not a boundary.
    #: `check-attr` is admitted alongside it as the
    #: identical query shape rather than waiting for its own false positive.
    #:
    #: `rm` writes, but it can only remove: `git rm --cached <sentinel>` untracks a
    #: committed sentinel, which re-arms every fresh checkout, and was denied as
    #: creation. `checkout`/`restore`, which can materialise one, stay out.
    #:
    #: Deliberately NOT widened past demonstrated need: this set is an
    #: enumerate-the-harmless allowlist by construction (see the class
    #: docstring's "THE INVERSION ITSELF"), so it grows one justified entry at
    #: a time. `blame`, `cat-file`, and `ls-tree` are equally read-only and
    #: equally absent -- add them when something actually needs them, with
    #: the same note.
    _SAFE_GIT_SUBCOMMANDS = frozenset(
        {
            "status", "diff", "log", "show", "ls-files", "rev-parse", "describe",
            "check-ignore", "check-attr", "rm",
            # `commit` records index state and never materialises a worktree file; a
            # tracked sentinel is no approval (the doctrine-edit gate refuses it), so
            # committing the `git rm` that disarms one was a deny with nothing to guard.
            "commit",
            # `grep` is a pure search when its flags are the closed set in
            # `_GIT_GREP_SAFE_FLAGS`; `-O<cmd>`/`--open-files-in-pager` run a program.
            "grep",
        }
    )

    _GIT_GREP_SAFE_FLAGS = frozenset(
        {"-l", "-n", "-i", "-w", "-F", "-E", "-I", "-c", "-q", "--cached", "--no-index"}
    )

    def _git_sub_index(self, seg_tokens: "list[str]", start: int) -> "Optional[int]":
        """Index of the git subcommand after leading `-C <dir>`, `--no-pager`, `-P`;
        any other leading dash token (`-c`, `--exec-path`, ...) or a missing subcommand is None."""
        i = start
        while i < len(seg_tokens):
            tok = seg_tokens[i]
            if tok == "-C":
                i += 2
            elif tok in ("--no-pager", "-P"):
                i += 1
            elif tok.startswith("-"):
                return None
            else:
                return i
        return None

    def _git_grep_is_safe(self, args: "list[str]") -> bool:
        i = 0
        while i < len(args):
            tok = args[i]
            if tok == "--":
                return True
            if tok == "-e":
                i += 2
                continue
            if tok.startswith("-") and tok not in self._GIT_GREP_SAFE_FLAGS:
                return False
            i += 1
        return True

    def _segment_is_safe(self, seg_tokens: "list[str]", argv0_idx: int) -> bool:
        base = _normalize_executable_basename(seg_tokens[argv0_idx])
        if base in self._SAFE_ARGV0:
            return True
        if base == "git":
            sub_idx = self._git_sub_index(seg_tokens, argv0_idx + 1)
            if sub_idx is not None and seg_tokens[sub_idx] in self._SAFE_GIT_SUBCOMMANDS:
                rest = seg_tokens[sub_idx + 1 :]
                if any(t.startswith("--out") for t in rest):
                    return False
                if seg_tokens[sub_idx] == "grep":
                    return self._git_grep_is_safe(rest)
                return True
        if base == "mv":
            return self._mv_only_moves_sentinel_away(seg_tokens[argv0_idx + 1 :])
        return False

    def _mv_only_moves_sentinel_away(self, args: "list[str]") -> bool:
        """True when `mv` cannot land a file named the sentinel: the destination does
        not name it, and when the destination is a directory (where each source keeps
        its basename) no source names it either. `-t`/`--target-directory` and an
        unresolvable directory fall to the deny side."""
        if any(a == "-t" or a.startswith("--target-directory")
               or (a.startswith("-") and not a.startswith("--") and "t" in a[1:]) for a in args):
            return False
        operands = [a for a in args if a != "--" and not a.startswith("-")]
        if len(operands) < 2:
            return False
        sources, dest = operands[:-1], operands[-1]
        if self._segment_mentions_target([dest]):
            return False
        if dest.endswith(("/", "\\")) or dest in (".", ".."):
            dest_is_dir = True
        elif self._cwd is None and not os.path.isabs(dest):
            return False
        else:
            dest_is_dir = os.path.isdir(os.path.join(self._cwd or "", dest))
        return not (dest_is_dir and self._segment_mentions_target(sources))

    def __init__(self, target_basename: str) -> None:
        super().__init__(target_basename)
        #: Variable names, tainted for the CURRENT `evaluate()` call only --
        #: recomputed at the top of `evaluate()` from that call's own
        #: command string, never carried over between calls. See class
        #: docstring "VARIABLE TAINT".
        self._tainted_vars: "set[str]" = set()
        #: Item 33: the PreToolUse payload's own `cwd`, set fresh by
        #: `evaluate()` on every call -- a relative script path resolves
        #: against this, never process cwd (see class docstring "ITEM 33
        #: NARROWING"). Defaults to `None` (no relative resolution) so a
        #: caller reaching the readable-script path before `evaluate()` --
        #: which does not happen in normal use -- fails to the safe side.
        self._cwd: Optional[str] = None
        #: F3 (GH #71): heredoc bodies extracted from THIS call's raw
        #: command, in left-to-right occurrence order -- see
        #: `_extract_heredoc_bodies` and `_next_heredoc_body`.
        self._heredoc_bodies: "list[str]" = []
        self._heredoc_idx = 0
        #: Names assigned inside the command being evaluated: their shell
        #: value is unknown here, so env expansion skips them.
        self._assigned_vars: "set[str]" = set()
        #: (POSIX tokens, backslash-preserving tokens) of the segment under
        #: evaluation, or None when the two do not align token-for-token.
        self._bs_pair: "Optional[Tuple[list[str], list[str]]]" = None
        #: Literal values of variables assigned exactly once, by a standalone
        #: assignment segment that precedes the segment under evaluation, so
        #: `P=/abs/p.py; python3 $P` resolves to a readable path.
        self._known_vars: "dict[str, str]" = {}
        #: Assignment count per variable name across the whole command.
        self._assign_counts: "dict[str, int]" = {}
        #: Heredoc-body indexes (into `_heredoc_bodies`) owned by each
        #: segment, or None when heredoc operators in the tokens do not
        #: line up one-to-one with the bodies extracted from the raw text.
        self._seg_heredocs: "Optional[list[list[int]]]" = None

    def _resolve_argv0(self, seg_tokens: "list[str]") -> "list[str]":
        """Replace an argv0 parameter expansion (`${COORDINATOR_PYTHON:-python3}`,
        `$PY`) with its env/default value so it classifies as the interpreter
        it names. Unresolvable expansions are left as written."""
        idx = self._env_skip_index(seg_tokens)
        if idx >= len(seg_tokens) or "$" not in seg_tokens[idx]:
            return seg_tokens
        resolved = _expand_from_env(seg_tokens[idx], self._assigned_vars)
        if not resolved or exceeds_tokenizable_ceiling(resolved):
            return seg_tokens
        try:
            parts = shlex.split(resolved)
        except ValueError:
            return seg_tokens
        if not parts:
            return seg_tokens
        return seg_tokens[:idx] + parts + seg_tokens[idx + 1 :]

    def _collect_tainted_vars(self, tokens: "list[str]") -> "set[str]":
        """Scan every token of the (whole, not-yet-segmented) command for a
        `VAR=value` assignment -- bare, or the half of `export VAR=value`
        that actually carries the value -- and return the set of tainted
        variable names, iterated to a FIXED POINT (see class docstring
        "TRANSITIVE TAINT"). Deliberately scans the FULL token stream rather
        than one segment at a time, so taint set in one segment is visible
        to a later segment in the same command string (see class docstring
        "VARIABLE TAINT").

        A variable is tainted if its assignment value either directly
        mentions the sentinel basename, or dereferences a variable name
        already in the tainted set (`B=$A`, `B="${A}"`, `B="$A"` -- shlex
        has already stripped the surrounding quotes by the time this guard
        sees the token, so the three spellings are indistinguishable here).
        Repeated passes let a chain of any length resolve regardless of
        which order its links were assigned in the command string."""
        assignments: "list[tuple[str, str]]" = []
        for tok in tokens:
            m = _ASSIGN_RE.match(tok)
            if m:
                assignments.append((m.group(1), m.group(2)))

        tainted: "set[str]" = set()
        changed = True
        while changed:
            changed = False
            for var, value in assignments:
                if var in tainted:
                    continue
                if self._mention_re.search(value):
                    tainted.add(var)
                    changed = True
                    continue
                if any(
                    vm.group(1) in tainted for vm in _VAR_REF_RE.finditer(value)
                ):
                    tainted.add(var)
                    changed = True
        return tainted

    def _token_dereferences_tainted_var(self, token: str) -> bool:
        return any(
            m.group(1) in self._tainted_vars for m in _VAR_REF_RE.finditer(token)
        )

    def _segment_mentions_target(self, seg_tokens: "list[str]") -> bool:
        for tok in seg_tokens:
            if self._mention_re.search(tok):
                return True
            if self._token_dereferences_tainted_var(tok):
                return True
        return False

    def _redirect_target_denies(self, seg_tokens: "list[str]") -> bool:
        """OVERRIDE (2026-07-30, round-two forge-closure fix): the parent's
        version only ever checks the literal-basename compare (`_is_target`)
        against the redirect's target token, so `cat /etc/hostname > $S`
        (with `S` tainted from an earlier segment) slipped through -- the
        redirect target token is literally `$S`, never the sentinel
        basename itself. Same two-token shapes as the parent (`> file` bare,
        `>file` attached, optionally fd-prefixed/duplicated), plus a
        tainted-variable-dereference check on the resolved candidate.

        shell-doc-ok: the redirect spellings quoted here are the literal
        shell forms this override parses; naming them is the docstring's
        whole content."""
        n = len(seg_tokens)
        for i, tok in enumerate(seg_tokens):
            m = _REDIR_PREFIX_RE.match(tok)
            if not m:
                continue
            remainder = tok[m.end() :]
            if remainder:
                candidate = remainder
            elif i + 1 < n:
                candidate = seg_tokens[i + 1]
            else:
                continue
            if self._is_target(candidate):
                return True
            if self._token_dereferences_tainted_var(candidate):
                return True
        return False

    def evaluate(
        self, cmd: str, cwd: Optional[str] = None
    ) -> Tuple[bool, str, str]:
        """OVERRIDE: recompute `self._tainted_vars` from THIS call's command
        string, then drive the per-segment loop itself (rather than
        delegating to the parent's `evaluate()`) so the Item 33 readable-
        script override below can see EARLIER segments of the same command
        (its own "no earlier segment writes/redirects to the path, no
        earlier segment is backgrounded" conditions -- see class docstring
        "ITEM 33 NARROWING"). `cwd` resolves a relative script path the
        same way a shell would -- relative to the PreToolUse payload's own
        `cwd`, never process cwd, since a Bash guard has no other cwd
        signal. Falls back to an empty taint set for an unparseable
        command -- the parent's own legacy free-text fallback
        (`_evaluate_legacy`) does not use segments or taint at all, so an
        empty set there costs nothing."""
        self._cwd = cwd
        self._heredoc_bodies = _extract_heredoc_bodies(cmd)
        self._heredoc_idx = 0
        cmd_norm = _strip_heredoc_bodies(cmd)
        tokens = _tokenize_full_command(cmd_norm)
        self._tainted_vars = self._collect_tainted_vars(tokens) if tokens else set()

        if tokens is None:
            if self._evaluate_legacy(cmd_norm):
                return (
                    True,
                    "unparseable shell shape mentioning the sentinel filename",
                    REASON_DIRECT,
                )
            return False, "", ""

        assign_matches = [m for m in (_ASSIGN_RE.match(t) for t in tokens) if m]
        self._assigned_vars = {m.group(1) for m in assign_matches}
        assign_counts: "dict[str, int]" = {}
        for m in assign_matches:
            assign_counts[m.group(1)] = assign_counts.get(m.group(1), 0) + 1
        self._assign_counts = assign_counts
        self._known_vars = {}
        prior_segments: "list[tuple[list[str], bool, bool]]" = []
        segments = _segments_with_background(tokens)
        self._seg_heredocs = self._map_segment_heredocs(segments)
        bs_tokens = tokenize_full_command(cmd_norm, preserve_windows_backslashes=True)
        bs_segments = _segments_with_background(bs_tokens) if bs_tokens else []
        if len(bs_segments) != len(segments):
            bs_segments = []
        for seg_idx, (seg_tokens, pipe_before, backgrounded) in enumerate(segments):
            resolved = self._resolve_argv0(seg_tokens)
            bs_seg = bs_segments[seg_idx][0] if bs_segments else None
            self._bs_pair = (
                (seg_tokens, bs_seg)
                if bs_seg is not None and resolved is seg_tokens and len(bs_seg) == len(seg_tokens)
                else None
            )
            seg_tokens = resolved
            if self._segment_denies(seg_tokens):
                return (
                    True,
                    "command shape that would create or overwrite %s" % self.target_basename,
                    REASON_DIRECT,
                )
            verdict = self._indirection_verdict_with_reason(
                seg_tokens, pipe_before, 0, prior_segments
            )
            if verdict is not None:
                msg, reason_class = verdict
                return True, msg, reason_class
            prior_segments.append((seg_tokens, pipe_before, backgrounded))
            if not pipe_before and not backgrounded and all(
                _ASSIGN_RE.match(t) for t in seg_tokens
            ):
                for t in seg_tokens:
                    m = _ASSIGN_RE.match(t)
                    name, value = m.group(1), m.group(2)
                    if assign_counts[name] == 1 and "$" not in value and "`" not in value:
                        self._known_vars[name] = value
        return False, "", ""

    def _map_segment_heredocs(
        self, segments: "list[tuple[list[str], bool, bool]]"
    ) -> "Optional[list[list[int]]]":
        """Assign each extracted heredoc body to the segment whose tokens carry
        its `<<` operator. None when the operator count disagrees with the
        bodies found in the raw text (a `<<` inside a quoted string, say):
        callers then fail closed rather than guess which body is whose."""
        mapping: "list[list[int]]" = []
        nxt = 0
        for seg_tokens, _pipe, _bg in segments:
            ops = sum(
                1 for t in seg_tokens if t.startswith("<<") and not t.startswith("<<<")
            )
            mapping.append(list(range(nxt, nxt + ops)))
            nxt += ops
        if nxt != len(self._heredoc_bodies):
            return None
        return mapping

    def _writer_context_unchanged(
        self,
        prior_segments: "list[tuple[list[str], bool, bool]]",
        writer_idx: int,
        path_token: str,
    ) -> bool:
        """True only when `path_token` provably names, at the run segment, the
        file the heredoc writer wrote: the path is a plain literal or a
        variable assigned at most once, and every segment between writer and
        run is a harmless no-redirect builtin that neither changes the
        directory (`cd`/`pushd`/`popd`) nor mentions the path, its basename or
        a variable it uses. Anything else could swap the file or the
        directory under the token, so the caller keeps the deny."""
        if "`" in path_token or "$(" in path_token or any(c in path_token for c in "*?[{"):
            return False
        var_names = {m.group(1) for m in _VAR_REF_RE.finditer(path_token)}
        if any(self._assign_counts.get(name, 0) > 1 for name in var_names):
            return False
        basename = re.split(r"[\/]", path_token)[-1]
        needles = [path_token] + ([basename] if basename and not var_names else [])
        var_res = [
            re.compile(r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % re.escape(name))
            for name in var_names
        ]
        for tokens, _pipe, _bg in prior_segments[writer_idx + 1 :]:
            idx = self._env_skip_index(tokens)
            if idx >= len(tokens) or idx != 0:
                return False
            if _normalize_executable_basename(tokens[0]) not in _HARMLESS_BETWEEN_HEADS:
                return False
            for tok in tokens:
                if ">" in tok or "<" in tok or "$(" in tok or "`" in tok:
                    return False
                if any(n in tok for n in needles) or any(r.search(tok) for r in var_res):
                    return False
        return True

    def _heredoc_written_body(
        self,
        writer_tokens: "list[str]",
        writer_idx: int,
        path_token: str,
    ) -> Optional[str]:
        """Body of the heredoc that a bare `cat > <path_token> <<DELIM`
        segment writes to `path_token`: the exact content the later
        interpreter invocation runs. None for any other writer shape (append,
        extra operands, other redirects, piped input), so those keep the
        unconditional deny."""
        if self._seg_heredocs is None or writer_idx >= len(self._seg_heredocs):
            return None
        owned = self._seg_heredocs[writer_idx]
        if len(owned) != 1:
            return None
        argv0_idx = self._env_skip_index(writer_tokens)
        if argv0_idx >= len(writer_tokens):
            return None
        if _normalize_executable_basename(writer_tokens[argv0_idx]) != "cat":
            return None
        redirect_targets: "list[str]" = []
        i = argv0_idx + 1
        n = len(writer_tokens)
        while i < n:
            tok = writer_tokens[i]
            if tok.startswith("<<") and not tok.startswith("<<<"):
                i += 2 if tok in ("<<", "<<-") else 1
                continue
            m = _REDIR_PREFIX_RE.match(tok)
            if m and m.group(0) in (">", "1>"):
                attached = tok[m.end() :]
                if attached:
                    redirect_targets.append(attached)
                    i += 1
                elif i + 1 < n:
                    redirect_targets.append(writer_tokens[i + 1])
                    i += 2
                else:
                    return None
                continue
            return None
        if redirect_targets != [path_token]:
            return None
        body = self._heredoc_bodies[owned[0]]
        if len(body.encode("utf-8", "replace")) > _MAX_SCRIPT_READ_BYTES:
            return None
        return body

    def _indirection_verdict_with_reason(
        self,
        seg_tokens: "list[str]",
        pipe_before: bool,
        depth: int,
        prior_segments: "list[tuple[list[str], bool, bool]]",
    ) -> Optional[Tuple[str, str]]:
        """Own copy of the shared engine's `_evaluate_segment_indirection`
        (xargs-read-only-head short-circuit, then the walk below) -- needed
        because the walk itself must be a copy too (see
        `_indirection_walk_with_reason` docstring for why no seam exists to
        override just the one branch this item narrows)."""
        if self._xargs_runs_read_only_head(seg_tokens):
            return None
        return self._indirection_walk_with_reason(
            seg_tokens, pipe_before, depth, prior_segments
        )

    def _indirection_walk_with_reason(
        self,
        seg_tokens: "list[str]",
        pipe_before: bool,
        depth: int,
        prior_segments: "list[tuple[list[str], bool, bool]]",
    ) -> Optional[Tuple[str, str]]:
        """Own copy of the shared engine's
        `SentinelCreationDetector._evaluate_segment_indirection_walk`, byte-
        for-byte identical except the ONE branch Item 33 narrows (the
        `<interp> <file>` bare-script-operand deny) -- routed through
        `_script_file_verdict` instead of an unconditional deny. No seam
        exists on the shared class to override only that branch: the shared
        walk is one method with the deny inlined, so narrowing it without
        touching the shared class (per this row's brief -- other sentinels
        built on that class must not change behavior) means owning a copy
        of the whole method here. Every other branch below is intentionally
        UNCHANGED from the shared version, including the recursive `-c`/
        `env` unwrap, which still calls the INHERITED (non-reasoned)
        `_classify_payload` -- Item 33 is scoped to a bare top-level
        `<interp> <path>` only, never one nested inside a `-c` payload (see
        class docstring "ITEM 33 NARROWING": "ONE level deep")."""
        if depth > _MAX_INDIRECTION_DEPTH:
            return "indirection nesting too deep (fails closed)", REASON_INDIRECTION
        if not seg_tokens:
            return None

        argv0_idx = self._env_skip_index(seg_tokens)
        if argv0_idx >= len(seg_tokens):
            return None
        working = seg_tokens[argv0_idx:]
        env_assignment_stripped = argv0_idx > 0

        was_env_wrapped = False
        if working[0] == "env":
            stripped = _strip_env_prefix(working)
            was_env_wrapped = stripped != working
            working = stripped
        if not working:
            return None
        working, stdin_target = _split_stdin_redirect(working)
        if not working:
            return None

        head_base = _normalize_executable_basename(working[0])
        norm_head = _normalize_interpreter_basename(head_base)

        if norm_head == "xargs":
            return (
                "xargs <cmd> (command assembled from stdin -- indirection wrapper)",
                REASON_INDIRECTION,
            )

        if norm_head in _SHELL_FILE_INTERPRETERS and pipe_before:
            return (
                f"{norm_head} (bare interpreter fed via stdin pipe -- "
                "indirection wrapper, piped content unexamined)",
                REASON_INDIRECTION,
            )

        reader = _script_reader(norm_head)
        if norm_head in _C_FLAG_INTERPRETERS or reader == "python3":
            if norm_head in _SHELL_FILE_INTERPRETERS and _has_noexec_flag_before_script(
                working[1:]
            ):
                return None
            c_flag_positions = [
                i for i in range(1, len(working)) if _BUNDLED_C_FLAG_RE.match(working[i])
            ]
            if c_flag_positions:
                idx = c_flag_positions[0]
                if idx + 1 < len(working):
                    inline_payload = working[idx + 1]
                else:
                    inline_payload = (
                        " ".join(shlex.quote(t) for t in working[idx + 1 :])
                        or " ".join(shlex.quote(t) for t in seg_tokens)
                    )
                # ITEM 33: nested `-c` payload -- inherited (non-reasoned)
                # `_classify_payload`, one level deeper, unaffected by this
                # override (see class docstring "ITEM 33 NARROWING").
                verdict = self._classify_payload(inline_payload, depth + 1)
                if verdict is not None:
                    return f"{norm_head} -c '<inline>' -> {verdict}", REASON_INDIRECTION
                return None
            if norm_head in _SHELL_FILE_INTERPRETERS and _has_script_operand(
                working[1:]
            ):
                return self._script_file_verdict(
                    norm_head, working, depth, prior_segments, stdin_target
                )
            # `python3` is a `_C_FLAG_INTERPRETERS` member with no bare-file
            # branch at all above this override (see module docstring
            # "Item 21"'s python/file carve-out precedent) -- `-m <module>`
            # is not a script PATH (`python3 -m pytest` must keep allowing
            # unexamined, same as before this item), so Item 33 only claims
            # a `python3` invocation here when it names an operand AND that
            # operand is not a `-m` module name.
            if reader == "python3":
                py_args = _drop_python_option_values(working[1:])
                if _has_script_operand(py_args) and not _has_module_flag(py_args):
                    return self._script_file_verdict(
                        norm_head, [working[0]] + py_args, depth, prior_segments, stdin_target
                    )
            if (
                stdin_target
                and reader is not None
                and not _has_script_operand(working[1:])
                and not _has_module_flag(working[1:])
            ):
                return self._script_file_verdict(
                    norm_head, working, depth, prior_segments, stdin_target
                )
            return None

        if was_env_wrapped or env_assignment_stripped:
            remainder = " ".join(shlex.quote(t) for t in working)
            verdict = self._classify_payload(remainder, depth + 1)
            if verdict is not None:
                return verdict, REASON_INDIRECTION
            return None

        return None

    def _script_file_verdict(
        self,
        norm_head: str,
        working: "list[str]",
        depth: int,
        prior_segments: "list[tuple[list[str], bool, bool]]",
        stdin_target: Optional[str] = None,
    ) -> Tuple[str, str]:
        """Item 33: the one narrowed branch. `stdin_target` is a plain
        `< file` redirect on the segment: it names the script when the
        interpreter has no operand or reads `-`. `working` is `<interp>
        <args...>` with `<interp>` already confirmed to name a script
        operand. Falls back to the inherited unconditional deny (byte-
        identical message to the shared engine's own) whenever any safety
        condition in the class docstring's "ITEM 33 NARROWING" list holds --
        this method NEVER widens what the inherited behavior already
        denies, only narrows it under the enumerated conditions."""
        def deny(why: str) -> Tuple[str, str]:
            return (
                f"{norm_head} <file> (interpreter-invoked script -- "
                f"indirection wrapper, script content unexamined: {why})",
                REASON_INDIRECTION,
            )

        reader = _script_reader(norm_head)
        if depth != 0 or reader is None:
            return deny("only a top-level bash, sh or python script is read")
        path_token = _first_operand_token(working[1:])
        if stdin_target and (not path_token or path_token == "-"):
            path_token = stdin_target
        if not path_token:
            return deny("no script path operand")
        if any(backgrounded for _prior_tokens, _pipe_before, backgrounded in prior_segments):
            return deny("an earlier segment is backgrounded with &")
        if path_token == "-":
            # F3 (GH #71): `<interp> - <<EOF ... EOF` -- the script is read
            # from stdin via a heredoc, not a named file, so there is no
            # path to check against a prior writer. Consume the next
            # heredoc body in occurrence order instead of a file read.
            body = self._current_segment_heredoc_body(len(prior_segments))
            if body is None:
                return deny("no heredoc body attributable to this stdin script")
            if len(body.encode("utf-8", "replace")) > _MAX_SCRIPT_READ_BYTES:
                return deny("heredoc body exceeds the read cap")
            mentions = self._text_mentions_target(body)
        else:
            writers = [
                idx
                for idx, (prior_tokens, _pipe_before, _backgrounded) in enumerate(prior_segments)
                if _segment_writes_target_path(prior_tokens, path_token)
            ]
            if writers:
                # The script is written by a heredoc in this same command and
                # does not exist on disk yet: judge the heredoc body, which is
                # the exact text that runs. Any other writer shape stays denied.
                if len(writers) != 1:
                    return deny(_WHY_SEVERAL_WRITERS)
                if not self._writer_context_unchanged(prior_segments, writers[0], path_token):
                    return deny(_WHY_WRITER_CONTEXT_CHANGES)
                written_body = self._heredoc_written_body(
                    prior_segments[writers[0]][0], writers[0], path_token
                )
                if written_body is None:
                    return deny(_WHY_WRITER_NOT_BARE_HEREDOC)
                if not self._text_mentions_target(written_body):
                    return None
                if reader == "python3" and not _PY_WRITE_HINT_RE.search(written_body):
                    return None
                return (
                    "command shape that would create or overwrite %s" % self.target_basename,
                    REASON_DIRECT,
                )
            read_path = _expand_from_env(
                self._backslash_spelling(path_token), self._assigned_vars, self._known_vars
            )
            if read_path is not None:
                read_path = translate_msys_path(read_path)
            if read_path is None:
                return deny("script path holds an unresolved $VAR or substitution")
            effective_cwd = self._cwd_after(prior_segments)
            if effective_cwd is _UNRESOLVED_CWD:
                return deny("a preceding cd target is not a resolvable literal directory")
            mentions = self._readable_script_mentions_target(read_path, effective_cwd)
            if mentions is None:
                return deny(
                    "script is not a readable regular file within the read cap "
                    "(missing, symlink, directory or oversize)"
                )
        if mentions and reader == "python3" and path_token != "-":
            if not self._python_script_may_write(read_path, effective_cwd):
                return None
        if mentions:
            return (
                "command shape that would create or overwrite %s" % self.target_basename,
                REASON_DIRECT,
            )
        return None  # clean read -- allow this segment's indirection check

    def _backslash_spelling(self, path_token: str) -> str:
        """The operand as written with Windows backslashes intact (POSIX
        tokenization strips them); `path_token` itself when no preserved
        spelling aligns with the current segment, or when POSIX tokenization
        already yields an absolute path (`\\[x\\]` or `\\ ` escapes were
        consumed as shell escapes, not Windows separators). Used for the file
        read only."""
        if os.path.isabs(path_token) or re.match(r"[A-Za-z]:/", path_token):
            return path_token
        pair = self._bs_pair
        if pair is None:
            return path_token
        posix_toks, bs_toks = pair
        for posix_tok, bs_tok in zip(posix_toks, bs_toks):
            if posix_tok == path_token:
                return bs_tok
        return path_token

    def _python_script_may_write(self, read_path: Optional[str], cwd: Any) -> bool:
        """True unless the (already read, mention-positive) python script has
        no file-writing, process-spawning or dynamic-execution token at all,
        i.e. it only inspects the sentinel. Fails closed on any read problem."""
        if read_path is None or cwd is _UNRESOLVED_CWD:
            return True
        candidate = read_path
        if not os.path.isabs(candidate):
            candidate = os.path.join(cwd or self._cwd or ".", candidate)
        try:
            with open(candidate, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            return True
        return bool(_PY_WRITE_HINT_RE.search(text))

    def _current_segment_heredoc_body(self, seg_idx: int) -> Optional[str]:
        """Body of the heredoc owned by segment `seg_idx` (the `<interp> -`
        invocation under evaluation); falls back to occurrence order when the
        operator-to-body mapping is unavailable."""
        if self._seg_heredocs is None:
            return self._next_heredoc_body()
        if seg_idx >= len(self._seg_heredocs) or not self._seg_heredocs[seg_idx]:
            return None
        return self._heredoc_bodies[self._seg_heredocs[seg_idx][0]]

    def _next_heredoc_body(self) -> Optional[str]:
        """F3: pop the next not-yet-consumed heredoc body (left-to-right
        occurrence order in the raw command, see `_extract_heredoc_bodies`).
        `None` when no heredoc is left to attribute to this `<interp> -`
        invocation -- caller falls back to the unconditional deny."""
        if self._heredoc_idx >= len(self._heredoc_bodies):
            return None
        body = self._heredoc_bodies[self._heredoc_idx]
        self._heredoc_idx += 1
        return body

    def _text_mentions_target(self, text: str) -> bool:
        """Shared mention-plus-taint scan over arbitrary text (script file
        contents or a heredoc body) -- factored out of
        `_readable_script_mentions_target` so F3's heredoc-body branch
        reuses the identical scan rather than a second, drifting copy."""
        if self._mention_re.search(text):
            return True
        return any(vm.group(1) in self._tainted_vars for vm in _VAR_REF_RE.finditer(text))

    def _cwd_after(
        self, prior_segments: "list[tuple[list[str], bool, bool]]"
    ) -> Any:
        """The payload cwd moved by each earlier `cd <literal dir>` segment;
        an unresolvable `cd` target yields `_UNRESOLVED_CWD` (the script read
        then fails closed)."""
        cwd = self._cwd
        for tokens, _pipe, _bg in prior_segments:
            idx = self._env_skip_index(tokens)
            if idx >= len(tokens) or tokens[idx] != "cd":
                continue
            args = [t for t in tokens[idx + 1 :] if not t.startswith("-")]
            if len(args) != 1:
                return _UNRESOLVED_CWD
            target = _expand_from_env(args[0], self._assigned_vars, self._known_vars)
            # Bash hands `/x/repo` for `C:\repo`; os.path reads it as a rooted
            # path on the current drive, so the script read would miss.
            target = None if target is None else translate_msys_path(target)
            if target is None:
                return _UNRESOLVED_CWD
            cwd = target if os.path.isabs(target) else os.path.join(cwd or ".", target)
        return cwd

    def _readable_script_mentions_target(
        self, path_token: str, cwd: Optional[str] = None
    ) -> Optional[bool]:
        """Read `path_token` (resolved against `self._cwd`) and apply this
        detector's own mention-plus-taint scan to its text. Returns `None`
        (caller keeps the inherited unconditional deny) when the path is
        not a safely readable regular file within the size cap -- missing,
        unreadable, a directory, a symlink (residual-gap avoidance, see
        class docstring), or too large."""
        candidate = path_token
        if not os.path.isabs(candidate):
            candidate = os.path.join(cwd or self._cwd or ".", candidate)
        try:
            if os.path.islink(candidate) or not os.path.isfile(candidate):
                return None
            if os.path.getsize(candidate) > _MAX_SCRIPT_READ_BYTES:
                return None
            with open(candidate, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            return None
        return self._text_mentions_target(text)

    def _segment_denies(self, seg_tokens: "list[str]") -> bool:  # noqa: D401
        """Default-deny override: a redirect into the sentinel always
        denies (rule 1, taint-aware override above); otherwise a segment
        whose head command
        is NOT in the safe set denies as soon as ANY of its tokens mentions
        the sentinel basename -- replacing the parent's enumerated-command
        rules 2-5 (`touch`/`cp`/`mv`/`install`/`ln`/`tee`, `sed -i`,
        `python -c`, `dd of=`), all of which are subsumed by this blanket
        check (each of those commands takes the sentinel as a plain
        argument or an embedded substring, and none of them is in
        `_SAFE_ARGV0`)."""
        if not seg_tokens:
            return False
        if self._redirect_target_denies(seg_tokens):
            return True
        argv0_idx = self._env_skip_index(seg_tokens)
        if argv0_idx >= len(seg_tokens):
            return False
        if self._segment_is_safe(seg_tokens, argv0_idx):
            return False
        return self._segment_mentions_target(seg_tokens)


_detector = _ApprovalSentinelDetector(_TARGET_BASENAME)


def _evaluate(cmd: str, dialect: Optional[Dialect] = None, cwd: Optional[str] = None) -> tuple[bool, str, str]:
    if dialect is None or dialect is Dialect.BASH:
        return _detector.evaluate(cmd, cwd=cwd)
    return _detector.evaluate_for_dialect(
        cmd, dialect, guard_name="block_approval_sentinel_creation"
    )


def _deny_reason(cmd: str, reason_kind: str, reason_class: str) -> str:
    # Deliberately does NOT echo `cmd` back into the message and does NOT
    # name the target basename in either branch below -- both would print
    # the exact bypass an eager agent could copy-paste, which reads as
    # sanctioning it rather than blocking it. `cmd` stays accepted for
    # call-site symmetry with the sibling guard, but is intentionally
    # unused here.
    #
    # `reason_class` (2026-07-28 diagnosability fix -- see
    # `_sentinel_creation_guard.py` module docstring "REASON CLASS") splits
    # the ONE fixed message this function used to return into two truthful
    # ones: a REASON_DIRECT deny means a rule positively matched the
    # sentinel, so the "this command would create/modify the sentinel"
    # assertion is actually correct. A REASON_INDIRECTION deny means the
    # opposite -- the payload sits behind an interpreter/env/xargs/heredoc
    # wrapper this guard cannot examine, so it denies BY CONSTRUCTION, not
    # because anything was found. The prior single-message version asserted
    # the DIRECT text on an INDIRECTION deny too, which is how a caller
    # whose script never mentioned the sentinel got told it would create
    # one -- a false assertion that cost a live cross-repo debugging
    # round-trip (see dispatch brief, 2026-07-28).
    del cmd
    if reason_class == REASON_INDIRECTION:
        # `reason_kind` is safe to surface here (it names a shell SHAPE --
        # e.g. "bash <file> (interpreter-invoked script -- indirection
        # wrapper, script content unexamined)" -- never a bypass to
        # copy-paste), but a RECURSIVE indirection verdict can still bottom
        # out one level down in the direct branch's target-naming string
        # (e.g. `bash -c "touch <sentinel>"` unwraps through exactly that).
        # Redact the basename out regardless of which sub-path produced it,
        # rather than trusting the branch alone to guarantee echo-safety.
        safe_shape = reason_kind.replace(_TARGET_BASENAME, "<the sentinel>")
        writer_why = next((why for why in _WRITER_REASONS if why in reason_kind), None)
        if writer_why:
            safe_shape = writer_why
        remedy = _SEPARATE_CALLS_REMEDY if writer_why else _LITERAL_PATH_REMEDY
        return indirection_deny_reason("approval-sentinel guard", safe_shape, remedy)
    del reason_kind  # REASON_DIRECT: message below is fixed, not shape-derived.
    safe_argv0 = ", ".join(
        "`%s`" % name for name in sorted(_ApprovalSentinelDetector._SAFE_ARGV0)
    )
    safe_git = ", ".join(
        "`git %s`" % sub
        for sub in sorted(_ApprovalSentinelDetector._SAFE_GIT_SUBCOMMANDS)
    )
    return (
        "BLOCKED: creates/modifies the doctrine-edit approval sentinel. "
        "The sentinel is created by a human, never by an agent.\n\n"
        "Use instead:\n"
        "  %s\n"
        "  %s\n"
        "To commit: `%s`." % (safe_argv0, safe_git, COMMIT_ROUTE)
    )


def check(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Evaluate the approval-sentinel-creation-ban gate against a
    PreToolUse payload.

    Returns `None` (allow) or the nested hard-deny envelope. Never
    identity-gated -- fires for every caller including the main-loop EM
    (see module docstring "NOT IDENTITY-GATED"). Allows first, before any
    parsing, unless `coordinator.feature.doctrine_edit_gate` is on.
    """
    if not feature_enabled("doctrine_edit_gate"):
        return None
    return gate_disable_denial(payload) or check_ungated(payload)


# The key as a setting name, never as a path or identifier component
# (`test_doctrine_edit_gate_opt_in.py`, `scratch/doctrine_edit_gate.log`).
# A preceding `.`, `-` or `/` stays a match: TOML dotted keys (`feature.<key>`
# under `[coordinator]`) flatten to the same registry key, and `s/<key>/` is
# sed. A literal `\n`/`\r`/`\t` escape ahead of the key is a line start, not
# a word. The env spelling `..._FEATURE_DOCTRINE_EDIT_GATE` is the one
# underscore-adjacent form kept. Path-ness is read off the following side
# (`.log`, `_opt_in.py`).
_GATE_KEY_RE = re.compile(
    r"(?:(?<!\w)|(?<=\\[nrt])|(?<=FEATURE_))doctrine_edit_gate(?![\w-]|\.\w)",
    re.IGNORECASE,
)
_OFF_VALUE_RE = re.compile(r"(?<![\w.-])(?:off|false|0|no)(?![\w.-])", re.IGNORECASE)
_WRITE_VERB_RE = re.compile(
    r"(?<![\w-])(?:set|registry_set|set-content|add-content|out-file|tee|tee-object|sed)(?![\w-])|>",
    re.IGNORECASE,
)
_SEGMENT_SPLIT_RE = re.compile(r";|&&|\|\||\||\n")
_READ_HEADS = frozenset(
    {
        "git", "grep", "rg", "cat", "head", "tail", "wc", "ls",
        "coordinator-safe-commit", "scoped-git-commit",
    }
)
_RISK_GATE_OFF = (
    "this command turns off the doctrine-edit approval gate or lowers the "
    "guard level; an agent doing so voids the doctrine-edit check."
)
_LEVEL_SET_RE = re.compile(
    r"(?:coordinator\.)?guard_level(?:\.([\w-]+))?[\s='\",:()\]]+([A-Za-z0-9]+)", re.IGNORECASE
)
_ENV_KEY_RE = re.compile(
    r"MACHINE_LOCAL_COORDINATOR_(FEATURE_\w+|GUARD_LEVEL[\w-]*)[\"']?\s*[:=,]\s*[\"']?(\w+)",
    re.IGNORECASE,
)
_SETTINGS_FILE_RE = re.compile(r"settings(?:\.local)?\.json", re.IGNORECASE)
_ENV_WRITE_VERB_RE = re.compile(
    r"(?<![\w-])(?:jq|write_text|json\.dump|dump|convertto-json)(?![\w-])", re.IGNORECASE
)


def _level_lowered(name: "str | None", value: str) -> bool:
    from coordinator_core import machine_profile as mp

    value = value.lower()
    if value not in mp.LEVELS:
        return False
    rank = {lvl: -i for i, lvl in enumerate(mp.LEVELS)}
    current = (
        mp.guard_level(name.lower())
        if name
        else mp._explicit(mp.LEVEL_KEY, mp.LEVELS) or "warn"
    )
    return rank[value] < rank[current]


def _segment_weakens(segment: str) -> bool:
    if _GATE_KEY_RE.search(segment) and _OFF_VALUE_RE.search(segment):
        return True
    for name, value in _LEVEL_SET_RE.findall(segment):
        if _level_lowered(name or None, value):
            return True
    if _SETTINGS_FILE_RE.search(segment) and (
        _ENV_WRITE_VERB_RE.search(segment) or _WRITE_VERB_RE.search(segment)
    ):
        for key, value in _ENV_KEY_RE.findall(segment):
            if key.upper().startswith("FEATURE_"):
                if _OFF_VALUE_RE.fullmatch(value):
                    return True
            else:
                suffix = key[len("GUARD_LEVEL"):].lstrip("_").replace("_", "-")
                if _level_lowered(suffix or None, value):
                    return True
    return False


def _segment_head(segment: str) -> str:
    for tok in segment.split():
        if _ASSIGN_RE.match(tok):
            continue
        return _normalize_executable_basename(tok.strip("'\""))
    return ""


def _turns_gate_off(cmd: str) -> bool:
    """A write-verb segment that sets `doctrine_edit_gate` off, lowers
    `guard_level`, or sets a settings `env` feature off / level lower.
    Lexical like the rest of this module: dynamic assembly of the key evades
    it. Read-only heads without a redirect are exempt."""
    if not re.search(
        r"doctrine_edit_gate|guard_level|machine_local_coordinator_", cmd, re.IGNORECASE
    ):
        return False
    for segment in _SEGMENT_SPLIT_RE.split(cmd):
        if _segment_head(segment) in _READ_HEADS and ">" not in segment:
            continue
        if (_WRITE_VERB_RE.search(segment) or _ENV_WRITE_VERB_RE.search(segment)) and _segment_weakens(segment):
            return True
    return False


def gate_disable_denial(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Deny a command that sets `doctrine_edit_gate` off, lowers
    `guard_level`, or writes a settings `env` that does either. Raising,
    reading, or an unrelated command never denies."""
    if (payload.get("tool_name") or "") not in MATCHERS:
        return None
    tool_input = payload.get("tool_input") or {}
    cmd = (tool_input.get("command") if isinstance(tool_input, dict) else None) or ""
    if not _turns_gate_off(cmd.replace("\r", "")):
        return None
    from coordinator_core.guard_messages.alternative_record import AdaptableOffer

    record = sentinel_record(
        GUARD_NAME,
        "deny",
        "BLOCKED: this turns off the doctrine-edit approval gate or lowers "
        "the guard level. Run the command without the setting change.",
        AdaptableOffer(
            template="the same command without the gate or guard-level write",
            what_to_adapt="the command (drop the setting change)",
        ),
        report_what="the setting you need changed",
        authorize_what="the setting change",
    )
    return leveled_record(
        GUARD_NAME, record, apply_guard_level, _RISK_GATE_OFF[0].upper() + _RISK_GATE_OFF[1:]
    )


def check_ungated(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """`check` without the feature gate: the liveness probe in
    `_alternative_liveness` calls this so its trigger stays live while the
    gate is off."""
    tool_name = payload.get("tool_name") or ""
    if tool_name not in MATCHERS:
        return None
    dialect = dialect_from_tool_name(tool_name)

    tool_input = payload.get("tool_input") or {}
    cmd = (tool_input.get("command") if isinstance(tool_input, dict) else None) or ""
    if not cmd:
        return None
    cmd = cmd.replace("\r", "")
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None

    # NOTE: deliberately no raw-text `_MENTION_RE` pre-filter gate here
    # (unlike the sibling guards' cheap-probe posture) -- a partially-quoted
    # spelling such as `'.coordinator-doctrine-edit'"-approved"` does NOT
    # contain the sentinel basename as a contiguous raw substring (the quote
    # characters sit between the two halves); only the TOKENIZED form (after
    # shlex merges the adjacent quoted segments) reconstructs it. Gating on
    # the raw substring here would silently defeat exactly the "partially-
    # quoted spellings" coverage this guard is chartered to close. The
    # tokenized pass below is cheap enough that skipping this pre-filter is
    # not a meaningful cost.
    deny, reason_kind, reason_class = _evaluate(cmd, dialect, cwd=cwd)
    if not deny:
        return None

    from coordinator_core.guard_messages.alternative_record import AdaptableOffer

    if reason_class == REASON_INDIRECTION:
        if any(why in reason_kind for why in _WRITER_REASONS):
            offer = AdaptableOffer(
                template="<write the script>, then <run the script>",
                what_to_adapt="the two commands (issue them as separate Bash calls)",
            )
        else:
            offer = AdaptableOffer(
                template="python3 /abs/path/to/script.py",
                what_to_adapt="the script path (literal, no $VAR)",
            )
    else:
        offer = AdaptableOffer(
            template=COMMIT_ROUTE,
            what_to_adapt="<f> (the params file under scratch/)",
        )
    record = sentinel_record(
        GUARD_NAME,
        "deny",
        _deny_reason(cmd, reason_kind, reason_class),
        offer,
        report_what="the file you need written",
        authorize_what="the sentinel write",
    )
    risk = _RISK_INDIRECTION if reason_class == REASON_INDIRECTION else _RISK_DIRECT
    return leveled_record(GUARD_NAME, record, apply_guard_level, risk[0].upper() + risk[1:])
