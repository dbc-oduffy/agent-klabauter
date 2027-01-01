"""
coordinator_core.ops.dispatch_emit.pathspec — waves -> commit pathspecs and a
terminal test scope.

Purpose: the single pathspec-derivation entry point for the dispatch-emit
pipeline (docs/plans/2026-08-12-emitter-turns-a-spine-into-one-workflow.md
§ C3). Consumes the ``WaveRow`` lists ``wave_map.build_waves`` produces and
derives two DIFFERENT things from them — a per-wave commit pathspec (AC3,
AC4) and a whole-spine terminal test scope (AC9, AC10, AC16). Both share one
derivation rule (declared ``writes:``, falling back to ``surface:`` only
when it is a concrete path) and one refusal shape (name the rows, never
emit an empty result), but they are NOT the same union — see § Pathspec vs
test scope below.

## Negative spec (AC3, AC9) — read this before "fixing" an empty result

There is NO code path in this module that enumerates the tree, globs a
directory, or shells out to git status. Concretely, this module never calls
``os.walk``, ``glob.glob``, ``Path.glob``/``Path.rglob``/``Path.iterdir``,
or any ``subprocess`` function. The two places this module DOES touch disk
(``is_concrete_surface``'s no-suffix branch, ``_map_written_path_to_test_
target``'s test-file check) each probe only fully-derived candidate paths
with ``Path.is_file()`` — targeted existence checks on paths derived from
what the caller already named, never a directory listing. The mapper walks
a ladder of such candidates rather than one, which changes the number of
probes and nothing else: each remains a named path derived from the
caller's own input. That distinction matters: an existence check on a known path
cannot discover anything the spine didn't already declare, so it can never
smuggle tree-survey back in.

The tempting fix for an empty pathspec or an empty test scope is exactly
the forbidden one — "just glob for what changed" or "ask git status" — and
the next reader will reach for it unless this file says not to. Refuse
instead (see ``NoWritesDeclaredError``/``NoTestTargetError`` below); a
fail-loud refusal is the correct behaviour for an under-declared spine, not
a bug to route around by widening the derivation.

## Pathspec vs test scope — different codomains (staff review correction)

A commit pathspec's members are ANY path a commit may carry — a doc, a
shebang script, a config file, anything ``writes:``/``surface:`` names.
``commit_pathspec`` returns exactly those paths, deduplicated, in row
order.

A terminal test scope's members must be RUNNABLE TEST TARGETS. Copying the
pathspec union in would put ``coordinator_core/subagent_sandbox/
CONTRACT.md`` and ``coordinator/bin/coordinator-doc-new.py`` — a markdown file
and a shebang script — into a pytest invocation, which is not a thing that
runs. ``terminal_test_scope`` therefore maps each written path through
``_map_written_path_to_test_target`` (an uncovered path maps to nothing)
rather than returning the written-path union itself.

The convention this module encodes, because no repo-wide "locate a
module's tests" helper exists, is a ``tests/test_<stem>.py`` file named for
the written path (see ``spine_read.py`` -> ``tests/test_spine_read.py``,
``wave_map.py`` -> ``tests/test_wave_map.py``, this very module ->
``tests/test_pathspec.py``). A path with no such file present maps to
nothing.

Three properties of that derivation are load-bearing, and each exists
because its absence broke a real spine:

  - It is by STEM, not by suffix. A data fixture whose driver test is named
    for it (``engine-root-conformance.json`` ->
    ``tests/test_engine_root_conformance.py``) resolves the same way a
    module does, so a config-only row alone in its wave is emittable rather
    than refused on a surface that is in fact covered.
  - The ``tests/`` directory is sought at every ancestor of the written
    path, not only the immediate one, so a repo keeping one flat test
    directory resolves under the same rule as a repo co-locating tests per
    package. Without it a flat-layout repo resolved NOTHING here and had to
    substitute this module's private bindings from outside.
  - A written path that IS a test file is its own target, and a candidate
    the spine declares in ``writes:`` counts as resolved before it exists.
    Together these are what let a row deliver a test, or a module together
    with the test covering it, without emission refusing on a surface the
    spine itself promises.

What the derivation must never become is resolution by directory
proximity, or by scanning test bodies for a citation of the written path —
that looser cut resolves a wiki doc to an unrelated test that merely names
it in an assertion message. Note that the ancestor walk above is NOT that:
it widens where a stem-named test may live, never what counts as a match.
An uncovered doc still maps to nothing, and a row writing only such paths
still refuses.

## Repo-supplied test-locator suffixes (AC4/AC5a/AC5b/AC5c/AC6)

The stem-derived ``tests/test_<stem>.py`` convention above is pytest-only
by construction — it can never resolve a written path whose covering test
is named by a different repo's own convention (a TS repo's ``*.test.ts``
sibling convention, e.g. ``foo.ts`` covered by ``foo.test.ts`` beside it).
``coordinator_core.ops.doc_registry.resolve_test_locator_config`` reads one
optional, additive ``coordinator.local.md`` key, ``test_locator_suffixes``
(a flow-style list of patterns, e.g. ``[*.test.ts]``), mirroring
``resolve_doc_registry_config``'s own resolution pattern. Absent the key,
resolution is byte-identical to today: ``test_locator_suffixes`` defaults
to ``()`` and no candidate beyond the ``.py`` ladder above is ever derived.

Each configured pattern extends both ``_candidate_test_targets`` (one more
sibling candidate, stem-derived the same way as the ``.py`` rung: strip the
pattern's leading ``*`` and join it to the written path's stem in the same
directory — never a directory listing) and ``_is_testable_surface`` (a
written path whose suffix matches a pattern's own source suffix is now a
surface a test COULD cover, not only a ``.py`` path). Both stay governed by
this module's negative spec: probing the derived candidate for existence,
never globbing or scanning a directory for anything matching the pattern.

**Derivation is not runnability (AC5b).** This module derives a candidate
path only; runnability is a separate question this module has no way to
answer directly, so the answer is read from
``coordinator:test-runner``'s own agent definition instead (read-only
citation, not an edit — that file is a coordinator-content-repo-owned surface this
plan's Anti-scope forbids touching): coordinator-content-repo
``coordinator/agents/test-runner.md`` § "Runner Resolution" (its
ecosystem table plus the instruction to "Read the manifest... before
inventing a command") names scoped invocation shapes for JS/TS
(``pnpm``/``npm``/``yarn``/``vitest``/``jest``), Go, and Rust, alongside
Python's ``pytest``. For a ``test_locator_suffixes`` pattern whose source
suffix matches one of those named ecosystems (e.g. a ``*.test.ts``
convention under the JS/TS row), the derived candidate **is VERIFIED
runnable**: ``coordinator:test-runner`` resolves it via the repo's own
manifest into a real scoped command, not an inert path. That table is a
closed list of named ecosystems, not a general suffix-to-runner mapping,
so a ``test_locator_suffixes`` pattern outside those rows (a suffix
naming no ecosystem the table lists) stays a **documented
consumer-runnability gap** — this module cannot confirm
``coordinator:test-runner`` resolves it to a runnable command, and a repo
configuring such a pattern should treat that candidate as inert config
until the table gains a row for it. This module's own docstring
previously named the repo-supplied test locator as "the real long-term
fix... out of scope here" (see ``emit.py``'s § "The terminal phase
degrades, it never vetoes" for that note's own text); that framing is now
stale for the derivation half described here, and, for a named-ecosystem
suffix, for the runnability half too — see the decision record ratifying
AC8/AC9 for the record of this same split.

## The sharp edge AC16 exists for

A doc-only spine (every row's ``writes:`` names only docs) DOES declare
``writes:`` — it passes AC10's literal wording, which only checks whether
any row declared the field. But every declared path maps to no test target,
so the derived scope is empty.

AC16's original cut refused every such spine, on the reasoning that an
empty scope is a green test run over nothing — worse than refusing, because
it reports success rather than absence. That reasoning was sound about the
CONSUMER and wrong about the discriminator. An empty scope is only a false
green if the terminal phase runs anyway; ``emit.compose_script`` now omits
the phase and narrates the omission onto the emitted script, so absence is
reported as absence and there is nothing left to be green.

What remains, and is the check's real subject, is telling apart two states
a ``None`` from ``_map_written_path_to_test_target`` collapses into one:

  - **An authoring omission** — a row writes ``.py`` and no test is named
    for it. The plan author CAN fix this, refusing is right, and a wave
    that proves nothing about code it wrote is exactly what AC16 exists to
    stop. ``NoTestTargetError``, naming the testable surfaces that missed.
  - **A fact about the surface** — every unmapped path is prose. No edit
    the author could make would satisfy the check; refusing makes the
    write-up chunk that is frequently the plan's actual deliverable
    structurally unexecutable through ``/execute-plan``, whose own body
    forbids a hand-dispatch fallback. Legitimately empty: return ``[]``.

``_is_testable_surface`` is that discriminator. A wave mixing the two still
refuses — one uncovered ``.py`` among the docs is an omission, and prose
wave-mates do not excuse it.

Cross-repo provenance: two repos hit the original cut independently
(``coordinator-content-repo-em`` 2026-08-18, ``project-rag-ue-addon-em`` 2026-08-20, the
latter with its plan's stated product deliverable unwritten). The
intermediate narrowing at ``2eab5b522`` — a written path that IS a test
maps to itself — cleared only spines that happen to author their own test,
which is why a second repo hit the same edge two days later.

## ``writes: []`` vs an absent ``writes:`` key — the asymmetry is real, and deliberate (finding A4)

These are NOT interchangeable authoring choices, and the difference is
sharper than it looks. Read ``spine_read``'s ``UNDECLARED`` sentinel
docstring first: omitting ``writes:`` entirely (or leaving it empty/``null``)
gets a row the ``UNDECLARED`` sentinel; writing ``writes: []`` explicitly
gets it a real, empty list — a structurally different value, by design.

For an ``epistemic-premise``-gated row (one whose predecessor decides
whether the row should even exist, so there is no surface to author against
yet), OMISSION is the safe choice and ``[]`` is the hazardous one — the
opposite of what the two spellings look like they'd mean to an author
reaching for "I don't have a value yet." Omitting the key:

  - forces ``wave_map._writes_overlap`` to treat the row as unable to share
    a wave with ANYTHING (UNDECLARED can't be proven disjoint from
    anything, including another UNDECLARED row) — so ``build_waves`` always
    lands it alone in its own wave;
  - which means ``commit_pathspec`` sees it solo, and the AC4
    ``declares_writes`` check refuses immediately and loudly, before any
    other row's work is anywhere near this row's fate.

Declaring ``writes: []`` does neither of those things: an empty list is
NOT the UNDECLARED sentinel, so ``_writes_overlap`` sees no claimed overlap
with anything and the row can freely land in a wave alongside rows that DO
declare real writes. That is exactly the shape finding A4 closed — see
``commit_pathspec``'s docstring for the per-row zero-contribution check
that catches it, and staff review finding P0-1 for why that check WARNS
rather than raises when the row shares a wave with a real-contributing
sibling. The two spellings end in DIFFERENT outcome classes, not the same
one, and by different mechanisms and at different moments: an
omitted-``writes:`` row lands solo in its own wave and hits the AC4
whole-wave ``NoWritesDeclaredError`` refusal immediately, before any
dispatch happens for that row (nothing in the wave declares writes at
all); a ``writes: []`` row sharing a wave with a real-contributing row
instead gets a named log warning at ``commit_pathspec`` time — which, per
this module's own negative spec above, runs to derive the commit phase
FOLLOWING a wave that has, by then, already been dispatched and executed —
and is silently excluded from that wave's pathspec, loud-not-silent but
not illegal. A `[]`-declared epistemic-premise row therefore still wastes
a real dispatch before the warning fires; it merely no longer LOSES that
dispatch's output without a trace. The one shape that still raises for
``writes: []`` is when NOTHING in the wave contributes — every row
declared ``[]`` — because an empty pathspec is never a legal return
regardless of which spelling produced it (``commit_pathspec``'s docstring,
refusal 2).

This is left as a documented asymmetry rather than reconciled into one
mechanism: reconciling would mean either (a) treating ``writes: []`` as
UNDECLARED, which destroys the one thing AC2 exists to preserve — a spine
author's ability to assert "this row genuinely writes nothing" as a fact
distinct from "unknown" — or (b) relaxing UNDECLARED to tolerate wave-
sharing, which reopens the exact "cannot prove disjoint" hazard point 1 of
this module's own docstring (spine_read's AC2 discussion) already rejected.
Neither is a fix; both trade one hazard for a worse one. The correct
authoring guidance, not a mechanical guarantee, is: for a row whose surface
is genuinely unknown (epistemic-premise, unresolved predecessor), OMIT
``writes:`` — never spell it ``[]``. ``writes: []`` is for a row whose
author is CERTAIN, right now, that it writes nothing at all: a real,
non-code declaration (operational/EM-owned rows, ``change_kind:
verification`` rows) that this module must accept, not an illegal spelling
(staff review finding P0-1; see ``commit_pathspec``'s docstring for the
per-row zero-contribution check that WARNS on it rather than refusing when
a real-contributing sibling is present).

## Run-time-named writes (``writes_under:``)

A row whose output filename is chosen when it runs (a dated audit, a
live-run row's output, a write into a growing corpus) declares a directory
PREFIX in ``writes_under:`` instead of a file in ``writes:``. ``writes:``
still refuses a directory (``DirectoryShapedWriteError``), so the two
spellings stay distinct.

This module never resolves a prefix to files. That would be the tree
survey the negative spec above forbids. ``commit_pathspec`` returns the
static part, legally empty when the wave carries a prefix, and
``commit_prefixes`` returns each prefix row's prefixes. The emitted commit
prompt adds the concrete files each prefix row's own report names, bounded
to that row's prefix. A prefix contributes no terminal test target: its
files have no name to map at emit time.

Source: state/improvement-queue/2026-09-11-dispatch-emit-takes-a-writes-under-prefi-309100e2b36b.yaml
(proposed by coordinator-content-repo-em).

## The executed premise this module's output inherits (AC14)

The orphan-claim gate that ``git-commit-agent`` enforces at runtime binds
the DISPATCHED committer, not the EM. Verified 2026-08-12: a dispatched
agent refused a heredoc-written path (``BLOCKED ... (orphan — dir...``),
while the EM's own ``scoped-git-commit`` accepted the IDENTICAL path at
``01e183d584c5``. A correctly-derived pathspec from this module is not
automatically claimable at runtime — this module derives provenance only
(AC3/AC4); it has no way to prove or enforce claimability, because that
gate evaluates state (working-tree diff, orphan status) this module never
touches. A future reader must not assume EM latitude carries over to an
emitted commit phase: it does not, and an emitted phase that assumes
otherwise will refuse at runtime with nobody present to widen it.
"""

