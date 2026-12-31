"""coordinator_core.bash_guards.guard_doctrine_surface_bash_write --
PreToolUse(Bash|PowerShell) hard-deny guard closing the Bash escape from the
C7 doctrine admission gate (coordinator-content-repo's ``check-claude-md-size.py``,
registered on ``Write|Edit|MultiEdit`` only).

Port of coordinator-content-repo's ``coordinator/hooks/scripts/guard-doctrine-surface-
bash-write.py`` (1537 lines, 488 executable), one of the four folded
PreToolUse(Bash) guards ``preuse-bash-dispatch.py`` runs in-process ahead of
the engine dispatch (see ``docs/plans/2026-08-28-the-four-folded-bash-
guards-get-registered-not-folded.md`` C4) -- this module ports the LOGIC
into the engine's own registered guard chain (``dispatch.py``) so DoE's
in-process fold can be deleted without the cold path losing coverage. Same
predicate, same SINK-based detection strategy; only the transport and the
governed-identifier SOURCE differ (see "GOVERNED IDENTIFIER SOURCE" below).

THE DEFECT THIS CLOSES: a shell redirect (``cat > file``, ``printf >>
file``, ``tee``), an interpreter payload (``python3 -c "open(p,'w').write(
...)"``, ``sed -i``, ``perl -i``), or a heredoc writes a governed doctrine
surface with the Write|Edit|MultiEdit admission gate never firing at all.
This guard is the mirror-image on the Bash/PowerShell surface, the same
paired-guard idiom already established for ``docs/plans/**``
(``write_guards.block_subagent_plan_body_write`` paired with
``bash_guards.block_subagent_plan_body_bash_write``).

GOVERNED IDENTIFIER SOURCE -- the one deliberate divergence from the DoE
original. DoE's copy imports ``_claude_md_ledger.GOVERNED_AUTHORING_
SURFACES`` at module import time and builds its identifier tables once, at
import, from that fixed tuple. This port CANNOT do that: it has no local
``_claude_md_ledger`` (a non-package module reachable only by
``sys.path.insert``, the wrong seam for a fleet-shared process -- see C3's
own body) and per this plan's own Anti-scope, the governed-authoring-
surfaces manifest must be read PER CALL, never memoized, so a cached
manifest cannot freeze to whichever session booted a resident warm server.
So every identifier-dependent helper below takes the caller's resolved
``identifiers_lower: Tuple[str, ...]`` as an explicit parameter rather than
reading a module-level constant -- see ``check()``, which is the one place
per call that turns the caller-supplied ``governed_surfaces`` list into that
tuple (``_governed_identifiers_lower``) and threads it down. No module-level
mutable cache exists anywhere in this file.

DETECTION STRATEGY -- deny by the WRITE SINK, not by the presence of shell
punctuation anywhere in the command (per this plan's own Anti-scope: "Do not
preserve DoE's cheap-detection variant ... The cheap version denied ordinary
read pipelines"):

  1. GOVERNED-IDENTIFIER MENTION (fast path). If no governed identifier
     (full repo-relative path or bare basename, case-folded) appears
     anywhere in the command text, the command cannot be directed at a
     governed surface by any means this guard can see -> ALLOW immediately.

  2. TOP-LEVEL SEGMENTATION. The command is split at top-level ``;``,
     ``&&``, ``||``, ``|``, and newline -- outside quotes and
     ``(...)``/``$(...)`` grouping -- so a pipe or semicolon embedded in a
     quoted argument does not fracture one logical command. Each segment is
     classified independently: a segment that does not itself mention a
     governed identifier cannot deny the command on its own.

  3. PER-SEGMENT SINK CLASSIFICATION. A segment that DOES mention a
     governed identifier is denied if it also contains, in that SAME
     segment: a write marker (``>``/``>>`` not fd-duplication/``/dev/null``,
     ``tee``, ``sed -i``/``perl -i``, ``cp``/``mv``/``install``/``dd``/
     ``truncate``, a write-mode ``open(...)``/``.write(``/``.write_text(``/
     ``.write_bytes(``, ``ex``/``ed``, ``patch``/``rsync``, ``curl -o``,
     ``wget -O``, ``sed ... w <file>``) OR an indirection marker
     (``python``/``python3``/``perl``/``ruby``/``node``, a ``sh``/``bash``/
     ``zsh -c`` subshell, ``eval``, ``xargs``, a backtick, or ``$(...)``) --
     inside an interpreter payload this guard cannot reliably prove a
     mention is a read, so it fails CLOSED.

  4. CROSS-SEGMENT VARIABLE-ASSIGNMENT INDIRECTION. If a segment is (or
     opens with) ``NAME=...`` whose value mentions a governed identifier,
     the WHOLE command is checked for a write marker (not scoped to that
     segment) -- "command assembly from a variable" stays denied by
     construction.

  5. FAIL-CLOSED POSTURE. Once an interpreter/indirection marker AND a
     governed-identifier mention are BOTH present in the same segment (or
     via point 4), the shape is denied unconditionally -- this guard never
     tries to parse whether an interpreter payload is actually reading or
     writing.

  6. READ-SHAPE CARVE-OUT. A segment mentioning a governed identifier but
     containing no write/indirection marker (``cat``, ``head``, ``grep``,
     ``wc``, ``git show/log/diff/status/cat-file``, ``ls``, ``stat``, ...)
     is a read and ALLOWED, even chained via ``|``/``;``/``&&`` with
     unrelated segments -- a pipeline whose SINK is read-only must not be
     denied merely because an upstream/downstream stage mentions an
     unrelated tool.

  7. GIT CONTENT-SAFE SUBCOMMAND CARVE-OUT (``commit``, ``add``, ``log``,
     ``show``, ``diff``, ``status``, ``cat-file``, ``tag``, ``notes``,
     ``rev-parse``, ``ls-files``, ``blame``) -- an allow-LIST, never a
     deny-list. Includes the ``ceremony.scoped_git_commit`` wrapper family
     (``scoped-git-commit``, ``coordinator-safe-commit``, ``spinoff-
     deliverable-and-commit``, basename-exact, ``.cmd``-suffix and
     case-insensitive on Windows), since a commit-message mentioning a
     governed surface in prose is not a path operand. Heredoc bodies are
     stripped first (data, not live shell); quoted spans are stripped
     before the write-marker re-scan (message prose containing ``>`` stays
     allowed) but code-execution markers are re-scanned on the UNSTRIPPED
     text (``git commit -m "$(python3 -c '...')"`` still denies); for
     ``git add``/``git commit`` only the operands after the subcommand are
     quote-stripped first, so a quoted ``python3`` in a message is prose
     while an env prefix or ``-c`` value before the subcommand still denies.

  8. GIT CONTENT-MUTATING SUBCOMMANDS ARE THEMSELVES A WRITE MARKER
     (``checkout``, ``restore``, ``switch``, ``apply``, ``reset``,
     ``clean``, ``rm``, ``mv``, ``stash``, ``revert``, ``cherry-pick``,
     ``merge``, ``rebase``, ``pull``) -- ``git checkout HEAD~5 --
     CLAUDE.md`` overwrites working-tree content with no redirect, ``tee``,
     or interpreter at all.

  9. ``coordinator_core.session.claude_md_grant`` CLI CARVE-OUT -- its
     write target is its own grant record for every subcommand, never the
     governed file, so a ``python3 -m coordinator_core.session.
     claude_md_grant`` invocation is read-shape for the governed-identifier
     mention (a real write marker outside a quoted argument still denies).
     CROSS-REPO INVARIANT: this rests on that module's write target never
     changing -- a new subcommand, force-write flag, or path argument there
     requires co-review here (that module is an engine-plane module this
     port CAN see locally, unlike DoE's original comment which flagged it
     as an unauditable cross-repo dependency).

  10. XARGS PIPE INDIRECTION -- ``echo CLAUDE.md | xargs tee`` substitutes
      the identifier into a DIFFERENT segment at runtime; any segment
      containing bare ``xargs`` in a command mentioning a governed
      identifier ANYWHERE denies, whole-command-scoped like point 4.

  11. INTERPRETER-INVOCATION READ-SHAPE -- a segment whose own command
      token IS an interpreter, no OS-exec escape hatch, no ``eval``/
      ``xargs``, is not a ``-m <module>`` invocation, and whose
      governed-identifier mention does NOT survive quoted-span stripping
      (i.e. it is quoted content, e.g.
      ``python3 -c "print('reads a governed surface')"``) is read-shape.

      NARROWED BY SINK 2026-08-29. This carve-out used to decline on ANY
      write marker in the segment. An interpreter payload is a SINGLE
      segment, so a governed read and an unrelated write shared it and the
      carve-out never applied -- the same defect point 4 carried, one leg
      over. A write marker now declines only when
      ``_interpreter_write_sinks_are_ungoverned`` cannot clear it: every
      write must be an analysable literal-path ``open()`` in a write mode
      landing on a non-governed path. Anything else -- a non-literal path,
      a file object bound to a name, a redirect, ``tee``, ``sed -i`` -- is
      unreadable here and still declines.

  12. ASSIGNMENT-CAPTURED-SUBSTITUTION READ-SHAPE -- port of coordinator-content-repo's
      Item-4 EM-stage-governed-doctrine-edit allowance
      (``coordinator/hooks/scripts/guard-doctrine-surface-bash-write.py``,
      sha ``5f7f50067004e15ab50592ef4c38cf836d29d928``,
      ``_is_assignment_captured_substitution_read_shape``). A segment that
      is nothing but ``NAME=$(...)``/``NAME="$(...)"`` -- e.g.
      ``f=$(ls ~/snippets/em-operating-doctrine.md)`` -- does not deny
      under point 3 merely for the bare ``$(...)`` indirection marker: the
      substitution's own inner command is scanned for its own write/
      indirection markers instead, and a segment carrying anything beyond
      the bare assignment (a trailing redirect, a second statement) is not
      this shape at all and falls through to the existing checks unchanged.

NEGATIVE-SPEC (accepted over-denial, preserved from the original): a segment
mentioning a governed surface AND an unrelated write marker in the SAME
segment (``git diff CLAUDE.md > /tmp/out.txt``) still denies -- this guard
does not parse which argument a redirect targets within one segment. A
second same-segment over-denial WAS an interpreter payload writing an
unrelated destination while quoting a governed filename; point 11's
by-sink narrowing (2026-08-29) closes it for the analysable literal-open
shape and leaves it standing everywhere else, by design.

A THIRD, UPSTREAM hole is open and is NOT an over-denial: point 1's
prefilter is plain substring matching, so a payload splitting the name
across a concatenation (``open('CLAU' 'DE.md', 'w')``) never reaches any
leg. Filed with its own measurement and a perf constraint at
``state/bug-backlog/2026-08-29-string-concatenation-defeats-the-governed-
identifier-prefilter.yaml``; pinned by a test that asserts the current
wrong behaviour so the fix cannot land silently.

DEFAULT-ON. The doctrine-edit gate is on every profile: ``check``
allows first, before any parsing, only after ``machine-local set
coordinator.feature.doctrine_edit_gate off`` has been run.

Contract: ``check(payload, governed_surfaces) -> Optional[Dict[str, Any]]``
(this package's own convention, replacing DoE's stdin/exit-code ``main()``).
``governed_surfaces`` is the per-call list ``dispatch.py``'s own
``resolve_governed_authoring_surfaces()`` resolves (never imported directly
by this module -- see "GOVERNED IDENTIFIER SOURCE"); ``None`` or an empty
list fails OPEN (this guard has nothing to key its detection on, mirroring
that resolver's own fail-open contract on a manifest miss). Fires only on
``tool_name in MATCHERS`` (``"Bash"`` or ``"PowerShell"`` -- both dialects
can redirect; see the plan's own C4 row).

Spec backlink: docs/plans/2026-08-28-the-four-folded-bash-guards-get-
registered-not-folded.md § C4; original: docs/plans/2026-07-30-boot-
doctrine-cut-and-refill-gate.md § C7a (coordinator-content-repo)
"""

from __future__ import annotations

import ast
import fnmatch
import io
import os
import posixpath
import re
import shlex
import tokenize
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from coordinator_core.bash_guards._command_tokenizer import (
    exceeds_tokenizable_ceiling,
    normalize_executable_basename,
    resolve_command_positions,
)
from coordinator_core._settings_home import LEGACY_SETTINGS_DIR_NAME, SETTINGS_DIR_NAME
from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES
from coordinator_core.machine_profile import apply_guard_level, feature_enabled
from coordinator_core.session import record_homes
from coordinator_core.write_guards._doctrine_edit_sentinel import (
    admit_advisory,
    deny_reason,
    git_dir_for,
    sentinel_present,
)
from coordinator_core.write_guards._guard_level import doctrine_surface_risk
from coordinator_core.bash_guards._write_bump_sink_shapes import (
    extract_interpreter_payload_write_sink_targets,
    extract_write_sink_targets_for_segment,
)
from coordinator_core import request_cwd

CLASS = "hard-deny"
MATCHERS = COMMAND_TOOL_NAMES
PRIORITY = 41

# Page-level on purpose: the section fragment alone cost ~75 prose bytes of the
# 220-byte cap (MESSAGE_PROSE_CAP_BYTES). The page's own section for this guard
# is "Doctrine-surface Bash-write guard: carve-outs and remedies".
_WIKI_ANCHOR = "coordinator/docs/wiki/guards/guard-message-concision.md"


#: Sizing records are schema-checked on Write/Edit only; the same sink
#: predicate refuses a shell write into their home.
_SIZING_RECORD_IDENTIFIERS = (Path(record_homes.home_dir("", "sizings")).as_posix() + "/",)
_SIZING_RECORD_DENY = (
    "Shell write into state/sizings bypasses the sizing-object schema check. "
    "New record: `sizing-assemble --write`. Amend: `sizing.record_pm_resolution` "
    "or `sizing-accept-exit-criterion`. "
    "Register: `sizing-assemble --register <yaml> --write <sizing>`. "
    "Plan scaffold: `coordinator-doc-new --type plan --sizing-object <yaml>`."
)


#: A literal-path redirect (``> p``, ``>> p``, ``2> p``), target unquoted or
#: quoted, ended by whitespace/operator. fd duplication (``2>&1``) never
#: matches: ``&`` is neither a target character nor skipped.
_LITERAL_REDIRECT_RE = re.compile(
    r"(?<![>&\d])\d?>>?[ \t]*(?:\"(?P<dq>[^\"$`\\\n]+)\"|'(?P<sq>[^'\n]+)'"
    r"|(?P<bare>[^\s;&|\"'<>()$`\\]+))(?=[\s;&|)]|$)"
)


def _strip_ungoverned_redirects(
    cmd: str, identifiers_lower: Tuple[str, ...]
) -> Optional[str]:
    """``cmd`` with every literal-path redirect removed, or ``None`` when that
    judgement is unavailable: no such redirect, a redirect target that names a
    governed identifier, or a command carrying a heredoc / live substitution
    (the target of a write there is not readable from the text)."""
    if "<<" in cmd or "$(" in cmd or "`" in cmd:
        return None
    removed = 0
    names_governed = False

    def _drop(match: "re.Match[str]") -> str:
        nonlocal removed, names_governed
        target = match.group("dq") or match.group("sq") or match.group("bare") or ""
        if target.lower() == "/dev/null":
            return match.group(0)
        if _mentions_governed_identifier(target, identifiers_lower):
            names_governed = True
            return match.group(0)
        removed += 1
        return " "

    stripped = _LITERAL_REDIRECT_RE.sub(_drop, cmd)
    if names_governed or not removed:
        return None
    return stripped


_CP_MV_FLAGS_WITH_ARG = frozenset({"-S", "--suffix", "-m", "--mode", "-o", "--owner", "-g", "--group"})
_CP_MV_UNJUDGED_CHARS = frozenset(";&|<>$`\n()*?[{~\\")


def _cp_mv_lands_in_home(cmd: str, identifiers_lower: Tuple[str, ...]) -> Optional[bool]:
    """For a lone ``cp``/``mv``/``install`` whose written operand (the last
    positional, or the ``-t`` target) is readable: whether it names a governed
    home (cp/install sources are only read; ``mv`` removes its source, so any
    ``mv`` operand counts as written). ``None`` for anything not a single plain
    command, which the full predicate judges."""
    if any(ch in _CP_MV_UNJUDGED_CHARS for ch in cmd):
        return None
    if exceeds_tokenizable_ceiling(cmd):
        return None
    try:
        words = shlex.split(cmd)
    except ValueError:
        return None
    if not words or words[0] not in ("cp", "mv", "install"):
        return None
    positional: List[str] = []
    target: Optional[str] = None
    pending: Optional[str] = None
    flags_done = False
    for word in words[1:]:
        if pending is not None:
            if pending == "-t":
                target = word
            pending = None
        elif not flags_done and word == "--":
            flags_done = True
        elif not flags_done and word.startswith("--target-directory="):
            target = word.split("=", 1)[1]
        elif not flags_done and word in ("-t", "--target-directory"):
            pending = "-t"
        elif not flags_done and word in _CP_MV_FLAGS_WITH_ARG:
            pending = "-"
        elif not flags_done and word.startswith("-") and len(word) > 1:
            if word[1:2] != "-" and (word[1:2] == "t" or "t" in word[1:] or word == "-d"):
                return None
            if word[1:2] != "-" and "d" in word[1:] and words[0] == "install":
                return None
        else:
            positional.append(word)
    if pending is not None:
        return None
    if target is not None:
        written = [target]
        if not positional:
            return None
    else:
        if len(positional) < 2:
            return None
        written = [positional[-1]]
    if words[0] == "mv":
        written = positional + ([target] if target is not None else [])
    bare_home = tuple(i.rstrip("/") for i in identifiers_lower)
    return any(
        _mentions_governed_identifier(w, identifiers_lower)
        or any(h in w.lower() for h in bare_home)
        for w in written
    )


#: Programs that write only through a shell redirect, so a command made of
#: them writes exactly where its redirects point. Excluded on purpose: ``sort``
#: (``-o FILE``), ``uniq`` (second operand is an output file) and ``cd`` (makes
#: a later relative redirect land in the store without naming it).
_READ_ONLY_PROGRAMS = frozenset({
    "grep", "egrep", "fgrep", "rg", "head", "tail", "cat", "wc",
    "ls", "cut", "tr", "echo", "printf", "pwd", "test", "[", "true",
    "basename", "dirname", "stat", "file", "diff", "realpath", "cd",
})
_XARGS_VALUE_FLAGS = frozenset({"-I", "-n", "-P", "-L", "-s", "-d", "-E", "-a"})

#: Any unquoted ``>``/``>>`` redirect with a readable target; unlike
#: ``_LITERAL_REDIRECT_RE`` a ``$`` may appear in the target, to be resolved
#: against the command's own assignments.
_ANY_REDIRECT_RE = re.compile(
    r"(?<![>&\d])\d?>>?[ \t]*(?:\"(?P<dq>[^\"`\\\n]+)\"|'(?P<sq>[^'\n]+)'"
    r"|(?P<bare>[^\s;&|\"'<>()`\\]+))(?=[\s;&|)]|$)"
)


def _unquoted_mask(text: str) -> "list[bool]":
    """Per character: True when it is outside every quote and not escaped."""
    mask: "list[bool]" = []
    quote: Optional[str] = None
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
            mask.append(False)
        elif ch == "\\" and quote != "'":
            escaped = True
            mask.append(False)
        elif quote:
            if ch == quote:
                quote = None
            mask.append(False)
        elif ch in ("'", '"'):
            quote = ch
            mask.append(False)
        else:
            mask.append(True)
    return mask


#: Flag names that conventionally name a destination, so their store value is a
#: write the script performs, not a read argument.
_WRITE_FLAG_RE = re.compile(
    r"--(?:[\w-]*-)?(?:out|outfile|output|outputfile|dest|destination|write|save|to|into|target|append|export|emit)(?:-[\w-]*)?",
    re.IGNORECASE,
)


def _is_script_run_with_store_flag_values(words: "list[str]") -> bool:
    """``python <script>.py ... --flag <store path> ...``: an interpreter run of a
    script file whose every store mention is the value of a ``--flag`` (a read
    argument, as ``--sizing state/sizings/x.yaml``). A positional store path, a
    short flag, ``-c``/``-m`` or any non-script invocation is not this shape."""
    if len(words) < 2 or not re.fullmatch(
        r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?", _command_token_basename(words[0]).lower()
    ):
        return False
    if not words[1].lower().endswith(".py") or _names_store(words[1]):
        return False
    for pos in range(2, len(words)):
        word = words[pos]
        if not _names_store(word):
            continue
        if word.startswith("--"):
            if "=" not in word or _names_store(word.split("=", 1)[0]):
                return False
            flag = word.split("=", 1)[0]
        elif not words[pos - 1].startswith("--") or "=" in words[pos - 1]:
            return False
        else:
            flag = words[pos - 1]
        if _WRITE_FLAG_RE.fullmatch(flag):
            return False
    return True


