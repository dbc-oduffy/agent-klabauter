"""Guard bodies relocated out of the `_dc_*` family so its aggregate line pin holds.

Each function is imported lazily from a thin wrapper in its original `_dc_*` module;
behaviour is unchanged.
"""

from __future__ import annotations

import os
import time
from typing import Callable, Dict, FrozenSet, List, Optional, Tuple

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.session_hub_path import hub_for_common

#: Root -> its live peer sessions and what they claim.
PeerClaims = Dict[str, List[Tuple[str, Optional[FrozenSet[str]]]]]


def rm_peer_claim_of(
    tgt_abs: str,
    root: str,
    dirty_paths_lookup: "Optional[Callable[[str], Optional[FrozenSet[str]]]]" = None,
    dirty_among: "Optional[Callable[[str, List[str]], Optional[FrozenSet[str]]]]" = None,
    peers: "Optional[PeerClaims]" = None,
) -> str:
    """Port of bash's `_rm_peer_claim_of` / `_gr_peer_claim_of` (identical
    trees in both source hooks; this one function serves both
    check_destructive_rm and check_destructive_git_revert, mirroring the
    bash "_gr_ names copied from _rm_ so this hook is self-contained"
    duplication as a single shared implementation instead).

    ``dirty_paths_lookup`` (uncommitted-delta gate, 2026-09-20): a touch
    record SURVIVES the commit that lands the edit -- ``project_live_claims``
    below answers "has this session ever touched this path", never "does it
    still have an uncommitted delta here right now". Left unfiltered, a live
    session goes on contesting every path it ever touched, including one it
    already committed cleanly, and a DIRECTORY target compounds this: one
    dirty file under it is enough to reach the claim scan, whose containment
    match then treats every OTHER already-committed claimed path under that
    same directory as still contested too. ``dirty_paths_lookup(root)``
    (built by ``_new_dirty_paths_memo`` -- ONE whole-tree
    ``git status --porcelain`` per root, never one per target/candidate; see
    that factory's own docstring for why a shared closure is required here)
    resolves the CURRENT dirty set, and a claim match below counts as
    contested only when the matched path is a member of it. Omitted
    (``None``, the default) makes this function build and use its own
    one-shot memo -- correct for a standalone/test call, but a caller inside
    a per-target loop MUST build one memo with ``_new_dirty_paths_memo()``
    and pass it into every call, or it pays the per-item git spawn this gate
    exists to forbid (`test_no_unbatched_per_item_git_spawn.py`).
    ``dirty_among(root, claimed_paths)`` answers for the matched paths only and
    goes ahead of it. Neither is asked when no claim matches.
    ``peers`` is the per-command store of ``_live_peer_claims`` by root: a caller
    with several paths passes one dict, or every path judges every session again.

    FAIL SAFE: ``dirty_paths_lookup`` returning ``None`` (the whole-tree
    ``git status`` itself failed) disables this filter entirely for that
    root -- every matched claim stays contested, exactly the pre-existing
    (unfiltered) behavior. An unreadable working tree must never be read as
    "nothing outstanding"; only a POSITIVELY confirmed clean path is ever
    forgiven.

    Liveness order (Q24 -- CLOSED, see module docstring "CLOSED PORTING
    GAPS"): for each candidate peer session dir under
    ``<root>/.coordinator-local/coordinator-sessions/*``, canonical liveness
    (``coordinator_core.session.liveness.live_session_ids``) is consulted
    FIRST, per-sid:
      - If the sid has a ``meta.json`` file, it is within canonical's scan
        scope ("covered"). A covered sid is treated as a live peer-claim iff
        it is a member of ``live_session_ids(cwd=root)`` -- regardless of its
        touched.txt mtime (a live-but-idle peer, e.g. mtime > 30 minutes
        stale, is STILL treated as contested). A covered sid absent from the
        live-set is dead -> not contested, and is skipped entirely (no mtime
        fallback for a sid canonical has already ruled on).
      - If the sid has NO ``meta.json``, it is outside canonical's scan scope
        (not "known dead" -- simply unseen), and degrades to the 30-minute
        ``touched.txt`` mtime backstop exactly as before.
    A ``live_session_ids`` call that raises (fail-safe, mirrors the bash
    subshell-isolated failure handling) degrades every sid to the mtime
    backstop, matching the bash "empty live-set -> everything degrades"
    fail-safe posture.

    Self-identity exclusion (2026-07-16 -- CLOSED, bug-backlog
    2026-07-16-dispatch-checks-py-peer-claim-guard-omit-811b3291dd8a.yaml):
    ``cur_sid`` is resolved via the canonical
    ``coordinator_core.session.core.resolve_session_id(cwd=root)`` -- the
    same 4-tier chain bash's ``cs_resolve_session_id`` walks -- and a sid
    equal to ``cur_sid`` is skipped in the per-sid scan below (a session
    never contests its own claim). Mirrors the bash
    ``[[ -n "$cur_sid" && "$sid" == "$cur_sid" ]] && continue`` guard
    exactly: the skip only fires when ``cur_sid`` is non-empty, so an
    unresolvable/ambiguous identity (``resolve_session_id`` returns ``""``
    on Tier-4 ambiguity -- see its own docstring) degrades to "exclude
    nothing" rather than "exclude everything" -- a genuine live peer stays
    contested, never a false-ALLOW.
    """
    from coordinator_core.bash_guards._dc_git_probe import _new_dirty_paths_memo

    sess_dir = str(hub_for_common(resolve_git_common_dir(root)))
    if not os.path.isdir(sess_dir):
        return ""
    try:
        tgt_rel = os.path.relpath(tgt_abs, root).replace(os.sep, "/")
    except ValueError:
        return ""
    if not tgt_rel:
        return ""

    peers = {} if peers is None else peers
    if root not in peers:
        peers[root] = _live_peer_claims(root, sess_dir)
    matched: List[Tuple[str, str]] = []
    for sid, claimed_paths in peers[root]:
        if claimed_paths is None:
            return sid
        for opath in claimed_paths:
            if (
                opath.startswith(tgt_rel + "/")
                or tgt_rel.startswith(opath + "/")
                or opath == tgt_rel
            ):
                matched.append((sid, opath))
    if not matched:
        return ""
    # Uncommitted-delta gate, asked ONCE per call (never per-sid, never
    # per-path): a claim on a path with NO outstanding delta right now is a
    # touch record that outlived the commit that landed it, not a live
    # contest. ``None`` means the status probe itself failed -- fail SAFE,
    # every matched claim stays contested.
    if dirty_among is not None:
        dirty_now = dirty_among(root, [opath for _sid, opath in matched])
    else:
        dirty_now = (dirty_paths_lookup or _new_dirty_paths_memo())(root)
    return next((sid for sid, opath in matched if dirty_now is None or opath in dirty_now), "")


