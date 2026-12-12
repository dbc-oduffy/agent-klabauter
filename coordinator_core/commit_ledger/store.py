"""
coordinator_core.commit_ledger.store — handoff-keyed, append-only commit ledger.

Spec backlink: state/dispatch-briefs/2026-08-19-the-baton-carries-its-commits/C1.md

One entry per commit, keyed on the owning handoff baton's ``handoff_id`` —
NOT a basename or path (both move when the boot sweep archives a file), and
NOT stored in handoff markdown frontmatter or in ``session_baton/store.py``
(session-keyed, wrong unit for this ledger, and a sibling collision).

Store location: ``<session hub>/.commit-ledger/<handoff_id>.jsonl``
(the session hub is ``session_hub_path.hub_for_common``) — one JSON
object per line, append-only. Dot-prefixed
(``.commit-ledger``) deliberately: ``ops/session/reap.py ::
_reap_stale_sessions`` archives any non-dot child of the session hub after
24h of inactivity and explicitly skips dot children — a bare
``<hub>/<handoff_id>.json`` file, or a non-dot subdirectory, would be swept
by the reaper or misread as a stale/malformed session directory.

NEGATIVE SPEC — what a sha's ABSENCE from this ledger does NOT mean
====================================================================
(2026-08-26, measured at HEAD; asked by a peer session scoping whether
``workstream_complete.brief()``'s review-scale numbers could come from a
store instead of shelling to git.)

**Absence is not evidence that the commit does not exist, and this ledger is
not a census of a branch.** It records commits made THROUGH the contract
layer, because that is the only place that writes it. :func:`append_entry`
has exactly two callers in the tree: ``contract/apply_base.py`` (the real
producer, via ``_ledger_kind_and_weight``) and :func:`mark_reviewed` in this
module. Nothing else ledgers anything.

So none of the following ever reach this store, and all of them are ordinary
on a shared branch:

  - a hand-run ``git commit``;
  - a peer session's commit, contract-routed or not, since the key is the
    OWNING baton's ``handoff_id``;
  - any commit made outside a handoff at all — there is no key to file it
    under even in principle.

Consequences for a caller, in the order they bite:

  - **Do NOT derive a review scale, a diff size, or any completeness verdict
    from this ledger alone.** It under-reports SILENTLY — there is no
    degrade signal distinguishing "this baton made two commits" from "this
    baton made nine and two went through the contract layer" — and it
    under-reports in the UNSAFE direction, recommending less review than the
    real diff warrants. A number that is both wrong and confident is worse
    than the git spawns it would replace.
  - ``weight_basis`` inherits the same limit: it is written only where the
    entry is, so an unledgered sha has no weight rather than a zero weight.

**"Silently" is a property of reading this store ALONE, and is escapable.**
Amendment from agent-klabauter-37, 2026-08-26, who was scoping exactly this
substitution and corrected an over-broad first draft of this block.
``oracle.py`` DOES carry a degrade signal this store does not —
``OracleReport.resolved`` plus ``_pending(reason)``. It is not sufficient on
its own, and that module says why in its own words: ``resolved=False`` fires
in exactly one case, no ledger file existing yet. An un-ledgered sha leaves no
trace at all, so a ledger that is present but partial answers ``resolved=True``
and wrong.

What would make it self-checking is a DENOMINATOR. A caller that already
knows this session's sha set from some other source can compare: a ledger
holding entries for fewer shas than that set names KNOWS it is incomplete,
without needing to detect the specific missing commit. That converts a silent
undercount into a loud one. Costed by agent-klabauter-37 as roughly one git
spawn (the trailer walk ``workstream_complete.brief()`` already pays for)
rather than zero — an honest failure mode at non-zero price, which is a
different trade than this block's "do not" and may well be the right one.

THAT NUMBER NOW EXISTS, and it settles both the prohibition and the escape
hatch against this store. Measured 2026-08-26 over a 3000-commit window on
``work/machine-a/2026-08-18to20`` (verdict record:
``docs/research/spike-verdicts/2026-08-26-ledger-backed-review-scale.md``):

  - COVERAGE 26.0% and FALLING — 1422 of 5474 trailer-attributed commits
    since this store's writer landed (``0e5613bb1``) are ledgered. Scoped to
    post-writer deliberately: this store is seven days old, and a lifetime
    average over history it could never have seen is not a coverage rate.
    Trajectory is the stronger signal and runs the wrong way: 14.4% over the
    last 24h against 26.0% lifetime, because commit volume is outgrowing
    contract-routed commits.
  - 0 of 25 sampled sessions have FULL coverage. The distribution is bimodal,
    which is the contract-layer boundary showing through: sessions committing
    through it are nearly complete (29/30, 27/29), sessions that do not are
    invisible (0 of 346, 0/31, 0/30).
  - ROW DISAGREEMENT 25 of 25, zero agreements. git resolves row 4; this
    store cannot reach a row at all and resolves ``unresolved``.
  - ``weight_basis`` IS NOT A LINE COUNT. All 1432 entries carry a numeric
    value, but it is a normalised 0.0-2.0 float and 709 of them are exactly
    0.0. ``decide_review_scale`` needs ``code_loc``/``gross_loc`` in LINES,
    so the row-4 brightline input is unavailable AT ANY COVERAGE RATE. This
    one ground does not depend on the other three.

The DENOMINATOR sketch above is retired by the same numbers, and by its own
author. The mechanism works; it is useless. At 17.1% coverage the check fires
on essentially every session, so the honest outcome is ``unresolved`` almost
always — a correct refusal to answer, not a cheaper answer.

Scope of this finding, stated so it is not over-read: it governs SUBSTITUTION
— sourcing review-scale inputs from this store INSTEAD of git. It says nothing
about ``decide_review_scale``'s ``oracle_report`` parameter, which is a
different mechanism: additive, opt-in, provably inert when ``None``
(``test_directives_review_oracle.py``), and able only to RAISE scale. That arm
was never measured here and is not prohibited by this block.

Same species as, and deliberately worded to match, the negative spec in
``session/claim_index.py`` (absence there means "this index cannot say",
never "unclaimed"). Both modules are authoritative about what they hold and
silent about what never reached them; the failure mode in both is a caller
reading silence as a fact.

Entry shape (one JSON object per line)::

    {
      "sha": str,
      "kind": str,
      "weight_basis": <any JSON-serialisable value>,
      "reviewed_by": [str, ...],
      "closes": [str, ...],       # optional, additive (C1) -- item_ids the
                                   # commit's OWN message closes; follows
                                   # "kind"'s first-line-wins rule, not
                                   # "reviewed_by"'s union rule
      "reverts_sha": str,         # optional, additive (C1)
    }

Append-only, NO read-modify-write: locked append only needs the ``write()``
itself under lock, not a parse-mutate-serialise cycle — cheaper than the
``locked_rmw`` shape ``session_baton/store.py`` uses, and avoids serialising
every agent commit under one EM's baton through a single RMW at this box's
load norm (see ``docs/wiki/machine-load-norm.md``). Mirrors
``coordinator_core.session.claims::atomic_dedup_append``'s locking shape
(``held_lock`` wrapping a scan/append region), not ``session_baton``'s
``locked_rmw`` shape — this store never reads-to-rewrite.

Dedup is a READ-time concern, not a write-time one: appending the same
``sha`` twice is tolerated (a duplicate line is filtered on read, never
rewritten) so a caller retrying a commit that landed despite a reported
failure can safely re-append without a pre-check. "Idempotent on sha" holds
for that retry case and is explicitly NOT claimed for amend/rebase/
cherry-pick, which mint new SHAs for the same content — those are accepted
as new, separate entries on purpose (documented for C10, not discovered
later: this module has no concept of "same logical commit, new SHA").

``reviewed_by`` is the one field that is UNIONED, not first-line-wins, at
read time (see :func:`read_entries`) — this is what lets
:func:`mark_reviewed` (C9) append a reviewer onto an already-ledgered
``sha`` without a read-modify-write: a mechanical "reviewer concluded over
this range" convenience, not a correctness mechanism, fails safe.

Negative-spec:
    - Do NOT write into handoff markdown frontmatter — that is explicitly
      out of scope (see the brief's Anti-scope).
    - Do NOT write into ``session_baton/store.py`` — session-keyed, wrong
      unit, a sibling namespace, not this ledger.
    - Do NOT use a non-dot-prefixed child of the session hub — the reaper
      sweeps those; see the module docstring above.
    - Do NOT do a read-modify-write on append — dedup happens on READ,
      never by rewriting the file to drop a duplicate line.
    - Do NOT treat amend/rebase/cherry-pick SHAs as continuations of a prior
      entry — each SHA is its own, separate, permanent entry.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, read_fm_nested_field, split_frontmatter
from coordinator_core.git.repo_root import show_toplevel
from coordinator_core.locked_write import LockTimeout, held_lock
from coordinator_core.session import core
from coordinator_core.session_hub_path import HUB_NAME

_LOG = logging.getLogger(__name__)

LEDGER_DIRNAME = ".commit-ledger"

#: Suffix for the write-time-resolved predecessor-pointer sidecar (AC18):
#: one small JSON object recording where THIS baton's predecessor lives,
#: written ONCE at successor-mint time by :func:`record_predecessor_pointer`
#: so :func:`read_chain` never re-derives it by walking the archive.
_PREDECESSOR_POINTER_SUFFIX = ".predecessor.json"

#: Hard bound on ancestor hops :func:`read_chain` will follow, pointer or
#: legacy fallback alike -- a cycle (corrupt/hand-edited pointer data) must
#: terminate the walk rather than loop forever.
_MAX_CHAIN_HOPS = 50

#: Hard bound on LEGACY (pointer-absent) hops specifically -- a baton minted
#: before this pointer existed still needs *a* predecessor lookup, but it is
#: allowed to cost ONE bounded on-disk search, never a walk repeated at every
#: hop of a growing chain (AC17/AC18's whole point). Stated here rather than
#: left implicit: at most this many consecutive pointer-less ancestors are
#: resolved per `read_chain` call before the walk gives up on any further
#: legacy ancestor.
_MAX_LEGACY_FALLBACK_HOPS = 3

#: Bounded wait for the cross-process flock — matches the sibling
#: ``touched.txt`` writer's timeout
#: (``coordinator_core.session.claims._ATOMIC_DEDUP_APPEND_LOCK_TIMEOUT_SECS``):
#: a per-commit append must never itself become the slow op at this box's
#: load norm.
_LOCK_TIMEOUT_SECS = 2.0



def _find_first_match(root, ref):
    """Thin call-time delegator to ``ops.resolve_swept_baton._find_first_match``.

    Deliberately NOT a module-scope ``from ... import``: this module is pulled
    in by ``hooks/subagent_review_mark.py``, which the hooks package imports
    EAGERLY, so a module-scope import here drags the whole op registry
    (percolate engine, publish transport, close_out_and_stamp,
    urllib.request, http.client, yaml) onto every SubagentStart catering fire
    -- measured at ~329ms of CPU per fire for a graph that path never uses.

    Kept as a same-named module-level function rather than inlining the import
    at each of the three call sites so that this module's own attribute
    surface is unchanged: ``store._find_first_match`` still resolves for any
    caller or test that reaches for it (``commit_ledger/tests/test_oracle.py``
    names it), and the three call sites read exactly as before.

    Behaviour is the delegate's, unchanged -- this adds a lazy import, never a
    second implementation. See docs/plans/2026-08-21-catering-costs-what-the-
    work-costs.md C3.
    """
    from coordinator_core.ops.resolve_swept_baton import (
        _find_first_match as _delegate,
    )

    return _delegate(root, ref)


def ledger_dir(cwd: Optional[str] = None) -> Optional[Path]:
    """The commit-ledger directory (``<session hub>/.commit-ledger``), or ``None`` when the session hub is unresolvable (not
    a git repo)."""
    base = core.sessions_dir(cwd)
    if not base:
        return None
    return Path(base) / LEDGER_DIRNAME


def ledger_path(handoff_id: str, cwd: Optional[str] = None) -> Optional[Path]:
    """The absolute path to ``<handoff_id>``'s ledger file, or ``None`` when
    ``handoff_id`` is empty or the session hub is unresolvable."""
    if not handoff_id:
        return None
    ldir = ledger_dir(cwd)
    if ldir is None:
        return None
    return ldir / f"{handoff_id}.jsonl"


def _lock_anchor(path: Path) -> Optional[Path]:
    """Derive the ``held_lock`` ``anchor_root`` from ``path``'s own on-disk
    position, mirroring ``coordinator_core.session.claims::
    _atomic_dedup_append_lock_anchor`` for the sibling ``touched.txt``
    writer under the same session hub. ``path`` is always
    ``<session hub>/.commit-ledger/<handoff_id>.jsonl``
    (``session_hub_path.hub_for_common``), so ``parents[1]`` is the hub, its
    parent ``.coordinator-local`` for every non-bare layout, and the anchor
    the checkout root above it.

    Returns ``None`` when ``path`` does not have the expected shape (a test
    fixture writing to an ad-hoc temp path, for instance) so the caller can
    fall back to an unlocked append rather than passing a nonsense anchor
    into ``held_lock``.
    """
    p = Path(os.path.abspath(str(path)))
    parents = p.parents
    if len(parents) < 3:
        return None
    if len(parents) < 4 or parents[1].name != HUB_NAME:
        return None
    local_dir = parents[2]
    if local_dir.name != ".coordinator-local":
        return None
    return parents[3]


def _entry_line(
    sha: str,
    kind: str,
    weight_basis: Any,
    reviewed_by: Optional[List[str]],
    agent_id: Optional[str] = None,
    sidecar_path: Optional[str] = None,
    closes: Optional[List[str]] = None,
    reverts_sha: Optional[str] = None,
    provenance: Optional[List[Dict[str, Any]]] = None,
) -> str:
    entry: Dict[str, Any] = {
        "sha": sha,
        "kind": kind,
        "weight_basis": weight_basis,
        "reviewed_by": list(reviewed_by) if reviewed_by else [],
    }
    # C4 extension (state/dispatch-briefs/2026-08-20-the-refusal-dies-and-the-
    # mark-falls-out/C4.md, step 7): carry the marking agent's identity and
    # sidecar provenance on a mark-only append. Additive-only -- omitted
    # entirely when not supplied, so every pre-existing append() call site
    # (real commit entries, and any caller that never passes these) keeps
    # writing the original four-key shape byte-for-byte.
    if agent_id:
        entry["agent_id"] = agent_id
    if sidecar_path:
        entry["sidecar_path"] = sidecar_path
    # C1 extension (state/dispatch-briefs/2026-08-22-the-commit-closure-pipe-
    # carries-rows/C1.md): the closure fact recorded at commit time, off the
    # commit message's OWN raw text (`coordinator_core.git.commit_trailers.
    # extract_closure_facts_from_text`) -- never git's parsed trailer block.
    # Additive-only, same convention as `agent_id`/`sidecar_path` above --
    # omitted entirely when not supplied.
    if closes:
        entry["closes"] = list(closes)
    if reverts_sha:
        entry["reverts_sha"] = reverts_sha
    if provenance:
        entry["provenance"] = list(provenance)
    return json.dumps(entry, sort_keys=True) + "\n"


def append_entry(
    handoff_id: str,
    sha: str,
    kind: str,
    weight_basis: Any = None,
    reviewed_by: Optional[List[str]] = None,
    cwd: Optional[str] = None,
    agent_id: Optional[str] = None,
    sidecar_path: Optional[str] = None,
    closes: Optional[List[str]] = None,
    reverts_sha: Optional[str] = None,
    provenance: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """Append one commit entry to ``handoff_id``'s ledger. ``provenance`` is an
    optional list of per-derived-artifact trail dicts (``artifact``,
    ``manifest_digest``, ``receipt_digest``, ``inputs``, ``consumes``), written
    verbatim and omitted from the row when empty. Pure append — NO
    read-modify-write: a duplicate ``sha`` (a retry of a commit that landed
    despite a reported failure) is safe to re-append and is deduplicated at
    READ time (see :func:`read_entries`), never by rewriting this file.

    Creates the ``.commit-ledger`` directory (and any missing ancestor)
    on first use — unlike ``session_baton/store.py``'s per-session
    directory, this namespace is owned entirely by this module, not a
    pre-existing session lifecycle object, so there is no "require it to
    already exist" constraint here.

    The append itself is wrapped in ``held_lock``, with the same bounded
    timeout the sibling ``touched.txt`` writer uses. Fails CLOSED, never
    open: no derivable anchor (see :func:`_lock_anchor`), ``LockTimeout``,
    ``RuntimeError`` (no lock backend), ``ValueError`` (``held_lock``'s own
    precondition), or ``OSError`` all SKIP the append and log a warning
    naming the unrecorded ``sha`` — an unlocked multi-writer append is not
    proven atomic on Windows (this repo's CLAUDE.md: "Windows is
    first-class"), so a concurrent writer racing the lock timeout must not
    be allowed to interleave a partial line into the file. This function
    itself still never raises for a lock failure: the plan's hard
    constraint is that a ledger write never fails the commit it
    accompanies, so an unrecorded sha is a silent-but-logged
    under-count, the same accepted-degradation shape AC3b/AC15 use for
    other failure modes — not a raise.

    Returns True on success, False when ``handoff_id``/``sha``/``kind`` is
    empty, the session hub is unresolvable, the lock could not be acquired
    (logged), or the locked append itself fails (``OSError``).
    """
    if not handoff_id:
        raise ValueError("handoff_id required")
    if not sha:
        raise ValueError("sha required")
    if not kind:
        raise ValueError("kind required")

    path = ledger_path(handoff_id, cwd)
    if path is None:
        return False

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False

    line = _entry_line(
        sha, kind, weight_basis, reviewed_by, agent_id, sidecar_path, closes, reverts_sha, provenance
    )

    def _append() -> None:
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)

    anchor = _lock_anchor(path)
    if anchor is None:
        _LOG.warning("commit-ledger append skipped (no lock anchor): sha=%s handoff_id=%s", sha, handoff_id)
        return False

    try:
        with held_lock(
            Path(os.path.abspath(str(path))),
            anchor_root=anchor,
            timeout=_LOCK_TIMEOUT_SECS,
        ):
            _append()
    except (LockTimeout, RuntimeError, ValueError):
        _LOG.warning("commit-ledger append skipped (lock unavailable): sha=%s handoff_id=%s", sha, handoff_id)
        return False
    except OSError:
        return False
    return True


def read_entries(handoff_id: str, cwd: Optional[str] = None) -> List[Dict[str, Any]]:
    """Read ``handoff_id``'s ledger, deduplicated on ``sha`` — the FIRST
    line for a given ``sha`` wins for ``kind``/``weight_basis``, later
    duplicate lines (a tolerated retry re-append, see :func:`append_entry`,
    OR a later :func:`mark_reviewed` mark-only append for a ``sha`` already
    ledgered) are dropped for those two fields. ``reviewed_by`` is the ONE
    exception: it is UNIONED (order-preserving, deduplicated) across every
    line sharing a ``sha`` — this is what lets :func:`mark_reviewed` append
    a reviewer onto an already-ledgered commit without a read-modify-write
    (see that function's docstring). Malformed lines (corrupt JSON, a JSON
    value that isn't an object, or an object missing ``sha``) are skipped,
    never raised. Returns ``[]`` when ``handoff_id`` is empty, the session
    hub is unresolvable, or the ledger file does not exist.

    Unlocked — a read racing a concurrent appender may miss the
    in-flight line or (never, given append-only single-line writes) see a
    torn one; either degrades gracefully rather than raising.
    """
    path = ledger_path(handoff_id, cwd)
    if path is None or not path.is_file():
        return []

    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []

    seen: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    reviewers: Dict[str, List[str]] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            data = json.loads(stripped)
        except (ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        sha = data.get("sha")
        if not sha or not isinstance(sha, str):
            continue
        if sha not in seen:
            order.append(sha)
            seen[sha] = data
        bucket = reviewers.setdefault(sha, [])
        for reviewer in data.get("reviewed_by") or []:
            if isinstance(reviewer, str) and reviewer and reviewer not in bucket:
                bucket.append(reviewer)

    result = []
    for sha in order:
        entry = dict(seen[sha])
        entry["reviewed_by"] = list(reviewers.get(sha, []))
        result.append(entry)
    return result


# ---------------------------------------------------------------------------
# Reviewed-marking (C9) — EM ergonomics, not a correctness mechanism
# ---------------------------------------------------------------------------

#: ``kind`` stamped on a mark-only append (see :func:`mark_reviewed`) —
#: distinguishes a reviewed-marking line from a real commit-kind append at
#: a glance on-disk. Never read back as an entry's "real" ``kind`` for a
#: ``sha`` that already has a prior, real entry: :func:`read_entries`
#: keeps the FIRST line's ``kind`` for a ``sha``, so this sentinel only
#: surfaces as the visible ``kind`` when the mark lands before any real
#: entry for that ``sha`` (fails safe — see module docstring's dedup rule).
_REVIEW_MARK_KIND = "review-mark"


def mark_reviewed(
    handoff_id: str,
    shas: List[str],
    reviewer: str,
    cwd: Optional[str] = None,
    agent_id: Optional[str] = None,
    sidecar_path: Optional[str] = None,
) -> bool:
    """Mark each of ``shas`` as reviewed by ``reviewer`` in ``handoff_id``'s
    ledger — EM ergonomics for "a dispatched reviewer concluded over this
    range", NOT a correctness mechanism (Anti-scope: no verification that
    ``shas`` are real, ledgered, or even hex-shaped; fails safe, worst case
    a redundant review).

    Mechanically an :func:`append_entry` call per sha with
    ``reviewed_by=[reviewer]`` and ``kind=_REVIEW_MARK_KIND`` — this store
    is append-only (see module docstring), so "marking" an already-ledgered
    commit reviewed can never rewrite that commit's existing line. Instead
    it appends a NEW line for the same ``sha``, and :func:`read_entries`'s
    read-time union of ``reviewed_by`` across every line sharing a ``sha``
    (see that function's docstring) is what makes the mark visible without
    a read-modify-write.

    ``agent_id``/``sidecar_path`` (C4, state/dispatch-briefs/2026-08-20-the-
    refusal-dies-and-the-mark-falls-out/C4.md step 7) are optional per-entry
    provenance for a mark-only append — the finishing reviewer's own
    ``agent_id`` and the run-report sidecar its ``reviewed_range`` was read
    from. Forwarded to every :func:`append_entry` call this function makes;
    omitted from the entry entirely when not supplied (see
    :func:`_entry_line`).

    Returns True only when EVERY sha's append succeeds (mirrors
    :func:`append_entry`'s own True/False contract); a partial failure
    still leaves whichever appends succeeded on disk (append-only, no
    rollback) since the failure mode here is "worst case a redundant
    review", not data loss. Returns False immediately, with no appends
    attempted, when ``handoff_id``, ``reviewer``, or ``shas`` is empty.
    """
    if not handoff_id or not reviewer or not shas:
        return False

    ok = True
    for sha in shas:
        if not sha:
            ok = False
            continue
        if not append_entry(
            handoff_id,
            sha,
            _REVIEW_MARK_KIND,
            weight_basis=None,
            reviewed_by=[reviewer],
            cwd=cwd,
            agent_id=agent_id,
            sidecar_path=sidecar_path,
        ):
            ok = False
    return ok


# ---------------------------------------------------------------------------
# Ancestor chain (AC17/AC18) — write-time predecessor pointer + read_chain
# ---------------------------------------------------------------------------


def _predecessor_pointer_path(handoff_id: str, cwd: Optional[str] = None) -> Optional[Path]:
    """The sidecar path holding ``handoff_id``'s resolved predecessor
    pointer, or ``None`` when ``handoff_id`` is empty or the session hub is
    unresolvable. Same directory as the per-baton ledger file, distinguished
    by suffix — both are dot-prefixed-parent children of the session hub, so
    both are equally exempt from the 24h reaper sweep (see module
    docstring).
    """
    if not handoff_id:
        return None
    ldir = ledger_dir(cwd)
    if ldir is None:
        return None
    return ldir / f"{handoff_id}{_PREDECESSOR_POINTER_SUFFIX}"


def _worktree_root(cwd: Optional[str] = None) -> Optional[Path]:
    """The repo worktree root for ``cwd``/current dir, or ``None``.

    Delegates to ``coordinator_core.git.repo_root.show_toplevel``, which
    WALKS the filesystem for a ``.git`` entry and never spawns a subprocess
    (see that module's docstring) -- required so neither this resolution nor
    anything built on it can violate AC9's zero-subprocess constraint.
    """
    top = show_toplevel(cwd)
    return Path(top) if top else None


def _read_handoff_frontmatter(fpath: Path) -> Dict[str, Any]:
    """Best-effort raw frontmatter field read for ``handoff_id`` /
    ``predecessor`` / ``predecessor_id`` off a handoff markdown file.

    Never raises: a missing file, an unreadable file, or a file with no
    frontmatter fence all degrade to ``{}``. Pure local file I/O and YAML/
    regex parsing via ``coordinator_core.frontmatter.primitives`` -- no
    subprocess, no nested interpreter (AC9).
    """
    try:
        raw = fpath.read_text(encoding="utf-8").replace("\r\n", "\n")
    except OSError:
        return {}
    split = split_frontmatter(raw)
    if split is None:
        return {}
    fields: Dict[str, Any] = {}
    for key in ("handoff_id", "predecessor", "predecessor_id", "continued_into"):
        val = read_fm_field_unquoted(split.fm_text, key)
        if val:
            fields[key] = val
    if "handoff_id_aliases:" in split.fm_text:
        flow = read_fm_field_unquoted(split.fm_text, "handoff_id_aliases") or ""
        block = read_fm_nested_field(split.fm_text, "handoff_id_aliases") or ""
        items = flow.strip("[]").split(",") if flow.startswith("[") else [
            ln.strip()[1:] for ln in block.splitlines() if ln.strip().startswith("-")
        ]
        fields["handoff_id_aliases"] = [a for a in (i.strip().strip("\"'") for i in items) if a]
    return fields


def _frontmatter_id_search(root: Path, target_id: str) -> Optional[Path]:
    """Locate a handoff file whose ``handoff_id:`` frontmatter field equals
    ``target_id`` by walking ``state/handoffs/`` then ``archive/handoffs/``.
    A record whose ``handoff_id_aliases`` lists ``target_id`` is returned
    only when no record holds it as a current id.

    This is the ONE case ``_find_first_match``'s basename search cannot
    cover: a bare ``handoff_id`` (e.g. ``hnd-<slug>-<hex6>``) generally
    does NOT match the on-disk filename (``<date>-<slug>.md``), so a
    filename-shaped search never finds it. Mirrors the id-shaped branch of
    ``ops.handoff_stamp._resolve_continued_into`` (same corpus, same
    shape); NOT a second version of ``_find_first_match`` -- that function
    covers path/basename shapes and stays the only resolver for those.

    Deliberately full-cost (an ``rglob`` over every archived handoff,
    reading each file's frontmatter): called at most ONCE per
    :func:`record_predecessor_pointer` invocation (a one-time write-time
    cost at successor-mint) or, on the read side, at most
    ``_MAX_LEGACY_FALLBACK_HOPS`` times per :func:`read_chain` call for a
    pointer-less legacy ancestor -- never per-ancestor on a pointer-backed
    walk (AC18's growth term). No subprocess, no nested interpreter (AC9).
    """
    state_dir = root / "state" / "handoffs"
    archive_dir = root / "archive" / "handoffs"
    alias_hit: Optional[Path] = None
    for rootdir, pattern in ((state_dir, "*.md"), (archive_dir, "*.md")):
        if not rootdir.is_dir():
            continue
        for fpath in rootdir.rglob(pattern):
            if not fpath.is_file():
                continue
            fm = _read_handoff_frontmatter(fpath)
            if fm.get("handoff_id") == target_id:
                return fpath
            if alias_hit is None and target_id in fm.get("handoff_id_aliases", ()):
                alias_hit = fpath
    return alias_hit


def record_predecessor_pointer(
    handoff_id: str,
    predecessor_ref: str,
    repo_root: Optional[str] = None,
    cwd: Optional[str] = None,
) -> bool:
    """Resolve ``predecessor_ref`` (a ``continued_into``-shaped value --
    either a bare ``handoff_id`` or a repo-relative path, see module-level
    plan citation) to a concrete on-disk location and store that
    resolution, ONCE, in ``handoff_id``'s predecessor-pointer sidecar
    (AC18).

    Intended caller: successor-mint time, by whichever mechanism mints
    ``handoff_id`` as a continuation of ``predecessor_ref`` -- OUT OF SCOPE
    for this chunk to wire (surface is this store module only; the mint
    call site belongs to the sibling one-baton-at-a-time plan, see this
    module's own docstring / C2 dispatch brief). This function is the API
    that caller uses; :func:`read_chain` is the API that consumes it.

    Reuses ``ops.resolve_swept_baton._find_first_match`` for path/basename
    resolution and :func:`_frontmatter_id_search` for the bare-``handoff_id``
    shape ``_find_first_match`` cannot cover (see that function's
    docstring) -- both are ONE-TIME write-time costs, and NEITHER is called
    from :func:`read_chain` on the pointer-backed path (that is the whole
    point of storing the result here instead of re-deriving it at read
    time).

    Returns True on a successful write, False on any unresolvable input
    (empty ``handoff_id``/``predecessor_ref``, unresolvable worktree root,
    predecessor file not found, or a write failure) -- never raises.
    """
    if not handoff_id or not predecessor_ref:
        return False

    root = Path(repo_root) if repo_root else _worktree_root(cwd)
    if root is None:
        return False

    ref = predecessor_ref.strip()
    if not ref:
        return False

    candidate: Optional[Path] = None
    if "/" in ref or ref.endswith(".md"):
        p = Path(ref)
        direct = p if p.is_absolute() else root / p
        if direct.is_file():
            candidate = direct
        else:
            candidate = _find_first_match(root, Path(ref).name)
    else:
        # id-shaped: no separator, no .md suffix -- basename search first
        # (cheap; catches the rare case a filename happens to equal the
        # handoff_id), falling back to the frontmatter id-match search
        # (see _frontmatter_id_search's docstring for why this is the ONE
        # write-time exception to "_find_first_match only").
        candidate = _find_first_match(root, ref) or _frontmatter_id_search(root, ref)

    if candidate is None or not candidate.is_file():
        return False

    fm = _read_handoff_frontmatter(candidate)
    try:
        rel = str(candidate.relative_to(root))
    except ValueError:
        rel = str(candidate)

    pointer = {
        "predecessor_id": fm.get("handoff_id") or (ref if not ("/" in ref or ref.endswith(".md")) else None),
        "predecessor_path": rel,
    }

    path = _predecessor_pointer_path(handoff_id, cwd)
    if path is None:
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(pointer, sort_keys=True), encoding="utf-8", newline="\n")
    except OSError:
        return False
    return True


def _read_predecessor_pointer(handoff_id: str, cwd: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Read back ``handoff_id``'s predecessor-pointer sidecar, or ``None``
    when absent/unreadable/malformed. Pure local file read -- no
    subprocess, no archive walk (AC9/AC18)."""
    path = _predecessor_pointer_path(handoff_id, cwd)
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _legacy_resolve_predecessor_id(
    handoff_id: str, root: Path, cwd: Optional[str] = None
) -> Optional[str]:
    """Bounded, pointer-absent fallback: locate ``handoff_id``'s own handoff
    file and read its ``predecessor_id`` (preferred) or ``predecessor``
    frontmatter field.

    Stated bound (AC18's "bound it and state the bound"): this does AT MOST
    one basename search via ``_find_first_match`` (itself one bounded rglob
    per archive subdir, ~2ms measured on this tree at 505 files -- see the
    plan's ruling section), falling back to one
    :func:`_frontmatter_id_search` (a full walk, same shape as
    ``record_predecessor_pointer``'s write-time id-match) ONLY when the
    basename search misses, PLUS one direct file read -- and this whole
    sequence is invoked at most ``_MAX_LEGACY_FALLBACK_HOPS`` times per
    :func:`read_chain` call. It is NOT invoked at all once a caller has
    back-filled the pointer via :func:`record_predecessor_pointer` for the
    batons on this walk.
    """
    direct = root / "state" / "handoffs" / f"{handoff_id}.md"
    fpath: Optional[Path] = (
        direct
        if direct.is_file()
        else (_find_first_match(root, handoff_id) or _frontmatter_id_search(root, handoff_id))
    )
    if fpath is None:
        return None
    fm = _read_handoff_frontmatter(fpath)
    pred_id = fm.get("predecessor_id")
    if pred_id:
        return pred_id
    pred = fm.get("predecessor")
    if not pred:
        return None
    # `predecessor` on this schema is path-shaped; resolve its own
    # handoff_id from ITS frontmatter (one more direct file read, not a
    # walk) so the caller always keys the next hop on handoff_id.
    p = Path(pred)
    pred_path = p if p.is_absolute() else root / p
    if pred_path.is_file():
        pred_fm = _read_handoff_frontmatter(pred_path)
        return pred_fm.get("handoff_id") or pred
    return pred


def read_chain(handoff_id: str, cwd: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return ``handoff_id``'s own ledger entries plus every ancestor's,
    walking the ``continued_into`` edge BACKWARD (AC17/AC18).

    Archive-aware by construction: ancestor resolution never inspects
    ``state/handoffs/`` vs ``archive/handoffs/*/`` as a precondition --
    the predecessor pointer (or its bounded legacy fallback) stores/reads a
    location under either root indifferently, per the corrected substrate
    measurement (153/154 ``continued_into``-bearing files are archived; see
    this plan's § Problem).

    Cost shape: each ancestor hop is either (a) ONE small local file read
    of a predecessor-pointer sidecar (the common case once
    :func:`record_predecessor_pointer` has back-filled it at successor-mint
    time) -- O(1), no archive walk -- or (b) the bounded legacy fallback
    (see :func:`_legacy_resolve_predecessor_id`), capped at
    ``_MAX_LEGACY_FALLBACK_HOPS`` uses total per call. The walk overall is
    capped at ``_MAX_CHAIN_HOPS`` to guarantee termination against a
    corrupt/cyclic pointer. No git subprocess, no nested interpreter on any
    branch (AC9).

    Returns ``[]`` when ``handoff_id`` is empty; a partial chain (never a
    raise) when an ancestor cannot be resolved -- resolution failure ends
    the walk at that ancestor, it does not drop entries already collected.
    """
    if not handoff_id:
        return []

    chain: List[Dict[str, Any]] = list(read_entries(handoff_id, cwd))

    root: Optional[Path] = None
    visited = {handoff_id}
    current = handoff_id
    legacy_hops_used = 0

    for _ in range(_MAX_CHAIN_HOPS):
        pointer = _read_predecessor_pointer(current, cwd)
        predecessor_id: Optional[str] = None
        if pointer is not None:
            predecessor_id = pointer.get("predecessor_id")
            if not predecessor_id:
                predecessor_path = pointer.get("predecessor_path")
                if predecessor_path:
                    if root is None:
                        root = _worktree_root(cwd)
                    if root is not None:
                        p = root / predecessor_path
                        if p.is_file():
                            predecessor_id = _read_handoff_frontmatter(p).get("handoff_id")
        elif legacy_hops_used < _MAX_LEGACY_FALLBACK_HOPS:
            if root is None:
                root = _worktree_root(cwd)
            if root is not None:
                legacy_hops_used += 1
                try:
                    predecessor_id = _legacy_resolve_predecessor_id(current, root, cwd)
                except OSError:
                    predecessor_id = None

        if not predecessor_id or predecessor_id in visited:
            break

        visited.add(predecessor_id)
        chain.extend(read_entries(predecessor_id, cwd))
        current = predecessor_id

    return chain