def _segment_writes_outside_store(segment: str) -> bool:
    """True when ``segment`` provably writes nowhere in the sizing store: every
    redirect target resolves to a path outside it, and the command word is a
    sanctioned writer or a read-only program (``xargs`` unwrapped)."""
    ids = _SIZING_RECORD_IDENTIFIERS
    bare_home = tuple(i.rstrip("/") for i in ids)
    mask = _unquoted_mask(segment)
    redirects = [m for m in _ANY_REDIRECT_RE.finditer(segment) if mask[m.start()]]
    blanked = segment
    for match in reversed(redirects):
        target = match.group("dq") or match.group("sq") or match.group("bare") or ""
        if target.lower() != "/dev/null":
            if "$" in target or "~" in target:
                return False
            if _mentions_governed_identifier(target, ids) or any(
                h in target.lower() for h in bare_home
            ):
                return False
        blanked = blanked[: match.start()] + " " + blanked[match.end():]
    if _is_sanctioned_sizing_writer_shape(blanked):
        return True
    if _has_write_marker(_strip_quoted_spans(blanked)):
        return False
    if exceeds_tokenizable_ceiling(blanked):
        return False
    try:
        words = shlex.split(blanked)
    except ValueError:
        return False
    idx = 0
    while idx < len(words) and _ASSIGN_RE.match(words[idx]):
        idx += 1
    if idx >= len(words):
        return True
    prog = _command_token_basename(words[idx]).lower()
    if re.sub(r"\.exe$", "", prog) == "coordinator-invoke":
        return True
    if (
        re.fullmatch(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?", prog)
        and words[idx + 1:idx + 2] == ["-c"]
        and len(words) == idx + 3
        and _is_pure_python_c_body(words[idx + 2])
    ):
        return True
    if _is_script_run_with_store_flag_values(words[idx:]):
        return True
    if prog == "xargs":
        idx += 1
        while idx < len(words) and words[idx].startswith("-"):
            idx += 2 if words[idx] in _XARGS_VALUE_FLAGS else 1
        if idx >= len(words):
            return False
    return _command_token_basename(words[idx]).lower() in _READ_ONLY_PROGRAMS


def _without_data_heredocs(cmd: str) -> Optional[str]:
    """``cmd`` with each real heredoc's operator, body and terminator removed,
    so the command is judged by its own redirects. ``None`` when that is not
    readable: a heredoc that is stdin-as-program (its body is code), an
    unterminated one, or an unquoted-delimiter body the shell would expand.
    A ``<<`` inside a quoted span is text, not a heredoc, and is left alone."""
    lines = cmd.split("\n")
    out: "list[str]" = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        idx += 1
        mask = _unquoted_mask(line)
        match = next(
            (
                m
                for m in _HEREDOC_START_RE.finditer(line)
                if mask[m.start()] and line[m.start() - 1 : m.start()] != "<"
            ),
            None,
        )
        if match is None:
            out.append(line)
            continue
        if _STDIN_PROGRAM_RE.search(line[: match.start()] + " "):
            return None
        scan = idx
        while scan < len(lines) and lines[scan].strip() != match.group(2):
            scan += 1
        if scan >= len(lines):
            return None
        if not match.group(1) and any(
            "`" in body_line or "$(" in body_line for body_line in lines[idx:scan]
        ):
            return None
        out.append(line[: match.start()] + " " + line[match.end():])
        idx = scan + 1
    return "\n".join(out)


def _writes_nothing_into_store(cmd: str) -> bool:
    """True when every segment of ``cmd`` is judged by its real write
    destination to land outside the sizing store. Text that merely names the
    store inside a quoted argument, or a pipeline of read-only programs, is not
    a write. Heredocs, substitutions and anything unresolved return False and
    fall to the full predicate."""
    if "<(" in cmd:
        return False
    if "<<" in cmd:
        cmd = _without_data_heredocs(cmd)
        if cmd is None:
            return False
    expanded = _expand_local_assignments(cmd)
    if _has_live_command_substitution(expanded):
        return False
    return all(
        _segment_writes_outside_store(segment)
        for segment in _split_top_level_segments(expanded)
        if segment.strip()
    )


def _names_store(text: str) -> bool:
    ids = _SIZING_RECORD_IDENTIFIERS
    return _mentions_governed_identifier(text, ids) or any(
        i.rstrip("/") in text.lower() for i in ids
    )


def _segment_words(segment: str) -> "list[str]":
    try:
        if exceeds_tokenizable_ceiling(segment):
            raise ValueError("over the tokenizable ceiling")
        words = shlex.split(segment)
    except ValueError:
        words = segment.split()
    idx = 0
    while idx < len(words) and _ASSIGN_RE.match(words[idx]):
        idx += 1
    return words[idx:]


def _output_operands(words: "list[str]") -> "list[str]":
    """Operands a ``sort``/``uniq`` command writes its result to: ``sort -o F``
    / ``--output=F``, and ``uniq``'s second positional."""
    if not words:
        return []
    prog = _command_token_basename(words[0]).lower()
    rest = words[1:]
    if prog == "sort":
        out: "list[str]" = []
        for i, w in enumerate(rest):
            if w == "-o" or w == "--output":
                out.extend(rest[i + 1:i + 2])
            elif w.startswith("--output="):
                out.append(w[len("--output="):])
            elif w.startswith("-o") and not w.startswith("--"):
                out.append(w[2:])
            elif w.startswith("-") and not w.startswith("--") and w.endswith("o"):
                out.extend(rest[i + 1:i + 2])
        return out
    if prog == "uniq":
        positionals: "list[str]" = []
        skip = False
        for w in rest:
            if skip:
                skip = False
            elif w in ("-f", "-s", "-w"):
                skip = True
            elif not w.startswith("-"):
                positionals.append(w)
        return positionals[1:2]
    return []


def _redirect_lands_in_cwd(segment: str) -> bool:
    """A redirect whose target is relative (or unresolvable) lands in the cwd."""
    mask = _unquoted_mask(segment)
    for m in _ANY_REDIRECT_RE.finditer(segment):
        if not mask[m.start()]:
            continue
        target = m.group("dq") or m.group("sq") or m.group("bare") or ""
        if target.lower() == "/dev/null":
            continue
        if target.startswith("/") and "$" not in target:
            continue
        return True
    return False


def _store_aimed_write(cmd: str) -> bool:
    """True for shell writes into the store that carry no redirect to it:
    ``sort -o`` / ``uniq`` output operands naming it, and any write after a
    ``cd``/``pushd`` into it."""
    expanded = _expand_local_assignments(cmd)
    in_store = False
    for segment in _split_top_level_segments(expanded):
        if not segment.strip():
            continue
        words = _segment_words(segment)
        if not words:
            continue
        prog = _command_token_basename(words[0]).lower()
        if any(_names_store(o) for o in _output_operands(words)):
            return True
        if prog in ("cd", "pushd"):
            in_store = any(_names_store(w) for w in words[1:])
            continue
        if in_store:
            bare = _strip_quoted_spans(segment)
            if (
                _redirect_lands_in_cwd(segment)
                or _has_non_redirect_write_marker(bare)
                or _output_operands(words)
            ):
                return True
    return False


def _sizing_write_denied(cmd: str) -> bool:
    """Sizing-record leg of the predicate, judged by write TARGET: a redirect
    landing outside ``state/sizings`` is not a write into it, so the command
    is re-judged without those redirects. Every other write marker and every
    indirection marker still decides on the remainder. A lone cp/mv/install
    is judged by its destination operand alone."""
    lands = _cp_mv_lands_in_home(cmd, _SIZING_RECORD_IDENTIFIERS)
    if lands is not None:
        return lands
    if _store_aimed_write(cmd):
        return True
    if _writes_nothing_into_store(cmd):
        return False
    if not is_denied_bash_write(cmd, _SIZING_RECORD_IDENTIFIERS):
        return False
    remainder = _strip_ungoverned_redirects(cmd, _SIZING_RECORD_IDENTIFIERS)
    if remainder is None:
        return True
    return is_denied_bash_write(remainder, _SIZING_RECORD_IDENTIFIERS)


_OPERATION_HEADS = ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD")
_PLAIN_REV_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./^@-]*")


def _operation_in_progress(cwd: str) -> bool:
    git_dir = git_dir_for(cwd)
    return git_dir is not None and any((git_dir / head).exists() for head in _OPERATION_HEADS)


def _is_committed_blob_checkout(cmd: str) -> bool:
    """True only for one plain ``git checkout [--ours|--theirs|<rev>] -- <path>...``
    command whose every path is a literal file under the sizing home: it writes
    bytes that already passed the sizing gate at their own commit. Any other
    flag, glob, substitution, chaining or redirect is not this shape."""
    if any(ch in _CP_MV_UNJUDGED_CHARS for ch in cmd):
        return False
    if exceeds_tokenizable_ceiling(cmd):
        return False
    try:
        words = shlex.split(cmd)
    except ValueError:
        return False
    if len(words) < 5 or words[0] != "git" or words[1] != "checkout" or "--" not in words:
        return False
    sep = words.index("--")
    selector, paths = words[2:sep], words[sep + 1:]
    if len(selector) != 1 or not paths:
        return False
    rev = selector[0]
    if rev not in ("--ours", "--theirs") and not _PLAIN_REV_RE.fullmatch(rev):
        return False
    home = _SIZING_RECORD_IDENTIFIERS[0]
    for path in paths:
        norm = posixpath.normpath(path)
        if not norm.startswith(home):
            return False
    return True


def _governed_identifiers_lower(surfaces: List[str]) -> Tuple[str, ...]:
    """Case-folded, de-duplicated, longest-first tuple of every full
    repo-relative path AND bare basename from ``surfaces`` -- the per-call
    mirror of DoE's import-time ``_GOVERNED_IDENTIFIERS_LOWER``. Computed
    fresh on every ``check()`` call; never cached at module scope (see
    module docstring "GOVERNED IDENTIFIER SOURCE")."""
    identifiers: "set[str]" = set()
    for surface in surfaces:
        identifiers.add(surface)
        identifiers.add(surface.rsplit("/", 1)[-1])
    return tuple(sorted((i.lower() for i in identifiers), key=len, reverse=True))


_SAFE_REDIRECT_RE = re.compile(r"\d?>&\d|>>?\s*/dev/null")
_BARE_REDIRECT_RE = re.compile(r">>?")


def _has_redirect_marker(text: str) -> bool:
    stripped = _SAFE_REDIRECT_RE.sub("", text)
    return bool(_BARE_REDIRECT_RE.search(stripped))


_TEE_RE = re.compile(r"\btee\b")
_SED_INPLACE_RE = re.compile(r"\bsed\b.{0,120}?(-i\b|--in-place\b)", re.DOTALL)
_PERL_INPLACE_RE = re.compile(r"\bperl\b.{0,120}?-i\b", re.DOTALL)
_PERL_WRITE_OPEN_RE = re.compile(r"\bopen\s*\(\s*[\w$]+\s*,\s*['\"]\s*\+?>")
_CP_MV_RE = re.compile(
    r"(?:^|[|&;()]|\|\||&&)\s*(?:\w+=\S*\s+)*(?:sudo\s+|command\s+|env\s+)*"
    r"\b(cp|mv|install|dd|truncate)\b"
)
_SORT_OUTPUT_RE = re.compile(
    r"(?:^|[|&;()]|\|\||&&)\s*(?:\w+=\S*\s+)*(?:sudo\s+|command\s+|env\s+)*"
    r"sort\b[^;&|\n]*?\s(?:-[A-Za-z]*o|--output)"
)
_WRITE_MODE_OPEN_RE = re.compile(r"open\([^)]*['\"][wax]['\"]")
_WRITE_METHOD_RE = re.compile(r"\.write(_text|_bytes)?\(")
_EX_ED_RE = re.compile(r"\b(ex|ed)\b")
_PATCH_RSYNC_RE = re.compile(r"\b(patch|rsync)\b")
_CURL_OUTPUT_RE = re.compile(r"\bcurl\b.{0,200}?(-o\b|--output\b)", re.DOTALL)
_WGET_OUTPUT_RE = re.compile(r"\bwget\b.{0,200}?(-O\b|--output-document\b)", re.DOTALL)
_SED_WRITE_SCRIPT_RE = re.compile(r"\bsed\b.{0,200}?\bw\s+\S", re.DOTALL)

#: PowerShell's own write verbs. `MATCHERS` has declared `"PowerShell"` since
#: this guard was written, but every marker above it is a POSIX shape, so a
#: `Set-Content CLAUDE.md x` reached no write marker at all and the guard
#: bare-cleaned on the dialect it claimed to cover -- exactly the
#: declaration-without-capability gap
#: `test_no_false_clean_on_unparsed_dialect.py` exists to name. Measured
#: 2026-08-30: `Set-Content`/`Add-Content`/`Out-File` all missed, while the
#: bash-idiom `echo x > <gov>` denied.
#:
#: Cmdlet names are matched case-insensitively (PowerShell itself is), and
#: each is anchored at a token boundary so `Set-ContentType` is not one.
#: `Set-Item`/`New-Item`/`Remove-Item`/`Move-Item`/`Copy-Item` are the
#: item-level writes; `Tee-Object` mirrors `tee`; the `>`/`>>` operators are
#: already covered by `_BARE_REDIRECT_RE`, which is dialect-neutral.
_PS_WRITE_CMDLET_RE = re.compile(
    r"(?<![\w-])(?:"
    r"Set-Content|Add-Content|Out-File|Tee-Object|Set-Item|New-Item"
    r"|Remove-Item|Move-Item|Copy-Item|Rename-Item|Clear-Content"
    r")(?![\w-])",
    re.IGNORECASE,
)


def _redirect_target_token(segment: str) -> Optional[str]:
    """The token immediately following the last real (non-fd-duplication,
    non-``/dev/null``) bare ``>``/``>>`` in ``segment``. ``None`` when
    ``segment`` carries no such redirect, or it is trailing with nothing
    after it.

    Literal joins are folded first (``> 'CLAU''DE.md'``). This token is read
    for its IDENTITY, never its offsets, so rewriting the segment here is
    safe -- and an unfolded read stopped at the first closing quote, returning
    a truncated name that matched no governed identifier. That is how a split
    name reached a real redirect target and was allowed."""
    segment = _fold_literal_joins(segment)
    masked = _SAFE_REDIRECT_RE.sub(lambda m: " " * len(m.group(0)), segment)
    last = None
    for match in _BARE_REDIRECT_RE.finditer(masked):
        last = match
    if last is None:
        return None
    rest = segment[last.end():].lstrip()
    if not rest:
        return None
    if rest[0] in ("'", '"'):
        quote = rest[0]
        end = rest.find(quote, 1)
        return rest[1:end] if end != -1 else rest[1:]
    end = 0
    while end < len(rest) and not rest[end].isspace():
        end += 1
    return rest[:end]


def _has_non_redirect_write_marker(text: str) -> bool:
    """DoE-parity helper (``guard-doctrine-surface-bash-write.py``, coordinator-content-repo
    sha ``5f7f50067004e15ab50592ef4c38cf836d29d928``): every write-marker
    family that is NOT a bare ``>``/``>>`` redirect -- ``tee``, an in-place
    editor, ``cp``/``mv``/``install``/``dd``/``truncate``, a write-mode
    ``open()``, a ``.write(``/``.write_text(``/``.write_bytes(`` call,
    ``ex``/``ed``, ``patch``/``rsync``, ``curl -o``, ``wget -O``, a ``sed``
    write script, or a write-shaped PowerShell cmdlet. Split out from
    ``_has_write_marker`` so a caller that has already resolved the redirect
    question on its own (``_has_write_marker_for_point3``'s quoted-redirect
    fallback below) can ask this half alone, without re-triggering the
    redirect check it just finished."""
    folded = _fold_literal_joins(text)
    for pattern in (
        _TEE_RE,
        _SED_INPLACE_RE,
        _PERL_INPLACE_RE,
        _PERL_WRITE_OPEN_RE,
        _CP_MV_RE,
        _SORT_OUTPUT_RE,
        _WRITE_MODE_OPEN_RE,
        _WRITE_METHOD_RE,
        _EX_ED_RE,
        _PATCH_RSYNC_RE,
        _CURL_OUTPUT_RE,
        _WGET_OUTPUT_RE,
        _SED_WRITE_SCRIPT_RE,
        _PS_WRITE_CMDLET_RE,
    ):
        if pattern.search(text) or pattern.search(folded):
            return True
    return False


def _has_write_marker(text: str) -> bool:
    if _has_redirect_marker(text):
        return True
    return _has_non_redirect_write_marker(text)


# An interpreter as a command word only: `\b` alone matched `python` inside a
# hyphenated operand (a sizing slug minted from the ask's words), so a plain
# read of `state/sizings/...-python-....yaml` was denied as an indirection.
_INTERPRETER_RE = re.compile(
    r"(?:^|(?<=[\s;&|(`'\"/]))(python(?:\d+(?:\.\d+)*)?|perl|ruby|node)(?:\.exe)?"
    r"(?=$|[\s;&|)`'\"])"
)
_SHELL_DASH_C_RE = re.compile(r"\b(sh|bash|zsh)\b.{0,40}?-c\b", re.DOTALL)
_EVAL_RE = re.compile(r"\beval\b")
_XARGS_RE = re.compile(r"\bxargs\b")
_CMD_SUBST_RE = re.compile(r"\$\(|`")

_INDIRECTION_PATTERNS = (
    _INTERPRETER_RE,
    _SHELL_DASH_C_RE,
    _EVAL_RE,
    _XARGS_RE,
)


def _has_live_command_substitution(text: str) -> bool:
    """``$(`` or a backtick the shell would EXECUTE: not inside single quotes,
    not backslash-escaped. Unbalanced quotes are unreadable and fail closed
    to the raw `_CMD_SUBST_RE` scan."""
    quote = ""
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        if quote != "'" and (ch == "`" or text.startswith("$(", i)):
            return True
        i += 1
    return bool(quote) and bool(_CMD_SUBST_RE.search(text))


_READONLY_SUBST_RE = re.compile(
    r"\$\(\s*(?:cat|head|tail|wc|date|basename|dirname)\b[^()`$<>|;&\n]*\)"
)


def _has_indirection_marker(text: str, *, quote_aware: bool = True) -> bool:
    """``quote_aware=False`` for a command carrying any heredoc: the segment
    splitter cuts bodies into per-line segments, so an unquoted body's
    expanding ``$(`` can sit inside quotes the segment alone cannot see
    through."""
    # A substitution that only reads a file executes nothing the segment's own
    # write markers do not already judge.
    text = _READONLY_SUBST_RE.sub(" ", text)
    substitution = (
        _has_live_command_substitution(text)
        if quote_aware
        else bool(_CMD_SUBST_RE.search(text))
    )
    return substitution or any(
        pattern.search(text) for pattern in _INDIRECTION_PATTERNS
    )


#: A ZERO-WIDTH literal join: two quote characters with nothing between them
#: but an optional ``+``, each optionally backslash-escaped. Covers shell
#: adjacency (``'CLAU''DE.md'``), Python implicit concatenation (the same
#: bytes), Python explicit concatenation (``'CLAU' + 'DE.md'``), either quote
#: style, mixed between them, and the escaped form a payload nested inside a
#: double-quoted shell word must use (``'CLAU'+\"DE.md\"``).
#: WHITESPACE-SEPARATED words are deliberately NOT joined: ``'a' 'b'`` is one
#: string in Python but two arguments in shell, and folding it would invent
#: governed mentions in ordinary commands. That is why a gap requires a ``+``.
#:
#: THIRD ALTERNATIVE -- a WORD-INTERNAL quote, i.e. one with a non-space
#: character on BOTH sides. Pair-folding alone leaves an ODD quote standing,
#: and one surviving quote separates the name just as well as two did.
#: Measured live 2026-08-31, a real Bash call that was ALLOWED and created
#: shell-doc-ok: quotes the live bash specimen the guard parses.
#: the file: ``echo probe > "$S/CLAUDE""".md``. Three adjacent quotes; the
#: pair rule consumed two and left ``claude".md``, which matches no governed
#: identifier. Real bash concatenates the lot and wrote ``CLAUDE.md``.
#:
#: This is shell semantics, not a heuristic: inside ONE word, quotes are
#: pure delimiters and every one of them is removed -- ``a"b"c`` is the
#: single word ``abc``. The whitespace guard above is what keeps ``'a' 'b'``
#: two arguments, and it is preserved exactly: a quote with space on either
#: side is not word-internal and is left alone, so a quoted target
#: containing spaces (``> "my file.md"``) still parses as before.
#:
#: Direction of error, per this function's own contract: folding is applied
#: IN ADDITION to the raw text, so a wider fold can only admit MORE commands
#: to the sink legs, never fewer. An over-fold costs a sink-leg evaluation
#: that then declines; an under-fold is the bypass above.
_LITERAL_JOIN_RE = re.compile(
    r"\\?['\"]\\?['\"]|\\?['\"]\s*\+\s*\\?['\"]|(?<=\S)\\?['\"](?=\S)"
)

_LITERAL_JOIN_FOLD_PASSES = 3


