"""coordinator_core.hooks.posix_invocation_detect — detection predicate: does
a text payload prescribe a POSIX-only shell invocation reaching a
coordinator-CLI forwarder?

Arrival note (W4-C7, docs/plans/2026-09-18-doe-holds-no-scripts.md): ported
verbatim from coordinator-content-repo `coordinator/hooks/scripts/_posix_invocation_detect.py`
-- pure predicate module, no DoE-repo-relative imports or paths, so only the
module rename was needed.

Purpose: `coordinator/snippets/resolve-coordinator-bin.md` rung 0 rules that
a PowerShell host takes Shape W (the `.cmd` sibling via the call operator),
never Shape A/B's `${VAR:-default}` shell-parameter-expansion form -- rungs
1-3 are POSIX-shell fences unrunnable on a PowerShell-only host without
spawning a bash first (see that snippet's own "Why not bareword" and rung-0
sections). This module is the ONE shared predicate for "does this text carry
that retired shape", imported by both the write-time advisory op
(`coordinator_core.hooks.guard_posix_invocation_doctrine_write`, warn-only,
never blocks) and the BIG-RED test assertion (`test_no_command_fences_in_
doctrine.py`, hard-fails) so a hook and a test can never disagree about what
counts as a violation -- see docs/plans/2026-08-18-retire-posix-invocation-
doctrine.md chunk C4's own brief: "a hook and a test that disagree about what
a violation is are worse than either alone."

Deliberately narrow, not a shell parser. This is a targeted predicate for
ONE shape: a POSIX `${VAR:-...}` parameter expansion (with balanced nested
braces, e.g. `${COORDINATOR_SETTINGS_HOME:-${CLAUDE_HOME:-$HOME}/...}`)
whose text reaches a `/bin/<cli>` forwarder suffix within a short trailing
window on the same line. It does not attempt the full H1-H5 fence/tag/
indentation classification machinery `test_no_command_fences_in_doctrine.py`
already owns for the wider "command fence in doctrine" gate -- that
machinery answers "is this a transport payload at all"; this module answers
the narrower, orthogonal question "does this specific text carry the
retired POSIX-expansion-to-forwarder shape", regardless of whether it sits
in a fence, an indented block, or bare prose.

Spec backlink: docs/plans/2026-09-18-doe-holds-no-scripts.md § W4-C7
"""

from __future__ import annotations

import re
from typing import NamedTuple

#: Opens on a POSIX shell parameter-expansion-with-default: `${VAR:-`. Only
#: the outer opening is matched here; `_balanced_brace_end` walks forward
#: from the `{` to find the true close, so a nested `${INNER:-...}` default
#: value does not prematurely terminate the outer expansion (the shape
#: `resolve-coordinator-bin.md` itself documents:
#: `${COORDINATOR_SETTINGS_HOME:-${CLAUDE_HOME:-$HOME}/.agent-coordinator-settings}`).
_EXPANSION_OPEN_RE = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*:-")

#: A forwarder invocation suffix: `/bin/<cli-name>`. Matched in the text
#: immediately following the expansion's closing brace, within
#: `_TRAILING_WINDOW` characters -- this is what tells a POSIX-shell default
#: expansion used for some unrelated purpose apart from a shape that
#: actually resolves the coordinator settings home down to a CLI forwarder.
_BIN_CLI_RE = re.compile(r"/bin/([A-Za-z0-9_.-]+)")

_TRAILING_WINDOW = 200

#: A Shape W invocation: the PowerShell call operator (`&`) applied to a
#: quoted path ending `\bin\<cli>.cmd` -- `resolve-coordinator-bin.md` rung
#: shell-doc-ok: quotes the PowerShell entrypoint shapes the regex matches.
#: 0's own documented form, e.g.
#: `& "$env:COORDINATOR_SETTINGS_HOME\bin\coordinator-doc-new.cmd" ...`.
#: The path prefix before `\bin\` varies (`$env:COORDINATOR_SETTINGS_HOME`,
#: `$HOME\.agent-coordinator-settings`, ...) so only the `\bin\<cli>.cmd`
#: suffix inside the quotes is pinned; `<cli>` is captured so a same-CLI
#: pairing (see `_has_nearby_shape_w_sibling`) can be checked structurally,
#: never by matching prose like "PowerShell hosts use Shape W".
_SHAPE_W_RE = re.compile(r'&\s*"[^"\n]*\\bin\\([A-Za-z0-9_.-]+?)\.cmd"')

_SIBLING_LINE_WINDOW = 8


class PosixInvocationHit(NamedTuple):

    start: int
    end: int
    text: str
    cli: str


