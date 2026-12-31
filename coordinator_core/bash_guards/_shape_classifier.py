"""coordinator_core.bash_guards._shape_classifier -- tokenizer-based shape
classifier for the six ranked bash-spawn shapes identified by the
1,389-transcript / 62,487-call fork-tax measurement
(``state/plan-sidecars/2026-07-28-bash-tax-negative-space.md``,
DoE ``docs/plans/2026-07-29-fleet-wide-bash-spawn-fan-out.md`` C2, AC-2):
grep-via-Bash (50.9% of forks), multi-probe banner commands (40.1%),
head/tail plumbing (25%), for-loops (9.0%), ``find -exec``/``xargs``
(3.5%), and while-read loops (unmeasured in that sample -- see
``docs/plans/2026-08-10-the-one-fan-out-shape-the-classifier-nev.md``,
added as the structural twin of the for-loop shape, spawn-per-iteration in
the exact same way, and no percentage of its own is invented for it).

Built exclusively on ``_command_tokenizer.tokenize_full_command`` and its
segment/binary-identity helpers -- NEVER regex for command-shape detection
(AC-2, plan Anti-scope "Do not use regex for shape detection"; three
independent regex holes were found in ``check_offer_git_c``'s matcher in a
single day). The one string-scanning helper this module defines,
``_has_banner_marker``, is a plain character-run counter over an ALREADY-
tokenized argument, not a regex over the raw command text -- see its own
docstring.

THIS MODULE DOES NOT DENY. It classifies a command string into zero or
more of the six shapes and returns a verdict object; C3 (grep-via-Bash),
C4 (multi-probe banner), C5 (head/tail plumbing + for-loop + while-read),
and C9 (find-exec/xargs, if shipped) each consume this module's output to
decide their own allow/advise/deny policy. Keeping detection and policy in
separate modules means a policy change in one guard can never silently
change what another guard sees as a match.

===========================================================================
PINNED CONTRACT for C3/C4/C5/C9 -- do not change these shapes without
updating every consumer and this module's own test file
(``tests/test_shape_classifier.py``):
===========================================================================

``Shape`` -- an ``str`` `Enum` naming the seven shapes. Six are the
bash-measured set; ``PIPELINE_FOREACH_OBJECT`` is PowerShell-only (D2,
pln-the-shape-classifier-reaches-a-e743e5 § C2) and never appears in the
BASH table entry -- a `ForEach-Object`/`%` pipeline stage has no bash
analogue, so there is no bash detector to reuse or fork.

``SHAPE_PRECEDENCE`` -- all seven shapes in fixed precedence order:
``GREP_VIA_BASH > MULTI_PROBE_BANNER > HEAD_TAIL_PLUMBING > FOR_LOOP >
PIPELINE_FOREACH_OBJECT > WHILE_READ_LOOP > FIND_EXEC_XARGS``. Both
``PIPELINE_FOREACH_OBJECT`` and ``WHILE_READ_LOOP`` sit between ``FOR_LOOP``
and ``FIND_EXEC_XARGS`` -- each is the structural twin of the for-loop shape
(spawn-per-iteration) and was unmeasured, not measured at zero, so each
inherits its position from that twin rather than carrying a rank of its own
(``WHILE_READ_LOOP``: docs/plans/2026-08-10-the-one-fan-out-shape-the-
classifier-nev.md § Design decisions already made; ``PIPELINE_FOREACH_OBJECT``:
this plan's D2, seated immediately after ``FOR_LOOP`` on the same argument).
This order is LOAD-BEARING, not incidental: the shapes overlap
(a single real command can be a multi-probe banner, a grep-via-Bash, AND
carry head/tail plumbing simultaneously -- the plan's own canonical
example is ``echo "=== ... ==="; ... | grep -i ... | head``), and with no
precedence rule AC-7 ("no shipped deny message misdescribes what tripped
it") is silently unsatisfiable, because a caller would have to pick
arbitrarily among simultaneously-true matches. This module removes that
arbitrariness by construction: ``classify_command`` walks
``SHAPE_PRECEDENCE`` in order and appends each shape's match (if any) to
the result, so the FIRST entry in ``ShapeClassification.matches`` is
always the precedence winner -- there is no separate sort step for a
caller to get wrong. A command that is both FOR_LOOP and WHILE_READ_LOOP
shaped classifies FOR_LOOP-primary, with the while-read match surfacing in
``.residue``.

``ShapeMatch`` -- a frozen dataclass pairing the matched ``Shape`` with a
human-readable ``evidence`` string (the matched segment's tokens, rejoined
with spaces) -- enough for a deny/advise message to say e.g. "this looks
like ``grep -rn TODO src/``" without re-deriving the segment itself.

``ShapeClassification`` -- a frozen dataclass carrying:
  - ``tokens``: the full tokenized command, or ``None`` if
    ``tokenize_full_command`` failed to parse it (unterminated quote /
    trailing backslash). A caller that must fail closed on an unparseable
    command checks ``tokens is None`` itself -- this module does not make
    that fail-open/fail-closed choice, since it never denies.
  - ``matches``: a tuple of every ``ShapeMatch`` that fired, in
    ``SHAPE_PRECEDENCE`` order (so ``matches[0]``, when non-empty, is
    always the precedence winner -- never an arbitrary pick).
  - ``.primary`` (property): ``matches[0]`` or ``None`` if nothing matched.
  - ``.residue`` (property): ``matches[1:]`` -- every OTHER shape this
    command also matches, in precedence order. A caller renders this as
    "this command is also a grep-via-Bash and carries head plumbing"
    rather than silently dropping the secondary matches.
  - ``.matched_shapes`` (property): just the ``Shape`` values, in the same
    order, for a caller that only needs identity, not evidence.
  - ``.has_shape(shape)``: membership test.

``classify_command(cmd_text: str, *, dialect: Optional[Dialect] =
Dialect.BASH) -> ShapeClassification`` -- the one entry point. `dialect` is
keyword-only and defaults to ``Dialect.BASH``, so every pre-existing caller
(passing nothing) gets byte-for-byte identical behaviour to the pre-dialect
version of this function. An explicitly passed ``dialect=None`` is SILENT
-- an empty classification with ``tokens=None`` -- and never falls back to
bash; the default and an explicit `None` stay distinguishable because the
default is a concrete enum member, not a sentinel that collapses with it.
Dialect-aware tokenization routes through ``_dialect.tokenize_command``,
never ``_command_tokenizer.tokenize_full_command`` directly, so a
POWERSHELL-dialect call never reaches the posix `shlex` tokenizer. Detection
per dialect is table-driven (``_DETECTOR_TABLE``, D4) rather than a branch
inside the walk; BASH's table entry reproduces ``SHAPE_PRECEDENCE`` exactly
minus ``PIPELINE_FOREACH_OBJECT`` (bash has no such shape). POWERSHELL's
entry (D2, C2) carries six of the seven shapes in ``SHAPE_PRECEDENCE``
order: three binary-identity detectors reused UNCHANGED from the bash leg
(``GREP_VIA_BASH``, ``HEAD_TAIL_PLUMBING``, ``FIND_EXEC_XARGS`` -- they key
on argv[0] identity, not shell keywords, so pwsh tokens already satisfy
them), two forked pwsh-vocabulary predicates (``MULTI_PROBE_BANNER``,
``FOR_LOOP``), and the new ``PIPELINE_FOREACH_OBJECT`` member.
``WHILE_READ_LOOP`` is deliberately ABSENT from the POWERSHELL entry --
PowerShell has no ``while read`` idiom -- see the comment at the table
entry itself (AC8): an absence with no stated reason reads as an oversight
to the next author. Never raises on ordinary unparseable/empty input (mirrors
``tokenize_full_command``'s own fail-return-None contract); a genuine
internal exception indicates a programming bug in this module, not user
input.

Spec backlink: pln-the-shape-classifier-reaches-a-e743e5 § C1
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Dict, List, Optional, Tuple

from ._command_tokenizer import (
    segments_from_tokens_with_pipe_flag,
    token_matches_binary,
)
from ._dialect import Dialect, tokenize_command
from ._verdict import record_silent
from .block_subagent_destructive_action import _strip_heredoc_bodies

__all__ = [
    "Shape",
    "SHAPE_PRECEDENCE",
    "ShapeMatch",
    "ShapeClassification",
    "classify_command",
    "tokenize_for_classification",
]


class Shape(str, Enum):

    GREP_VIA_BASH = "grep_via_bash"
    MULTI_PROBE_BANNER = "multi_probe_banner"
    HEAD_TAIL_PLUMBING = "head_tail_plumbing"
    FOR_LOOP = "for_loop"
    #: PowerShell-only -- see `_DETECTOR_TABLE`'s POWERSHELL entry (D2, C2
    #: of pln-the-shape-classifier-reaches-a-e743e5). No bash analogue: a
    #: bash `for`/`while` loop is source text the classifier can see ahead
    #: of the spawn, but a `ForEach-Object`/`%` PIPELINE STAGE spawns once
    #: per input object with no bash equivalent shape. Seated here, between
    #: `FOR_LOOP` and `WHILE_READ_LOOP`, on the same "structural twin of the
    #: for-loop shape" argument `WHILE_READ_LOOP` itself was seated on --
    #: unmeasured, not measured at zero (see `SHAPE_PRECEDENCE` below).
    PIPELINE_FOREACH_OBJECT = "pipeline_foreach_object"
    WHILE_READ_LOOP = "while_read_loop"
    FIND_EXEC_XARGS = "find_exec_xargs"
    #: Bash-only; seated last so every spawn-shape verdict outranks it.
    LABEL_OR_EXIT_ECHO = "label_or_exit_echo"


#: Fixed precedence order, highest first. See the module docstring's
#: "PINNED CONTRACT" section for why this exists and why it must not
#: become a per-call sort -- ``classify_command`` derives match ORDER
#: directly from iterating this tuple, so the precedence rule cannot drift
#: out of sync with the actual detection order.
SHAPE_PRECEDENCE: Tuple[Shape, ...] = (
    Shape.GREP_VIA_BASH,
    Shape.MULTI_PROBE_BANNER,
    Shape.HEAD_TAIL_PLUMBING,
    Shape.FOR_LOOP,
    Shape.PIPELINE_FOREACH_OBJECT,
    Shape.WHILE_READ_LOOP,
    Shape.FIND_EXEC_XARGS,
    Shape.LABEL_OR_EXIT_ECHO,
)

_GREP_FAMILY_BINARIES: Tuple[str, ...] = ("grep", "egrep", "fgrep", "rg")

_HEAD_TAIL_BINARIES: Tuple[str, ...] = ("head", "tail")

#: Session-fact probe binaries this fleet's harness already knows the
#: answer to -- the family the MULTI_PROBE_BANNER shape's own name and
#: docstring claim to detect (``echo``/``printf`` carry the banner label
#: itself and are handled separately in ``_is_probe_segment``; the
#: remaining harness-known-fact probes are ``git``, ``pwd``, ``whoami``,
#: ``date``, and ``uname`` -- the same family
#: ``dispatch_checks._bt_probe_segment_kind`` recognizes as translatable
#: session-fact probes for the sibling rewrite guard. Not imported from
#: there: that module imports THIS one, and duplicating a five-name tuple
#: is cheaper than restructuring the import graph for it.
_SESSION_FACT_PROBE_BINARIES: Tuple[str, ...] = (
    "git",
    "pwd",
    "whoami",
    "date",
    "uname",
)

_MIN_BANNER_SEGMENTS = 3


@dataclass(frozen=True)
class ShapeMatch:

    shape: Shape
    evidence: str


@dataclass(frozen=True)
class ShapeClassification:
    """Full classification result for one command. See the module
    docstring's "PINNED CONTRACT" section -- this is the shape C3/C4/C5/C9
    are authored against.
    """

    tokens: Optional[List[str]]
    matches: Tuple[ShapeMatch, ...]

    @property
    def primary(self) -> Optional[ShapeMatch]:
        return self.matches[0] if self.matches else None

    @property
    def residue(self) -> Tuple[ShapeMatch, ...]:
        return self.matches[1:]

    @property
    def matched_shapes(self) -> Tuple[Shape, ...]:
        return tuple(m.shape for m in self.matches)

    def has_shape(self, shape: Shape) -> bool:
        return shape in self.matched_shapes


def _has_banner_marker(token: str) -> bool:
    """Return whether `token` contains a run of 3+ consecutive `=`
    characters -- the ``===`` banner-delimiter convention this fleet's
    multi-probe commands use (e.g. ``echo "=== git status ==="``).

    Plain character-run counting over one ALREADY-tokenized argument, not
    a regex over the raw command string -- this module's one string-scan
    helper, kept deliberately this simple so it cannot become the kind of
    regex-over-raw-text shape detector AC-2 forbids. A run of 3 is chosen
    over an exact ``===`` literal match so ``====`` / longer banner rules
    used inconsistently across a transcript still count as a banner.
    """
    run = 0
    for ch in token:
        if ch == "=":
            run += 1
            if run >= 3:
                return True
        else:
            run = 0
    return False


def _detect_grep_via_bash(
    segments: List[Tuple[List[str], bool]]
) -> Optional[ShapeMatch]:
    """Match if ANY segment invokes a grep-family binary
    (``_GREP_FAMILY_BINARIES``), at any pipe position -- a piped
    ``... | grep -i foo`` is exactly as much "grep via Bash" as a bare
    ``grep -rn foo src/``.
    """
    for tokens, _pipe_before in segments:
        if not tokens:
            continue
        if any(token_matches_binary(tokens[0], b) for b in _GREP_FAMILY_BINARIES):
            return ShapeMatch(Shape.GREP_VIA_BASH, evidence=" ".join(tokens))
    return None


_ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _peel_probe_prefix(tokens: List[str]) -> List[str]:
    if not tokens:
        return tokens
    head = tokens[0]
    if token_matches_binary(head, "sudo"):
        return tokens[1:]
    if token_matches_binary(head, "env"):
        rest = tokens[1:]
        i = 0
        while i < len(rest) and _ENV_ASSIGNMENT_RE.match(rest[i]):
            i += 1
        return rest[i:]
    return tokens


def _is_probe_segment(tokens: List[str]) -> bool:
    """Whether `tokens` (one already-split segment) invokes a
    harness-known-fact probe binary -- ``echo``/``printf`` (the banner
    label itself, or a bare probe echo like ``echo "=== git status ==="``
    or ``echo hi``) or one of ``_SESSION_FACT_PROBE_BINARIES`` (``git``,
    ``pwd``, ``whoami``, ``date``, ``uname``), after peeling a leading
    `sudo`/`env VAR=x ...` prefix (`_peel_probe_prefix`). Used by
    ``_detect_multi_probe_banner`` to require every OTHER segment in a
    banner-shaped command to actually be a session-fact re-derivation,
    not just formatted like one -- see that function's docstring.
    """
    if not tokens:
        return False
    tokens = _peel_probe_prefix(tokens)
    if not tokens:
        return False
    head = tokens[0]
    if token_matches_binary(head, "echo") or token_matches_binary(head, "printf"):
        return True
    return any(token_matches_binary(head, b) for b in _SESSION_FACT_PROBE_BINARIES)


def _detect_multi_probe_banner(
    segments: List[Tuple[List[str], bool]]
) -> Optional[ShapeMatch]:
    """Match if the command contains a banner-marked ``echo``/``printf``
    segment (see ``_has_banner_marker``), the command has at least
    ``_MIN_BANNER_SEGMENTS`` total segments (a banner label alone --
    ``echo "=== status ==="; git status``, 2 segments -- is a single
    labeled probe, not the N-unrelated-probes-in-one-call shape this
    detector targets), AND every OTHER TOP-LEVEL segment (``pipe_before``
    is ``False`` -- the head of a ``;``/``&``-separated command, not a
    pipe continuation of one) is itself a harness-known-fact probe
    (``_is_probe_segment``: ``echo``/``printf`` or the
    ``git``/``pwd``/``whoami``/``date``/``uname`` family).

    Pipe-continuation segments (``pipe_before`` True) are deliberately
    NOT required to be probe-shaped: the plan's own canonical overlap
    example, ``echo "=== git status ==="; git status | grep -i modified |
    head``, is a SINGLE probe (``git status``) piped through plumbing --
    the ``grep``/``head`` segments are shape of that one probe's output,
    not additional probes, and gating on them here would make this
    detector silent on its own pinned canonical case
    (``TestPrecedence.test_canonical_triple_overlap_resolves_grep_first``).

    That third condition is the semantic content this shape's own name
    claims: "re-derives session facts the harness already knows". Without
    it, this detector was pure banner-formatting shape (``echo`` + ``===``
    + 3+ segments) and matched ANY labeled multi-segment command -- e.g.
    ``echo "=== EM snippets ==="; wc -c a.md b.md; ls x``, a legitimate
    labeled multi-file measurement that probes nothing the harness
    already knows. Confirmed false positive,
    ``state/audits/2026-08-14-boot-payload-baseline.md`` § "The
    false-positive matcher". A command that mixes a real probe segment
    with a non-probe segment (``echo "=== x ==="; git status; wc -l a``)
    does not match either -- it is not PURELY the re-derive-known-facts
    shape, so this detector stays silent and lets whatever shape (if any)
    the non-probe segment matches speak for itself, rather than misnaming
    the mix.
    """
    banner_segment: Optional[List[str]] = None
    for tokens, _pipe_before in segments:
        if not tokens:
            continue
        if token_matches_binary(tokens[0], "echo") or token_matches_binary(
            tokens[0], "printf"
        ):
            if any(_has_banner_marker(tok) for tok in tokens[1:]):
                banner_segment = tokens
                break
    if banner_segment is None:
        return None
    if len(segments) < _MIN_BANNER_SEGMENTS:
        return None
    for tokens, pipe_before in segments:
        if tokens is banner_segment:
            continue
        if not tokens:
            continue
        if pipe_before:
            continue
        if not _is_probe_segment(tokens):
            return None
    return ShapeMatch(Shape.MULTI_PROBE_BANNER, evidence=" ".join(banner_segment))


def _is_redirect_token(token: str) -> bool:
    return token.lstrip("0123456789").startswith((">", "<"))


def _detect_label_or_exit_echo(
    segments: List[Tuple[List[str], bool]]
) -> Optional[ShapeMatch]:
    """Match a top-level ``echo``/``printf`` segment in a multi-segment
    command that is either an exit-code readout (an argument containing
    ``$?``; the tool seam already reports exit status) or a LABEL.

    The label test is structural: every argument is a literal (contains no
    ``$``), no argument is a redirection operator, the segment is not the
    source of a pipe (the next segment's ``pipe_before`` is False), and at
    least one other top-level segment is not itself ``echo``/``printf``
    (real work the label decorates). Unlike ``MULTI_PROBE_BANNER`` this
    needs no ``=`` banner marker (``---`` and ``Session info:`` label too)
    and does not require the other segments to be known-fact probes. A
    value print (``echo $f``) is not a label and stays silent. Tokens are
    quote-stripped, so ``echo "$f"`` reads as ``echo $f``.
    """
    if len(segments) < 2:
        return None
    # Hoisted: a matching segment is itself echo/printf, so "some OTHER segment is real work"
    # is the same question for every candidate. Re-asked per candidate it is quadratic in
    # the segment count.
    has_other_work = any(
        not pb
        and other
        and not (
            token_matches_binary(other[0], "echo")
            or token_matches_binary(other[0], "printf")
        )
        for other, pb in segments
    )
    for idx, (tokens, pipe_before) in enumerate(segments):
        if pipe_before or not tokens:
            continue
        if not (
            token_matches_binary(tokens[0], "echo")
            or token_matches_binary(tokens[0], "printf")
        ):
            continue
        args = tokens[1:]
        if any(_is_redirect_token(tok) for tok in args):
            continue
        if idx + 1 < len(segments) and segments[idx + 1][1]:
            continue
        exit_readout = any("$?" in tok for tok in args)
        if not exit_readout and (not args or any("$" in tok for tok in args)):
            continue
        if not exit_readout and not has_other_work:
            continue
        return ShapeMatch(Shape.LABEL_OR_EXIT_ECHO, evidence=" ".join(tokens))
    return None


def _detect_head_tail_plumbing(
    segments: List[Tuple[List[str], bool]]
) -> Optional[ShapeMatch]:
    for tokens, pipe_before in segments:
        if not tokens:
            continue
        if pipe_before and any(
            token_matches_binary(tokens[0], b) for b in _HEAD_TAIL_BINARIES
        ):
            return ShapeMatch(Shape.HEAD_TAIL_PLUMBING, evidence=" ".join(tokens))
    return None


def _detect_for_loop(tokens: List[str]) -> Optional[ShapeMatch]:
    if not tokens:
        return None
    if tokens[0] != "for":
        return None
    if "do" in tokens and "done" in tokens:
        preview = tokens[: min(len(tokens), 12)]
        return ShapeMatch(Shape.FOR_LOOP, evidence=" ".join(preview))
    return None


def _detect_while_read_loop(
    segments: List[Tuple[List[str], bool]], tokens: List[str]
) -> Optional[ShapeMatch]:
    if "do" not in tokens or "done" not in tokens:
        return None
    for seg_tokens, _pipe_before in segments:
        if not seg_tokens:
            continue
        if seg_tokens[0] != "while":
            continue
        if "read" in seg_tokens[1:]:
            preview = seg_tokens[: min(len(seg_tokens), 12)]
            return ShapeMatch(Shape.WHILE_READ_LOOP, evidence=" ".join(preview))
    return None


def _detect_find_exec_xargs(
    segments: List[Tuple[List[str], bool]]
) -> Optional[ShapeMatch]:
    for tokens, _pipe_before in segments:
        if not tokens:
            continue
        if token_matches_binary(tokens[0], "find") and any(
            tok == "-exec" for tok in tokens[1:]
        ):
            return ShapeMatch(Shape.FIND_EXEC_XARGS, evidence=" ".join(tokens))
        if token_matches_binary(tokens[0], "xargs"):
            return ShapeMatch(Shape.FIND_EXEC_XARGS, evidence=" ".join(tokens))
    return None


# ---------------------------------------------------------------------------
# PowerShell-only detectors (D2, D5). Every predicate below is authored
# against PRINTED `_powershell_tokens` output, never assumed isomorphic to
# the bash detectors above -- see each function's own docstring for the
# measured tokens it was written against. D5's binding fact: a NUMERIC flag
# splits (`git log -1` -> `['git', 'log', '-', '1']`) while an IDENTIFIER
# flag survives intact (`-Recurse`, `-l`) -- no predicate below matches a
# numeric flag token.
# ---------------------------------------------------------------------------

#: PowerShell banner-cmdlet vocabulary -- the pwsh analogue of bash's
#: ``echo``/``printf`` (handled inline in `_is_probe_segment`'s bash
#: version). Matched via `token_matches_binary` (case-insensitive, cmdlet
#: names carry no path separator so this reduces to a case-fold).
#:
#: ``echo`` is here because PowerShell ships it as a live ALIAS of
#: ``Write-Output``, exactly as it ships ``%`` for ``ForEach-Object``
#: (`_PWSH_FOREACH_OBJECT_ALIASES` below applies the same reasoning). D2
#: phrases this vocabulary as "``Write-Host``/``Write-Output``, not
#: ``echo``/``printf``" -- that contrast is drawn against BASH's builtins,
#: and reading it as a prohibition on the pwsh alias re-opens the very
#: escape hatch this dialect leg exists to close: ``echo '=== x ==='; git
#: status; git log -1; pwd`` runs under the PowerShell tool and spawns per
#: probe exactly as its ``Write-Host`` spelling does. ``printf`` is
#: correctly absent -- PowerShell ships no such alias, so admitting it
#: would match a name that cannot run.
_PWSH_BANNER_BINARIES: Tuple[str, ...] = ("write-host", "write-output", "echo")

_PWSH_FOREACH_OBJECT_ALIASES: Tuple[str, ...] = ("foreach-object", "foreach", "%")


def _is_probe_segment_pwsh(tokens: List[str]) -> bool:
    """PowerShell analogue of `_is_probe_segment`: whether `tokens` (one
    already-split segment) invokes a banner cmdlet (`_PWSH_BANNER_BINARIES`)
    or one of `_SESSION_FACT_PROBE_BINARIES` (`git`, `pwd`, `whoami`,
    `date`, `uname` -- reused UNCHANGED; these are the same argv[0]
    identities on the PowerShell leg, e.g. `git status` and bare `pwd`, the
    latter a native pwsh alias for `Get-Location` but still the harness-
    known-fact re-derivation this shape targets). No `sudo`/`env` prefix
    peeling -- unlike bash, `sudo`/`env FOO=bar` wrapping is not a pwsh
    idiom this shape has a measured case for.
    """
    if not tokens:
        return False
    head = tokens[0]
    if any(token_matches_binary(head, b) for b in _PWSH_BANNER_BINARIES):
        return True
    return any(token_matches_binary(head, b) for b in _SESSION_FACT_PROBE_BINARIES)


def _detect_multi_probe_banner_pwsh(
    segments: List[Tuple[List[str], bool]]
) -> Optional[ShapeMatch]:
    """PowerShell analogue of `_detect_multi_probe_banner`, same structure
    (banner-marked segment + `_MIN_BANNER_SEGMENTS` total + every OTHER
    top-level segment is probe-shaped) with the vocabulary swapped:
    `Write-Host`/`Write-Output` instead of `echo`/`printf`
    (`_is_probe_segment_pwsh` instead of `_is_probe_segment`).
    `_has_banner_marker` (the ``===`` character-run counter) is reused
    UNCHANGED -- it scans one already-tokenized argument's text, which is
    dialect-agnostic.

    Measured (D5) against
    ``Write-Host '=== status ==='; git status; git log -1; pwd`` ->
    ``['Write-Host', "'=== status ==='", ';', 'git', 'status', ';', 'git',
    'log', '-', '1', ';', 'pwd']``, four segments, all three non-banner
    segments probe-shaped -> matches. A bare
    ``Write-Host 'hello'`` -> ``['Write-Host', "'hello'"]`` is ONE segment,
    below `_MIN_BANNER_SEGMENTS` -- inherited from the shared minimum
    check, this alone keeps a lone banner call from matching (AC7).
    """
    banner_segment: Optional[List[str]] = None
    for tokens, _pipe_before in segments:
        if not tokens:
            continue
        if any(token_matches_binary(tokens[0], b) for b in _PWSH_BANNER_BINARIES):
            if any(_has_banner_marker(tok) for tok in tokens[1:]):
                banner_segment = tokens
                break
    if banner_segment is None:
        return None
    if len(segments) < _MIN_BANNER_SEGMENTS:
        return None
    for tokens, pipe_before in segments:
        if tokens is banner_segment:
            continue
        if not tokens:
            continue
        if pipe_before:
            continue
        if not _is_probe_segment_pwsh(tokens):
            return None
    return ShapeMatch(Shape.MULTI_PROBE_BANNER, evidence=" ".join(banner_segment))


def _detect_for_loop_pwsh(tokens: List[str]) -> Optional[ShapeMatch]:
    """Match PowerShell's `foreach ($x in $y) { ... }` STATEMENT grammar --
    the command's own first token is (case-insensitively) `foreach`,
    immediately followed by a `(` (the parenthesised `in` clause -- this is
    what distinguishes the statement from the `ForEach-Object`/`foreach`/`%`
    shell-doc-ok: the measured example below is the PowerShell statement this
    matcher fires on -- rendering it safely would leave the docstring unable
    to name the grammar it matches.
    PIPELINE-STAGE alias `_detect_pipeline_foreach_object` matches, which is
    never the command's own first token since a pipeline stage is always
    preceded by a `|`), an `in` token somewhere in that clause, and a brace
    block. No `do`/`done` -- that is bash's grammar, not pwsh's (D2 row-14
    supersession).

    Measured (D5) against ``foreach ($f in $files) { git log -1 $f }`` ->
    ``['foreach', '(', '$f', 'in', '$files', ')', '{', 'git', 'log', '-',
    '1', '$f', '}']``.
    """
    if not tokens:
        return None
    if "{" not in tokens or "}" not in tokens:
        return None
    head = tokens[0].lower()

    if head == "foreach":
        if len(tokens) < 2 or tokens[1] != "(":
            return None
        if not any(tok.lower() == "in" for tok in tokens):
            return None
        preview = tokens[: min(len(tokens), 12)]
        return ShapeMatch(Shape.FOR_LOOP, evidence=" ".join(preview))

    # The other three PowerShell loop grammars, added 2026-09-01. Each runs
    # its brace block once per iteration, which is the fan-out `FOR_LOOP`
    # names -- so they classify as `FOR_LOOP` rather than taking a new
    # `SHAPE_PRECEDENCE` seat. Precedent for the naming is one branch up:
    # `foreach` is not a `for` either, and has classified `FOR_LOOP` since
    # this detector existed. The consumer leg is advisory-only on every
    # platform (`guard_plumbing_and_loops`' negative-spec), so widening what
    # classifies here widens what gets ADVISED, never what gets denied.
    #
    # Measured before the change: `for ($i=0; $i -lt 10; $i++) { git log -1 }`,
    # `while ($true) { git log -1 }` and `do { git log -1 } while ($i -lt 3)`
    # all returned NO SHAPES, while `foreach` and the `%` pipeline alias
    # classified. Raised by coordinator-content-repo-aa, who found the C-style `for` from
    # their own tree and could not tell intent from omission -- correctly,
    # because no intent was recorded. This module's own docstring sets that
    # standard: an absence with no stated reason reads as an oversight.
    #
    # `WHILE_READ_LOOP` stays absent from the POWERSHELL table entry and this
    # does not disturb it. That absence is about the bash `while read` IDIOM,
    # which pwsh has no analogue for. PowerShell having no `while read` idiom
    # never meant it has no `while` LOOP -- it has one, and it fans out. The
    # two are separate facts and only the first was ever documented.
    if head in ("for", "while"):
        if len(tokens) < 2 or tokens[1] != "(":
            return None
        preview = tokens[: min(len(tokens), 12)]
        return ShapeMatch(Shape.FOR_LOOP, evidence=" ".join(preview))

    if head == "do":
        if not any(tok.lower() in ("while", "until") for tok in tokens):
            return None
        preview = tokens[: min(len(tokens), 12)]
        return ShapeMatch(Shape.FOR_LOOP, evidence=" ".join(preview))

    return None


#: Approved-verb prefix set for the in-process-cmdlet exclusion
#: (`_is_pwsh_inprocess_head`, Finding 2 fix). PowerShell cmdlets run
#: in-process by construction -- a `Verb-Noun` head matching one of these
#: approved verbs is excluded from `_block_has_native_call`'s call-head
#: test, not because D3 permits hand-listing cmdlets as a SHAPE signal
#: (it doesn't -- this list never determines a MATCH, only rules out a
#: false one) but because using cmdlet identity to EXCLUDE a false
#: positive serves D3's goal (no confident-wrong verdict) rather than
#: violating it.
#:
#: Deliberately excludes `Start` and `Invoke` -- the carve-out is this
#: omission itself, reasoned at `_PWSH_CMDLET_VERB_PATTERN` below; there
#: is no separate constant naming it. Anchored on this
#: specific verb list, not a bare "contains a hyphen" check, so a
#: hyphenated native executable (`docker-compose`, `git-lfs`) still fails
#: the match and is correctly treated as a native call.
_PWSH_APPROVED_VERBS: Tuple[str, ...] = (
    "Get", "Set", "New", "Remove", "Write", "Select", "Where", "ForEach",
    "Out", "Format", "Measure", "Sort", "Group", "Compare", "Test", "Add",
    "Clear", "Copy", "Move", "Rename", "Import", "Export", "ConvertTo",
    "ConvertFrom", "Join", "Split", "Read", "Receive", "Send", "Push",
    "Pop", "Enter", "Exit",
)

#: `Start-Process`, `Invoke-Expression`, `Invoke-Command`, `Invoke-Item`
#: genuinely spawn a process, so `Start`/`Invoke` are deliberately absent
#: from `_PWSH_APPROVED_VERBS` above: those two verbs are semantically
#: the process-starting ones, and a `Start-`/`Invoke-` head must keep
#: matching as a native call rather than being excluded by this rule.
_PWSH_CMDLET_VERB_PATTERN = re.compile(
    r"^(?:" + "|".join(_PWSH_APPROVED_VERBS) + r")-\w+$",
    re.IGNORECASE,
)

#: Known in-process cmdlet ALIASES -- these fork nothing on the
#: PowerShell leg (unlike a same-named bash builtin/binary), so a block
#: sub-segment headed by one of these is excluded from
#: `_block_has_native_call`'s call-head test on the same D3-serving
#: grounds as `_PWSH_CMDLET_VERB_PATTERN`.
_PWSH_INPROCESS_ALIASES: Tuple[str, ...] = (
    "echo", "write", "select", "sls", "where", "?", "%",
    "cat", "ls", "dir", "gci", "gc", "type",
)


def _is_pwsh_inprocess_head(head: str) -> bool:
    """Whether `head` (a block sub-segment's first token) names an
    in-process PowerShell cmdlet or alias -- an approved-verb `Verb-Noun`
    cmdlet (`_PWSH_CMDLET_VERB_PATTERN`) or a known cmdlet alias
    (`_PWSH_INPROCESS_ALIASES`) -- and so spawns nothing even though it
    is a call. Case-insensitive both ways: PowerShell command-name
    matching is case-insensitive, and a hand-typed `get-childitem` or
    `ECHO` is exactly as in-process as its canonically-cased spelling.
    """
    if _PWSH_CMDLET_VERB_PATTERN.match(head):
        return True
    return head.lower() in _PWSH_INPROCESS_ALIASES


def _block_has_native_call(block_tokens: List[str]) -> bool:
    """Whether `block_tokens` (a `ForEach-Object`/`%` script block's tokens,
    braces already stripped) contains a NATIVE call -- as opposed to being
    purely a variable/member-access chain (`$_.FullName`, `$_.Name`) or an
    in-process cmdlet/alias call (`Select-Object -First 1`, `Write-Host
    $_`).

    Re-segments the block (`;`-separated statements inside one block are a
    real, if unmeasured, case) and treats a sub-segment as a native call
    only if its FIRST token (Finding 2 fix, D3):

    1. Does not start with `$` (unchanged -- a pure member-access chain is
       not a call).
    2. Is NOT an approved-verb `Verb-Noun` cmdlet
       (`_is_pwsh_inprocess_head`) -- PowerShell cmdlets run in-process by
       construction, so a `Get-ChildItem | ForEach-Object { Select-Object
       -First 1 }` block spawns nothing and must not match.
    3. Is NOT a known in-process cmdlet alias (`echo`, `select`, `%`, ...)
       -- these are cmdlet aliases on the PowerShell leg and fork nothing,
       even though the same spelling is a real bash builtin/binary on the
       bash leg.

    Where a sub-segment head is ambiguous, this prefers the FALSE
    NEGATIVE (treat it as not-a-call) over a confident wrong verdict --
    this module never denies, so silence on an unmeasured shape is always
    shell-doc-ok: the measured examples below are the PowerShell sub-segment
    heads this matcher classifies -- they are the specimens, not prose about
    them.
    the safer failure than a false positive advisory (the D3
    confident-wrong-verdict failure this fix exists to close).

    Measured (D5): ``python3 script.py $_ . FullName`` (from the AC6
    `ForEach-Object` case) -> first sub-segment head `python3`, does not
    start with `$`, not an approved-verb cmdlet, not a known alias -> call,
    matches. ``$_ . Name`` (the D2/AC7 pure-property-access negative) ->
    first (only) sub-segment head `$_` -> no call, does not match.
    ``Select-Object -First 1`` -> head `Select-Object`, approved-verb
    cmdlet -> in-process, no call, does not match.
    """
    for seg_tokens, _pipe_before in segments_from_tokens_with_pipe_flag(
        block_tokens
    ):
        if not seg_tokens:
            continue
        head = seg_tokens[0]
        if head.startswith("$"):
            continue
        if _is_pwsh_inprocess_head(head):
            continue
        return True
    return False


def _detect_pipeline_foreach_object(tokens: List[str]) -> Optional[ShapeMatch]:
    """Read the whole pipeline stage from the same tokens as the command guards.

    The body now has its own command boundaries. Only a pipe-fed alias
    starts a stage, and only calls inside its braces count towards it.
    """
    stage = None
    depth = 0
    for i, token in enumerate(tokens):
        if depth:
            if token == "{":
                depth += 1
            elif token == "}":
                depth -= 1
                if not depth:
                    if _block_has_native_call(tokens[body:i]):
                        return ShapeMatch(Shape.PIPELINE_FOREACH_OBJECT, evidence=" ".join(tokens[stage:i+1]))
                    stage = None
        elif token in (";", "&", "&&", "||", "|"):
            stage = None
        elif i and tokens[i - 1] == "|":
            if any(token_matches_binary(token, alias) for alias in _PWSH_FOREACH_OBJECT_ALIASES):
                stage = i
        elif stage is not None and token == "{":
            body = i + 1
            depth = 1
    return None


Detector = Callable[[List[str], List[Tuple[List[str], bool]]], Optional[ShapeMatch]]

#: Dialect-indexed detector table (D4): a dialect's shape set is DATA, not a
#: branch inside `classify_command`'s walk. BASH's entry reproduces
#: `SHAPE_PRECEDENCE`'s walk exactly minus `PIPELINE_FOREACH_OBJECT` (bash
#: has no such shape) -- same six shapes, same order, same detector
#: functions, adapted only to the uniform `Detector` signature above.
#:
#: POWERSHELL's entry (D2, C2 of pln-the-shape-classifier-reaches-a-e743e5):
#: six of the seven `SHAPE_PRECEDENCE` shapes, in `SHAPE_PRECEDENCE` order.
#: `GREP_VIA_BASH`/`HEAD_TAIL_PLUMBING`/`FIND_EXEC_XARGS` reuse their bash
#: detector functions UNCHANGED -- measurement (D5, the plan's own
#: pre-flight sizing) confirmed all three already key on argv[0] identity
#: at a segment head, which pwsh tokens satisfy just as well as posix ones;
#: forking them would be behaviour-identical code with no purpose.
#: `MULTI_PROBE_BANNER`/`FOR_LOOP` use forked pwsh-vocabulary predicates
#: (`_detect_multi_probe_banner_pwsh`, `_detect_for_loop_pwsh`) --
#: `Write-Host`/`Write-Output` is not `echo`/`printf`, and `foreach (...) {}`
#: is not `for...do...done` (D2's row-14-superseding note).
#: `PIPELINE_FOREACH_OBJECT` is the new member (D2), seated here immediately
#: after `FOR_LOOP` per `SHAPE_PRECEDENCE`.
#:
#: `WHILE_READ_LOOP` is DELIBERATELY ABSENT from this tuple (AC8) --
#: PowerShell has no `while read` idiom to detect. This is the stated
#: reason an absence with no comment would otherwise read as an oversight
#: to the next author, not silence to be rediscovered.
_DETECTOR_TABLE: Dict[Dialect, Tuple[Tuple[Shape, Detector], ...]] = {
    Dialect.BASH: (
        (
            Shape.GREP_VIA_BASH,
            lambda tokens, segments: _detect_grep_via_bash(segments),
        ),
        (
            Shape.MULTI_PROBE_BANNER,
            lambda tokens, segments: _detect_multi_probe_banner(segments),
        ),
        (
            Shape.HEAD_TAIL_PLUMBING,
            lambda tokens, segments: _detect_head_tail_plumbing(segments),
        ),
        (
            Shape.FOR_LOOP,
            lambda tokens, segments: _detect_for_loop(tokens),
        ),
        (
            Shape.WHILE_READ_LOOP,
            lambda tokens, segments: _detect_while_read_loop(segments, tokens),
        ),
        (
            Shape.FIND_EXEC_XARGS,
            lambda tokens, segments: _detect_find_exec_xargs(segments),
        ),
        (
            Shape.LABEL_OR_EXIT_ECHO,
            lambda tokens, segments: _detect_label_or_exit_echo(segments),
        ),
    ),
    Dialect.POWERSHELL: (
        (
            Shape.GREP_VIA_BASH,
            lambda tokens, segments: _detect_grep_via_bash(segments),
        ),
        (
            Shape.MULTI_PROBE_BANNER,
            lambda tokens, segments: _detect_multi_probe_banner_pwsh(segments),
        ),
        (
            Shape.HEAD_TAIL_PLUMBING,
            lambda tokens, segments: _detect_head_tail_plumbing(segments),
        ),
        (
            Shape.FOR_LOOP,
            lambda tokens, segments: _detect_for_loop_pwsh(tokens),
        ),
        (
            Shape.PIPELINE_FOREACH_OBJECT,
            lambda tokens, segments: _detect_pipeline_foreach_object(tokens),
        ),
        # Shape.WHILE_READ_LOOP -- deliberately absent, see comment above.
        (
            Shape.FIND_EXEC_XARGS,
            lambda tokens, segments: _detect_find_exec_xargs(segments),
        ),
    ),
}

_GUARD_NAME = "shape_classifier.classify_command"


def tokenize_for_classification(
    cmd_text: str, dialect: Optional[Dialect], *, guard_name: str = _GUARD_NAME
) -> Optional[List[str]]:
    """The one tokenization policy ``classify_command`` applies: heredoc
    bodies stripped (they are stdin data, never command text), then
    ``tokenize_command``. A caller that needs the tokens BEFORE classifying
    (e.g. a decline check) calls this and hands the result to
    ``classify_command(tokens=...)`` so one tokenize serves both and both
    see the same heredoc policy. ``None`` on a parse failure."""
    return tokenize_command(
        _strip_heredoc_bodies(cmd_text), dialect, guard_name=guard_name
    )


def classify_command(
    cmd_text: str,
    *,
    dialect: Optional[Dialect] = Dialect.BASH,
    tokens: Optional[List[str]] = None,
) -> ShapeClassification:
    """Classify `cmd_text` against the shape set for `dialect` and return a
    ``ShapeClassification`` whose ``matches`` are in that dialect's fixed
    precedence order (see module docstring; BASH's order is
    ``SHAPE_PRECEDENCE``). Never raises on ordinary unparseable input -- if
    tokenization returns ``None`` (unterminated quote / trailing backslash
    on the BASH leg, or an unparseable PowerShell command on the POWERSHELL
    leg), this returns a ``ShapeClassification`` with ``tokens=None`` and no
    matches; the fail-open-vs-fail-closed decision on an unparseable command
    belongs to the calling guard, not to this classifier (this module never
    denies).

    `dialect` is keyword-only (D1) and defaults to ``Dialect.BASH`` -- a
    caller not participating in dialect routing (i.e. every pre-existing
    caller of this function) passes nothing and gets today's behaviour
    exactly, byte-for-byte. A caller that DOES participate in dialect
    routing passes ``dialect_from_tool_name(tool_name)``, which returns
    ``None`` for an absent or unrecognized `tool_name`. An explicitly
    passed ``dialect=None`` is SILENT -- an empty classification with
    ``tokens=None`` -- and NEVER falls back to bash; the default value and
    an explicit `None` stay distinguishable by construction (defaulting to
    ``Dialect.BASH`` rather than a sentinel), which is the whole point of
    D1. See the module's spec backlink for the plan this distinction is
    load-bearing for.

    Heredoc-body stripping (2026-07-30, added alongside the shared
    tokenizer's unquoted-newline-to-``;`` pre-pass): a heredoc BODY is stdin
    DATA, never shell command text. Before that pre-pass, a heredoc body
    (whitespace-joined by the tokenizer's own newline-as-whitespace
    handling) could only be mistaken for one of these six shapes if it
    happened to contain a literal ``;``/``&``/``|`` -- narrow, and already
    an accepted limitation. Once a bare newline became a segment boundary
    too, EVERY multi-line heredoc body would fragment at each line break,
    and prose merely describing (say) a ``find ... -exec`` shape could
    classify as one. ``cmd_text`` is run through ``_strip_heredoc_bodies``
    (the same helper ``block_worktree_creation.check()`` already relies on)
    before tokenizing, so no consumer of this classifier
    (``guard_grep_via_bash``, ``guard_multiprobe_banner``,
    ``guard_head_tail_rewrite``, ``guard_plumbing_and_loops``) ever sees a
    heredoc body as a candidate segment.

    `tokens` (keyword-only, optional): tokens the caller already obtained
    from ``tokenize_for_classification(cmd_text, dialect)``. When given,
    ``cmd_text`` is not re-stripped or re-tokenized; passing tokens from
    any other tokenization forfeits the heredoc policy above.
    """
    if dialect is None:
        record_silent(
            _GUARD_NAME,
            "explicit dialect=None (AC3): never falls back to bash",
        )
        return ShapeClassification(tokens=None, matches=())

    if tokens is None:
        tokens = tokenize_for_classification(cmd_text, dialect)
    if tokens is None:
        return ShapeClassification(tokens=None, matches=())

    segments = segments_from_tokens_with_pipe_flag(tokens)

    matches: List[ShapeMatch] = []
    for shape, detector in _DETECTOR_TABLE.get(dialect, ()):
        match = detector(tokens, segments)
        if match is not None:
            matches.append(match)

    return ShapeClassification(tokens=tokens, matches=tuple(matches))