def _fold_literal_joins(text: str) -> str:
    """``text`` with zero-width literal joins collapsed, so a governed name
    split across a concatenation reads as contiguous text.

    WHY THIS EXISTS: the prefilter below is plain substring matching, so
    ``open('CLAU' 'DE.md', 'w')`` named no governed surface anywhere in the
    raw command and was allowed at the fast path -- never reaching any sink
    leg (measured 2026-08-29; the defect predated both by-sink narrowings).
    Folding is applied IN ADDITION to the raw text, never instead of it, so
    this can only ever admit more commands to the sink legs, never fewer.

    Bounded: each pass strictly shortens the string, and the loop stops when
    a pass changes nothing, so a pathological payload cannot spin here.

    The quote-character test first is a HOT-PATH guard, not tidiness: this
    runs on every Bash tool call in the fleet, and a command carrying no
    quote at all cannot contain a join, so it must not pay for a regex scan
    to find that out."""
    if "'" not in text and '"' not in text:
        return text
    for _ in range(_LITERAL_JOIN_FOLD_PASSES):
        folded = _LITERAL_JOIN_RE.sub("", text)
        if folded == text:
            return text
        text = folded
    return text


def _mentions_governed_identifier(text: str, identifiers_lower: Tuple[str, ...]) -> bool:
    """Whole-command PREFILTER: does ``text`` mention a governed surface at
    all? Deliberately UNBOUNDED (plain substring) -- see module docstring
    point 1 and the original's own rationale for why an anchored prefilter
    would miss a variable-name-shaped smuggled write.

    Checked against the raw text AND its literal-join fold, so splitting the
    name across a concatenation does not evade the guard. The raw check runs
    first and short-circuits, so the ordinary case -- a command that names a
    governed surface plainly, or one that mentions none -- pays for the fold
    only when the raw text has already missed."""
    lowered = text.lower()
    if any(_identifier_in(identifier, lowered) for identifier in identifiers_lower):
        return True
    folded = _fold_literal_joins(lowered)
    if folded == lowered:
        return False
    return any(_identifier_in(identifier, folded) for identifier in identifiers_lower)


#: invariant: ``claude.md`` and ``agents.md`` are matched as whole basenames: a name that merely ends in
#: one (``coordinator-content-repo.md``, ``my_agents.md``) is not the doctrine file.
_BARE_CLAUDE_MD_RE = re.compile(r"(?<![\w.-])claude\.md")
_BARE_AGENTS_MD_RE = re.compile(r"(?<![\w.-])agents\.md")


def _identifier_in(identifier: str, lowered: str) -> bool:
    if identifier == "claude.md":
        return bool(_BARE_CLAUDE_MD_RE.search(lowered))
    if identifier == "agents.md":
        return bool(_BARE_AGENTS_MD_RE.search(lowered))
    return identifier in lowered


def _has_write_marker_for_point3(
    segment: str, identifiers_lower: Tuple[str, ...]
) -> bool:
    """Point 3's write-marker check, narrowed for the BARE-REDIRECT shape
    only -- a redirect counts as evidence of a governed write iff EITHER
    the identifier mention survives quoted-span stripping (a bare operand)
    OR the redirect's own target token names a governed identifier. When
    neither holds, every OTHER write marker is still checked at its
    existing broad, fail-closed scope."""
    if not _has_redirect_marker(segment):
        return _has_write_marker(segment)
    target = _redirect_target_token(segment)
    target_mentions = bool(target) and _mentions_governed_identifier(target, identifiers_lower)
    if target_mentions:
        return True
    stripped = _strip_quoted_spans(segment)
    if not _has_redirect_marker(stripped):
        # DoE-parity fallback (sha 5f7f50067004e15ab50592ef4c38cf836d29d928):
        # the only `>`/`>>` in the raw segment lived inside a quoted span --
        # QUOTED SCRIPT SYNTAX (an awk/sed one-liner's own `>` operator), not
        # a real redirect. Asking `_has_write_marker(without_redirect)` here
        # would re-run the (now-irrelevant) redirect check against a blindly
        # regex-substituted string; asking `_has_non_redirect_write_marker`
        # directly on the original segment is the DoE original's own move
        # and keeps this leg answering only "is there a write marker that
        # ISN'T the quoted-script `>` we just ruled out".
        return _has_non_redirect_write_marker(segment)
    bare_mention = _mentions_governed_identifier(stripped, identifiers_lower)
    if bare_mention:
        return True
    without_redirect = _BARE_REDIRECT_RE.sub(" ", _SAFE_REDIRECT_RE.sub(" ", segment))
    return _has_write_marker(without_redirect)


_CODE_EXECUTION_PATTERNS = (
    _INTERPRETER_RE,
    _SHELL_DASH_C_RE,
    _EVAL_RE,
    _XARGS_RE,
)


def _has_code_execution_marker(text: str) -> bool:
    return any(pattern.search(text) for pattern in _CODE_EXECUTION_PATTERNS)


_HEREDOC_START_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


def _strip_heredoc_bodies(text: str) -> str:
    lines = text.split("\n")
    out: "list[str]" = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        match = _HEREDOC_START_RE.search(line)
        idx += 1
        if not match:
            out.append(line)
            continue
        terminator = match.group(2)
        scan = idx
        while scan < len(lines) and lines[scan].strip() != terminator:
            scan += 1
        if scan < len(lines):
            out.append(line)
            out.append(lines[scan])
            idx = scan + 1
            continue
        term_token_re = re.compile(r"(?<!\S)" + re.escape(terminator) + r"(?!\S)")
        term_match = term_token_re.search(line, match.end())
        if term_match is None:
            out.append(line)
            continue
        out.append(line[: match.end()])
        out.append(line[term_match.start():])
    return "\n".join(out)


def _strip_data_heredoc_bodies(text: str) -> str:
    """``text`` with the body of every DATA heredoc stripped, exactly like
    ``_strip_heredoc_bodies``, EXCEPT a heredoc whose introducing line makes
    stdin the PROGRAM (``_STDIN_PROGRAM_RE``) keeps its body inline -- that
    body is executed code, not inert data, and the main deny loop below
    (``is_denied_bash_write``) needs its lines to stay analysable so a
    direct literal write inside it (``python3 <<PY\\nopen(<gov>,'w')...``)
    is still caught.

    THE OVER-FIRE THIS CLOSES: a DATA heredoc -- body text redirected
    verbatim into an ungoverned file (``cat > script.py <<'EOF' ...``) --
    denied whenever that body merely CONTAINED write-shaped text mentioning
    a governed surface, even though nothing in the command executes it.
    Quoting the delimiter does not change this: quoting only controls
    whether the shell expands the body, never whether the body is data or
    code, which is why the discriminant here is the INTRO line
    (``_STDIN_PROGRAM_RE``), not the delimiter's quoting. Measured
    2026-09-23: ``cat > state/scratch.py <<'EOF'\\nopen(<gov>,'w')...\\nEOF``
    denied with no path to the governed surface at all. See P143-T10."""
    lines = text.split("\n")
    out: "list[str]" = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        match = _HEREDOC_START_RE.search(line)
        idx += 1
        if not match:
            out.append(line)
            continue
        terminator = match.group(2)
        scan = idx
        while scan < len(lines) and lines[scan].strip() != terminator:
            scan += 1
        if scan < len(lines):
            out.append(line)
            if _STDIN_PROGRAM_RE.search(line[: match.start()] + " "):
                out.extend(lines[idx:scan])
            out.append(lines[scan])
            idx = scan + 1
            continue
        term_token_re = re.compile(r"(?<!\S)" + re.escape(terminator) + r"(?!\S)")
        term_match = term_token_re.search(line, match.end())
        if term_match is None:
            out.append(line)
            continue
        out.append(line[: match.end()])
        out.append(line[term_match.start():])
    return "\n".join(out)


#: A heredoc whose delimiter is QUOTED (``<<'PY'``, ``<<"PY"``). The quoting is
#: the whole point: the shell performs NO expansion inside such a body -- no
#: parameter expansion, no command substitution -- so a ``$(`` or a backtick
#: there is inert text by the shell's own contract, not a substitution the
#: guard is declining to analyse. `_HEREDOC_START_RE`'s own group 1 is
#: OPTIONAL and matches the unquoted form too; this pattern requires it.
_HEREDOC_QUOTED_START_RE = re.compile(r"<<-?\s*(['\"])([A-Za-z_][A-Za-z0-9_]*)\1")


def _quoted_heredoc_bodies(text: str) -> "list[str]":
    """The BODY of every QUOTED-delimiter heredoc in ``text``.

    Consumed by point 3's indirection leg alone (see
    `_lies_in_a_quoted_heredoc_body`), never by any write-marker leg: a body
    that genuinely writes a governed surface still denies through
    `_has_write_marker_for_point3` and `_has_stdin_program_var_write`, both
    of which run over these same bytes untouched.

    Deliberately NOT keyed on `_STDIN_PROGRAM_RE`: the quoting alone is what
    makes shell indirection markers inert, whether the body is a program on
    stdin (``python - <<'PY'``) or data (``cat <<'EOF' > out``). An UNQUOTED
    heredoc is excluded exactly because the shell DOES expand its body.
    """
    bodies: "list[str]" = []
    lines = text.split("\n")
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        match = _HEREDOC_QUOTED_START_RE.search(line)
        idx += 1
        if not match:
            continue
        terminator = match.group(2)
        scan = idx
        while scan < len(lines) and lines[scan].strip() != terminator:
            scan += 1
        if scan < len(lines):
            body = "\n".join(lines[idx:scan])
            idx = scan + 1
            if body:
                bodies.append(body)
    return bodies


def _lies_in_a_quoted_heredoc_body(segment: str, bodies: "Sequence[str]") -> bool:
    stripped = segment.strip()
    if not stripped:
        return False
    return any(stripped in body for body in bodies)


_STDIN_PROGRAM_RE = re.compile(
    r"(?:^|[;&|]|\s)(?:python3?|perl|ruby|node)\s+-(?=\s|$)"
    r"|(?:^|[;&|]|\s)(?:bash|sh)\s+-s(?=\s|$)"
    r"|(?:^|[;&|]|\s)(?:bash|sh)\s*(?=<<)"
    # A python3/perl/ruby/node token with NO `-` flag at all, immediately
    # followed by a heredoc, is stdin-as-program too -- exactly the same
    # shell contract already carved out for bash/sh above one line up.
    # Measured miss 2026-09-23: `python3 <<'PY' ... PY` denied nothing
    # because this regex required the `-` flag that real `python3` does
    # NOT require to read a heredoc as its script. See P143-T10.
    #
    # Anchored on END-OF-STRING (`\s*$`), not a `(?=<<)` lookahead: every
    # caller here matches this against `line[:match.start()] + " "` --
    # the text BEFORE the heredoc token, with the `<<` itself already cut
    # off -- so a lookahead for `<<` can never fire (the bash/sh third
    # alternative one line up shares this same call shape and is exactly
    # as unreachable via that path; left as-is, out of this item's scope).
    r"|(?:^|[;&|]|\s)(?:python3?|perl|ruby|node)\s*$"
)


def _stdin_program_heredoc_bodies(text: str) -> "list[str]":
    """The BODY of every heredoc whose introducing line makes stdin the
    program (``_STDIN_PROGRAM_RE``) -- for these the body IS executed code,
    unlike every other heredoc ``_strip_heredoc_bodies`` treats as inert
    stdin data."""
    bodies: "list[str]" = []
    lines = text.split("\n")
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        match = _HEREDOC_START_RE.search(line)
        idx += 1
        if not match:
            continue
        terminator = match.group(2)
        scan = idx
        while scan < len(lines) and lines[scan].strip() != terminator:
            scan += 1
        body = "\n".join(lines[idx:scan]) if scan < len(lines) else ""
        if scan < len(lines):
            idx = scan + 1
        if body and _STDIN_PROGRAM_RE.search(line[: match.start()] + " "):
            bodies.append(body)
    return bodies


_PAYLOAD_ASSIGN_RE = re.compile(
    r"(?<![\w.])([A-Za-z_][A-Za-z0-9_]*)\s*=\s*"
    r"(?:('''|\"\"\")([\s\S]*?)\2"
    r"|(['\"])([^'\"]*)\4|([^\s;&|()]+))"
)


def _has_stdin_program_var_write(cmd: str, identifiers_lower: Tuple[str, ...]) -> bool:
    for body in _stdin_program_heredoc_bodies(cmd):
        for match in _PAYLOAD_ASSIGN_RE.finditer(body):
            name = match.group(1)
            value = (
                match.group(3) or match.group(5) or match.group(6) or ""
            ).strip().replace("\\", "/")
            if " " in value:
                continue
            # The full value too: a directory-home identifier (`<home>/`) never
            # survives the basename cut.
            if not _mentions_governed_identifier(
                value, identifiers_lower
            ) and not _mentions_governed_identifier(value.rsplit("/", 1)[-1], identifiers_lower):
                continue
            deref = re.compile(
                r"open\s*\(\s*%s\s*,\s*['\"][wax]"
                r"|%s\s*,\s*['\"][wax]"
                r"|%s\s*\)\s*\.\s*write"
                r"|>\s*\$?\{?%s\}?\b"
                r"|\bPath\s*\(\s*%s\s*\)\s*\.\s*open\s*\(\s*['\"][wax]" % ((re.escape(name),) * 5)
            )
            if deref.search(body):
                return True
    return False


_PY_STDIN_DASH_RE = re.compile(r"(?:^|[;&|]|\s)python3?\s+-(?=\s|$)")
_SHELL_WORD_RE = re.compile(r"'[^']*'|\"[^\"]*\"|[^\s'\"]+")
_ARGV_REF_RE = re.compile(r"\bargv\b")
_ARGV_INDEX_RE = re.compile(r"\bsys\s*\.\s*argv\s*\[\s*(\d+)\s*\]")
_PY_STATEMENT_SPLIT_RE = re.compile(r"[;\n]")
_PY_ASSIGN_RE = re.compile(r"^\s*([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*=(?!=)(.*)$")
_PATH_WRAPPER_RE = re.compile(r"(?:(?:pathlib\s*\.\s*)?Path|os\s*\.\s*path\s*\.\s*\w+|str)\s*\(")
_PY_MOVE_SINK_RE = re.compile(r"\bshutil\s*\.\s*(?:copy\w*|move)\s*\(|\bos\s*\.\s*(?:replace|rename)\s*\(")


def _stdin_program_argv_pairs(cmd: str) -> "list[tuple[list[str], str]]":
    """(argv words after ``-``, body) for every ``python -`` heredoc in ``cmd``,
    with this command's own literal assignments expanded into the words."""
    pairs: "list[tuple[list[str], str]]" = []
    lines = _expand_local_assignments(cmd).split("\n")
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        match = _HEREDOC_START_RE.search(line)
        idx += 1
        if not match:
            continue
        terminator = match.group(2)
        scan = idx
        while scan < len(lines) and lines[scan].strip() != terminator:
            scan += 1
        body = "\n".join(lines[idx:scan]) if scan < len(lines) else ""
        if scan < len(lines):
            idx = scan + 1
        dash = None
        for dash in _PY_STDIN_DASH_RE.finditer(line[: match.start()]):
            pass
        if dash is None or not body:
            continue
        words = [w.strip("'\"") for w in _SHELL_WORD_RE.findall(line[dash.end() : match.start()])]
        pairs.append((words, body))
    return pairs


def _path_alias(expr: str, targets: "set[str]") -> bool:
    """``expr`` is one of ``targets`` with only path-preserving wrappers around it."""
    expr = expr.strip()
    while True:
        match = _PATH_WRAPPER_RE.match(expr)
        if not match:
            break
        expr = expr[match.end():].strip()
        if not expr.endswith(")"):
            return False
        expr = expr[:-1].strip()
    return expr in targets


def _writes_through(statement: str, target: str) -> bool:
    t = r"(?<![\w.])%s(?![\w\[])" % re.escape(target)
    wrapped = r"(?:(?:pathlib\s*\.\s*)?Path|os\s*\.\s*path\s*\.\s*\w+|str)\s*\(\s*%s\s*\)" % t
    subject = r"(?:%s|%s)" % (t, wrapped)
    mode = r"\s*['\"][^'\"]*[wax]"
    return bool(
        re.search(r"\bopen\s*\(\s*%s\s*,%s" % (subject, mode), statement)
        or re.search(r"%s\s*\.\s*(?:write_text|write_bytes|touch)\s*\(" % subject, statement)
        or re.search(r"%s\s*\.\s*open\s*\(%s" % (subject, mode), statement)
        or re.search(
            r"\b(?:shutil\s*\.\s*(?:copy\w*|move)|os\s*\.\s*(?:replace|rename))\s*\([^,]*,\s*%s\s*[,)]"
            % subject,
            statement,
        )
    )


def _has_stdin_program_argv_write(cmd: str, identifiers_lower: Tuple[str, ...]) -> bool:
    """A governed path passed as argv to a ``python -`` heredoc and written through.

    A variable bound to the governed path, passed to a ``python3 -`` heredoc, then ``p = sys.argv[1]`` and
    ``open(p, 'w')``: the governed name sits only in the argv word and the
    write only in the body, so no segment holds both. Denies when a write or
    move sink TARGETS the governed ``sys.argv[i]`` or a name bound to it
    through path-preserving wrappers (``Path(...)``, ``os.path.*(...)``,
    ``str(...)``). Content read from it and written elsewhere is not a
    governed write. Argv read in any non-indexed form (a slice, a loop,
    ``from sys import argv``) is unresolvable and fails closed against any
    write marker in the body."""
    for words, body in _stdin_program_argv_pairs(cmd):
        governed = {
            i + 1 for i, word in enumerate(words) if _mentions_governed_identifier(word, identifiers_lower)
        }
        if not governed:
            continue
        if len(_ARGV_REF_RE.findall(body)) != len(_ARGV_INDEX_RE.findall(body)):
            if _has_write_marker(body) or _PY_MOVE_SINK_RE.search(body):
                return True
            continue
        body = _ARGV_INDEX_RE.sub(lambda m: "sys.argv[%s]" % m.group(1), body)
        targets = {"sys.argv[%d]" % i for i in governed}
        statements = [s for s in _PY_STATEMENT_SPLIT_RE.split(body) if s.strip()]
        # Two passes so a name rebound from a bound name is followed too.
        for _ in range(2):
            for statement in statements:
                match = _PY_ASSIGN_RE.match(statement)
                if not match:
                    continue
                names = [n.strip() for n in match.group(1).split(",")]
                values = match.group(2).split(",")
                if len(names) == len(values):
                    targets.update(n for n, v in zip(names, values) if _path_alias(v, targets))
                elif any(_path_alias(v, targets) for v in values):
                    targets.update(names)
        if any(_writes_through(s, t) for s in statements for t in targets):
            return True
    return False


_PY_STRING_LITERAL_RE = re.compile(r"('''|\"\"\")[\s\S]*?\1|'[^'\n]*'|\"[^\"\n]*\"")


_BODY_OPEN_RE = re.compile(r"\bopen\s*\(\s*(?P<path>(['\"])[^'\"\n]*\2)?\s*(?P<rest>[^)]*)\)")
_BODY_PATH_SINK_RE = re.compile(
    r"\bPath\s*\(\s*(['\"])(?P<path>[^'\"\n]*)\1\s*\)\s*\.\s*write_(?:text|bytes)\s*\("
)
_BODY_UNRESOLVED_SINK_RE = re.compile(r"\.\s*(?:open|touch|mkdir)\s*\(|\bos\s*\.\s*(?:open|fdopen)\s*\(")
_BODY_DUMP_RE = re.compile(r"\.\s*dump\s*\(")
_BODY_ANY_WRITE_RE =re.compile(r"\.\s*write(?:_text|_bytes|lines)?\s*\(|\bprint\s*\([^)]*\bfile\s*=")


def _body_sinks_are_ungoverned(body: str, identifiers_lower: Tuple[str, ...]) -> bool:
    """True iff every write construct in a stdin-program body is a literal-path
    ``open(<lit>, w|a|x)`` or ``Path(<lit>).write_text/_bytes`` naming an
    ungoverned path, or the body has no write construct at all. Any write
    whose sink is not a literal (variable path, ``.write`` on an unbound
    stream, shutil/os move) returns False."""
    if _PY_MOVE_SINK_RE.search(body) or _BODY_UNRESOLVED_SINK_RE.search(body):
        return False
    if _BODY_DUMP_RE.search(body) and not any(
        _WRITE_MODE_RE.search(m.group("rest")) for m in _BODY_OPEN_RE.finditer(body)
    ):
        return False
    resolved_writes = 0
    for match in _BODY_OPEN_RE.finditer(body):
        rest = match.group("rest")
        if not _WRITE_MODE_RE.search(rest):
            continue
        if match.group("path") is None:
            return False
        if _mentions_governed_identifier(match.group("path"), identifiers_lower):
            return False
        resolved_writes += 1
    path_sinks = 0
    for match in _BODY_PATH_SINK_RE.finditer(body):
        if _mentions_governed_identifier(match.group("path"), identifiers_lower):
            return False
        path_sinks += 1
    if len(re.findall(r"\.\s*write_(?:text|bytes)\s*\(", body)) > path_sinks:
        return False
    if resolved_writes or path_sinks:
        return True
    return not _BODY_ANY_WRITE_RE.search(body)