from __future__ import annotations

import logging
import os
import posixpath
from collections import OrderedDict
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any, cast

from coordinator_core.ops.dispatch_emit.inventory_mint import (
    as_git_pathspec,
    strip_literal_pathspec,
)
from coordinator_core.ops.dispatch_emit.spine_read import UNDECLARED
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow
from coordinator_core.ops.doc_registry import resolve_test_locator_config

_logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[3]


class NoWritesDeclaredError(ValueError):
    """Raised in two shapes, both from ``commit_pathspec`` and
    ``terminal_test_scope``'s equivalent whole-spine check — see each
    function's own docstring for the exact boundary:

      1. No row in scope declares ``writes:`` at all — every row is
         UNDECLARED with a non-concrete surface (AC4, AC10). With zero
         declarations there is no way to single out a subset as "the"
         offenders, so this names every row in scope.
      2. Every row DOES declare, but the union of their contributions is
         still empty — every row declared ``writes: []``. Names the
         zero-contributing rows (in this shape, every row in scope). This
         shape exists because a per-row ``writes: []`` is NOT, by itself,
         an error (see case below) — but a wave/spine whose declared
         writes contribute nothing must still refuse rather than emit an
         empty pathspec/scope, per the module docstring's negative spec
         ("name the rows, never emit an empty result").

    A row that declares ``writes: []`` while SHARING scope with a
    real-contributing row is a different case and does NOT raise this
    error — that per-row zero contribution is a named ``_logger.warning``,
    not a refusal (staff review finding P0-1; see ``commit_pathspec``'s
    docstring). Making ``writes: []`` categorically fatal, for every row
    regardless of its wave-mates, made it an unrepresentable state for a
    row whose author is certain, right now, that it writes nothing at all
    (operational/EM-owned rows, ``change_kind: verification`` rows) — see
    module docstring's § ``writes: []`` vs an absent ``writes:`` key.
    """