def _balanced_brace_end(text: str, open_idx: int) -> int:
    if open_idx < 0 or open_idx >= len(text) or text[open_idx] != "{":
        return -1
    depth = 0
    i = open_idx
    n = len(text)
    while i < n:
        c = text[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _shape_w_lines_by_cli(text: str) -> "dict[str, list[int]]":
    """`{cli: [line_no, ...]}` for every Shape W invocation in `text`,
    keyed by the CLI basename it names -- used to check whether a POSIX
    hit for that same CLI sits within `_SIBLING_LINE_WINDOW` lines of one."""
    by_cli: "dict[str, list[int]]" = {}
    for m in _SHAPE_W_RE.finditer(text):
        by_cli.setdefault(m.group(1), []).append(_line_of(text, m.start()))
    return by_cli


def _has_nearby_shape_w_sibling(
    hit_line: int, cli: str, shape_w_lines: "dict[str, list[int]]"
) -> bool:
    """True if `text` carries a Shape W invocation of the SAME `cli` within
    `_SIBLING_LINE_WINDOW` lines of `hit_line`. Matching on CLI name means a
    Shape W block for one CLI can never launder an unrelated POSIX
    invocation for a different CLI (see `POSIX_SCOPE_TREES`' percolate-gate
    case, which has no Shape W sibling naming it and stays flagged
    regardless of window)."""
    return any(
        abs(line - hit_line) <= _SIBLING_LINE_WINDOW
        for line in shape_w_lines.get(cli, ())
    )


def find_posix_forwarder_invocations(text: str) -> "list[PosixInvocationHit]":
    """Every POSIX-only `${VAR:-...}` shell expansion in `text` whose text
    reaches a `/bin/<cli>` forwarder suffix within `_TRAILING_WINDOW` chars
    of the expansion's close -- Shape A/B (POSIX-host rungs 1-2), the shape
    `resolve-coordinator-bin.md` rung 0 now ranks below Shape W on any
    PowerShell host. Returns `[]` for text carrying no such pairing (an
    ordinary `${VAR:-default}` used for something other than resolving a
    settings-home CLI forwarder is not flagged -- only the specific
    expansion-then-forwarder pairing is).

    A nested inner expansion (e.g. `${CLAUDE_HOME:-$HOME}` inside the outer
    `${COORDINATOR_SETTINGS_HOME:-...}` default value) also independently
    satisfies the regex and would otherwise pair with the SAME downstream
    `/bin/<cli>` suffix, double-reporting one invocation as two hits. A hit
    whose opening `$` falls strictly inside an already-accepted hit's span
    is dropped -- only the outermost expansion for a given forwarder
    pairing is reported.

    SIBLING-AWARE: rungs 1-3 remain legitimate, REQUIRED POSIX-host forms
    (macOS/Linux are first-class, P0) -- the doctrine this predicate
    enforces is "no POSIX-ONLY invocation", not "no POSIX invocation at
    all". A POSIX hit is dropped (not reported) when `text` also carries a
    Shape W invocation of the SAME `cli` within `_SIBLING_LINE_WINDOW`
    lines -- the documented rung-ladder pattern of showing both forms side
    by side (see `coordinator/commands/install.md`, which pairs all 21 of
    its POSIX invocations with an adjacent Shape W block and must report
    zero hits). A prose cross-reference ("PowerShell hosts use Shape W per
    the note above") does NOT satisfy this -- only a structural, same-CLI
    Shape W invocation within the window does; see
    `_has_nearby_shape_w_sibling`."""
    shape_w_lines = _shape_w_lines_by_cli(text)
    raw: "list[PosixInvocationHit]" = []
    for m in _EXPANSION_OPEN_RE.finditer(text):
        open_idx = m.start() + 1
        close_idx = _balanced_brace_end(text, open_idx)
        if close_idx == -1:
            continue
        window_start = close_idx + 1
        window_end = min(len(text), window_start + _TRAILING_WINDOW)
        bin_match = _BIN_CLI_RE.search(text, window_start, window_end)
        if bin_match is None:
            continue
        cli = bin_match.group(1)
        if _has_nearby_shape_w_sibling(_line_of(text, m.start()), cli, shape_w_lines):
            continue
        end = bin_match.end()
        raw.append(
            PosixInvocationHit(
                start=m.start(),
                end=end,
                text=text[m.start() : end],
                cli=bin_match.group(1),
            )
        )
    hits: "list[PosixInvocationHit]" = []
    for hit in raw:
        if any(prior.start < hit.start < prior.end for prior in hits):
            continue
        hits.append(hit)
    return hits


def has_posix_forwarder_invocation(text: str) -> bool:
    return bool(find_posix_forwarder_invocations(text))