def _has_stdin_program_unresolved_governed_write(
    cmd: str, identifiers_lower: Tuple[str, ...]
) -> bool:
    """A stdin-program heredoc body that names a governed surface anywhere and writes
    through any sink ``_body_sinks_are_ungoverned`` cannot clear.

    The by-name legs (`_has_stdin_program_var_write`, `_has_stdin_program_argv_write`)
    follow one binding shape each, so a path built (``os.path.join(d, <gov>)``,
    ``Path(d) / <gov>``) or iterated (``for n in [<gov>]``) before ``open(x, 'w')``
    escaped both. Inside one program a governed mention and an unanalysable write are
    not provably unrelated, so the pair denies. Prose literals are blanked first, the
    same carve-out point 3 honours."""
    for body in _stdin_program_heredoc_bodies(_blank_prose_literal_mentions(cmd, identifiers_lower)):
        if _mentions_governed_identifier(body, identifiers_lower) and not _body_sinks_are_ungoverned(
            body, identifiers_lower
        ):
            return True
    return False


#: ``--flag 'value'`` / ``--flag="value"``: a quoted free-text flag value.
_QUOTED_FLAG_VALUE_RE = re.compile(
    r"(?<![\w-])(?P<flag>--[\w-]+)(?P<sep>=|[ \t]+)(?P<val>'[^'\n]*'|\"[^\"\n]*\")"
)
#: Flags whose quoted value is a destination or a program, never free text.
_CODE_OR_DEST_FLAG_RE = re.compile(
    r"--(?:[\w-]*-)?(?:exec|command|cmd|script|eval|expression|program|run|shell"
    r"|regexp|file|path)(?:-[\w-]*)?",
    re.IGNORECASE,
)


def _blank_quoted_flag_value_mentions(
    segment: str, identifiers_lower: Tuple[str, ...]
) -> str:
    """``segment`` with each quoted ``--flag`` value that names a governed
    identifier replaced by ``''``: such a value is content (a ``--body``), not a
    write target. A destination or program flag, a double-quoted value carrying
    a live substitution, and a value outside a ``--flag`` are left alone."""
    if "--" not in segment:
        return segment
    mask = _unquoted_mask(segment)

    def _blank(match: "re.Match[str]") -> str:
        flag = match.group("flag")
        val = match.group("val")
        if not mask[match.start()]:
            return match.group(0)
        if _WRITE_FLAG_RE.fullmatch(flag) or _CODE_OR_DEST_FLAG_RE.fullmatch(flag):
            return match.group(0)
        if not _mentions_governed_identifier(val, identifiers_lower):
            return match.group(0)
        if val[0] == '"' and ("`" in val or "$(" in val):
            return match.group(0)
        return flag + match.group("sep") + "''"

    return _QUOTED_FLAG_VALUE_RE.sub(_blank, segment)


#: Programs whose quoted operands are code, a destination, or a wrapped command,
#: so a governed name inside one is never provably prose.
_PROSE_OPERAND_UNSAFE_PROGRAMS = frozenset({
    "sh", "bash", "zsh", "dash", "ksh", "fish", "cmd", "pwsh", "powershell",
    "eval", "exec", "xargs", "env", "sudo", "command", "nohup", "time", "timeout",
    "nice", "stdbuf", "ssh", "find", "awk", "gawk", "mawk", "sed", "perl", "ruby",
    "node", "deno", "bun", "php", "lua", "tee", "cp", "mv", "install", "dd",
    "truncate", "ex", "ed", "vi", "vim", "nano", "patch", "rsync", "curl", "wget",
    "touch", "ln", "tar", "unzip", "zip", "7z", "gzip", "gunzip", "git", "sort",
    "uniq", "start", "invoke-expression", "iex",
})
_PROSE_FLAG_PREFIX_RE = re.compile(r"--?[\w-]+=")


def _shell_word_spans(segment: str) -> "list[tuple[int, int]]":
    """Quote- and escape-aware whitespace word spans; ``[]`` for an unclosed quote."""
    spans: "list[tuple[int, int]]" = []
    start: Optional[int] = None
    quote: Optional[str] = None
    i = 0
    n = len(segment)
    while i < n:
        ch = segment[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            if start is None:
                start = i
            i += 2
            continue
        if ch in "'\"":
            if start is None:
                start = i
            quote = ch
        elif ch.isspace():
            if start is not None:
                spans.append((start, i))
                start = None
        elif start is None:
            start = i
        i += 1
    if quote:
        return []
    if start is not None:
        spans.append((start, n))
    return spans


def _prose_operands_are_data(words: "list[str]") -> bool:
    """The command word runs a program whose quoted operands are inert text to
    the shell and to the program: not a shell, interpreter payload, wrapper,
    in-place editor or file-writing utility. A python run qualifies only as a
    ``.py`` script run, never ``-c``/``-m``/stdin."""
    idx = 0
    while idx < len(words) and (_ASSIGN_RE.match(words[idx]) or words[idx] in ("&", ".")):
        idx += 1
    if idx >= len(words):
        return False
    prog = re.sub(r"\.exe\Z", "", _command_token_basename(words[idx].replace("\\", "/")).lower())
    if prog in _PROSE_OPERAND_UNSAFE_PROGRAMS or _PS_WRITE_CMDLET_RE.search(prog):
        return False
    if _PYTHON_PROG_RE.match(prog):
        idx += 1
        while idx < len(words) and words[idx] in _PY_INTERP_FLAGS:
            idx += 1
        return idx < len(words) and words[idx].strip("'\"").lower().endswith(".py")
    return True


def _blank_prose_operand_mentions(segment: str, identifiers_lower: Tuple[str, ...]) -> str:
    """``segment`` with each fully-quoted operand that names a governed identifier
    and is free text (whitespace in it) or a JSON blob replaced by ``''``.

    Such an operand is an argv mention, not a write target: the shell writes only
    through redirects and writer commands, which stay in the text. Left alone: a
    quoted operand without whitespace (a path), one carrying a live substitution,
    one following a redirect operator, and every operand of a program
    ``_prose_operands_are_data`` does not clear."""
    if not _mentions_governed_identifier(segment, identifiers_lower):
        return segment
    spans = _shell_word_spans(segment)
    words = [segment[s:e] for s, e in spans]
    if not words or not _prose_operands_are_data(words):
        return segment
    out = segment
    for pos in range(len(words) - 1, 0, -1):
        raw = words[pos]
        flag = _PROSE_FLAG_PREFIX_RE.match(raw)
        body = raw[flag.end():] if flag else raw
        if body[:1] not in ("'", '"') or not _mentions_governed_identifier(raw, identifiers_lower):
            continue
        if words[pos - 1][-1:] in (">", "<"):
            continue
        owner = flag.group(0).rstrip("=") if flag else words[pos - 1]
        if _WRITE_FLAG_RE.fullmatch(owner) or _CODE_OR_DEST_FLAG_RE.fullmatch(owner):
            continue
        if re.sub(r"['\"]", "", _strip_quoted_spans(body)):
            continue
        inner = re.sub(r"['\"]", "", body)
        if not (any(c.isspace() for c in inner) or inner.lstrip()[:1] in ("{", "[")):
            continue
        start, end = spans[pos]
        out = out[: start + (flag.end() if flag else 0)] + "''" + out[end:]
    return out


def _blank_prose_literal_mentions(cmd: str, identifiers_lower: Tuple[str, ...]) -> str:
    """``cmd`` with every string literal in a QUOTED-delimiter stdin-program
    heredoc body that mentions a governed identifier AND carries whitespace
    replaced by ``''``.

    A literal with whitespace in it is prose quoting the path, not a path
    operand -- the same discriminant ``_has_stdin_program_var_write`` applies
    to a bound value. Without this, a body that writes an ungoverned file
    while its message text names a governed one is denied by point 3, whose
    write marker is never related to its sink. A literal path operand has no
    whitespace and keeps the point-3 leg's fail-closed scope.

    Not narrowed: an unquoted body (the shell expands it), a body carrying an
    exec marker (a literal there can be a shell command), or a literal that
    itself carries a write marker."""

    def _blank(match: "re.Match[str]") -> str:
        text = match.group(0)
        if (
            any(c.isspace() for c in text)
            and _mentions_governed_identifier(text, identifiers_lower)
            and not _has_write_marker(text)
        ):
            return "''"
        return text

    def _blank_all(match: "re.Match[str]") -> str:
        text = match.group(0)
        return "''" if _mentions_governed_identifier(text, identifiers_lower) else text

    quoted = set(_quoted_heredoc_bodies(cmd))
    for body in _stdin_program_heredoc_bodies(cmd):
        if body not in quoted or _has_os_exec_marker(body):
            continue
        blanker = _blank_all if _body_sinks_are_ungoverned(body, identifiers_lower) else _blank
        blanked = _PY_STRING_LITERAL_RE.sub(lambda m: blanker(m), body)
        if blanked != body:
            cmd = cmd.replace(body, blanked, 1)
    return cmd


def _copy_command_substitution(text: str, start: int) -> "tuple[str, int]":
    n = len(text)
    if text[start] == "`":
        end = start + 1
        while end < n and text[end] != "`":
            end += 1
        end = min(end + 1, n)
        return text[start:end], end - start
    depth = 0
    i = start
    while i < n:
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                i += 1
                break
        i += 1
    return text[start:i], i - start


def _strip_quoted_spans(text: str) -> str:
    out: "list[str]" = []
    quote: Optional[str] = None
    prev = ""
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote:
            if ch == quote and (quote == "'" or prev != "\\"):
                quote = None
                out.append(ch)
                prev = ch
                i += 1
                continue
            if quote == '"' and (ch == "`" or text[i: i + 2] == "$("):
                span, consumed = _copy_command_substitution(text, i)
                out.append(span)
                prev = span[-1] if span else prev
                i += consumed
                continue
            prev = ch
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(text[i: i + 2])
            prev = text[i + 1]
            i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            prev = ch
            i += 1
            continue
        out.append(ch)
        prev = ch
        i += 1
    return "".join(out)


_GIT_CONTENT_SAFE_SUBCOMMANDS = frozenset(
    {
        "commit", "add", "log", "show", "diff", "status", "cat-file",
        "tag", "notes", "rev-parse", "ls-files", "blame", "grep",
    }
)

#: ``git grep`` runs a pager program for ``-O[<pager>]`` / ``--open-files-in-pager``.
_GIT_GREP_PAGER_RE = re.compile(r"(?<!\S)(?:-O|--open-files-in-pager)")

_GIT_CONTENT_MUTATING_SUBCOMMANDS = frozenset(
    {
        "checkout", "restore", "apply", "reset", "clean", "rm", "mv",
        "stash", "switch", "revert", "cherry-pick", "merge", "rebase", "pull",
    }
)

_GIT_VALUE_OPTS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})

_ASSIGN_RE = re.compile(r"^\s*[A-Za-z_][A-Za-z0-9_]*=")


def _git_subcommand(segment: str) -> Optional[str]:
    # Folded before tokenizing: `'g''it' checkout HEAD~5 -- <governed>` is a
    # git content mutation to the shell, but the raw first token was never the
    # literal `git`, so point 8 never classified it and the segment fell
    # through to the read-shape carve-out (measured 2026-08-29). This reads
    # the segment for verb IDENTITY only, never to reconstruct arguments --
    # which is also why the quote characters come off each token: folding
    # `'g''it'` leaves `'git'`, still not the literal `git` the walk below
    # compares against.
    tokens = [
        token.replace("'", "").replace('"', "")
        for token in _fold_literal_joins(segment).split()
    ]
    idx = 0
    while idx < len(tokens) and tokens[idx] != "git":
        if not _ASSIGN_RE.match(tokens[idx]):
            return None
        idx += 1
    if idx >= len(tokens):
        return None
    idx += 1
    while idx < len(tokens):
        token = tokens[idx]
        if not token.startswith("-"):
            return token
        if token in _GIT_VALUE_OPTS:
            idx += 2
            continue
        idx += 1
    return None


_COMMIT_WRAPPER_BASENAMES = frozenset(
    {"scoped-git-commit", "coordinator-safe-commit", "spinoff-deliverable-and-commit"}
)

_CMD_SUFFIX_RE = re.compile(r"\.cmd$", re.IGNORECASE)


def _segment_command_token(segment: str) -> Optional[str]:
    tokens = segment.split()
    for token in tokens:
        if _ASSIGN_RE.match(token):
            continue
        return token
    return None


def _command_token_basename(token: str) -> str:
    stripped = token.strip("'\"")
    return stripped.rsplit("/", 1)[-1]


def _is_commit_wrapper_command(segment: str) -> bool:
    token = _segment_command_token(segment)
    if token is None:
        return False
    basename = _command_token_basename(token)
    basename = _CMD_SUFFIX_RE.sub("", basename)
    return basename.lower() in _COMMIT_WRAPPER_BASENAMES


def _is_commit_wrapper_read_shape(segment: str) -> bool:
    if not _is_commit_wrapper_command(segment):
        return False
    without_heredocs = _strip_heredoc_bodies(segment)
    if _has_write_marker(_strip_quoted_spans(without_heredocs)):
        return False
    return not _has_code_execution_marker(without_heredocs)


#: The sanctioned sizing-record writers the sizing deny message names, and
#: `coordinator-invoke`, which runs the `sizing.*`/`fleet.*` ops that amend or
#: archive a record. Each validates the record itself, so the segment's own
#: write is the sanctioned route.
_SIZING_WRITER_BASENAMES = frozenset(
    {"sizing-assemble", "coordinator-doc-new", "coordinator-invoke"}
)


_SCRIPT_SUFFIX_RE = re.compile(r"\.(?:py|cmd|ps1|exe)$", re.IGNORECASE)

#: A leading PowerShell call / dot-source operator is not the program.
_POWERSHELL_CALL_OPERATORS = frozenset({"&", "."})


def _segment_program_basename(segment: str) -> Optional[str]:
    """Lower-cased basename (no ``.py``/``.cmd``/``.ps1``) of the program the
    segment runs: its command word, or the script operand when the command
    word is a bare ``python``/``python3``. ``python -c``/``-m`` names no
    script, so it yields the interpreter basename itself."""
    tokens = segment.split()
    idx = 0
    while idx < len(tokens) and _ASSIGN_RE.match(tokens[idx]):
        idx += 1
    if idx < len(tokens) and tokens[idx] in _POWERSHELL_CALL_OPERATORS:
        idx += 1
    if idx >= len(tokens):
        return None
    first = _command_token_basename(tokens[idx])
    if first.lower() in _PYTHON_BASENAMES and idx + 1 < len(tokens):
        script = tokens[idx + 1]
        if not script.startswith("-"):
            first = _command_token_basename(script)
    return _SCRIPT_SUFFIX_RE.sub("", _CMD_SUFFIX_RE.sub("", first)).lower()


def _runs_only_named_program_operands(
    segment: str, basenames: "frozenset[str]"
) -> bool:
    """The segment runs one of ``basenames`` and carries no shell write, heredoc,
    process or command substitution of its own: every governed-path mention in
    it is an operand of that program, never a write sink."""
    if _segment_program_basename(segment) not in basenames:
        return False
    if "<<" in segment or _has_live_command_substitution(segment):
        return False
    bare = _strip_quoted_spans(segment)
    if "<(" in bare or _has_redirect_marker(bare):
        return False
    # Operands are data: a write word is a write only as a pipe's downstream stage.
    _, pipe, downstream = bare.partition("|")
    return not (pipe and _has_non_redirect_write_marker(downstream))


def _is_sanctioned_sizing_writer_shape(segment: str) -> bool:
    """A sanctioned writer as the segment's command, with no shell write of
    its own. Its operands are data -- an interpreter name in ``--intent`` or
    in the record's filename runs nothing -- so the only execution left in
    the segment is a substitution: a live ``$(``/backtick or ``<(``. An
    interpreter-launched writer carries no ``-c``/``-m`` operand."""
    if any(
        re.fullmatch(r"-[A-Za-z]*[cm]", token.strip("'\"")) for token in _strip_quoted_spans(segment).split()
    ) and _segment_command_word_is_python(segment):
        return False
    return _runs_only_named_program_operands(segment, _SIZING_WRITER_BASENAMES)


_CLAIM_RELEASE_SUBCOMMANDS = frozenset({"release-artifact", "clear-claim-if-dead"})


def _is_claim_release_shape(segment: str) -> bool:
    """``session-claim-cli release-artifact|clear-claim-if-dead <operand>``: it
    writes the claim ledger, never the named record, so a governed path operand
    is data. Any other subcommand, or a shell write in the segment, declines."""
    if not _runs_only_named_program_operands(segment, frozenset({"session-claim-cli"})):
        return False
    tokens = _strip_quoted_spans(segment).split()
    idx = 0
    while idx < len(tokens) and _ASSIGN_RE.match(tokens[idx]):
        idx += 1
    if idx + 1 >= len(tokens) or _segment_command_word_is_python(segment):
        return False
    return tokens[idx + 1] in _CLAIM_RELEASE_SUBCOMMANDS


def _segment_command_word_is_python(segment: str) -> bool:
    tokens = segment.split()
    idx = 0
    while idx < len(tokens) and _ASSIGN_RE.match(tokens[idx]):
        idx += 1
    if idx < len(tokens) and tokens[idx] in _POWERSHELL_CALL_OPERATORS:
        idx += 1
    return idx < len(tokens) and _command_token_basename(tokens[idx]).lower() in {
        "python",
        "python3",
    }


def _is_commit_cli_argument_shape(segment: str) -> bool:
    """A commit CLI (``coordinator-safe-commit`` and kin, bare or run through
    ``python``) whose governed-path mention is a pathspec operand. A redirect,
    ``tee``, ``cp``/``mv`` or heredoc in the same segment still declines, and a
    chained write is its own segment, judged on its own."""
    return _runs_only_named_program_operands(segment, _COMMIT_WRAPPER_BASENAMES)


_GIT_RESET_WORKTREE_FLAGS = frozenset({"--hard", "--merge", "--keep"})


def _is_git_index_only_reset(segment: str) -> bool:
    """``git reset`` without ``--hard``/``--merge``/``--keep`` rewrites index
    entries only; the working-tree file is untouched."""
    if _git_subcommand(segment) != "reset":
        return False
    tokens = _fold_literal_joins(segment).split()
    return not any(
        token.replace("'", "").replace('"', "") in _GIT_RESET_WORKTREE_FLAGS
        for token in tokens
    )


def _is_git_content_mutation(segment: str) -> bool:
    if _git_subcommand(segment) not in _GIT_CONTENT_MUTATING_SUBCOMMANDS:
        return False
    return not (_is_git_index_only_reset(segment) and _passes_git_read_checks(segment))


def _is_git_read_shape(segment: str) -> bool:
    if _git_subcommand(segment) not in _GIT_CONTENT_SAFE_SUBCOMMANDS and not _is_git_index_only_reset(segment):
        return False
    return _passes_git_read_checks(segment)


def _git_subcommand_end(segment: str) -> Optional[int]:
    """Offset just past the subcommand token, walked as ``_git_subcommand``
    walks it; None when the segment names no subcommand."""
    idx = 0
    seen_git = False
    skip = False
    for match in re.finditer(r"\S+", segment):
        token = match.group().replace("'", "").replace('"', "")
        if not seen_git:
            if token == "git":
                seen_git = True
            elif not _ASSIGN_RE.match(token):
                return None
            continue
        if skip:
            skip = False
            continue
        if not token.startswith("-"):
            return match.end()
        if token in _GIT_VALUE_OPTS:
            skip = True
    return None


def _passes_git_read_checks(segment: str) -> bool:
    without_heredocs = _strip_heredoc_bodies(segment)
    if _has_write_marker(_strip_quoted_spans(without_heredocs)):
        return False
    if _git_subcommand(segment) == "grep" and _GIT_GREP_PAGER_RE.search(without_heredocs):
        return False
    if _git_subcommand(segment) in ("add", "commit"):
        end = _git_subcommand_end(without_heredocs)
        if end is not None:
            # Env prefix and global -c values execute, so they stay
            # unstripped; add/commit operands are data, so a quoted
            # interpreter word there runs nothing.
            return not (
                _has_code_execution_marker(without_heredocs[:end])
                or _has_code_execution_marker(_strip_quoted_spans(without_heredocs[end:]))
            )
    return not _has_code_execution_marker(without_heredocs)


_CLAUDE_MD_GRANT_MODULE = "coordinator_core.session.claude_md_grant"

_PYTHON_BASENAMES = frozenset({"python", "python3"})