#: Paths a `NoTestTargetError` names; the staged manifest carries them, so its size is bounded, not per-row.
NO_TARGET_NAMED_CAP = 20


def _named(paths: list[str]) -> str:
    """`repr` of the first `NO_TARGET_NAMED_CAP` paths, then the count of the rest."""
    head = repr(paths[:NO_TARGET_NAMED_CAP])
    rest = len(paths) - NO_TARGET_NAMED_CAP
    return head if rest <= 0 else f"{head} and {rest} more"


class NoTestTargetError(ValueError):

    def __init__(
        self,
        message: str,
        *,
        unmapped_paths: tuple[str, ...] = (),
        testable_omissions: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.unmapped_paths = unmapped_paths
        self.testable_omissions = testable_omissions


class DirectoryShapedWriteError(ValueError):
    pass


def is_concrete_surface(surface: str, *, repo_root: Path | None = None) -> bool:
    """True if ``surface`` is a concrete path the pathspec fallback may use.

    The fallback rule (AC3) says "use ``surface:`` only when it is a
    concrete path, never when it names a subsystem or a directory-shaped
    concept." Three cases decide False explicitly:

      - A trailing ``/`` (``coordinator_core/ops/`` — directory-shaped by
        construction, never a single committable file).
      - A path with no suffix that matches no file on disk (a targeted,
        single-path existence check — see module docstring's negative
        spec; NOT a directory listing).
      - A bare package/subsystem name (e.g. ``dispatch_emit``) — this is
        the same case as the one above: no suffix, and no file at that
        exact path exists.

    A path WITH a suffix (``pathspec.py``, ``CONTRACT.md``) is concrete
    unconditionally — no disk check needed, since a suffixed path names a
    specific file by construction, not a subsystem.

    Hidden-dotfile edge case: ``PurePosixPath.suffix`` treats a leading dot
    as the filename, not an extension marker, so a hidden file with no
    further extension (``.gitignore``, ``.env``) has an EMPTY ``.suffix``
    and falls through to the disk-existence check like a bare
    package/subsystem name — it is only judged concrete if it actually
    exists on disk at that exact path, not unconditionally. A hidden file
    that DOES carry a further extension (``.github/workflows/x.yml``,
    ``.env.local``) has a non-empty ``.suffix`` (``.yml``, ``.local``) and
    is concrete unconditionally, same as any other suffixed path — the
    leading-dot directory/filename segment plays no special role there.
    """
    if not surface or surface.endswith("/"):
        return False
    candidate = PurePosixPath(surface)
    if candidate.suffix:
        return True
    root = repo_root or _REPO_ROOT
    return (root / surface).is_file()


def _declared_paths(row: WaveRow) -> list[str]:
    """Resolve one row's contribution to a pathspec: declared ``writes:``,
    falling back to ``surface:`` only when concrete (AC3). A row with
    neither (UNDECLARED writes and a non-concrete surface) contributes
    nothing — it does not, by itself, trigger the wave/spine-level refusal;
    see ``NoWritesDeclaredError``'s docstring for that boundary.

    Every declared ``writes:`` entry is checked for directory shape (a
    trailing ``/`` or, since a Windows-authored spine is first-class here,
    ``\\``) before being returned — the same trailing-separator-SHAPE check
    ``is_concrete_surface`` already applies to the ``surface:`` fallback
    below, closing the hole where that check ran on the fallback path but
    not the primary one (see ``DirectoryShapedWriteError``). Deliberately
    NOT an on-disk ``is_dir()`` test (Review: staff-eng, Finding 13): a bare
    ``state/memo-outbox/sent`` (no trailing separator) naming a real
    directory is not caught here — spine derivation must not depend on
    worktree state, so parity with ``is_concrete_surface`` is trailing-
    separator-shape only, not full on-disk discrimination.
    """
    if row.writes is not UNDECLARED:
        # `WaveRow.writes` is typed `object` so one field can carry either a
        # real list or the UNDECLARED sentinel. Identity against the sentinel
        # is the documented gate (never truthiness — `writes: []` is a
        # POSITIVE declaration), but it does not narrow for a type checker,
        # and the sentinel is that field's only non-list inhabitant.
        declared = cast("list[str]", row.writes)
        for path in declared:
            if path.endswith("/") or path.endswith("\\"):
                raise DirectoryShapedWriteError(
                    f"{row.id}'s `writes:` entry {path!r} is directory-shaped. "
                    "Name the file, or declare it under `writes_under:` if "
                    "the row chooses the name at run time."
                )
        return list(declared)
    if is_concrete_surface(row.surface):
        return [row.surface]
    return []


def is_zero_contribution(row: WaveRow) -> bool:
    return (
        row.writes is not UNDECLARED
        and not _declared_paths(row)
        and not row.writes_under
    )


def _dedupe(paths: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for path in paths:
        if path not in seen:
            seen.add(path)
            ordered.append(path)
    return ordered


_WARNED_ROWS_CAP = 512
_warned_rows: OrderedDict[int, WaveRow] = OrderedDict()


def _first_warning(row: WaveRow) -> bool:
    """True the first time this ``WaveRow`` OBJECT is warned about.

    One emit calls ``commit_pathspec`` several times over the same row
    objects; the next emit re-reads the spine and builds fresh ones, so
    object identity is the emit boundary. The map holds the row itself so its
    ``id()`` cannot be recycled, and is capped so a warm engine never grows it.
    """
    key = id(row)
    if key in _warned_rows:
        return False
    _warned_rows[key] = row
    if len(_warned_rows) > _WARNED_ROWS_CAP:
        _warned_rows.popitem(last=False)
    return True


def _named_rows(rows) -> str:
    return ", ".join(repr(row.id) for row in rows)


def commit_pathspec(wave: list[WaveRow]) -> list[str]:
    """Derive the commit pathspec for the commit phase following ``wave``
    (AC3). Two distinct refusals, both ``NoWritesDeclaredError``, both
    naming rows, because both guard the same invariant — this function
    never returns an empty pathspec (module docstring's negative spec:
    "name the rows, never emit an empty result"):

      1. NO row in ``wave`` declares ``writes:`` at all (AC4) — every row
         is UNDECLARED with a non-concrete surface. Fires before any
         per-row contribution is computed, naming every row in the wave,
         since with zero declarations there is no way to single out a
         subset as "the" offenders.
      2. Every row DOES declare (none UNDECLARED), but the union of their
         contributions is still empty — every row declared ``writes: []``.
         Fires AFTER the union, naming the rows that contributed nothing
         (which, in this all-empty shape, is every row in the wave).

    Between those two refusals sits the WARN-not-raise case (staff review
    finding P0-1): if SOME but not all rows in ``wave`` declare ``writes:
    []`` while others contribute real paths, the zero-contributing rows are
    excluded from the returned pathspec and named in a ``_logger.warning``,
    but the wave is not refused — the real-contributing rows' paths are
    still returned. That row's dispatched executor still ran and may have
    written real files this pathspec never carries, and no later wave's
    (file-pathspec, not directory-pathspec) commit phase sweeps them up
    either — the warning exists to surface that loudly, not silently. An
    earlier version of this check RAISED per row instead of warning here;
    that made ``writes: []`` an unrepresentable state — a single such row
    anywhere in a spine failed ``dispatch.emit`` for the WHOLE plan, even
    when sharing a wave with real-contributing rows, including for rows
    whose author declared it deliberately (operational/EM-owned rows,
    ``change_kind: verification`` rows — real, open, non-deferred rows on
    disk do this). See module docstring § ``writes: []`` vs an absent
    ``writes:`` key and ``NoWritesDeclaredError``'s docstring.

    Refusal 2 is what keeps the ALL-empty case from falling through that
    same warn-and-continue path into an empty return: an all-``writes: []``
    wave has nothing UNDECLARED, so refusal 1's ``declares_writes`` check
    does not fire, and every row is zero-contributing, so the union is
    empty — the warning still logs (both fire together in this shape), but
    the empty result additionally raises, because an empty pathspec handed
    to a commit phase is never a legal return regardless of which spelling
    produced it.

    An UNDECLARED row that also contributes zero paths (unknown surface, no
    concrete-surface fallback) is a different case, not covered by either
    of these — ``wave_map._writes_overlap`` forces every UNDECLARED row
    into its own solitary wave, so it can only ever reach here alongside
    other rows via a hand-built wave bypassing ``build_waves`` (as this
    module's own test suite does for coverage) — refusal 1 above already
    covers the real, ``build_waves``-reachable UNDECLARED case.

    One shape returns an EMPTY pathspec legally: a wave carrying a
    ``writes_under:`` prefix (see ``commit_prefixes``). Its files exist by
    the time the commit phase runs, but their names are chosen at run time,
    so the commit prompt adds them from each prefix row's own report. The
    empty static part is then the correct answer, not a missing one. A
    prefix row is also never zero-contribution for the warning below.
    """
    declares_writes = [row for row in wave if row.writes is not UNDECLARED]
    if not declares_writes:
        raise NoWritesDeclaredError(
            "wave has no row declaring writes: refusing to emit a commit "
            f"phase pathspec (rows: {_named_rows(wave)})"
        )

    zero_contribution = [
        row for row in wave if is_zero_contribution(row) and _first_warning(row)
    ]
    if zero_contribution:
        _logger.warning(
            "writes: [] declared, excluded from this wave's commit "
            "pathspec (rows: %s)",
            _named_rows(zero_contribution),
        )

    paths: list[str] = []
    for row in wave:
        paths.extend(_declared_paths(row))
    paths = _dedupe(paths)
    if not paths and not any(row.writes_under for row in wave):
        raise NoWritesDeclaredError(
            "wave's declared writes contribute no paths: refusing to emit "
            f"an empty commit phase pathspec (rows: {_named_rows(wave)})"
        )
    # An App Router/route-group path carries `[`/`(` that git's own
    # pathspec parser reads as glob magic by default -- literalize it so
    # the commit stage agrees with this module's own literal-path
    # classification (klabauter#71 F24a; see `as_git_pathspec`).
    return [as_git_pathspec(path) for path in paths]


def commit_pathspec_or_none(wave: list[WaveRow]) -> list[str] | None:
    """``commit_pathspec(wave)``, degraded to ``None`` instead of raising
    ``NoWritesDeclaredError`` for either of that function's two refusal
    shapes (klabauter#44/#35).

    ``emit.compose_script`` already has ONE caller-side dodge for this —
    ``_all_writes_declared_empty`` gates the all-``writes: []`` shape
    (refusal 2) BEFORE ``commit_pathspec`` is ever called, so that wave
    gets no commit phase instead of a raise. That dodge cannot reach
    refusal 1: a wave holding a single UNDECLARED, non-concrete-surface row
    — the shape a depended-on epistemic-premise row with no writes of its
    own takes when it lands solo in its own wave (``wave_map._writes_
    overlap`` forces exactly that) — still calls ``commit_pathspec``
    directly and still raises, sinking the whole plan's emission on a row
    that legitimately has nothing to commit. This function is the single
    primitive a caller reaches for instead of hand-rolling a second
    pre-check ahead of ``commit_pathspec``, covering both refusal shapes
    the same way: catch ``NoWritesDeclaredError``, return ``None``.

    ``DirectoryShapedWriteError`` is NOT caught here — a directory-shaped
    ``writes:`` entry is an authoring defect ``commit_pathspec`` exists to
    surface loudly (see that error's own docstring), never a legitimate
    "nothing to commit" shape this function's callers should silently
    swallow.

    A non-``None`` return is never empty (``commit_pathspec`` itself never
    returns ``[]``) — callers may treat ``None`` as "no commit phase for
    this wave" and any other return as a legal pathspec, without a second
    truthiness check.
    """
    try:
        return commit_pathspec(wave)
    except NoWritesDeclaredError:
        return None


def candidate_test_additions(
    pathspec: list[str],
    repo_root: Path | None = None,
    probe_memo: dict[tuple[str, str], Any] | None = None,
) -> list[str]:
    """The co-located test-file path each ``.py`` entry in ``pathspec`` would
    be paired with, by this repo's own ``tests/test_<stem>.py`` convention —
    the same one ``_candidate_test_targets`` encodes for ``terminal_test_
    scope``, narrowed to its nearest rung (``candidate.parent / "tests" /
    test_name``) only.

    ``commit_pathspec`` derives strictly from a wave's declared ``writes:``
    (module docstring's one derivation rule) and that return is pinned —
    callers besides ``emit.py``'s commit-prompt composition read it as an
    exact, unwidened set. This function is a SEPARATE, additive derivation a
    caller may fold into the pathspec IT hands to a dispatched committer,
    never something ``commit_pathspec`` computes for itself.

    Exists because an AC-satisfying executor's actual touched-files set is
    reliably a strict superset of a wave's ``writes:``-derived pathspec — the
    spine declares production surfaces, but an executor is required to write
    the test covering them. Handed only the narrower pathspec, the commit
    agent reads the executor's own reported test file as an unaccounted-for
    path and refuses (state/bug-backlog/2026-08-26-emitted-wave-commit-legs-
    are-handed-a-wr-c0f443ac1fdb.yaml). A path this function names but the
    executor never wrote is harmless: the commit brief's own "UNCHANGED
    DECLARED PATHS" rule drops an unchanged declared path rather than
    refusing over it, and the preflight phase already treats a nonexistent
    declared path as expected, not a refusal — widening costs nothing on the
    miss and closes the refusal on the hit.

    Narrowed to the nearest rung ON PURPOSE, not the full ancestor walk
    ``_candidate_test_targets`` offers ``terminal_test_scope``: every
    incident this exists for paired a module with a test in its own
    co-located ``tests/`` directory, and the full ladder would multiply the
    per-``.py``-path candidate count into the rendered commit prompt that
    ``test_commit_brief_stays_bounded.py`` holds to a byte ceiling. A path
    that is already a test file (``_is_test_file``) is excluded — it is its
    own target, not a source a test is derived FOR — and this module's
    negative spec still holds: every candidate is stem-derived from a path
    the caller already declared, never a directory listing or a git query.

    ``probe_memo`` is a caller-owned, call-scoped stat memo (see ``_memo_is_file``): a
    caller resolving one row at a time passes one dict for the whole batch so a shared
    ``tests/`` directory is probed once, not once per row.
    """
    split = [_split_posix(strip_literal_pathspec(p)) for p in pathspec]
    declared_names = {name for _parent, name, _stem, _suffix in split}
    candidates: list[str] = []
    for parent_s, name, stem, suffix in split:
        if suffix != ".py" or name.startswith("test_") or stem.endswith("_test"):
            continue
        if "tests" in parent_s.split("/"):
            # A non-test helper already living under tests/ is its own file;
            # pairing it would join tests/ onto itself (tests/tests/test_x.py).
            continue
        test_name = _normalized_test_name(stem)
        if test_name is None or test_name in declared_names:
            continue
        target = _resolve_test_dir_target_of(parent_s, stem, repo_root, probe_memo)
        if repo_root is not None and not _memo_is_dir(
            str(repo_root), posixpath.dirname(target) or ".", probe_memo if probe_memo is not None else {}
        ):
            continue
        candidates.append(as_git_pathspec(target))
    return _dedupe(candidates)


def collapse_test_scope(scope: list[str], repo_root: Path | None) -> list[str]:
    """One path per test file name: an entry present on disk beats an absent
    twin, else the first named wins. Order preserved."""
    chosen: dict[str, str] = {}
    for path in scope:
        name = PurePosixPath(path).name
        held = chosen.get(name)
        if held is None:
            chosen[name] = path
        elif repo_root is not None and not (Path(repo_root) / held).is_file() and (
            Path(repo_root) / path
        ).is_file():
            chosen[name] = path
    keep = set(chosen.values())
    return [p for p in _dedupe(scope) if p in keep]


@lru_cache(maxsize=8)
def _pytest_testpaths(root: str) -> tuple[str, ...]:
    try:
        import tomllib

        data = tomllib.loads((Path(root) / "pyproject.toml").read_text("utf-8"))
    except (OSError, ValueError, ImportError):
        return ()
    paths = (
        data.get("tool", {}).get("pytest", {}).get("ini_options", {}).get("testpaths")
    )
    if not isinstance(paths, list):
        return ()
    return tuple(p.strip("/") for p in paths if isinstance(p, str))


def _resolve_test_dir_target(
    candidate: PurePosixPath,
    repo_root: Path | None,
    probe_memo: dict[tuple[str, str], Any] | None = None,
) -> str:
    """The ONE test path (posix string) for source ``candidate``, by the layout on disk.

    Order: an existing stem-named test at any ancestor ``tests/``; the
    nearest ancestor ``tests/`` directory that exists (an existing sibling
    ``tests/`` first); a pytest ``testpaths`` entry containing the source;
    else the nearest-rung convention. Without ``repo_root`` only the last
    applies. Stats only; never lists a directory.
    """
    return _resolve_test_dir_target_of(candidate.parent.as_posix(), candidate.stem, repo_root, probe_memo)


def _split_posix(path: str) -> tuple[str, str, str, str]:
    """`(parent, name, stem, suffix)` of a posix path string, as `PurePosixPath` reports them
    (`parent` is `.` for a bare name); the pathlib object is built only for a path it would normalize."""
    if "//" in path or "/./" in path or path.startswith(("./", "/")) or path.endswith(("/", "/.")) or path in ("", "."):
        p = PurePosixPath(path)
        return p.parent.as_posix(), p.name, p.stem, p.suffix
    parent, _, name = path.rpartition("/")
    dot = name.rfind(".")
    suffix = name[dot:] if 0 < dot < len(name) - 1 else ""
    return parent or ".", name, name[:dot] if suffix else name, suffix


def _resolve_test_dir_target_of(
    parent_s: str,
    stem: str,
    repo_root: Path | None,
    probe_memo: dict[tuple[str, str], Any] | None = None,
) -> str:
    """`_resolve_test_dir_target` over a source's parent directory and stem, both posix strings."""
    test_name = _normalized_test_name(stem)
    assert test_name is not None, "dunder stems are filtered by the caller"
    nearest = _tests_under(parent_s, test_name)
    if repo_root is None:
        return nearest
    root_s = str(repo_root)
    memo = probe_memo if probe_memo is not None else {}
    layout = memo.get(("layout", parent_s))
    if layout is None:
        layout = memo[("layout", parent_s)] = _layout_of(root_s, parent_s, memo)
    existing, testpath_base = layout
    for parent in existing:
        target = _tests_under(parent, test_name)
        if _memo_is_file(root_s, target, memo):
            return target
    if existing:
        return _tests_under(existing[0], test_name)
    if testpath_base is not None:
        return test_name if testpath_base == "." else f"{testpath_base}/{test_name}"
    return nearest


def _layout_of(root_s: str, parent_s: str, memo: dict[tuple[str, str], Any]) -> tuple[tuple[str, ...], str | None]:
    """For one source directory, `(ancestors holding a tests/ directory, nearest first; the first
    ``testpaths`` entry under an ancestor)`: everything about the layout that does not depend on the
    source's stem, so a batch of sources in one directory probes the layout once."""
    ancestors = [parent_s]
    while ancestors[-1] not in (".", "/"):
        ancestors.append(posixpath.dirname(ancestors[-1]) or ".")
    existing = tuple(p for p in ancestors if _memo_is_dir(root_s, _tests_under(p, ""), memo))
    for testpath in _pytest_testpaths(root_s):
        base = PurePosixPath(testpath)
        if base.parent.as_posix() in ancestors and _memo_is_dir(root_s, base.as_posix(), memo):
            return existing, base.as_posix()
    return existing, None


def _tests_under(directory: str, name: str) -> str:
    """``directory/tests[/name]`` as posix, ``directory`` being ``.`` for the repo root."""
    base = "tests" if directory == "." else posixpath.join(directory, "tests")
    return posixpath.join(base, name) if name else base


def commit_prefixes(wave: list[WaveRow]) -> list[tuple[str, tuple[str, ...]]]:
    return [(row.id, tuple(row.writes_under)) for row in wave if row.writes_under]


def _normalized_test_name(stem: str) -> str | None:
    """The importable test file name for a module stem; None for a dunder stem
    (``__main__``, ``__init__``), which has no stem-named test."""
    if stem.startswith("__") and stem.endswith("__"):
        return None
    return f"test_{stem.replace('-', '_')}.py"


def _is_test_file(path: PurePosixPath) -> bool:
    return path.suffix == ".py" and (path.name.startswith("test_") or path.stem.endswith("_test"))


def _locator_source_suffix(pattern: str) -> str:
    return PurePosixPath(pattern.lstrip("*")).suffix


def _candidate_test_targets(
    candidate: PurePosixPath,
    *,
    test_locator_suffixes: tuple[str, ...] = (),
) -> list[PurePosixPath]:
    return [
        PurePosixPath(target)
        for target in _candidate_target_strings(candidate, test_locator_suffixes)
    ]


def _is_testable_surface(
    path: str, *, test_locator_suffixes: tuple[str, ...] = ()
) -> bool:
    suffix = PurePosixPath(path).suffix
    if suffix == ".py":
        return True
    return any(
        suffix == _locator_source_suffix(pattern) for pattern in test_locator_suffixes
    )


def _map_written_path_to_test_target(
    path: str,
    *,
    repo_root: Path | None = None,
    declared: frozenset[str] = frozenset(),
    test_locator_suffixes: tuple[str, ...] | None = None,
    is_file_cache: dict[tuple[str, str], bool] | None = None,
) -> str | None:
    """``test_locator_suffixes`` and ``is_file_cache`` are call-scoped hoists
    a batch caller passes so config and stat probes run once per batch."""
    candidate = PurePosixPath(path)
    if _is_test_file(candidate):
        return candidate.as_posix()
    root = repo_root or _REPO_ROOT
    if test_locator_suffixes is None:
        test_locator_suffixes = tuple(
            resolve_test_locator_config(str(root)).test_locator_suffixes
        )
    if any(
        path.endswith(pattern.lstrip("*")) for pattern in test_locator_suffixes
    ):
        return candidate.as_posix()
    if is_file_cache is None:
        is_file_cache = {}
    root_s = str(root)
    for posix in _candidate_target_strings(candidate, test_locator_suffixes):
        if posix in declared or _memo_is_file(root_s, posix, is_file_cache):
            return posix
    return None


def _candidate_target_strings(
    candidate: PurePosixPath, test_locator_suffixes: tuple[str, ...]
) -> tuple[str, ...]:
    """The one derivation of a source's candidate test paths (``_candidate_test_targets``
    wraps it), as posix strings built without per-target path objects: the batch
    scope maps tens of thousands of paths. Pure in its arguments, so the
    process-wide memo holds no filesystem state."""
    return _candidate_target_strings_for(candidate.as_posix(), test_locator_suffixes)


@lru_cache(maxsize=65536)
def _candidate_target_strings_for(
    posix: str, test_locator_suffixes: tuple[str, ...]
) -> tuple[str, ...]:
    candidate = PurePosixPath(posix)
    parent = posixpath.dirname(posix)
    join = posixpath.join
    targets: list[str] = []
    test_name = _normalized_test_name(candidate.stem)
    if test_name is not None:
        directory, previous = parent, None
        while directory != previous:
            targets.append(join(directory, "tests", test_name))
            directory, previous = posixpath.dirname(directory), directory
        targets.append(join(parent, test_name))
    suffix = candidate.suffix
    for pattern in test_locator_suffixes:
        if suffix == _locator_source_suffix(pattern):
            targets.append(join(parent, f"{candidate.stem}{pattern.lstrip('*')}"))
    return tuple(targets)


def _memo_is_file(root: str, posix: str, memo: dict[tuple[str, str], bool]) -> bool:
    """``(root / posix).is_file()``, probing the parent directory first so a
    directory missing for many targets costs one stat; both answers are kept
    in the caller's call-local ``memo``."""
    key = ("f", posix)
    known = memo.get(key)
    if known is not None:
        return known
    parent = posixpath.dirname(posix)
    parent_ok = memo.get(("d", parent))
    if parent_ok is None:
        parent_ok = memo[("d", parent)] = os.path.isdir(os.path.join(root, parent))
    known = memo[key] = parent_ok and os.path.isfile(os.path.join(root, posix))
    return known


def _memo_is_dir(root: str, posix: str, memo: dict[tuple[str, str], bool]) -> bool:
    """``(root / posix).is_dir()``, answered once per ``memo``. A ``.`` or empty ``posix`` is the root."""
    key = ("d", posix)
    known = memo.get(key)
    if known is None:
        known = memo[key] = os.path.isdir(os.path.join(root, posix))
    return known


def terminal_test_scope(
    waves: list[list[WaveRow]], *, repo_root: Path | None = None, probes: dict[tuple[str, str], bool] | None = None,
) -> list[str]:
    """The test targets of every path the waves write. `probes` is the caller's call-scoped stat memo
    (`_memo_is_file`): a caller running several passes over one tree shares one dict so each path is probed once."""
    all_rows = [row for wave in waves for row in wave]
    declares_writes = [row for row in all_rows if row.writes is not UNDECLARED]
    if not declares_writes:
        raise NoWritesDeclaredError(
            "spine has no row declaring writes: refusing to emit a "
            f"terminal test scope (rows: {_named_rows(all_rows)})"
        )

    written_paths: list[str] = []
    for row in all_rows:
        written_paths.extend(_declared_paths(row))
    written_paths = _dedupe(written_paths)
    declared = frozenset(written_paths)

    test_locator_suffixes = tuple(
        resolve_test_locator_config(
            str(repo_root or _REPO_ROOT)
        ).test_locator_suffixes
    )
    is_file_cache: dict[tuple[str, str], bool] = {} if probes is None else probes
    targets: list[str] = []
    unmapped: list[str] = []
    for path in written_paths:
        target = _map_written_path_to_test_target(
            path,
            repo_root=repo_root,
            declared=declared,
            test_locator_suffixes=test_locator_suffixes,
            is_file_cache=is_file_cache,
        )
        if target is None:
            unmapped.append(path)
        else:
            targets.append(target)
    targets = _dedupe(targets)

    if not targets:
        omissions = [
            path
            for path in unmapped
            if _is_testable_surface(path, test_locator_suffixes=test_locator_suffixes)
        ]
        if omissions or (not unmapped and not any(row.writes_under for row in all_rows)):
            raise NoTestTargetError(
                "every written path mapped to no runnable test target, "
                f"refusing an empty terminal test scope (paths: {_named(unmapped)}; "
                f"testable surfaces with no target: {_named(omissions)})",
                unmapped_paths=tuple(unmapped[:NO_TARGET_NAMED_CAP]),
                testable_omissions=tuple(omissions[:NO_TARGET_NAMED_CAP]),
            )
        _logger.info(
            "spine writes no testable surface; terminal test scope is "
            "legitimately empty (paths: %r)",
            unmapped,
        )
    return targets