def _live_peer_claims(root: str, sess_dir: str) -> List[Tuple[str, Optional[FrozenSet[str]]]]:
    """Each live peer session of ``root`` with the paths it claims, None when its record cannot be read
    (it then contests every path). Ends at the first unreadable one: nothing after it is ever asked."""
    from coordinator_core.bash_guards._dc_git_probe import _UNKNOWN_MTIME

    # lazy, per-call import. An
    # ImportError here (or any other exception) degrades identically to the
    # pre-existing "unresolvable identity" path: cur_sid = "" -> the
    # self-exclusion guard below simply does not fire (never widens to
    # "exclude everything"), so a genuine live peer stays contested.
    try:
        from coordinator_core.session.core import resolve_session_id
        cur_sid = resolve_session_id(cwd=root)
    except Exception:
        cur_sid = ""

    # lazy, per-call import. An
    # ImportError here degrades identically to a raising `live_session_ids`
    # call: live_ok=False forces every sid through the mtime backstop below
    # (fail-CLOSED for the destructive guard -- never "canonical says dead,
    # allow").
    live_ok = True
    try:
        from coordinator_core.session import liveness
        live_sids = liveness.live_session_ids(cwd=root)
    except Exception:
        live_sids = frozenset()
        live_ok = False

    # Hoisted once per call rather than
    # per-sid (bash re-reads epoch per sid); skew is sub-millisecond across
    # the loop, far below the 30-minute backstop window -- intentional.
    now = time.time()
    try:
        entries = os.listdir(sess_dir)
    except OSError:
        return []

    peers: List[Tuple[str, Optional[FrozenSet[str]]]] = []
    for sid in entries:
        if sid in (".archive", ".agents"):
            continue
        if cur_sid and sid == cur_sid:
            continue
        sid_dir = os.path.join(sess_dir, sid)
        if not os.path.isdir(sid_dir):
            continue

        meta_path = os.path.join(sid_dir, "meta.json")
        # A raising live_session_ids call
        # must degrade EVERY sid (covered or not) to the mtime backstop, per
        # this function's own docstring; gating solely on meta.json presence
        # silently reopened a false-allow for covered sids when the try/except
        # above caught an exception.
        canon_covers = live_ok and os.path.isfile(meta_path)
        if canon_covers:
            if sid not in live_sids:
                continue  # canonical says dead -> not contested
            # canonical says live -> contested regardless of mtime; fall
            # through to the touched.txt path-match below (no mtime check).
        else:
            # Degradation backstop: sid unseen by canonical liveness.
            # AC6/C5 -- repointed onto `liveness.newest_record_mtime`, the
            # single shared recency policy (C3 brief), rather than a
            # hardcoded `touched.txt` isfile+mtime probe. Post-cutover, a
            # session writing only `touch-record.jsonl` (no `touched.txt`)
            # must still be found live by this backstop -- the old literal
            # probe treated that sid as UNCLAIMED (fail-open on this
            # destructive guard), which is the C7b failure class arriving
            # from an mtime probe instead of a content read.
            #
            # Lazy, per-call import, mirroring the `live_ok` guard above: an
            # ImportError (or any other exception) here must degrade
            # fail-CLOSED -- fall through as contested -- never silently
            # `continue` past a genuine live peer because the session
            # package failed to import.
            try:
                from coordinator_core.session.liveness import newest_record_mtime

                mtime = newest_record_mtime(sid_dir)
            except Exception:
                mtime = _UNKNOWN_MTIME
            if mtime is None:
                continue
            if mtime is not _UNKNOWN_MTIME and now - mtime > 1800:
                continue

        # NEGATIVE SPEC -- do NOT restore the legacy AC21 claim union here on
        # the shape of the 2026-08-03 fail-open. That restoration was correct
        # while a live writer still emitted the old dialect; no writer can
        # emit that dialect now, so a restored union would read a corpus that cannot grow, and would
        # re-admit the legacy PARSER this seam exists to retire. If a legacy
        # writer ever reappears, the defect is the writer.
        try:
            from coordinator_core.session.touch_record import (
                project_live_claims,
                sink_path,
            )

            projection = project_live_claims(sink_path(sid_dir), cwd=root)
            claimed = None if projection.degraded else frozenset(projection.claims)
        except Exception:
            claimed = None
        peers.append((sid, claimed))
        if claimed is None:
            break
    return peers