def _python_dash_m_module(segment: str) -> Optional[str]:
    tokens = segment.split()
    idx = 0
    while idx < len(tokens) and _ASSIGN_RE.match(tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return None
    if _command_token_basename(tokens[idx]) not in _PYTHON_BASENAMES:
        return None
    idx += 1
    while idx < len(tokens):
        if tokens[idx] == "-m" and idx + 1 < len(tokens):
            return tokens[idx + 1].strip("'\"")
        idx += 1
    return None


def _is_claude_md_grant_invocation(segment: str) -> bool:
    return _python_dash_m_module(segment) == _CLAUDE_MD_GRANT_MODULE


def _is_claude_md_grant_read_shape(segment: str) -> bool:
    if not _is_claude_md_grant_invocation(segment):
        return False
    without_heredocs = _strip_heredoc_bodies(segment)
    return not _has_write_marker(_strip_quoted_spans(without_heredocs))


_PYTHON_VERSIONED_BASENAME_RE = re.compile(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?$")
_UNIMATRIX_SEND_FLAGS = frozenset({"-u", "-B", "-E", "-I", "-s", "-S", "-O", "-OO"})
_SINGLE_QUOTED_SPAN_RE = re.compile(r"'[^']*'")


def _is_unimatrix_send_read_shape(segment: str) -> bool:
    """Python running unimatrix-send.py with no redirects, substitutions, or write pipes."""
    without_heredocs = _strip_heredoc_bodies(segment)
    unquoted = _strip_quoted_spans(without_heredocs)
    if _has_write_marker(unquoted) or ">" in unquoted or "|" in unquoted:
        return False
    without_single_quotes = _SINGLE_QUOTED_SPAN_RE.sub(" ", without_heredocs)
    if any(tok in without_single_quotes for tok in ("$(", "`", "<(", ">(")):
        return False
    if exceeds_tokenizable_ceiling(without_heredocs):
        return False
    try:
        tokens = shlex.split(without_heredocs, posix=True)
    except ValueError:
        return False
    idx = 0
    while idx < len(tokens) and _ASSIGN_RE.match(tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return False
    py_base = _command_token_basename(tokens[idx]).lower()
    if not _PYTHON_VERSIONED_BASENAME_RE.fullmatch(py_base):
        return False
    idx += 1
    while idx < len(tokens) and tokens[idx] in _UNIMATRIX_SEND_FLAGS:
        idx += 1
    if idx >= len(tokens):
        return False
    script = tokens[idx]
    if script.startswith("-"):
        return False
    return os.path.basename(script.replace("\\", "/")).lower() == "unimatrix-send.py"


def _segment_spans(cmd: str, *, pipelines: bool = False) -> "list[tuple[int, int]]":
    """``(start, end)`` of each top-level segment. ``pipelines=True`` keeps ``|`` inside a
    segment and also cuts at a lone ``&``."""
    spans: "list[tuple[int, int]]" = []
    start = 0
    quote: Optional[str] = None
    paren_depth = 0
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if quote:
            if ch == quote and (quote == "'" or cmd[i - 1] != "\\"):
                quote = None
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "(":
            paren_depth += 1
            i += 1
            continue
        if ch == ")":
            paren_depth = max(0, paren_depth - 1)
            i += 1
            continue
        if paren_depth == 0:
            if cmd[i: i + 2] in ("&&", "||"):
                spans.append((start, i))
                i += 2
                start = i
                continue
            lone_amp = (
                pipelines
                and ch == "&"
                and cmd[i - 1: i] not in ("<", ">", "|")
                and cmd[i + 1: i + 2] != ">"
            )
            if ch in (";", "\n") or (ch == "|" and not pipelines) or lone_amp:
                spans.append((start, i))
                i += 1
                start = i
                continue
        i += 1
    spans.append((start, n))
    return spans


def _split_top_level_segments(cmd: str) -> "list[str]":
    return [cmd[start:end] for start, end in _segment_spans(cmd)]


def _leading_assignment_text(segment: str) -> str:
    """The leading ``NAME=value`` words of ``segment``: all of it for a bare
    assignment, only the env prefix for ``NAME=v cmd ...`` -- the command's own
    operands are not part of what the variable is bound to."""
    spans = _shell_word_spans(segment)
    if not spans:
        return segment
    end = 0
    for start, stop in spans:
        if not _ASSIGN_RE.match(segment[start:stop]):
            return segment[:end]
        end = stop
    return segment


def _has_var_assignment_indirection(
    segments: "list[str]", identifiers_lower: Tuple[str, ...]
) -> bool:
    for segment in segments:
        if _ASSIGN_RE.match(segment) and _mentions_governed_identifier(
            _leading_assignment_text(segment), identifiers_lower
        ):
            return True
    return False


_ASSIGN_NAME_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=")
_VAR_DEREF_RE = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")


_EXPANSION_MAX_ROUNDS = 8


def _local_assignment_values(segments: "list[str]") -> "dict[str, str]":
    values: "dict[str, str]" = {}
    for segment in segments:
        match = _ASSIGN_NAME_RE.match(segment)
        if not match:
            continue
        raw = segment[match.end():].strip()
        raw = raw.split()[0] if raw.split() else ""
        if not raw:
            continue
        if any(ch in raw for ch in ("`", "*", "?", "(", ")")) or "$(" in raw:
            continue
        if (raw[:1], raw[-1:]) in (("'", "'"), ('"', '"')) and len(raw) >= 2:
            raw = raw[1:-1]
        if "$" in raw and not _VAR_DEREF_RE.search(raw):
            continue
        values[match.group(1)] = raw
    return values


def _expand_local_assignments(cmd: str) -> str:
    """`cmd` with `$NAME`/`${NAME}` replaced by values assigned in `cmd`.

    shell-doc-ok: quotes the bash command specimens this guard parses.

    THE CLASS THIS CLOSES. `_mentions_governed_identifier` is a substring
    test, so it needs the governed name to appear CONTIGUOUSLY. A command can
    split it across an assignment boundary and never satisfy that:

        N=CLAUDE; echo probe > "$SOME_DIR/$N.md"

    The stem sits in an assignment and the suffix is a separate literal, so
    `CLAUDE.md` appears nowhere, no leg of this guard is ever reached, and the
    write lands. Measured as a LIVE bypass through the armed hook on
    2026-08-31 -- allowed, with the governed-named file on disk afterwards.

    This is NOT a table of evasion shapes, which is what
    `state/bug-backlog/2026-08-31-variable-expansion-still-evades-the-doct-
    5764bcce7a61.yaml` correctly said could never close the class. It resolves
    the command to what it will actually RUN and lets the existing legs judge
    that. A variable can be assembled from arbitrary fragments, but every
    fragment that decides the sink has to be in the command for the shell to
    run it too -- so following the assignments follows the class, not a
    spelling of it.

    WHY THIS DOES NOT MANUFACTURE FALSE DENIALS. Only literal assignments
    from this same command are substituted, so the expansion is what the
    operator wrote, not a guess: if `N=CLAUDE` and the command writes
    `"$N.md"`, then `CLAUDE.md` is the file that gets created. A value whose
    runtime content is unknowable (command substitution, backtick, glob) is
    deliberately NOT collected -- an unresolvable variable expands to
    nothing here and the command is judged exactly as it is today.

    An environment variable this command does not itself assign is likewise
    left alone: `$SOME_DIR` above stays literal, which is correct, because
    the directory does not decide governance -- the basename does.
    """
    segments = _split_top_level_segments(cmd)
    values = _local_assignment_values(segments)
    if not values:
        return cmd

    expanded = cmd
    for _ in range(_EXPANSION_MAX_ROUNDS):
        def _sub(match: "re.Match[str]") -> str:
            return values.get(match.group(1), match.group(0))

        nxt = _VAR_DEREF_RE.sub(_sub, expanded)
        if nxt == expanded:
            break
        expanded = nxt
    return expanded


def _governed_bound_variables(
    segments: "list[str]", identifiers_lower: Tuple[str, ...]
) -> "set[str]":
    bound: "set[str]" = set()
    for _ in range(len(segments) + 1):
        changed = False
        for segment in segments:
            match = _ASSIGN_NAME_RE.match(segment)
            if not match:
                continue
            name = match.group(1)
            if name in bound:
                continue
            value = segment[match.end():]
            if _mentions_governed_identifier(segment, identifiers_lower) or any(
                deref in bound for deref in _VAR_DEREF_RE.findall(value)
            ):
                bound.add(name)
                changed = True
        if not changed:
            break
    return bound


def _assignment_indirection_reaches_a_write(
    segments: "list[str]", identifiers_lower: Tuple[str, ...]
) -> bool:
    """Point 4's by-SINK narrowing -- MEASURED FALSE POSITIVE FIX.

    shell-doc-ok: quotes the bash command specimens this guard parses.

    Point 4 denied on "some segment assigns a governed path to a variable"
    AND "a write marker exists ANYWHERE in the whole command". The second
    conjunct never asked what the write actually TARGETS, so a command that
    merely READS the governed file through the variable and writes somewhere
    unrelated was denied. Reproduced independently by three sessions in one
    day (2026-08-28), minimal pair, the only difference being the assignment:

        p=<governed> ; cat $p ; echo x > /tmp/probe.txt   -> denied (wrong)
        cat <governed> ;        echo x > /tmp/probe.txt   -> allowed

    This mirrors, for point 4, exactly the narrowing
    ``_has_write_marker_for_point3`` already applies to point 3: a REDIRECT
    counts as evidence of a governed write only when its own target names one
    -- here, when the target dereferences a variable bound to a governed path
    (``> $p``, ``> "${p}"``) or names a governed identifier outright.

    FAIL-CLOSED EVERYWHERE ELSE, deliberately. Only the plain-redirect shape
    is analysable by target token. A segment carrying any OTHER write marker
    (``tee``, ``cp``/``mv``, ``sed -i``, an interpreter payload, ``xargs``)
    keeps point 4's original broad behaviour, because this guard cannot
    cheaply tell ``tee $p`` from ``tee /tmp/x``. Narrowing those needs
    argument parsing per marker family; it is not attempted here, and a
    future narrowing must add them one measured family at a time.

    Ported from coordinator-content-repo ``9d1404fa6``; the only divergence is that
    ``identifiers_lower`` is threaded in per call rather than read off an
    import-time constant (module docstring, "GOVERNED IDENTIFIER SOURCE")."""
    bound = _governed_bound_variables(segments, identifiers_lower)
    for segment in segments:
        if not _has_write_marker(segment):
            continue
        # A git add/commit pathspec through the variable is staging; those
        # shapes already ignore marker words in quoted operands (-m text).
        if _is_git_read_shape(segment) or _is_commit_wrapper_read_shape(segment):
            continue
        if not _has_redirect_marker(segment):
            return True
        without_redirect = _BARE_REDIRECT_RE.sub(
            " ", _SAFE_REDIRECT_RE.sub(" ", segment)
        )
        if _has_write_marker(without_redirect):
            return True
        target = _redirect_target_token(segment)
        if not target:
            return True
        if _mentions_governed_identifier(target, identifiers_lower):
            return True
        if any(deref in bound for deref in _VAR_DEREF_RE.findall(target)):
            return True
    return False


def _has_xargs_pipe_indirection(
    segments: "list[str]",
    identifiers_lower: Tuple[str, ...],
    executable_segments: Optional["list[str]"] = None,
) -> bool:
    """``executable_segments`` is ``segments`` with prose operands blanked: an
    ``xargs`` word inside one is text, while the governed mention is still read
    from ``segments`` (a piped-in name reaches the ``xargs`` stage)."""
    if not any(_mentions_governed_identifier(segment, identifiers_lower) for segment in segments):
        return False
    return any(_XARGS_RE.search(segment) for segment in (executable_segments or segments))


_OS_EXEC_RE = re.compile(
    r"\bos\.system\(|\bsubprocess\.(run|call|Popen|check_call|check_output)\("
    r"|shell\s*=\s*True|\beval\(|\bexec\("
)


def _has_os_exec_marker(text: str) -> bool:
    return bool(_OS_EXEC_RE.search(text))


_OPEN_CALL_RE = re.compile(r"\bopen\s*\(")
_WRITE_MODE_RE = re.compile(r"['\"][^'\"]*[wax][^'\"]*['\"]")
_LITERAL_FIRST_ARG_RE = re.compile(r"\A\s*(['\"])(?P<path>[^'\"]*)\1\s*(?:,|\Z)")
_TRAILING_WRITE_CALL_RE = re.compile(r"\A\s*\.\s*write(?:_text|_bytes)?\s*\(")


def _open_call_spans(segment: str) -> "list[tuple[int, int, str]]":
    spans: "list[tuple[int, int, str]]" = []
    for match in _OPEN_CALL_RE.finditer(segment):
        depth = 0
        i = match.end() - 1
        while i < len(segment):
            if segment[i] == "(":
                depth += 1
            elif segment[i] == ")":
                depth -= 1
                if depth == 0:
                    spans.append((match.start(), i + 1, segment[match.end():i]))
                    break
            i += 1
    return spans


def _python_c_body(segment: str) -> Optional[str]:
    """The program text of a segment that is exactly ``python[3] -c <body>``
    (shell quoting resolved), or ``None`` for any other shape: extra argv, a
    redirect, a pipe, or text the shell split cannot read."""
    if exceeds_tokenizable_ceiling(segment):
        return None
    try:
        words = shlex.split(segment)
    except ValueError:
        return None
    idx = 0
    while idx < len(words) and _ASSIGN_RE.match(words[idx]):
        idx += 1
    rest = words[idx:]
    if len(rest) != 3 or rest[1] != "-c":
        return None
    if _command_token_basename(rest[0]) not in _PYTHON_BASENAMES:
        return None
    return rest[2]


_PY_IGNORED_TOKENS = frozenset({
    tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.ENDMARKER,
})
_PY_DATA_OPS = frozenset("{}[](),:-+")
_PY_DATA_NAMES = frozenset({"True", "False", "None"})
_PY_FILE_WRITE_METHODS = ("write", "write_text", "write_bytes")


def _py_significant_tokens(body: str) -> "Optional[Tuple[list, list]]":
    """``(tokens, line_offsets)`` for ``body`` (comment and layout tokens are
    kept; the caller filters them); ``None`` when the text does not tokenize or holds
    an f-string (its replacement fields are code the scan below cannot see)."""
    try:
        raw = list(tokenize.generate_tokens(io.StringIO(body).readline))
    except (tokenize.TokenError, SyntaxError):
        return None
    fstring_start = getattr(tokenize, "FSTRING_START", None)
    offsets: "list[int]" = []
    total = 0
    for line in body.split("\n"):
        offsets.append(total)
        total += len(line) + 1
    kept = []
    for tok in raw:
        if tok.type == tokenize.ERRORTOKEN or (fstring_start is not None and tok.type == fstring_start):
            return None
        if tok.type == tokenize.STRING and "f" in tok.string.split("'", 1)[0].split('"', 1)[0].lower():
            return None
        kept.append(tok)
    return kept, offsets


def _py_match_close(sig: "list", open_idx: int) -> Optional[int]:
    depth = 0
    for j in range(open_idx, len(sig)):
        if sig[j].type == tokenize.OP:
            if sig[j].string in "([{":
                depth += 1
            elif sig[j].string in ")]}":
                depth -= 1
                if depth == 0:
                    return j
    return None


def _py_call_args(sig: "list", open_idx: int, close_idx: int) -> "Optional[list]":
    """The token slices of a call's depth-1 comma-separated arguments."""
    args: "list[list]" = []
    current: "list" = []
    depth = 0
    for tok in sig[open_idx + 1:close_idx]:
        if tok.type == tokenize.OP:
            if tok.string in "([{":
                depth += 1
            elif tok.string in ")]}":
                depth -= 1
            elif tok.string == "," and depth == 0:
                args.append(current)
                current = []
                continue
        current.append(tok)
    if current:
        args.append(current)
    if any(arg and arg[0].type == tokenize.OP and arg[0].string in ("*", "**") for arg in args):
        return None
    return args


def _py_string_value(arg: "list") -> Optional[str]:
    if len(arg) != 1 or arg[0].type != tokenize.STRING:
        return None
    try:
        value = ast.literal_eval(arg[0].string)
    except (ValueError, SyntaxError):
        return None
    return value if isinstance(value, str) else None


def _py_split_keywords(args: "list") -> "Tuple[list, dict]":
    positional: "list" = []
    keywords: "dict" = {}
    for arg in args:
        if len(arg) >= 2 and arg[0].type == tokenize.NAME and arg[1].type == tokenize.OP and arg[1].string == "=":
            keywords[arg[0].string] = arg[2:]
        else:
            positional.append(arg)
    return positional, keywords


def _py_mode_writes(mode: "Optional[list]") -> bool:
    if mode is None:
        return False
    value = _py_string_value(mode)
    if value is None:
        return True
    return any(ch in value for ch in "wax+")


def _py_path_receiver_literal(sig: "list", dot_idx: int) -> "Optional[Tuple[str, int]]":
    """For ``<dotted>.Path('<literal>')`` ending just before the ``.`` at
    ``dot_idx``: ``(literal, index of the chain's first token)``; else ``None``."""
    close = dot_idx - 1
    if close < 1 or sig[close].string != ")":
        return None
    depth = 0
    start = None
    for j in range(close, -1, -1):
        if sig[j].type == tokenize.OP:
            if sig[j].string in ")]}":
                depth += 1
            elif sig[j].string in "([{":
                depth -= 1
                if depth == 0:
                    start = j
                    break
    if start is None or start < 1 or sig[start - 1].type != tokenize.NAME or sig[start - 1].string != "Path":
        return None
    literal = _py_string_value(sig[start + 1:close])
    if literal is None:
        return None
    first = start - 1
    while first >= 2 and sig[first - 1].string == "." and sig[first - 2].type == tokenize.NAME:
        first -= 2
    return literal, first


def _python_c_write_sinks_are_ungoverned(
    body: str, identifiers_lower: Tuple[str, ...]
) -> Optional[bool]:
    """Classify the python ``-c`` program ``body`` by the path it opens for
    writing. True only when the body writes through at least one analysable
    literal-path sink (``open(<literal>, <write mode>)``, ``Path(<literal>)``
    ``.open(<write mode>)`` / ``.write_text`` / ``.write_bytes``), every such
    path names no governed surface, and no write marker or governed name survives once those
    sink calls, the string literals inside ``.write`` / ``.write_text`` / ``.write_bytes``
    payloads, comments, and the string literals inside a pure-data first argument
    of ``json.dump``/``json.dumps`` are blanked. A doctrine filename or a
    write-marker word inside that data is therefore not a write target.
    ``None`` when the body is unanalysable or holds no such sink (the caller
    falls back to the generic scan); ``False`` when a sink was analysed and
    something governed or write-like survives; ``True`` when it is clean."""
    scanned = _py_significant_tokens(body)
    if scanned is None:
        return None
    toks, offsets = scanned
    sig = [t for t in toks if t.type not in _PY_IGNORED_TOKENS and t.type != tokenize.COMMENT]
    kills: "list[Tuple[Tuple[int, int], Tuple[int, int]]]" = [
        (t.start, t.end) for t in toks if t.type == tokenize.COMMENT
    ]
    analysable = False
    for i, tok in enumerate(sig):
        if tok.type != tokenize.NAME:
            continue
        nxt = sig[i + 1] if i + 1 < len(sig) else None
        prev = sig[i - 1] if i else None
        is_call = nxt is not None and nxt.type == tokenize.OP and nxt.string == "("
        after_dot = prev is not None and prev.type == tokenize.OP and prev.string == "."
        if tok.string == "json" and not after_dot and i + 3 < len(sig):
            if (
                sig[i + 1].string == "."
                and sig[i + 2].string in ("dump", "dumps")
                and sig[i + 3].string == "("
            ):
                close = _py_match_close(sig, i + 3)
                args = _py_call_args(sig, i + 3, close) if close is not None else None
                if args:
                    data = args[0]
                    if all(
                        t.type in (tokenize.STRING, tokenize.NUMBER)
                        or (t.type == tokenize.OP and t.string in _PY_DATA_OPS)
                        or (t.type == tokenize.NAME and t.string in _PY_DATA_NAMES)
                        for t in data
                    ):
                        kills.extend((t.start, t.end) for t in data if t.type == tokenize.STRING)
            continue
        if tok.string == "open" and is_call:
            close = _py_match_close(sig, i + 1)
            if close is None:
                return None
            args = _py_call_args(sig, i + 1, close)
            if args is None:
                return None
            positional, keywords = _py_split_keywords(args)
            if after_dot:
                receiver = _py_path_receiver_literal(sig, i - 1)
                if receiver is None:
                    return None
                path_value, first = receiver
                mode = positional[0] if positional else keywords.get("mode")
                start_tok = sig[first]
            else:
                path_arg = positional[0] if positional else keywords.get("file")
                mode = positional[1] if len(positional) > 1 else keywords.get("mode")
                start_tok = tok
                path_value = _py_string_value(path_arg) if path_arg is not None else None
            if not _py_mode_writes(mode):
                kills.append((start_tok.start, sig[close].end))
                continue
            if path_value is None:
                return None
            if _mentions_governed_identifier(path_value, identifiers_lower):
                return None
            analysable = True
            end_tok = sig[close]
            kills.append((start_tok.start, end_tok.end))
            if (
                close + 3 < len(sig)
                and sig[close + 1].string == "."
                and sig[close + 2].string in _PY_FILE_WRITE_METHODS
                and sig[close + 3].string == "("
            ):
                payload_close = _py_match_close(sig, close + 3)
                if payload_close is None:
                    return None
                kills.append((sig[close + 1].start, sig[close + 2].end))
                for payload in sig[close + 4:payload_close]:
                    if payload.type == tokenize.STRING:
                        kills.append((payload.start, payload.end))
            continue
        if tok.string in ("write_text", "write_bytes") and is_call and after_dot:
            receiver = _py_path_receiver_literal(sig, i - 1)
            if receiver is None:
                return None
            path_value, first = receiver
            if _mentions_governed_identifier(path_value, identifiers_lower):
                return None
            payload_close = _py_match_close(sig, i + 1)
            if payload_close is None:
                return None
            analysable = True
            kills.append((sig[first].start, tok.end))
            for payload in sig[i + 2:payload_close]:
                if payload.type == tokenize.STRING:
                    kills.append((payload.start, payload.end))
    if not analysable:
        return None
    skeleton = list(body)
    for (srow, scol), (erow, ecol) in kills:
        begin = offsets[srow - 1] + scol
        end = offsets[erow - 1] + ecol
        for k in range(begin, min(end, len(skeleton))):
            if skeleton[k] != "\n":
                skeleton[k] = " "
    remaining = "".join(skeleton)
    return not _has_write_marker(remaining) and not _mentions_governed_identifier(remaining, identifiers_lower)


def _interpreter_write_sinks_are_ungoverned(
    segment: str, identifiers_lower: Tuple[str, ...]
) -> bool:
    """Point 3's by-SINK narrowing for the INTERPRETER shape -- MEASURED
    FALSE POSITIVE FIX, the companion leg to
    ``_assignment_indirection_reaches_a_write``.

    ``_is_interpreter_read_shape`` declines the moment the segment carries
    ANY write marker, regardless of what that write targets. A ``python3 -c``
    payload is a SINGLE segment, so a governed READ and an unrelated write
    share it and the carve-out never applies:

        python3 -c "print(open('<governed>').read()); open('/tmp/x','w').write('y')"

    ...is denied even though the only write lands in scratch. Same defect as
    point 4's, one leg over: the marker was never related to its sink.

    True only when EVERY write in the payload is an analysable literal-path
    ``open()`` in a write mode and none of those paths names a governed
    surface. A write-mode ``open()`` whose path is not a string literal
    (``open(p, 'w')``) is unresolvable and returns False, as does any write
    marker left over once the analysable opens are blanked out -- a
    redirect, ``tee``, ``sed -i``, ``.write(`` on a name bound earlier
    (``f = open(...)`` then ``f.write(...)``), or anything else.

    FAIL-CLOSED EVERYWHERE ELSE, deliberately, and narrower than point 4's
    equivalent: only the adjacent ``open(<literal>, <write mode>)`` shape --
    optionally chained into ``.write()``/``.write_text()``/``.write_bytes()``
    -- is analysed. Widening this to a bound file object needs dataflow
    inside the payload, which this guard does not have and must not fake.
    Pinned by a test so a later widening is a deliberate act.

    READS ARE NOT SINKS. A read-mode ``open('<governed>')`` is left standing
    on purpose: reading a governed surface is exactly the shape this
    narrowing exists to stop denying."""
    body = _python_c_body(segment)
    if body is not None:
        verdict = _python_c_write_sinks_are_ungoverned(body, identifiers_lower)
        if verdict is not None:
            return verdict
    blanked = list(segment)
    analysable = False
    for start, end, args in _open_call_spans(segment):
        if not _WRITE_MODE_RE.search(args[args.find(",") + 1:]) or "," not in args:
            continue
        literal = _LITERAL_FIRST_ARG_RE.match(args)
        if literal is None:
            return False
        if _mentions_governed_identifier(literal.group("path"), identifiers_lower):
            return False
        analysable = True
        stop = end
        chained = _TRAILING_WRITE_CALL_RE.match(segment[end:])
        if chained is not None:
            stop = end + chained.end()
        for i in range(start, stop):
            blanked[i] = " "
    if not analysable:
        return False
    return not _has_write_marker("".join(blanked))


_STD_STREAM_WRITE_RE = re.compile(r"\bsys\.std(?:out|err)\.write\(")


def _is_interpreter_read_shape(segment: str, identifiers_lower: Tuple[str, ...]) -> bool:
    token = _segment_command_token(segment)
    if token is None:
        return False
    if _command_token_basename(token) not in _PYTHON_BASENAMES and _command_token_basename(
        token
    ) not in ("perl", "ruby", "node"):
        return False
    if _python_dash_m_module(segment) is not None:
        return False
    # `>` inside the quoted program is an operator, not a redirect, and
    # sys.stdout/stderr.write is output, not a file write.
    program = _STD_STREAM_WRITE_RE.sub(" ", segment)
    if (
        _has_non_redirect_write_marker(program)
        or _has_redirect_marker(_strip_quoted_spans(program))
    ) and not _interpreter_write_sinks_are_ungoverned(segment, identifiers_lower):
        return False
    if _has_os_exec_marker(segment):
        return False
    if _EVAL_RE.search(segment) or _XARGS_RE.search(segment):
        return False
    return not _mentions_governed_identifier(_strip_quoted_spans(segment), identifiers_lower)


_ASSIGN_CAPTURE_LHS_RE = re.compile(r"^\s*[A-Za-z_][A-Za-z0-9_]*=")


def _assignment_capture_inner_command(segment: str) -> "Optional[str]":
    """DoE-parity port (sha 5f7f50067004e15ab50592ef4c38cf836d29d928): if
    ``segment`` IS, in its entirety (modulo surrounding whitespace), a shell
    assignment whose RHS is a single command substitution --
    ``NAME=$(...)`` or ``NAME="$(...)"`` -- return the substitution's inner
    command text. Returns ``None`` for anything else, including a segment
    that merely STARTS that way but carries more after the substitution
    closes (``f=$(cat x) > CLAUDE.md`` keeps its trailing redirect live and
    must not be read-shaped), and for a substitution whose closing paren is
    never found (fails closed by returning ``None``).

    Uses ``_copy_command_substitution`` (the same nested-paren/backtick
    walker ``_strip_quoted_spans`` already relies on) rather than a regex,
    so a substitution containing its own parens or quotes is matched
    correctly."""
    match = _ASSIGN_CAPTURE_LHS_RE.match(segment)
    if not match:
        return None
    rest = segment[match.end() :]
    quote = None
    if rest[:1] in ("'", '"'):
        quote = rest[0]
        rest = rest[1:]
    if not rest.startswith("$("):
        return None
    span, consumed = _copy_command_substitution(rest, 0)
    if not span.endswith(")"):
        return None
    remainder = rest[consumed:]
    if quote is not None:
        if not remainder.startswith(quote):
            return None
        remainder = remainder[1:]
    if remainder.strip():
        return None
    return span[2:-1]


def _is_assignment_captured_substitution_read_shape(
    segment: str, identifiers_lower: Tuple[str, ...]
) -> bool:
    """DoE-parity port -- the EM-stage governed-doctrine-edit allowance:
    ``f=$(ls ~/snippets/em-operating-doctrine.md)`` (and the same shape over
    any other governed surface) was denied by point 3's per-segment loop
    purely because ``_has_indirection_marker`` treats a bare ``$(...)`` as
    an indirection marker with no regard for WHAT it sits inside of -- a
    ``$(...)`` that is the whole RHS of an assignment does not write
    anything by itself, it captures the inner command's stdout into a
    variable. Point 4 already reasons about this shape for its own
    (broader) purpose; this is that same move applied to point 3's
    per-segment indirection check.

    Still fails closed: this is a read-shape carve-out ONLY when the
    substitution's own inner command has no write marker and no further
    indirection this guard cannot resolve (``eval``/``xargs``/a nested
    ``sh -c`` subshell/another interpreter) -- so
    ``f=$(tee ~/snippets/em-operating-doctrine.md)`` and
    ``f=$(cat x | tee ~/snippets/em-operating-doctrine.md)`` both keep
    denying: the substitution captures a write, not a read. A segment that
    carries MORE than the bare assignment (a trailing redirect, a second
    statement) is not this shape at all -- ``_assignment_capture_inner_
    command`` returns ``None`` for it and this function declines, leaving
    it to the existing write-marker/indirection checks unchanged."""
    inner = _assignment_capture_inner_command(segment)
    if inner is None:
        return False
    if _has_write_marker(inner):
        return False
    if (
        _EVAL_RE.search(inner)
        or _XARGS_RE.search(inner)
        or _SHELL_DASH_C_RE.search(inner)
        or _INTERPRETER_RE.search(inner)
        or _CMD_SUBST_RE.search(inner)
    ):
        return False
    return True


def _neutralize_home_path_operands(
    segment: str, identifiers_lower: Tuple[str, ...]
) -> str:
    """``segment`` with the filename part of every operand under a governed
    DIRECTORY home (an identifier ending ``/``) replaced by ``x``.

    A slug minted from prose (``state/sizings/...-patch-the-guard.yaml``) holds
    words the write-marker patterns read as commands (``patch``, ``tee``,
    ``ed``), so a pathspec after ``--`` was judged a write. The home prefix is
    kept, so a redirect or ``tee`` TARGETING the home still names it."""
    for identifier in identifiers_lower:
        if not identifier.endswith("/"):
            continue
        segment = re.sub(
            r"(?i)(" + re.escape(identifier) + r")[^\s'\"`;&|()<>]+",
            r"\1x",
            segment,
        )
    return segment


_PY_C_SUBSTITUTION_RE = re.compile(r"\$\(\s*python3?(?:\.\d+)?\s+-c\s+'(?P<body>[^'`]*)'\s*\)")
#: A bare ``python -c '<body>'`` / ``python -c "<body>"`` command (not a
#: substitution); a double-quoted body with ``$``/backslash is shell-expanded
#: and stays unmatched.
_PY_C_DIRECT_RE = re.compile(
    r"(?<![\w$./-])python3?(?:\.\d+)?\s+-c\s+(?:'(?P<sq>[^'`]*)'|\"(?P<dq>[^\"`$\\]*)\")"
)
_PY_C_SAFE_IMPORT_RE =re.compile(r"\bimport\s+([\w\s,]+)")
_PY_C_SAFE_MODULES = frozenset({"json", "sys", "re", "datetime", "time"})
_PY_C_GUARD_IMPORT_RE = re.compile(
    r"\bfrom\s+coordinator_core\.bash_guards\.\w+\s+import\s+\w+(?:\s+as\s+\w+)?"
)
_PY_C_CAPABILITY_RE = re.compile(
    r"\b(?:open|exec|eval|compile|getattr|setattr|globals|locals|vars|input|breakpoint|"
    r"os|shutil|subprocess|pathlib|Path|system|popen|write\w*|dump|print_to|modules)\b|__|\bfile\s*=|\bfrom\b"
)


def _is_pure_python_c_body(body: str) -> bool:
    """A ``python -c`` body that can only compute and print: it imports nothing
    outside ``_PY_C_SAFE_MODULES`` (bar one name from a ``bash_guards`` predicate module) and names no file, process, reflection or
    write capability, so a governed path inside it is a string value."""
    body = _PY_C_GUARD_IMPORT_RE.sub(" ", body)
    if _PY_C_CAPABILITY_RE.search(body):
        return False
    for match in _PY_C_SAFE_IMPORT_RE.finditer(body):
        names = {n.strip() for n in match.group(1).replace(";", ",").split(",")}
        if not names <= _PY_C_SAFE_MODULES:
            return False
    return True


def _neutralize_mention_only_python_substitutions(
    segment: str, identifiers_lower: Tuple[str, ...]
) -> str:
    """``segment`` with each ``$(python -c '<pure body>')`` that mentions a
    governed identifier replaced by ``x``: the body computes a string (a JSON
    argument naming the path), it does not write it. A body with any file,
    process or write capability keeps its substitution and stays judged."""

    def _swap(match: "re.Match[str]") -> str:
        body = match.group("body")
        if _mentions_governed_identifier(body, identifiers_lower) and _is_pure_python_c_body(body):
            return "x"
        return match.group(0)

    def _swap_direct(match: "re.Match[str]") -> str:
        body = match.group("sq") if match.group("sq") is not None else match.group("dq")
        if _mentions_governed_identifier(body, identifiers_lower) and _is_pure_python_c_body(body):
            return "x"
        return match.group(0)

    segment = _PY_C_SUBSTITUTION_RE.sub(_swap, segment)
    return _PY_C_DIRECT_RE.sub(_swap_direct, segment)


def _neutralize_invoke_substitutions(segment: str, identifiers_lower: Tuple[str, ...]) -> str:
    """``segment`` with each ``$(coordinator-invoke ...)`` / backtick substitution that mentions a
    governed identifier replaced by ``x`` when the inner command, judged on its own, writes no
    governed target: the identifier is argument text. An inner redirect or tee into a governed
    file keeps the substitution and stays denied."""
    out: "list[str]" = []
    i = 0
    while i < len(segment):
        if segment[i] == "`" or segment.startswith("$(", i):
            span, consumed = _copy_command_substitution(segment, i)
            inner = span[1:-1] if span[0] == "`" else span[2:-1]
            closed = span.endswith("`") if span[0] == "`" else span.endswith(")")
            token = _segment_command_token(inner)
            if (
                closed
                and len(span) > 1
                and token is not None
                and re.sub(r"\.exe$", "", _command_token_basename(token).lower()) == "coordinator-invoke"
                and _mentions_governed_identifier(inner, identifiers_lower)
                and not is_denied_bash_write(inner, identifiers_lower)
            ):
                out.append("x")
                i += consumed
                continue
        out.append(segment[i])
        i += 1
    return "".join(out)


_SINK_UNRESOLVED_CHARS = frozenset("$`*?[]{}~\"'%;&|<>()")
_FD_DUP_RE = re.compile(r"\d?>&(?:\d+|-)(?![\w./$-])")
_PS_IO_WRITE_RE = re.compile(r"WriteAll|StreamWriter|\[(?:system\.)?io\.file\]", re.IGNORECASE)
_SINK_LEADING_KEYWORDS = frozenset({"do", "then", "else", "elif", "if", "while", "until", "!", "{", "time"})
_SINK_BENIGN_WORDS = frozenset({"}", "done", "fi", "esac"})
_SINK_LIST_HEADS = frozenset({"for", "case", "select"})
_SINK_CWD_MOVERS = frozenset({"cd", "pushd", "popd", "set-location", "sl"})
_SINK_READ_ONLY = (_READ_ONLY_PROGRAMS - {"cd"}) | frozenset({
    "tac", "nl", "sleep", "date", "which", "read", ":", "sha256sum", "md5sum", "du",
    "shasum", "sha1sum", "sha512sum", "cksum", "b2sum", "md5",
    "get-content", "gc", "get-childitem", "gci", "dir", "select-string", "sls",
    "test-path", "get-item", "gi", "measure-object", "write-output", "write-host",
    "resolve-path", "split-path", "join-path", "get-location", "get-command",
    "get-date", "convertto-json", "select-object", "sort-object",
})
_FIND_ACTION_RE = re.compile(r"-(?:exec|execdir|ok|okdir|delete|fprint\w*|fls)\Z")
_SED_EXEC_RE = re.compile(r"(?<![\w-])e\s+\S|/[gIimMp0-9]*e[gIimMp0-9]*(?:\s|;|}|$)")
_PYTHON_PROG_RE = re.compile(r"python(?:\d+(?:\.\d+)*)?\Z")
_PY_INTERP_FLAGS = frozenset({"-u", "-B", "-I", "-E", "-s", "-S", "-O", "-OO", "-q"})
_PY_PAYLOAD_DYNAMIC_RE = re.compile(r"__import__|importlib|getattr|\beval\b|\bexec\b|compile\s*\(|ctypes")
_PY_PATH_LITERAL_WRITE_RE = re.compile(
    r"(?:pathlib\s*\.\s*)?Path\s*\(\s*(['\"])(?P<path>[^'\"\n]*)\1\s*\)\s*\.\s*write_(?:text|bytes)\s*\("
)
_SHELL_C_FLAG_RE = re.compile(r"-[A-Za-z]*c[A-Za-z]*\Z")
_SCRIPT_INPLACE_FLAG_RE = re.compile(r"--?(?:in-?place|overwrite)(?:=.*)?\Z", re.IGNORECASE)


_FETCH_COMMANDS = frozenset({"gh", "curl", "wget"})
_OUTPUT_FLAG_RE = re.compile(r"(?<!\S)(?:-o|-O|--output|--output-document|--output-dir)(?![\w-])")


def _is_fetch_to_ungoverned_file_shape(
    segment: str, cmd: str, identifiers_lower: Tuple[str, ...]
) -> bool:
    """``gh``/``curl``/``wget`` naming a governed file only as a URL operand, whose sole write is a
    redirect to a literal, ungoverned path (``$VAR`` resolved from ``cmd``'s own assignments)."""
    words = segment.split()
    while words and _ASSIGN_RE.match(words[0]):
        words.pop(0)
    if not words or words[0] not in _FETCH_COMMANDS:
        return False
    target = _redirect_target_token(segment)
    if not target:
        return False
    values = _local_assignment_values(_split_top_level_segments(cmd))
    resolved = _VAR_DEREF_RE.sub(lambda m: values.get(m.group(1), m.group(0)), target)
    if "$" in resolved or "`" in resolved or "~" in resolved:
        return False
    if _mentions_governed_identifier(resolved, identifiers_lower):
        return False
    head = segment.rsplit(target, 1)[0].rstrip()
    head = re.sub(r"\d*>{1,2}\s*[\"']?$", "", head).rstrip()
    if _OUTPUT_FLAG_RE.search(head) or "<" in head or "$(" in head or "`" in head:
        return False
    return not _has_write_marker_for_point3(head, identifiers_lower) and not _has_indirection_marker(head)


_GIT_WORD_RE = re.compile(r"(?<![\w.-])git(?![\w-])")
_SUBST_PLACEHOLDER_RE = re.compile(r"\$s(?!\w)")


def _literal_non_md_suffix(text: str, pos: int) -> bool:
    """True when the shell word continues past ``pos`` with literal text not ending in ``.md``."""
    end = pos
    while end < len(text) and not text[end].isspace() and text[end] not in ";&|<>()":
        end += 1
    suffix = text[pos:end].replace('"', "").replace("'", "")
    if not suffix or any(ch in suffix for ch in "$`*?[{~\\"):
        return False
    return not suffix.lower().endswith(".md")
_GIT_SUBST_READ_SUBCOMMANDS = frozenset({
    "ls-tree", "show", "log", "diff", "ls-files", "rev-parse", "cat-file", "blame",
    "status", "rev-list", "merge-base", "show-ref",
})
_GIT_SUBST_GLOBAL_FLAGS = frozenset({
    "--no-pager", "--no-optional-locks", "--no-replace-objects", "--literal-pathspecs",
})
#: trap: git accepts unique abbreviations (``--outp``), so a spelling that is a prefix of one
#: of these, or extends one, is refused.
_GIT_SUBST_PROGRAM_OPTIONS = (
    "output", "ext-diff", "textconv", "filters", "paginate",
    "open-files-in-pager", "exec-path", "config-env", "config",
)


def _is_git_substitution_read(words: "list[str]") -> bool:
    """True for a read-only git stage of a ``$( )`` body."""
    if not words or words[0] != "git":
        return False
    i = 1
    while i < len(words):
        word = words[i]
        if word == "-C" and i + 1 < len(words):
            i += 2
        elif word in _GIT_SUBST_GLOBAL_FLAGS:
            i += 1
        else:
            break
    if i >= len(words) or words[i] not in _GIT_SUBST_READ_SUBCOMMANDS:
        return False
    for word in words[i + 1:]:
        if word == "--":
            return True
        if not word.startswith("--"):
            continue
        name = word[2:].partition("=")[0]
        if any(
            opt.startswith(name) or name.startswith(opt)
            for opt in _GIT_SUBST_PROGRAM_OPTIONS
        ):
            return False
    return True


_LEADING_COMMENT_LINES_RE = re.compile(r"\A(?:[ \t]*#[^\r\n]*\r?\n)+")
_PLAIN_COMMENT_LINE_RE = re.compile(r"(?m)^[ \t]*#[A-Za-z0-9 \t.,:_=+-]*$")


def _blank_comment_lines(cmd: str) -> str:
    """``cmd`` with its plain-text comment lines emptied."""
    # trap: a later comment may sit inside a quote or be a heredoc terminator, so only a line with
    # no shell metacharacter is emptied, its newline kept, and none when the command has a heredoc.
    return cmd if "<<" in cmd else _PLAIN_COMMENT_LINE_RE.sub("", cmd)


class _SinkClassifier:
    """Sink-based read-only judgement. ``command_ok`` is True only when every
    write sink of every segment resolves to a literal path and none lands on a
    governed identifier; anything unresolvable is False, which leaves the
    verdict to the fail-closed legs of ``is_denied_bash_write`` unchanged."""

    def __init__(self, identifiers_lower: Tuple[str, ...]) -> None:
        self.ids = identifiers_lower
        self.moved = False
        self.has_substitution = False

    def sink_ok(self, raw: str) -> bool:
        """A literal path that is not a governed surface or inside a governed home."""
        target = _fold_literal_joins(raw.strip())
        if target.lower() == "/dev/null":
            return True
        if not target or any(ch in _SINK_UNRESOLVED_CHARS for ch in target):
            return False
        path = target.replace("\\", "/").lower()
        absolute = path.startswith("/") or bool(re.match(r"[a-z]:/", path))
        if not absolute and self.moved:
            return False
        raw_parts = [part for part in path.split("/") if part not in ("", ".")]
        if ".." in raw_parts:
            return False
        parts = [part.rstrip(". ") for part in raw_parts]
        parts = [part for part in parts if part]
        if not parts or ":" in parts[-1]:
            return False
        joined = "/".join(parts)
        base = parts[-1]
        for ident in self.ids:
            if ident.endswith("/"):
                if "/" + ident.lstrip("/") in "/" + joined + "/":
                    return False
            elif "/" not in ident:
                if base == ident:
                    return False
            elif joined == ident or joined.endswith("/" + ident):
                return False
        return True

    def command_ok(self, cmd: str, depth: int = 0) -> bool:
        if depth > 4 or "<(" in cmd or ">(" in cmd:
            return False
        if _PS_WRITE_CMDLET_RE.search(cmd) or _PS_IO_WRITE_RE.search(cmd):
            return False
        if "<<" in cmd:
            stripped = _without_data_heredocs(cmd)
            if stripped is None:
                return False
            cmd = stripped
        split = self._extract_substitutions(cmd)
        if split is None:
            return False
        outer, inners = split
        self.has_substitution = self.has_substitution or bool(inners)
        if not all(self.command_ok(inner, depth + 1) for inner in inners):
            return False
        return all(
            self._segment_ok(segment, depth)
            for segment in _split_top_level_segments(outer)
            if segment.strip()
        )

    def _extract_substitutions(self, text: str) -> "Optional[tuple[str, list[str]]]":
        out: "list[str]" = []
        inners: "list[str]" = []
        quote = ""
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if ch == "\\" and quote != "'":
                out.append(text[i: i + 2])
                i += 2
                continue
            if quote:
                if ch == quote:
                    quote = ""
            elif ch in "'\"":
                quote = ch
            if quote != "'" and (ch == "`" or text.startswith("$(", i)):
                if ch == "`":
                    end = text.find("`", i + 1)
                    span, consumed = text[i: end + 1], end + 1 - i
                    if (
                        end == -1
                        or "\\" in span
                        or "$(" in span
                        or _GIT_WORD_RE.search(span)
                    ):
                        return None
                    inner = span[1:-1]
                else:
                    span, consumed = _copy_command_substitution(text, i)
                    if not span.endswith(")"):
                        return None
                    inner = span[2:-1]
                inners.append(inner)
                # invariant: a git-derived value, or a substitution naming a governed file with
                # nothing literal after it in its word, names a path nobody resolved: the
                # placeholder must fail sink_ok and command-position checks.
                unresolved = bool(_GIT_WORD_RE.search(span)) or (
                    _mentions_governed_identifier(inner, self.ids)
                    and not _literal_non_md_suffix(text, i + consumed)
                )
                out.append("$s" if unresolved else "x")
                i += consumed
                continue
            out.append(ch)
            i += 1
        return "".join(out), inners

    def _strip_redirects(self, text: str) -> Optional[str]:
        """``text`` with every redirect removed once its target is judged; None
        when a redirect lands on a governed or unresolvable target, or any
        unquoted ``>``/``&`` is left that the redirect grammar did not read."""
        mask = _unquoted_mask(text)
        chars = list(text)
        spans = [m.span() for m in _FD_DUP_RE.finditer(text) if mask[m.start()]]
        for match in _ANY_REDIRECT_RE.finditer(text):
            if not mask[match.start()]:
                continue
            target = match.group("dq") or match.group("sq") or match.group("bare") or ""
            if not self.sink_ok(target):
                return None
            spans.append(match.span())
        for start, end in spans:
            for k in range(start, end):
                chars[k] = " "
        blanked = "".join(chars)
        rest = _unquoted_mask(blanked)
        if any(rest[k] and blanked[k] in ">&" for k in range(len(blanked))):
            return None
        return blanked

    def _segment_ok(self, segment: str, depth: int) -> bool:
        text = segment.strip()
        if text.startswith("("):
            return False
        text = self._strip_redirects(text)
        if text is None:
            return False
        if exceeds_tokenizable_ceiling(text):
            return False
        try:
            words = shlex.split(text)
        except ValueError:
            return False
        env_prefixed = bool(words) and bool(_ASSIGN_RE.match(words[0]))
        while words and _ASSIGN_RE.match(words[0]):
            words = words[1:]
        while words and words[0].lower() in _SINK_LEADING_KEYWORDS:
            words = words[1:]
        if not words or words[0] in _SINK_BENIGN_WORDS:
            return True
        if words[0] in _SINK_LIST_HEADS:
            # A `case` arm (`pat) cmd`) shares the head segment with a command.
            return ")" not in text
        prog = re.sub(r"\.exe\Z", "", words[0].replace("\\", "/").rsplit("/", 1)[-1].lower())
        sinky = "\\" not in text
        if prog in _SINK_CWD_MOVERS:
            self.moved = True
            return True
        if prog in _SINK_READ_ONLY:
            return not (prog == "rg" and any(w.startswith("--pre") for w in words))
        if prog == "command":
            return words[1:2] in (["-v"], ["-V"])
        if prog == "find":
            return not any(_FIND_ACTION_RE.match(w) for w in words[1:])
        if prog in ("sort", "uniq"):
            return not any(w.startswith("--compress-program") for w in words) and all(
                self.sink_ok(o) for o in _output_operands(words)
            )
        if prog == "git":
            if self.has_substitution:
                return (
                    not env_prefixed
                    and not any(w == "x" or _SUBST_PLACEHOLDER_RE.search(w) for w in words)
                    and _is_git_substitution_read(words)
                )
            return _is_git_read_shape(text)
        if prog in ("awk", "gawk", "mawk"):
            return not any(
                any(ch in w for ch in ">|") or "system(" in w or "getline" in w or "inplace" in w
                for w in words[1:]
            )
        if prog in ("sh", "bash", "zsh", "dash"):
            if len(words) < 3 or not _SHELL_C_FLAG_RE.match(words[-2]):
                return False
            if not all(w.startswith("-") for w in words[1:-2]):
                return False
            return self.command_ok(words[-1], depth + 1)
        if prog == "eval":
            return len(words) == 2 and self.command_ok(words[1], depth + 1)
        if prog in ("pwsh", "powershell"):
            flags = [i for i, w in enumerate(words) if w.lower() in ("-command", "-c")]
            return flags == [len(words) - 2] and self.command_ok(words[-1], depth + 1)
        if prog == "xargs":
            i = 1
            while i < len(words) and words[i].startswith("-"):
                i += 2 if words[i] in _XARGS_VALUE_FLAGS else 1
            inner = words[i:]
            if not inner:
                return False
            iprog = re.sub(r"\.exe\Z", "", inner[0].replace("\\", "/").rsplit("/", 1)[-1].lower())
            return (
                iprog in _SINK_READ_ONLY
                and not (iprog == "rg" and any(w.startswith("--pre") for w in inner))
            )
        if not sinky:
            return False
        if prog == "tee":
            return all(self.sink_ok(w) for w in words[1:] if not w.startswith("-"))
        if prog in ("cp", "mv", "install"):
            return (
                not self.moved
                and ".." not in text
                and _cp_mv_lands_in_home(text, self.ids) is False
            )
        if prog == "sed":
            return self._sed_ok(words)
        if _PYTHON_PROG_RE.match(prog):
            if words[1:2] == ["-c"]:
                return len(words) == 3 and self._python_payload_ok(words[2])
            i = 1
            while i < len(words) and words[i] in _PY_INTERP_FLAGS:
                i += 1
            if i < len(words) and words[i].lower().endswith(".py"):
                return self._script_ok(words[i + 1:])
            return False
        if words[0].lower().endswith(".py"):
            return self._script_ok(words[1:])
        return False

    def _sed_ok(self, words: "list[str]") -> bool:
        body = " ".join(words[1:])
        if _SED_WRITE_SCRIPT_RE.search("sed " + body) or _SED_EXEC_RE.search(body):
            return False
        flags = [w for w in words[1:] if w.startswith("-")]
        inplace = any(
            w.startswith("--in-place") or (not w.startswith("--") and "i" in w[1:]) for w in flags
        )
        if not inplace:
            return True
        operands = [w for w in words[1:] if not w.startswith("-")]
        if not any(
            w in ("-e", "-f") or w.startswith(("--expression", "--file")) for w in flags
        ):
            operands = operands[1:]
        return not self.moved and all(self.sink_ok(o) for o in operands)

    def _script_ok(self, args: "list[str]") -> bool:
        """A script run's sinks are the values of its output flags; a governed
        path introduced by a subcommand or a flag is a read. A governed path
        as the script's first operand is the file it acts on: unresolvable."""
        if any(_SCRIPT_INPLACE_FLAG_RE.match(a) or a == "-i" for a in args) and any(
            _mentions_governed_identifier(a, self.ids) for a in args
        ):
            return False
        if args and not args[0].startswith("-") and _mentions_governed_identifier(args[0], self.ids):
            return False
        if any(
            _mentions_governed_identifier(a, self.ids) and _has_non_redirect_write_marker(a)
            for a in args
        ):
            return False
        i = 0
        while i < len(args):
            flag, eq, value = args[i].partition("=")
            i += 1
            if flag == "-o" or _WRITE_FLAG_RE.fullmatch(flag):
                if not eq:
                    value = args[i] if i < len(args) and not args[i].startswith("-") else ""
                    i += 1 if value else 0
            elif flag.startswith("-o") and not flag.startswith("--") and not eq:
                value = flag[2:]
            else:
                continue
            if value and not self.sink_ok(value):
                return False
        return True

    def _python_payload_ok(self, payload: str) -> bool:
        if _has_os_exec_marker(payload) or _PY_PAYLOAD_DYNAMIC_RE.search(payload):
            return False
        if _PY_MOVE_SINK_RE.search(payload):
            return False
        blanked = list(_STD_STREAM_WRITE_RE.sub(lambda m: " " * len(m.group(0)), payload))
        for start, end, args in _open_call_spans(payload):
            if "," not in args or not _WRITE_MODE_RE.search(args[args.find(",") + 1:]):
                continue
            literal = _LITERAL_FIRST_ARG_RE.match(args)
            if literal is None or not self.sink_ok(literal.group("path")):
                return False
            stop = end
            chained = _TRAILING_WRITE_CALL_RE.match(payload[end:])
            if chained is not None:
                stop = end + chained.end()
            for k in range(start, stop):
                blanked[k] = " "
        for match in _PY_PATH_LITERAL_WRITE_RE.finditer(payload):
            if not self.sink_ok(match.group("path")):
                return False
            for k in range(match.start(), match.end()):
                blanked[k] = " "
        return not _has_non_redirect_write_marker("".join(blanked))


_BINDING_HEADS = frozenset({
    "for", "case", "select", "read", "declare", "typeset", "local", "export", "readonly",
    "let", "mapfile", "readarray", "getopts",
})
_SCOPE_DEFINING_RE = re.compile(
    r"(?<![\w.-])(?:alias|source|function)\s|(?:^|[;&|(\n])\s*\.\s+\S|\w\s*\(\s*\)\s*\{"
    r"|(?<![\w$])PATH\+?="
)
_UNRESOLVED_PARAM_RE = re.compile(r"\$(?:[@*_0-9]|\{)")
_XARGS_WORD_RE = re.compile(r"(?<![\w-])xargs(?![\w-])")
_PRINTF_V_RE = re.compile(r"(?<![\w-])printf\s+-v\b")


def _binds_a_variable(pipeline: str) -> bool:
    for segment in _split_top_level_segments(pipeline):
        if exceeds_tokenizable_ceiling(segment):
            return True
        try:
            words = shlex.split(segment)
        except ValueError:
            return True
        while words and words[0].lower() in _SINK_LEADING_KEYWORDS:
            words = words[1:]
        if words and (_ASSIGN_RE.match(words[0]) or words[0] in _BINDING_HEADS):
            return True
    return bool(_PRINTF_V_RE.search(pipeline))


def _moves_cwd(pipeline: str) -> bool:
    for segment in _split_top_level_segments(pipeline):
        if exceeds_tokenizable_ceiling(segment):
            return True
        try:
            words = shlex.split(segment)
        except ValueError:
            return True
        while words and (_ASSIGN_RE.match(words[0]) or words[0].lower() in _SINK_LEADING_KEYWORDS):
            words = words[1:]
        if words and re.sub(r"\.exe\Z", "", words[0].replace("\\", "/").rsplit("/", 1)[-1].lower()) in _SINK_CWD_MOVERS:
            return True
    return False


def _has_dynamic_word(pipeline: str) -> bool:
    """A substitution, glob, brace or tilde word, or a parameter this command may not have bound."""
    if _has_live_command_substitution(pipeline) or "`" in pipeline:
        return True
    if _UNRESOLVED_PARAM_RE.search(pipeline) or re.search(r"(?<!\S)~", pipeline):
        return True
    mask = _unquoted_mask(pipeline)
    for k, ch in enumerate(pipeline):
        if not mask[k]:
            continue
        if ch in "*[" or (ch == "?" and pipeline[k - 1: k] != "$"):
            return True
        if ch == "{" and not pipeline[k + 1: k + 2].isspace():
            return True
    return False


def _names_a_bound_variable(pipeline: str, whole: str) -> bool:
    for match in re.finditer(r"\$\{?([A-Za-z_]\w*)", pipeline):
        name = re.escape(match.group(1))
        rest = re.sub(r"\$\{?" + name + r"\}?", " ", whole)
        if re.search(r"(?<![\w$])" + name + r"(?!\w)", rest):
            return True
    return False


def _pipeline_sink_literals(pipeline: str) -> "list[str]":
    targets = list(_resolved_write_sink_targets(pipeline))
    for match in _ANY_REDIRECT_RE.finditer(pipeline):
        targets.append(match.group("dq") or match.group("sq") or match.group("bare") or "")
    return [t.strip().strip("\"'") for t in targets if t.strip().strip("\"'") not in ("", "/dev/null")]


def _read_only_pipeline_spans(
    original: str, text: str, identifiers_lower: Tuple[str, ...]
) -> "list[tuple[int, int]]":
    """Spans of ``text`` holding a governed pipeline that a fresh sink classifier proves read-only
    on its own, empty unless every other pipeline is plain: it names no value this command
    computes, and none of the proven pipeline's own sinks."""
    if "<<" in original and _without_data_heredocs(original) is None:
        return []
    if _SCOPE_DEFINING_RE.search(text):
        return []
    probe = _SinkClassifier(identifiers_lower)
    split = probe._extract_substitutions(text)
    if split is None:
        return []
    has_substitution = bool(split[1])
    pipelines = [
        (start, end, text[start:end])
        for start, end in _segment_spans(text, pipelines=True)
        if text[start:end].strip()
    ]
    proven: "list[bool]" = []
    moved = False
    for _start, _end, pipeline in pipelines:
        fresh = _SinkClassifier(identifiers_lower)
        fresh.moved = moved
        fresh.has_substitution = has_substitution
        proven.append(not _binds_a_variable(pipeline) and fresh.command_ok(pipeline))
        moved = moved or _moves_cwd(pipeline)
    unproven = [p for (_s, _e, p), ok in zip(pipelines, proven) if not ok]
    redirect_checker = _SinkClassifier(identifiers_lower)
    redirect_checker.moved = moved
    for pipeline in unproven:
        if (
            _has_dynamic_word(pipeline)
            or _XARGS_WORD_RE.search(pipeline)
            or _names_a_bound_variable(pipeline, text)
            or redirect_checker._strip_redirects(pipeline) is None
        ):
            return []
    spans: "list[tuple[int, int]]" = []
    for (start, end, pipeline), ok in zip(pipelines, proven):
        if not ok or not _mentions_governed_identifier(pipeline, identifiers_lower):
            continue
        if any(lit in other for lit in _pipeline_sink_literals(pipeline) for other in unproven):
            continue
        spans.append((start, end))
    return spans


_REMOVAL_DOCTRINE_NAMES = ("claude.md", "agents.md")
_REMOVAL_WRAPPERS = frozenset({"sudo", "command", "env", "nohup", "exec", "time"})


def _removal_operands(segment: str) -> List[str]:
    """The operands one command segment removes or replaces: every operand of
    ``rm``, the operand of ``unlink``, and the destination of a forced ``ln``.
    ``[]`` for any other command, so a read or a ``ln -s <doctrine> other`` is untouched."""
    if exceeds_tokenizable_ceiling(segment):
        tokens = [word.strip("\"'") for word in segment.split()]
    else:
        try:
            tokens = shlex.split(segment, comments=True)
        except ValueError:
            tokens = segment.split()
    while tokens and (
        re.fullmatch(r"\w+=.*", tokens[0]) or tokens[0].lstrip("\\") in _REMOVAL_WRAPPERS
    ):
        tokens.pop(0)
    if not tokens:
        return []
    verb = posixpath.basename(tokens[0].lstrip("\\").replace("\\", "/")).lower()
    if verb not in ("rm", "unlink", "ln"):
        return []
    operands: List[str] = []
    forced = False
    flags_done = False
    for token in tokens[1:]:
        if not flags_done and token == "--":
            flags_done = True
        elif not flags_done and token.startswith("--"):
            forced = forced or token == "--force"
        elif not flags_done and token.startswith("-") and len(token) > 1:
            forced = forced or "f" in token[1:]
        else:
            operands.append(token)
    if verb == "ln":
        return operands[-1:] if forced and len(operands) >= 2 else []
    return operands


def _is_doctrine_removal_operand(operand: str, identifiers_lower: Tuple[str, ...]) -> bool:
    base = operand.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()
    return any(
        name in identifiers_lower and fnmatch.fnmatchcase(name, base)
        for name in _REMOVAL_DOCTRINE_NAMES
    ) if base else False


def _doctrine_removal_targets(cmd: str, identifiers_lower: Tuple[str, ...]) -> List[str]:
    """Literal-or-glob operands of an ``rm``, ``unlink`` or forced ``ln`` in any segment of
    ``cmd`` whose file name is a governed CLAUDE.md or AGENTS.md."""
    out: List[str] = []
    for segment in _split_top_level_segments(_strip_data_heredoc_bodies(cmd)):
        out.extend(
            op for op in _removal_operands(segment)
            if _is_doctrine_removal_operand(op, identifiers_lower)
        )
    return out


def is_denied_bash_write(cmd: str, identifiers_lower: Tuple[str, ...]) -> bool:
    """The whole predicate, isolated from payload plumbing so it is directly
    unit-testable. ``identifiers_lower`` is the per-call resolved governed-
    identifier tuple (see module docstring "GOVERNED IDENTIFIER SOURCE").
    Returns True (deny) iff:

      (a) some top-level segment mentions a governed identifier AND that
          same segment contains a write or indirection marker (point 3), or
      (b) some segment is a variable assignment whose value mentions a
          governed identifier, AND some segment's write actually REACHES a
          governed sink -- a redirect whose own target names a governed
          identifier or dereferences a variable bound to one, or any write
          marker family too coarse to analyse by target (point 4, narrowed
          by ``_assignment_indirection_reaches_a_write``).

    ...EXCEPT a segment satisfying the point-7 git carve-out, the point-7
    wrapper-family mirror, the point-9 grant-CLI carve-out, the point-11
    interpreter-read-shape carve-out, or the point-12
    assignment-captured-substitution carve-out."""
    if not identifiers_lower:
        return False
    # trap: a quote, `$(` or `<<` in a leading comment would swallow the write on the next line.
    cmd = original = _LEADING_COMMENT_LINES_RE.sub("", cmd)
    if not _mentions_governed_identifier(cmd, identifiers_lower):
        expanded = _expand_local_assignments(cmd)
        if expanded == cmd or not _mentions_governed_identifier(
            expanded, identifiers_lower
        ):
            return False
        # Judge the RESOLVED command from here: every leg below asks what
        # this command writes, and the resolved form is what writes it.
        cmd = expanded

    if _doctrine_removal_targets(cmd, identifiers_lower):
        return True

    # Judged on the unexpanded text: a `$VAR` sink is unresolvable there.
    if _SinkClassifier(identifiers_lower).command_ok(_blank_comment_lines(original)):
        return False

    quoted_heredoc_bodies = _quoted_heredoc_bodies(cmd)

    stripped_cmd = _strip_heredoc_bodies(cmd)
    stripped_segments = _split_top_level_segments(stripped_cmd)
    if _has_var_assignment_indirection(
        stripped_segments, identifiers_lower
    ) and _assignment_indirection_reaches_a_write(stripped_segments, identifiers_lower):
        return True

    if _has_stdin_program_var_write(cmd, identifiers_lower):
        return True

    if _has_stdin_program_argv_write(cmd, identifiers_lower):
        return True

    if _has_stdin_program_unresolved_governed_write(cmd, identifiers_lower):
        return True

    xargs_segments = _split_top_level_segments(_strip_data_heredoc_bodies(cmd))
    if _has_xargs_pipe_indirection(
        xargs_segments,
        identifiers_lower,
        [_blank_prose_operand_mentions(s, identifiers_lower) for s in xargs_segments],
    ):
        return True

    data_stripped_text = _strip_data_heredoc_bodies(_blank_prose_literal_mentions(cmd, identifiers_lower))
    read_spans = (
        _read_only_pipeline_spans(original, data_stripped_text, identifiers_lower)
        if cmd == original
        else []
    )
    for lo, hi in read_spans:
        data_stripped_text = data_stripped_text[:lo] + " " * (hi - lo) + data_stripped_text[hi:]
    for segment in _split_top_level_segments(data_stripped_text):
        segment = _neutralize_mention_only_python_substitutions(segment, identifiers_lower)
        segment = _neutralize_invoke_substitutions(segment, identifiers_lower)
        segment = _blank_quoted_flag_value_mentions(segment, identifiers_lower)
        segment = _blank_prose_operand_mentions(segment, identifiers_lower)
        if not _mentions_governed_identifier(segment, identifiers_lower):
            continue
        segment = _neutralize_home_path_operands(segment, identifiers_lower)
        if _is_git_content_mutation(segment):
            return True
        if (
            _is_git_read_shape(segment)
            or _is_file_test_read_shape(segment)
            or _is_commit_wrapper_read_shape(segment)
            or _is_sanctioned_sizing_writer_shape(segment)
            or _is_commit_cli_argument_shape(segment)
            or _is_claim_release_shape(segment)
            or _is_claude_md_grant_read_shape(segment)
            or _is_unimatrix_send_read_shape(segment)
            or _is_interpreter_read_shape(segment, identifiers_lower)
            or _is_assignment_captured_substitution_read_shape(segment, identifiers_lower)
            or _is_fetch_to_ungoverned_file_shape(segment, cmd, identifiers_lower)
        ):
            continue
        if _has_write_marker_for_point3(segment, identifiers_lower):
            return True
        if not _lies_in_a_quoted_heredoc_body(
            segment, quoted_heredoc_bodies
        ) and _has_indirection_marker(segment, quote_aware="<<" not in cmd):
            return True

    return False

_TEST_COMMAND_TOKENS = frozenset({"test", "[", "[["})
_TEST_LEADING_KEYWORDS = frozenset({"if", "elif", "while", "until", "then", "do", "!"})
_FILE_TEST_FLAG_RE = re.compile(r"(?<!\S)-[a-zA-Z]\b")


def _is_file_test_read_shape(segment: str) -> bool:
    """`test -f <governed>` / `[ -f <governed> ]`, optionally led by a
    shell keyword, with only discard redirects: a predicate on the path,
    never a write to it."""
    masked = _SAFE_REDIRECT_RE.sub(" ", segment)
    if "<" in masked or ">" in masked or "$(" in masked or "`" in masked:
        return False
    tokens = masked.split()
    while tokens and tokens[0] in _TEST_LEADING_KEYWORDS:
        tokens.pop(0)
    if not tokens or tokens[0] not in _TEST_COMMAND_TOKENS:
        return False
    return bool(_FILE_TEST_FLAG_RE.search(masked))


_PRIVILEGED_KEY_RE = re.compile(
    r"(?<![\w-])[\w-]*(?:_cmd|_reason|_post_command|_shape)\s*:"
)
_GUARD_NAME = "guard-doctrine-surface-bash-write"
#: Level-resolution name for the governed-manifest and sizing legs: unregistered in
#: ``deny_registry``, so those verdicts stay advisory; only the CLAUDE.md-class leg holds the floor.
_ADVISORY_LEG_NAME = _GUARD_NAME + "-governed"


def _governed_write_targets(cmd: str, identifiers_lower: Tuple[str, ...]) -> List[str]:
    targets = list(_resolved_write_sink_targets(cmd))
    targets.extend(_doctrine_removal_targets(cmd, identifiers_lower))
    for segment in _split_top_level_segments(cmd):
        target = _redirect_target_token(segment)
        if target:
            targets.append(target)
    return [t for t in targets if _mentions_governed_identifier(t, identifiers_lower)]


def _is_onboarding_write(
    cmd: str, identifiers_lower: Tuple[str, ...], cwd: str
) -> bool:
    """Every governed sink is a missing `CLAUDE.md` or `AGENTS.md`, or `coordinator.local.md`
    written without a `*_cmd`/`*_reason`/`*_post_command`/`*_shape` key and
    either missing or carrying `project_type`."""
    targets = _governed_write_targets(cmd, identifiers_lower)
    if not targets:
        return False
    for raw in targets:
        base = raw.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()
        dynamic = "$" in raw or "`" in raw
        exists = True
        if not dynamic:
            path = os.path.expanduser(raw)
            if not os.path.isabs(path):
                path = os.path.join(cwd or request_cwd.current(), path)
            # trap: `..` through a missing directory hides the file from the raw path; through a symlink, from normpath.
            exists = os.path.lexists(path) or os.path.lexists(os.path.normpath(path))
        if base == "coordinator.local.md":
            if _PRIVILEGED_KEY_RE.search(cmd):
                return False
            if exists and "project_type" not in cmd:
                return False
        elif base in ("claude.md", "agents.md"):
            if exists or dynamic or "global-doctrine" in raw or "snippets" in raw:
                return False
        else:
            return False
    return True


def _looks_commit_shaped(cmd: str) -> bool:
    for segment in _split_top_level_segments(cmd):
        if _git_subcommand(segment) in ("commit", "add"):
            return True
        if _is_commit_wrapper_command(segment):
            return True
    return False


def _resolved_write_sink_targets(cmd: str) -> List[str]:
    """Every write-sink target string this command resolves to, across BOTH
    extractors this fleet already owns: the binary/redirection table
    (``extract_write_sink_targets_for_segment``, per tokenized segment) and
    the interpreter-payload sink shapes
    (``extract_interpreter_payload_write_sink_targets``, over the raw text).

    REUSED, NOT RE-DERIVED. This function deliberately owns no table of its
    own: a second copy of "which binaries write" is exactly the drift this
    package has already paid for once. Both callees are best-effort and
    over-inclusive by their own documented design; an over-inclusive answer
    here can only make the deny message MORE specific, never turn a deny
    into an allow -- this is message selection on a path ``check()`` has
    already decided to deny.

    Never raises: an unparseable command yields the binary half's empty
    list, and the caller falls back to the redirect-token test alone."""
    targets: List[str] = []
    try:
        for resolved in resolve_command_positions(cmd):
            if not resolved.tokens:
                continue
            targets.extend(
                extract_write_sink_targets_for_segment(
                    resolved.tokens, normalize_executable_basename(resolved.tokens[0])
                )
            )
    except Exception:  # noqa: BLE001 -- message selection only; see docstring
        pass
    try:
        targets.extend(extract_interpreter_payload_write_sink_targets(cmd))
    except Exception:  # noqa: BLE001 -- message selection only; see docstring
        pass
    return targets


def _looks_quoted_content_shaped(cmd: str, identifiers_lower: Tuple[str, ...]) -> bool:
    mentioning_segments = [
        segment
        for segment in _split_top_level_segments(cmd)
        if _mentions_governed_identifier(segment, identifiers_lower)
    ]
    if not mentioning_segments:
        return False
    for segment in mentioning_segments:
        target = _redirect_target_token(segment)
        if target and _mentions_governed_identifier(target, identifiers_lower):
            return False
    for sink_target in _resolved_write_sink_targets(cmd):
        if _mentions_governed_identifier(sink_target, identifiers_lower):
            return False
    return all(
        not _mentions_governed_identifier(_strip_quoted_spans(segment), identifiers_lower)
        for segment in mentioning_segments
    )


def _compose_deny_message(
    *,
    commit_shaped: bool = False,
    quoted_content_shaped: bool = False,
    edit_target: Optional[str] = None,
    resolve_wiki_citation: Optional[Callable[[str], str]] = None,
) -> str:
    """Construction-verified equivalent of DoE's ``_compose_deny_message`` +
    ``render()`` pipeline: same three prose shapes, a trailing wiki pointer.
    See module docstring "GOVERNED IDENTIFIER SOURCE" note on ``_WIKI_ANCHOR``
    for why this module carries no resolution machinery of its own.

    ``resolve_wiki_citation``, when given, is called on ``_WIKI_ANCHOR`` HERE
    -- on the deny path only, since this function is only ever reached once
    ``check()`` has already decided to deny -- never on the allow path. The
    caller (``dispatch.py``'s ``resolve_doctrine_surface_wiki_citation``,
    threaded down from ``check()``'s own ``resolve_wiki_citation`` parameter)
    owns the resolution logic and its own plugin-root-derived fail-open
    behaviour; this module only invokes what it is handed, mirroring the
    ``governed_surfaces`` parameter's own caller-resolves shape. ``None``
    (the default -- no resolver supplied, or the caller's own resolution
    missed) leaves ``_WIKI_ANCHOR`` untouched, the pre-existing behaviour."""
    citation = resolve_wiki_citation(_WIKI_ANCHOR) if resolve_wiki_citation else _WIKI_ANCHOR
    if commit_shaped:
        prose = (
            "BLOCKED: this looks commit-shaped, but a write marker sits "
            "outside the message. Use the pathspec form, not Write/Edit."
        )
    elif quoted_content_shaped:
        prose = (
            "BLOCKED: the governed name is quoted content, not a write "
            "target. Edit the real destination; see "
            "findings-self-persist-sentinel.md."
        )
    elif edit_target is not None:
        prose = f"BLOCKED: writes a governed doctrine surface. Edit {edit_target} with the Edit tool."
    else:
        prose = (
            "BLOCKED: writes a governed doctrine surface. Name one non-derived "
            "target file and use the Edit tool on it."
        )
    return f"{prose}\n\nSee {citation}."


def _admitted_edit_target(
    payload: Dict[str, Any], cmd: str, identifiers_lower: Tuple[str, ...]
) -> Optional[str]:
    """The one governed file this command writes, when an Edit on it passes
    ``guard_doctrine_surface_edits`` for this caller; ``None`` for zero or several
    targets, or a refused one. Message selection only: never changes the verdict."""
    try:
        from coordinator_core.write_guards.guard_doctrine_surface_edits import edit_admitted

        targets = sorted(set(_governed_write_targets(cmd, identifiers_lower)))
        if len(targets) != 1:
            return None
        target = targets[0]
        if "$" in target or "`" in target:
            return None
        expanded = os.path.expanduser(target)
        cwd = str(payload.get("cwd") or "")
        if cwd and not os.path.isabs(expanded):
            expanded = os.path.join(cwd, expanded)
        return target if edit_admitted(payload, expanded) else None
    except Exception:  # noqa: BLE001 -- message selection only
        return None


#: CLAUDE.md-class surfaces beyond the governed manifest: the live rules
#: mirror and its authoring source. Plain-substring identifiers, like the rest.
_ADVISORY_EXTRA_IDENTIFIERS = (".claude/rules/", "global-doctrine/rules/")


def _sentinel_admit_advisory(cwd: str, targets: Tuple[str, ...] = ()) -> Dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": admit_advisory(cwd, targets),
        }
    }


def _expanded_governed_targets(cmd: str, identifiers: Tuple[str, ...], cwd: str) -> Tuple[str, ...]:
    """Absolute paths of the governed files ``cmd`` writes, so the approval marker is looked up in
    the repo each file lives in; literal tokens only."""
    out = []
    for raw in sorted(set(_governed_write_targets(cmd, identifiers))):
        if "$" in raw or "`" in raw:
            continue
        path = os.path.expanduser(raw)
        if cwd and not os.path.isabs(path):
            path = os.path.join(cwd, path)
        out.append(path)
    return tuple(out)


def _class_write_denied(cmd: str, payload: Dict[str, Any], cwd: str) -> Any:
    """The verdict for a write to a CLAUDE.md, AGENTS.md or rules file.

    ``None`` when the command writes no such file (the governed-manifest leg decides);
    ``""`` when it does and the write is admitted (onboarding); the sentinel-admit advisory
    envelope for an EM caller with a fresh sentinel; the deny otherwise. A dispatched caller stays denied whatever the sentinel
    says, and is not told about it. A fixed floor: independent of the governed manifest.
    """
    identifiers = tuple(
        sorted(
            {*_governed_identifiers_lower(["CLAUDE.md", "AGENTS.md"]), *_ADVISORY_EXTRA_IDENTIFIERS},
            key=len,
            reverse=True,
        )
    )
    if not is_denied_bash_write(cmd, identifiers):
        return None
    if _is_onboarding_write(cmd, identifiers, cwd):
        return ""
    dispatched = bool(payload.get("agent_id"))
    targets = _expanded_governed_targets(cmd, identifiers, cwd)
    if not dispatched and sentinel_present(cwd, targets):
        return _sentinel_admit_advisory(cwd, targets)
    return _levelled_deny(
        _SUBAGENT_CLASS_DENY if dispatched else deny_reason(cwd, targets),
        doctrine_surface_risk("this command writes a CLAUDE.md, AGENTS.md or rules file."),
        offer_edit=False,
        floor=True,
        subagent=dispatched,
    )


_SUBAGENT_CLASS_DENY = (
    "BLOCKED: writes a CLAUDE.md, AGENTS.md or rules file. Report the change you need to whoever dispatched you."
)


def _record(verdict_kind: str, text: str, *, offer_edit: bool = True) -> Any:
    """This guard's record; its EM text is ``text`` verbatim, so the EM render is the legacy envelope.
    ``offer_edit=False`` drops the Write/Edit offer, for a caller no Edit door is open to."""
    from coordinator_core.guard_messages.alternative_record import (
        AdaptableOffer,
        AlternativeRecord,
        EscalationRoute,
    )

    return AlternativeRecord(
        verdict_kind=verdict_kind,
        guard_name=_GUARD_NAME,
        summary=text,
        em_text=text,
        members=(
            *(
                (
                    AdaptableOffer(
                        template="the Edit tool",
                        what_to_adapt="the governed file path",
                    ),
                )
                if offer_edit
                else ()
            ),
            EscalationRoute(
                report_what="the governed doctrine surface you need changed to whoever dispatched you",
                authorize_what="an edit to a governed doctrine surface",
            ),
        ),
    )


def _levelled_deny(
    message: str, risk: str, *, offer_edit: bool = True, floor: bool = False, subagent: bool = False
) -> Any:
    """The deny record; a non-strict guard level returns the levelled envelope instead."""
    from coordinator_core.guard_messages.alternative_record import Audience
    from coordinator_core.guard_messages.render import render

    record = _record("deny", message, offer_edit=offer_edit)
    envelope = render(record, Audience.EM)
    leveled = apply_guard_level(
        _GUARD_NAME if floor else _ADVISORY_LEG_NAME, envelope, risk=risk, subagent=subagent
    )
    return record if leveled == envelope else leveled


#: The bash launcher prefix ``ask_compose._measured_instruction_js`` emits, spelled out here rather than
#: imported so the guard stays free of the dispatch_emit package; a drift test renders it from the source.
#: The Windows form is the resolved settings-home path (`_native_measured_rev_prefix`).
_MEASURED_REV_INVOKE_PREFIXES = tuple(
    '"${COORDINATOR_SETTINGS_HOME:-$HOME/' + name + '}/bin/coordinator-invoke"'
    for name in (SETTINGS_DIR_NAME, LEGACY_SETTINGS_DIR_NAME)
)
#: Operand forms the engine emits: a run of single-quoted spans (PowerShell
#: ``''`` and bash ``'"'"'`` escapes both decompose into these), or a bare path.
_MEASURED_REV_OPERAND = r"(?:'[^']*'|\"'\")+"
_MEASURED_REV_REPO_OPERAND = r"(?:" + _MEASURED_REV_OPERAND + r"|[\w@%+=:,./\\-]+)"
_MEASURED_REV_TAIL_RE = re.compile(
    r" dispatch\.measured_rev " + _MEASURED_REV_OPERAND + r"(?: --repo " + _MEASURED_REV_REPO_OPERAND + r")?"
)


def _native_measured_rev_prefix() -> str:
    from coordinator_core._settings_home import settings_home_selection

    return settings_home_selection().root.as_posix() + "/bin/coordinator-invoke.exe"


def _is_engine_measured_rev_invoke(cmd: str) -> bool:
    """Is ``cmd`` exactly the ``dispatch.measured_rev`` invoke the engine tells
    its test-leg runner to run: a fixed launcher prefix, the op, one
    single-quoted params operand and an optional ``--repo`` operand, and nothing
    else? Single-quoted operands execute nothing, so a governed name inside the
    run's declared paths is data here; any chaining, redirect or extra word
    falls out of this shape and is judged by the full predicate."""
    text = cmd.strip()
    for prefix in _MEASURED_REV_INVOKE_PREFIXES + (_native_measured_rev_prefix(),):
        if text.startswith(prefix):
            return _MEASURED_REV_TAIL_RE.fullmatch(text, len(prefix)) is not None
    return False


_BACKSLASH_PATH_TOKEN_RE = re.compile(r"[\w.:~$@+/-]+(?:\\[\w.:@+~/-]+)+")
_DRIVE_PREFIX_RE = re.compile(r"[A-Za-z]:\\")


def _slash_path_token(match: "re.Match[str]") -> str:
    token = match.group(0)
    if token.count("\\") >= 2 or _DRIVE_PREFIX_RE.match(token):
        return token.replace("\\", "/")
    return token


def _slash_path_separators(cmd: str) -> str:
    """``cmd`` with native Windows separators in path-shaped tokens read as ``/``, so a backslash
    target names the same governed surface as its slash form. Only drive-prefixed or multi-segment
    tokens change; a lone ``\\`` escape is left alone."""
    if "\\" not in cmd:
        return cmd
    return _BACKSLASH_PATH_TOKEN_RE.sub(_slash_path_token, cmd)


def check(
    payload: Dict[str, Any],
    governed_surfaces: Optional[List[str]],
    resolve_wiki_citation: Optional[Callable[[str], str]] = None,
) -> Optional[Dict[str, Any]]:
    """The verdict for a Bash command. Judged with path separators made equivalent first, then as
    written: a deny from either reading stands, so normalising never admits what the raw text denied."""
    tool_input = payload.get("tool_input")
    raw = tool_input.get("command") if isinstance(tool_input, dict) else None
    if isinstance(raw, str) and "\\" in raw:
        normalized = _slash_path_separators(raw)
        if normalized != raw:
            verdict = _check_command(
                {**payload, "tool_input": {**tool_input, "command": normalized}},
                governed_surfaces,
                resolve_wiki_citation,
            )
            if verdict is not None and not _is_admit_envelope(verdict):
                return verdict
            raw_verdict = _check_command(payload, governed_surfaces, resolve_wiki_citation)
            if raw_verdict is not None and not _is_admit_envelope(raw_verdict):
                return raw_verdict
            return verdict if verdict is not None else raw_verdict
    return _check_command(payload, governed_surfaces, resolve_wiki_citation)


def _is_admit_envelope(verdict: Any) -> bool:
    """True for the sentinel-admit advisory: a context-only envelope, no permission decision."""
    if not isinstance(verdict, dict):
        return False
    output = verdict.get("hookSpecificOutput") or {}
    return "permissionDecision" not in output and "additionalContext" in output


def _check_command(
    payload: Dict[str, Any],
    governed_surfaces: Optional[List[str]],
    resolve_wiki_citation: Optional[Callable[[str], str]] = None,
) -> Optional[Dict[str, Any]]:
    if (payload.get("tool_name") or "") not in MATCHERS:
        return None

    tool_input = payload.get("tool_input") or {}
    cmd = (tool_input.get("command") if isinstance(tool_input, dict) else None) or ""
    if not cmd:
        return None
    cmd = cmd.replace("\r", "")

    if _is_engine_measured_rev_invoke(cmd):
        return None

    if _sizing_write_denied(cmd) and not (
        _is_committed_blob_checkout(cmd)
        and _operation_in_progress(str(payload.get("cwd") or ""))
    ):
        return _levelled_deny(
            _SIZING_RECORD_DENY,
            doctrine_surface_risk("this command writes the sizing store."),
            offer_edit=False,
        )

    if not feature_enabled("doctrine_edit_gate"):
        return None

    cwd = str(payload.get("cwd") or "")
    class_denied = _class_write_denied(cmd, payload, cwd)
    if class_denied is not None:
        return class_denied or None

    if not governed_surfaces:
        return None

    identifiers_lower = _governed_identifiers_lower(governed_surfaces)

    if not is_denied_bash_write(cmd, identifiers_lower):
        return None

    if _is_onboarding_write(cmd, identifiers_lower, cwd):
        return None

    commit_shaped = _looks_commit_shaped(cmd)
    quoted = _looks_quoted_content_shaped(cmd, identifiers_lower)
    edit_target = (
        None if commit_shaped or quoted else _admitted_edit_target(payload, cmd, identifiers_lower)
    )
    message = _compose_deny_message(
        commit_shaped=commit_shaped,
        quoted_content_shaped=quoted,
        edit_target=edit_target,
        resolve_wiki_citation=resolve_wiki_citation,
    )

    return _levelled_deny(
        message,
        doctrine_surface_risk("this command writes a governed doctrine surface."),
        offer_edit=edit_target is not None,
    )
