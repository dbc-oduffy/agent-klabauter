"""
coordinator_core.ops.ceremony.commit_v2 -- JSON-RPC "ceremony.commit_v2" op.

Purpose: a fresh dispatchable identity over the 694 measured, zero-spawn lines
in `coordinator_core/git/commit.py` (`commit_paths`) and
`coordinator_core/git/index_write.py` (`splice_index`, called internally by
`commit_paths`). `ceremony.commit` is DEAD (`coordinator_core/op_budget_suspension.py`) and
ITS NAME STAYS DEAD: this op is a fresh identity, ONCE, so every guard, budget
row and test fixture keyed to the old name is unambiguous about which op it
describes. Do not resurrect "ceremony.commit" for this handler or any other.

Handler shape: a thin envelope over `commit.commit_paths`. It does NOT import
`run_commit_pipeline`, and does NOT import anything from `commit_pipeline.py` or `git_native.py` --
those two modules are the 11,015-line surface this op exists to make
un-necessary, and importing from them here would make the v2 a second path
into the same pipeline rather than a replacement for it
(docs/plans/2026-08-27-something-must-commit-ceremony-commit-v2.md, C3 body).

Keying scope: common_dir; the worktree derives from `main_worktree_root(repo_root)`.
`params.repo_root` is the optional D3 consistency assertion only
(`check_repo_root`), never the worktree-resolution source.

The handler supplies `blob_fallback` (`commit.hash_worktree_blobs_via_spawn`, not
`git_native.py`'s `_hash_worktree_blobs`, barred below) so an `eol=crlf`-pinned
path carrying CR bytes lands via ONE batched `git hash-object -w --stdin-paths`
spawn per commit rather than propagating as a structured `FilterUnsupported`. A refusal `commit_paths` cannot
resolve even with the fallback (the fallback itself fails, or returns no sha
for a path) still propagates as a structured error, unmodified in substance
-- this handler does not catch, retry, or widen it.

Negative-spec (hard-won, restated for this row):
  - Does NOT import `coordinator_core.ops.ceremony.commit_pipeline` or
    `coordinator_core.ops.ceremony.git_native` in any form -- not
    `run_commit_pipeline`, not a helper, not a type. If the handler needs
    something those modules have, it is restated in `git/`, small, or it does
    not come (C3 body, verbatim).
  - Does NOT use the name "ceremony.commit" anywhere -- registry key,
    docstring, error message, or test fixture. That identity is dead and
    stays dead.
  - Does NOT catch `CommitRefused`/`FilterUnsupported` and retry, guess, or
    widen scope -- a refusal from `commit_paths` is returned as a structured
    error, unmodified in substance, so the caller sees exactly why nothing
    was written. No signing-shaped carve-out: `commit_paths` never raises over a signing failure; a
    broken signing setup lands the commit unsigned and reports `CommitOutcome.sign_warning`.
  - Does NOT use `params.repo_root` as the worktree-resolution source (D3:
    socket-authoritative common_dir only).
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
import time
from pathlib import Path
from typing import Callable, NamedTuple, Optional, Sequence, cast

from coordinator_core.git.commit import (
    CommitOutcome,
    BlobDriftRefused,
    CommitRefused,
    NothingToCommit,
    FilterUnsupported,
    commit_paths,
    hash_worktree_blobs_via_spawn,
    _index_key,
)
from coordinator_core.git.commit_trailers import (
    _UUID_RE,
    apply_missing_trailers,
    message_missing_subject,
)
from coordinator_core.git.commit import partition_declared_deletions
from coordinator_core.git.run import run_git
from coordinator_core.git import checkpoint_guard
from coordinator_core.git.git_state import head_sha
from coordinator_core.git.git_index import IndexParseError, parse_index_identity
from coordinator_core.git.index_write import IndexStaleAfterCommit
from coordinator_core.git.eol_declared import (
    find_declared_eol_drift,
    repair_declared_eol_drift,
)
from functools import partial
from coordinator_core.git.commit_walk import commit_meta
from coordinator_core.git.git_dir import resolve_git_common_dir, resolve_git_dir
from coordinator_core.git.main_commit_policy import main_commit_refusal
from coordinator_core.git.git_objects import _OBJECT_CACHE, _read_object
from coordinator_core.git.git_state import read_tree_spine
from coordinator_core.authoring_leaks import leak_gate
from coordinator_core.ipc import register_op
from coordinator_core.ops.ceremony.commit_gates import (
    abs_path_citation_gate,
    attribution_gate,
    carry_gate,
    residue_gate,
    split_process_paths,
    _PROCESS_PREFIXES,
    claude_md_budget_gate,
    declared_deletion_gate,
    files_present,
    GateOutcome,
    import_closure_gate,
    landed_names_gate,
    machine_path_leak_gate,
    merge_parent_identical_paths,
    op_scope_coverage_gate,
    registration_quad_gate,
    reparse_advisory_gate,
    scratch_input_advisory_gate,
    scratch_citation_gate,
)
from coordinator_core.ops.ceremony.commit_admission import (
    derived_artifact_admission_refusal,
    publish_allowlist_drift_refusal,
    skill_weight_check_worktree,
    worktree_assembled,
)
from coordinator_core.ops.ceremony import governed_by
from coordinator_core.ops.ceremony.commit_source import post_commit_reader
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.session import claim_index as session_claim_index
from coordinator_core.session import core as session_core
from coordinator_core.session import liveness as session_liveness
from coordinator_core.session import scope as session_scope
from coordinator_core.session import touch_record
from coordinator_core import dispatch_abandon
from coordinator_core.warm import dispatch_fence
from coordinator_core.ops.dispatch_emit import land_intent
from coordinator_core.ops.ceremony.commit_v2_phases import PhaseLedger
from coordinator_core.telemetry import spawn_counter


def detect_class_transition(old_source, new_source):
    """Lazy seam over `guard_class_relay.detect_class_transition`; loads `write_guards.engine`
    only when a guard module is in the landing."""
    from coordinator_core.write_guards.guard_class_relay import detect_class_transition as _impl

    return _impl(old_source, new_source)


def stage_class_transition_memo(entry, repo_root=None):
    """Lazy seam over `guard_class_relay.stage_class_transition_memo`."""
    from coordinator_core.write_guards.guard_class_relay import stage_class_transition_memo as _impl

    return _impl(entry, repo_root=repo_root)


#: Prefix filter for the guard-class-relay step: only paths under this directory can carry a
#: `write_guards` CLASS constant; no path under it means the step does no work.
_GUARD_MODULE_DIR = "coordinator_core/write_guards/"


def _guard_module_paths(paths: list, deleted_paths: list) -> list:
    """Guard-module `.py` paths present in either `paths` or `deleted_paths`,
    de-duplicated, order-preserving. A path under `_GUARD_MODULE_DIR` that is
    not `.py` (e.g. a stray non-source file) is not a guard module and is
    excluded -- `detect_class_transition` only has an opinion about source.
    """
    seen: dict = {}
    for p in list(paths) + list(deleted_paths):
        if p.startswith(_GUARD_MODULE_DIR) and p.endswith(".py"):
            seen.setdefault(p, None)
    return list(seen)


def _blob_source(
    spine: Optional[dict], common_dir: Path, path: str
) -> Optional[str]:
    """The decoded text of `path`'s blob per `spine` (a `read_tree_spine`
    result), or `None` when the path is absent from the spine (added/
    deleted wholesale), the blob is unreadable, or it is not valid UTF-8 --
    all three read as "no source to compare", matching
    `detect_class_transition`'s own "missing source is not a transition"
    posture. Never raises.
    """
    if spine is None:
        return None
    head_dir, _, head_name = path.rpartition("/")
    entry = spine.get(head_dir, {}).get(head_name)
    if entry is None:
        return None
    result = _read_object(common_dir, entry[1])
    if result is None:
        return None
    _otype, payload = result
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _pre_commit_guard_sources(worktree_root: Path, guard_paths: list) -> dict:
    """`{path: source_or_None}` for `guard_paths` as they stand at HEAD
    BEFORE `commit_paths` runs -- called from `_handler` prior to the
    `commit_paths` call, while HEAD still points at the pre-commit tree.
    Once `commit_paths` lands the commit, HEAD moves and `read_tree_spine`
    (HEAD-relative, no explicit-root parameter) can no longer see this
    state -- capturing it here is the only in-process route, and it is the
    SAME `read_tree_spine` call `commit_paths` itself makes at
    `commit.py:448` over (a superset of) these same paths, so the tree
    objects along this spine are already warm in `git_objects._OBJECT_CACHE`
    by the time `commit_paths` re-walks them a moment later (docs/research/
    spike-verdicts/2026-08-29-guard-class-relay-commit-seam.md Q4).

    Returns `{}` when `guard_paths` is empty (no read at all) or when
    `read_tree_spine` itself returns `None` (unreadable/corrupt HEAD tree --
    every path then reads as "no pre-commit source", never raises).
    """
    if not guard_paths:
        return {}
    common_dir = resolve_git_common_dir(worktree_root)
    spine = read_tree_spine(worktree_root, guard_paths)
    return {path: _blob_source(spine, common_dir, path) for path in guard_paths}


def _guard_class_relay_step(
    worktree_root: Path,
    guard_paths: list,
    pre_commit_sources: dict,
    committed_sha: str,
    repo_root: Optional[Path] = None,
) -> dict:
    """Runs AFTER `commit_paths` has already landed the commit -- this step
    cannot refuse, delay, or fail it (NEGATIVE SPEC, C2 body). Detects a
    `write_guards` module CLASS transition (hard-deny <-> advisory) across
    the commit just made, via C1's `detect_class_transition`
    (`write_guards/guard_class_relay.py`), and stages a memo for each
    detected transition via C3's `stage_class_transition_memo` (same
    module) -- an in-process `memo.draft`/`memo.compose` op call, never a
    subprocess.

    `pre_commit_sources` is `_pre_commit_guard_sources`'s result, captured BEFORE
    `commit_paths` ran. The "new" side reads the worktree: it holds what was just committed.

    Returns `{"transitions": [...], "skips": [...]}`, both possibly empty.
    A `transitions` entry is `{"module", "old_class", "new_class", "sha",
    "memo_staged", "memo_topic"}` -- the last two report
    `stage_class_transition_memo`'s outcome for that entry (memo_staged is
    True on a fresh stage OR an idempotent no-op re-stage; memo_topic is the
    composed topic slug). A per-transition emission failure never drops the
    detected transition itself -- it is recorded as a NAMED `skips` entry
    alongside it (C3 negative spec: "never raise" must not become "silently
    do nothing"). Any exception anywhere in this step (detection itself, not
    a single emission) is caught and degrades to one `skips` string -- this
    step never raises and never touches `committed`/`sha` in the caller's
    own result.
    """
    if not guard_paths:
        return {"transitions": [], "skips": []}

    transitions: list = []
    skips: list = []
    try:
        for path in guard_paths:
            old_source = pre_commit_sources.get(path)
            file_path = worktree_root / path
            try:
                new_source: Optional[str] = file_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                new_source = None
            transition = detect_class_transition(old_source, new_source)
            if transition is not None:
                old_class, new_class = transition
                entry = {
                    "module": path,
                    "old_class": old_class,
                    "new_class": new_class,
                    "sha": committed_sha,
                }
                transitions.append(entry)
                # Emission failure is NAMED, never swallowed -- but scoped to THIS transition's
                # try/except so one bad emission does not stop the loop staging the rest.
                try:
                    emission = stage_class_transition_memo(
                        entry, repo_root=repo_root
                    )
                except Exception as exc:  # noqa: BLE001 -- never raise
                    emission = {
                        "staged": False, "topic": None,
                        "reason": f"stage_class_transition_memo raised: {exc!r}",
                    }
                entry["memo_staged"] = emission.get("staged")
                entry["memo_topic"] = emission.get("topic")
                if not emission.get("staged"):
                    skips.append(
                        f"skip: guard_class_relay memo emission for "
                        f"{path!r}: {emission.get('reason')}"
                    )
    except Exception as exc:  # noqa: BLE001 -- never raise (negative spec)
        skips.append(f"skip: guard_class_relay step: {exc!r}")

    return {"transitions": transitions, "skips": skips}


def _release_committed_claims_step(
    worktree_root: Path, released: list[str], sha: Optional[str] = None
) -> Optional[str]:
    """Runs AFTER `commit_paths` has already landed the commit -- like
    `_guard_class_relay_step`, this step cannot refuse, delay, or fail it
    (NEGATIVE SPEC). Past the land_run deadline it skips the release, records (sid, sha, paths)
    via `deferred_release.record` for the session's next op or Stop to drain, and returns the
    note naming the leg; a recording failure is swallowed.

    `sid` comes from `session_core.resolve_session_id`, which can resolve to the SPAWNING
    session inside the resident warm server rather than the true caller.
    """
    if not released:
        return None
    from coordinator_core.ops.dispatch_emit import land_deadline

    if land_deadline.expired():
        try:
            from coordinator_core.session import deferred_release

            deferred_release.record(
                session_core.resolve_session_id(str(worktree_root)), str(worktree_root), sha, released
            )
        except Exception:  # noqa: BLE001 -- never raise (negative spec)
            pass
        return (
            "land-deadline: leg commit_v2._release_committed_claims_step skipped past the land_run "
            "budget; release deferred to the next op"
        )
    session_scope.release_committed_claims_or_retain(
        worktree_root,
        released,
        session_core.resolve_session_id(str(worktree_root)),
        "commit_v2",
    )
    return None


#: Body line naming a live peer's write-claimed path this commit carried, so history carries
#: the fact for the peer. A body line, not a trailer: a new trailer key is a contract bump.
ABSORBED_PEER_CLAIM_PREFIX = "Absorbed-Peer-Claim"


def _disclose_peer_holds(message: str, peer_holds: list) -> str:
    """Insert one disclosure line per live peer hold after the subject
    paragraph, so any trailer block stays last."""
    if not peer_holds:
        return message
    lines = "\n".join(f"{ABSORBED_PEER_CLAIM_PREFIX} {sid} {path}" for path, sid in peer_holds)
    head, sep, rest = message.partition("\n\n")
    if not sep:
        return f"{message.rstrip(chr(10))}\n\n{lines}\n"
    return f"{head}\n\n{lines}\n\n{rest}"


def _disclose_gone_deletions(message: str, gone: list) -> str:
    """A `Removes:` line per path `gone_tracked_as_deleted` reclassified.

    The message is composed before anyone knows which declared paths were deleted, and the
    undeclared-staged-deletion check reads it."""
    if not gone:
        return message
    lines = "\n".join(f"Removes: {path}" for path in gone)
    head, sep, rest = message.partition("\n\n")
    if not sep:
        return f"{message.rstrip(chr(10))}\n\n{lines}\n"
    return f"{head}\n\n{lines}\n\n{rest}"


def _lineage_self_sids(worktree_root: Path, own_sid: Optional[str]) -> frozenset:
    """Sessions that are ``own_sid``'s own predecessors: the authors (and their direct predecessors'
    authors) of every handoff baton ``own_sid`` holds a claim on, per the baton frontmatter.
    Read from the engine's claim and baton records only; never raises; empty when no record links."""
    if not own_sid:
        return frozenset()
    try:
        from coordinator_core.session import claims as session_claims, record_homes

        matches, _errors = session_claims.list_claims_by_session_checked(
            own_sid, str(worktree_root), classes=("handoff-claims",)
        )
        if not matches:
            return frozenset()
        from coordinator_core import pickup_brief  # cold import; paid only when a baton is claimed

        related: set = set()
        for _class, basename in matches:
            try:
                artifact = pickup_brief.resolve_artifact(f"{record_homes.home_rel('handoffs')}/{basename}", worktree_root)
                text = (worktree_root / artifact["path"]).read_text(encoding="utf-8", errors="replace")
                fm = pickup_brief._read_fm_dict(text)
                related |= set(pickup_brief._lineage_related_sessions(worktree_root, fm))
            except Exception:  # noqa: BLE001 -- one unreadable baton never hides the rest
                continue
        related.discard(own_sid)
        return frozenset(related)
    except Exception:  # noqa: BLE001 -- lineage is a refinement; never refuse the commit
        return frozenset()


def _peer_claim_warnings(
    worktree_root: Path, paths: list, peer_holds: Optional[list] = None,
    own_sid: Optional[str] = None, abandoned_holds: Optional[list] = None,
) -> list:
    """One batched ``claim_index.lookup(paths)`` plus a liveness check on each non-self claimant.
    Reports a live peer's hold; never refuses, never spawns, never raises: a lookup failure or
    ``UNANSWERABLE`` entry degrades to a "claim state indeterminate" warning.
    A claimant ``session_abandoned`` reads idle joins ``abandoned_holds`` (when given), not
    ``peer_holds``. ``own_sid`` (opt-in) names the caller's session.
    """
    if not paths:
        return []

    if own_sid is None:
        try:
            own_sid = session_core.resolve_session_id(str(worktree_root))
        except Exception:
            own_sid = None

    try:
        lookup_result = session_claim_index.lookup(list(paths), cwd=str(worktree_root))
    except Exception as exc:  # noqa: BLE001 -- never refuse the commit
        return [f"claim state indeterminate ({exc!r})"]

    self_sids = _lineage_self_sids(worktree_root, own_sid) | {own_sid}
    warnings: list = []
    verdicts: dict = {}

    def _verdict(sid: str) -> Optional[tuple]:
        """(live, abandoned) for ``sid``, computed once; None when liveness raised."""
        if sid not in verdicts:
            try:
                live = session_liveness.session_live(sid, str(worktree_root))
                abandoned = False
                if live:
                    try:
                        abandoned = session_liveness.session_abandoned(sid, str(worktree_root))
                    except Exception:  # noqa: BLE001 -- see docstring
                        abandoned = False
                verdicts[sid] = (live, abandoned)
            except Exception:  # noqa: BLE001 -- see docstring
                verdicts[sid] = None
        return verdicts[sid]

    for path in paths:
        claimants = lookup_result.get(path, [])
        if session_claim_index.UNANSWERABLE in claimants:
            warnings.append(f"claim state indeterminate for {path!r}")
            continue
        kinds = (lookup_result.recorded_kind or {}).get(path, {})
        for sid in claimants:
            if sid in self_sids or not touch_record.kind_blocks_a_peer_commit(kinds.get(sid)):
                continue
            verdict = _verdict(sid)
            if verdict is None:
                warnings.append(f"claim state indeterminate for {path!r}")
                continue
            live, abandoned = verdict
            if live:
                if abandoned:
                    if abandoned_holds is not None:
                        abandoned_holds.append((path, sid))
                    warnings.append(
                        f"{path!r} is held by session {sid!r}, live but idle here past the "
                        "abandonment window -- claim released, committed"
                    )
                    continue
                if peer_holds is not None:
                    peer_holds.append((path, sid))
                warnings.append(
                    f"{path!r} is held by live peer session {sid!r} -- "
                    "committed anyway"
                )
    return warnings


def _landed_text(read_source: Callable[[str], Optional[bytes]]) -> Callable[[str], Optional[str]]:
    """Decoded landed bytes for `read_source`; None when absent or not UTF-8 (a detector then sees the path as absent, not as the worktree copy)."""
    def read(rel: str) -> Optional[str]:
        data = read_source(rel)
        if data is None:
            return None
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None
    return read


def _read_worktree_bytes(root: str, rel: str) -> Optional[bytes]:
    """Bytes of `root/rel`, None when unreadable; one open and one read for a file under 64 KiB."""
    try:
        fd = os.open(os.path.join(root, rel), os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except (OSError, ValueError):
        return None
    try:
        data = os.read(fd, 65536)
        if len(data) < 65536:
            return data
        chunks = [data]
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)


def _worktree_landed_text(
    root: Path, read_source: Callable[[str], Optional[bytes]], off_source: set,
) -> Callable[[str], Optional[str]]:
    """Landed text for a path whose landed bytes ARE its worktree bytes, read from the landing's
    memoised `read_source` with the newline translation `Path.read_text` applies; a path in
    `off_source` (declared removed, so absent from the landed tree) keeps its worktree read."""
    from coordinator_core.authoring_leaks.import_closure import read_text

    def read(rel: str) -> Optional[str]:
        if rel.replace("\\", "/") in off_source:
            return read_text(root / rel)
        data = read_source(rel)
        if data is None:
            return None
        try:
            return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeDecodeError:
            return None
    return read


def state_blob_gate(
    worktree_root: Path,
    gate_paths: Sequence[str],
    read_source: Callable[[str], Optional[bytes]],
    deleted_paths: Sequence[str] = (),
    grandfathered: Optional[list] = None,
) -> GateOutcome:
    """Refuse a commit landing a binary or oversize `state/` blob; `deleted_paths` are excluded. In-process, no spawn.

    An oversize blob no larger than the blob tracked at HEAD is admitted and its path appended to `grandfathered`.
    On a merge commit a path whose blob oid equals its blob at HEAD or MERGE_HEAD is not judged, at any size.
    """
    from coordinator_core.git.git_objects import read_object_header
    from coordinator_core.git.git_state import head_blobs
    from coordinator_core.ops.state_commit_policy import STATE_BLOB_REMEDY, STATE_PREFIX, state_blob_violations

    gone = {p.replace("\\", "/") for p in deleted_paths}
    landed = [
        p for p in gate_paths
        if p.replace("\\", "/") not in gone and p.replace("\\", "/").lstrip("/").startswith(STATE_PREFIX)
    ]
    if landed:
        unchanged = merge_parent_identical_paths(worktree_root, landed, read_source)
        landed = [p for p in landed if p not in unchanged]
    if not landed:
        return GateOutcome(passed=True, skipped=True, diagnostics=[])
    def head_size(rel: str) -> Optional[int]:
        try:
            entry = head_blobs(worktree_root, [rel]).get(rel)
            if entry is None:
                return None
            header = read_object_header(resolve_git_common_dir(worktree_root), entry[1])
        except Exception:  # noqa: BLE001 -- an unreadable HEAD blob grandfathers nothing
            return None
        return header[1] if header is not None and header[0] == "blob" else None

    found = state_blob_violations(landed, read_source, head_size=head_size, grandfathered=grandfathered)
    if found:
        # Joined to the first line: the caller shows only the first five diagnostics.
        found = [f"{found[0]}. {STATE_BLOB_REMEDY}", *found[1:]]
    return GateOutcome(passed=not found, skipped=False, diagnostics=found)


def _gate_row(name: str, passed: bool, mark: tuple) -> dict:
    """One gate-check report row: verdict, process/wall ms, spawns since `mark` (cpu, spawns, perf)."""
    return {
        "gate": name,
        "passed": bool(passed),
        "process_ms": round((time.process_time() - mark[0]) * 1000.0, 3),
        "wall_ms": round((time.perf_counter() - mark[2]) * 1000.0, 3),
        "spawns": spawn_counter.spawn_count() - mark[1],
    }


def _pre_commit_gates(
    worktree_root: Path,
    paths: list,
    deleted_paths: list,
    read_source: Callable[[str], Optional[bytes]],
    prefer_staged: Sequence[str] = (),
    deliberate_stage: bool = False,
    advisories: Optional[list] = None,
    known_present: Optional[set] = None,
    fast_worktree_read: bool = False,
    supplied_blobs: Sequence[str] = (),
    grandfathered: Optional[list] = None,
    report: Optional[list] = None,
) -> Optional[str]:
    """Run the gates `run_commit_pipeline` ran before landing, returning a
    refusal string or None. TWO of its four, and the omissions are the point.

    Runs now, in order: `declared_deletion_gate`, `carry_gate`, `residue_gate`,
    `op_scope_coverage_gate`, `leak_gate`, `registration_quad_gate`,
    `claude_md_budget_gate`, `machine_path_leak_gate`, `abs_path_citation_gate`, `state_blob_gate`, `reparse_advisory_gate`, `scratch_input_advisory_gate`, `scratch_citation_gate`, `import_closure_gate`, `landed_names_gate`, `attribution_gate`.
    `read_source` is the post-commit reader (`commit_source.post_commit_reader`): every gate
    handed it judges the tree this commit lands, never the worktree or the index.

    `run_commit_pipeline` ran four; C3 repointed every caller onto this op,
    which ran none, and the resulting capability drop was filed as a P1
    (`the-commit-v2-route-runs-none-of-the-fou`). The spike that P1 asked for
    measured all four in this exact call shape:
    docs/research/spike-verdicts/2026-08-30-what-the-four-commit-gates-actually-cost.md.
    All four together cost 71.6ms at one path and 99.0ms at 35, with ZERO
    process spawns, so the budget objection the P1 anticipated never applied --
    the brightline is about process creation, and these create none.

    WHY `deletion_block_gate` IS NOT HERE, and it is not an oversight or a
    budget call. It is the cheapest of the four to justify dropping and the
    most expensive mistake to include. Its Assertion-3 refuses a commit whose
    IN-SCOPE staged deletions are not accounted for by a "Step 2.67" block in
    the commit body -- a `workstream-complete` CEREMONY convention, not a
    general commit convention. `run_commit_pipeline` was the ceremony
    committer and could assume it; `ceremony.commit_v2` is the general
    committer every session and the dispatchable `git-commit-agent` route
    through, and cannot. Measured against this repo's own history before
    wiring: 346 of the last 400 commits delete a path and NONE carries a Step
    2.67 block, so reinstating it here would have refused roughly 86% of this
    repo's commits across every concurrent session. Verified it genuinely
    fires rather than no-oping in this shape -- a staged deletion in scope
    with an ordinary message returns passed=False -- so this is a real
    exclusion, not a gate that would have sat inert.

    That check still HAS a live home on the ceremony path it was written for:
    `commit_gates.main()`, reached by
    `coordinator/bin/check-workstream-complete-deletion-blocks`. What it lost
    in the repoint was an in-commit caller on the ceremony route, and putting
    it on the general route is not the way to give it one back.

    Deletion accountability itself is NOT skipped, though -- it is covered by
    a DIFFERENT oracle, `declared_deletion_gate` (docs/plans/2026-08-30-
    deletion-accountability-without-the-cere.md), called explicitly below
    rather than through the loop. `commit_v2` receives `params.deleted_paths`
    as a structured declaration of what this commit removes -- a parameter
    the ceremony committer never had, which is exactly why the ceremony gate
    had to parse the commit body instead. The new gate compares that
    declaration against staged reality directly: every in-scope staged
    deletion must appear in `deleted_paths`, no prose required. So the ~86%
    figure above stays true of `deletion_block_gate` specifically -- its
    prose-body oracle is still the wrong shape for this route -- but the gap
    it left, an undeclared deletion landing unnoticed, is now closed.

    WHY `dirty_tree_gate` IS NOT HERE EITHER, and this one is redundancy
    rather than blast radius. DR-227's vacuity argument already proves that
    for a SCOPED caller the only case-(c) member reachable at all is an
    unstaged deletion -- an in-scope path with an index entry whose worktree
    file has vacated. Through THIS op that path does not survive to the gate:
    `commit_paths` reads every non-deleted member's bytes to build the tree
    and refuses before anything lands. The axis is already covered, louder
    and earlier, by the committer itself.

    QUOTE THE MESSAGE FROM THE RAISE SITE, NOT FROM HERE. This paragraph
    used to say the refusal reads `cannot read <path>`, which stopped being
    true at `62fe8736d1`: a named path that git still tracks and the
    worktree no longer has now refuses with "<path> is gone from the
    worktree but still tracked -- pass it in `deleted_paths` to commit the
    deletion", and only a path git does not track falls through to the
    errno-shaped `cannot read`. The stale quote cost a real reader real
    time -- coordinator-content-repo-em read it on 2026-08-31 while verifying a cross-repo
    memo, concluded the refusal gave the caller no route, and filed an ask
    for a fix that had landed in the very tree they were reading. A
    docstring that quotes a message verbatim is a copy that goes stale
    silently; `coordinator_core/git/commit.py::commit_paths` is the
    authority.

    It is also the one that could not be made cheap. Its scoped branch calls
    `read_index` unscoped -- 35.16ms of the ~40ms it costs -- and the obvious
    swap to `parse_index_identity` (1.95-3.91ms, and what `commit_paths`
    already uses) does NOT preserve behaviour: `read_index` raises
    `IndexParseError` on an unmerged index and `parse_index_identity` raises
    it too unless handed `unmerged_out`; a swap that passed `unmerged_out`
    would silently turn a mid-merge-conflict refusal into a
    pass -- the exact regression this gate's own F1 code-review finding
    exists to prevent. Reinstating it as written would also put this op over
    `PROCESS_TIME_TARGET_MS` (50.0), the standing budget its own gate asserts.

    `carry_gate` and `op_scope_coverage_gate` are free (zero spawns) and catch two things
    nothing else on this route catches: a staged handoff whose `carried_items` declare
    undeclared state, and a registry-map change registering an op with no scope coverage.

    `leak_gate` (`coordinator_core/authoring_leaks`) runs every detector in
    `authoring_leaks.WIRED_DETECTORS` over one shared `HeadView`, with zero spawns; a
    detector that fails to import or raises refuses the commit.
    """
    gate_paths = list(paths) + list(deleted_paths)
    if not gate_paths:
        return None

    from coordinator_core.ops.dispatch_emit import land_deadline

    # `declared_deletion_gate` takes the declaration the other gates do not, so it runs outside the
    # `(name, gate)` loop, explicitly and BEFORE `commit_paths`: a refusal after the commit is none.
    mark = (time.process_time(), spawn_counter.spawn_count(), time.perf_counter())
    land_deadline.mark("commit_gates.declared_deletion_gate")
    deletion_outcome = declared_deletion_gate(
        worktree_root, gate_paths, deleted_paths,
        known_present={p.replace("\\", "/") for p in known_present} if known_present else None,
    )
    if report is not None:
        report.append(_gate_row("declared_deletion_gate", deletion_outcome.passed, mark))
    if not deletion_outcome.passed:
        land_deadline.mark("commit_v2.after_gates")
        return "declared_deletion_gate: " + "; ".join(deletion_outcome.diagnostics[:5])

    # One read per landed path for every gate that judges landed bytes. With `fast_worktree_read`
    # (the caller's `read_source` is `commit_source.post_commit_reader`), a path landing its worktree
    # bytes (declared, not removed, not staged-preferred) is read here without the pathlib and
    # buffered-IO layers; every other path asks the reader.
    landed: dict = {}
    source = read_source
    worktree_landed = None if deliberate_stage or not fast_worktree_read else {
        p.replace("\\", "/") for p in paths
    } - {p.replace("\\", "/") for p in (*deleted_paths, *prefer_staged, *supplied_blobs)}
    root_str = os.fspath(worktree_root)

    def read_source(rel: str) -> Optional[bytes]:
        if rel not in landed:
            key = rel.replace("\\", "/")
            if worktree_landed is not None and key in worktree_landed:
                landed[rel] = _read_worktree_bytes(root_str, key)
            else:
                landed[rel] = source(rel)
        return landed[rel]

    # Named explicitly rather than read off `gate.__name__`: a wrapped gate would report `<lambda>`.
    for name, gate in (
        ("carry_gate", carry_gate),
        ("residue_gate", residue_gate),
        ("op_scope_coverage_gate", partial(op_scope_coverage_gate, read_source=read_source)),
        ("leak_gate", partial(leak_gate, landed_text=(
            _landed_text(read_source) if prefer_staged or deliberate_stage
            else _worktree_landed_text(
                worktree_root, read_source, {p.replace("\\", "/") for p in deleted_paths},
            )
        ))),
        ("registration_quad_gate", partial(registration_quad_gate, read_source=read_source)),
        ("claude_md_budget_gate", partial(claude_md_budget_gate, read_source=read_source)),
        ("machine_path_leak_gate", partial(machine_path_leak_gate, read_source=read_source)),
        ("abs_path_citation_gate", partial(abs_path_citation_gate, read_source=read_source)),
        ("state_blob_gate", partial(
            state_blob_gate, read_source=read_source, deleted_paths=deleted_paths,
            grandfathered=grandfathered,
        )),
        ("reparse_advisory_gate", reparse_advisory_gate),
        ("scratch_input_advisory_gate", partial(scratch_input_advisory_gate, read_source=read_source)),
        ("scratch_citation_gate", partial(scratch_citation_gate, read_source=read_source)),
        ("import_closure_gate", partial(import_closure_gate, read_source=read_source)),
        ("landed_names_gate", partial(landed_names_gate, read_source=read_source)),
        ("attribution_gate", partial(
            attribution_gate, vacated=deleted_paths,
            prefer_staged=prefer_staged, deliberate_stage=deliberate_stage,
            read_source=read_source,
        )),
    ):
        mark = (time.process_time(), spawn_counter.spawn_count(), time.perf_counter())
        land_deadline.mark(f"commit_gates.{name}")
        outcome = gate(worktree_root, gate_paths)
        if report is not None:
            report.append(_gate_row(name, outcome.passed, mark))
        # A failing gate's diagnostics go to its refusal, never to advisories.
        if name in (
            "reparse_advisory_gate", "scratch_input_advisory_gate", "scratch_citation_gate", "landed_names_gate",
            "import_closure_gate",
        ) and advisories is not None and (name == "reparse_advisory_gate" or outcome.passed):
            advisories.extend(outcome.diagnostics)
        if not outcome.passed:
            land_deadline.mark("commit_v2.after_gates")
            shown = (
                outcome.diagnostics if name == "attribution_gate"
                else outcome.diagnostics[:5]
            )
            return f"{name}: " + "; ".join(shown)

    land_deadline.mark("commit_v2.after_gates")
    return None


def _expand_untracked_dirs(worktree_root: Path, untracked: list) -> list:
    dirs = [
        p for p in untracked
        if p.endswith(("/", "\\")) or (worktree_root / p).is_dir()
    ]
    if not dirs:
        return untracked
    # Per-use spawn: runs only for a declared untracked directory (never on the terminal_commit
    # path); one batched spawn, since the HEAD tree under a directory has no in-process reader here.
    result = run_git(
        ["-C", str(worktree_root), "--no-optional-locks", "ls-tree", "-r", "-z",
         "--name-only", "HEAD", "--", *[d.replace("\\", "/") for d in dirs]]
    )
    if result.timed_out or result.returncode != 0:
        return untracked
    expanded = [p for p in result.stdout.split("\0") if p]
    dir_set = set(dirs)
    return [p for p in untracked if p not in dir_set] + expanded


def _drop_missing(worktree_root: Path, paths: list) -> tuple:
    absent = [p for p in paths if not (worktree_root / p).exists()]
    if not absent:
        return list(paths), []
    partition = partition_declared_deletions(worktree_root, absent)
    if partition is None:
        return list(paths), []
    gone = set(partition[1])
    return [p for p in paths if p not in gone], [p for p in paths if p in gone]


def _index_classify(
    worktree_root: Path, paths: list, head_absent_out: Optional[set] = None, present_out: Optional[set] = None,
) -> tuple:
    """(kept, untracked, in_index): on-disk HEAD-tracked paths absent from the index move to
    untracked, so a `git rm --cached` lands. `in_index` is the on-disk members of `paths` the index
    holds, or None when unread; zero spawns, one scoped index walk; any read failure leaves `paths`
    as given. `head_absent_out`, when given, receives the on-disk members HEAD lacks (the one HEAD
    spine walk, shared with `_ignored_untracked`)."""
    on_disk = files_present(worktree_root, paths)
    present = [p for p in paths if p in on_disk]
    if present_out is not None:
        present_out.update(present)
    if not present:
        return list(paths), [], None
    try:
        partition = partition_declared_deletions(worktree_root, present)
        if partition is None:
            return list(paths), [], None
        if head_absent_out is not None:
            head_absent_out.update(partition[1])
        in_index = set(parse_index_identity(
            worktree_root, wanted={p.replace("\\", "/") for p in present}
        ))
    except Exception:  # noqa: BLE001
        return list(paths), [], None
    gone = {p for p in partition[0] if p.replace("\\", "/") not in in_index}
    return [p for p in paths if p not in gone], [p for p in paths if p in gone], in_index


def _checkpoint_symbol_refusal(
    worktree_root: Path, paths: list, deleted: list, blobs: dict
) -> Optional[str]:
    """Refusal text when the bytes a checkpoint commits remove a symbol an outside caller uses."""
    py_paths = [p for p in [*paths, *deleted] if p.endswith(".py")]
    if not py_paths:
        return None
    from coordinator_core.git.checkpoint_symbols import removed_symbol_refusal
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.git_state import head_blobs

    common = resolve_git_common_dir(worktree_root)
    head: dict = {}
    for path, (_mode, sha) in head_blobs(worktree_root, py_paths).items():
        got = read_object(common, sha)
        head[path.replace("\\", "/")] = got[1] if got else None
    staged: dict = {}
    for path in py_paths:
        key = path.replace("\\", "/")
        if path in deleted:
            staged[key] = None
        elif key in blobs:
            got = read_object(common, blobs[key])
            staged[key] = got[1] if got else None
        else:
            try:
                staged[key] = (worktree_root / path).read_bytes()
            except OSError:
                staged[key] = None
    return removed_symbol_refusal(worktree_root, staged, head)


def _paths_equal_to_head(worktree_root: Path, paths: Sequence[str]) -> set:
    """The `paths` whose worktree bytes are HEAD's own blob: nothing for a checkpoint to land or hold there.

    Fail-safe: a sha256 object-format repo, a clean/autocrlf filter or an unreadable HEAD makes a
    path read as changed, so the caller withholds it rather than landing it."""
    import hashlib

    from coordinator_core.git.git_state import head_blobs

    try:
        head = head_blobs(Path(worktree_root), [p.replace("\\", "/") for p in paths])
    except Exception:  # noqa: BLE001 -- unreadable HEAD: every path counts as changed
        return set()
    same: set = set()
    for p in paths:
        entry = head.get(p.replace("\\", "/"))
        try:
            data = (Path(worktree_root) / p).read_bytes()
        except OSError:
            continue
        if entry and hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == entry[1]:
            same.add(p)
    return same


def _checkpoint_import_refusal(
    worktree_root: Path, paths: list, deleted: list, untracked: list, blobs: dict
) -> Optional[str]:
    """Refusal text when a staged `.py` from-imports a `coordinator_core` name, or reads a
    `module.attr`, the would-be tree does not define; fails open when the resolver is absent or
    HEAD unresolvable."""
    staged_py = [p for p in [*paths, *untracked] if p.endswith(".py")]
    if not staged_py:
        return None
    head = head_sha(worktree_root)
    if not head:
        return None

    lib = Path(__file__).resolve().parents[3] / "coordinator" / "lib"
    if not (lib / "percolate" / "import_closure.py").is_file():
        return None
    if str(lib) not in sys.path:
        sys.path.insert(0, str(lib))
    from percolate.import_closure import (
        CommitReadError,
        find_would_be_tree_violations,
    )
    from coordinator_core.git.git_objects import read_object

    common = resolve_git_common_dir(worktree_root)
    overlay: dict = {}
    for path in staged_py:
        key = path.replace("\\", "/")
        if key in blobs:
            got = read_object(common, blobs[key])
            raw = got[1] if got else None
        else:
            try:
                raw = (worktree_root / path).read_bytes()
            except OSError:
                raw = None
        if raw is not None:
            overlay[key] = raw.decode("utf-8", "replace")
    for path in deleted:
        if path.endswith(".py"):
            overlay[path.replace("\\", "/")] = None

    def reader(sha: str):
        got = read_object(common, sha)
        return got[1] if got else None

    try:
        violations, attr_violations = find_would_be_tree_violations(worktree_root, head, overlay, reader)
    except CommitReadError:
        return None
    if not violations and not attr_violations:
        return None
    listed = "; ".join(
        ([f"{importer} imports {name}" for importer, name in violations]
         + [f"{importer} reads {name}" for importer, name in attr_violations])[:10]
    )
    return (
        f"checkpoint would land an import absent from the committed tree: {listed}. "
        "Stage the defining file or hunk in the same checkpoint."
    )


def _merge_side_paths(worktree_root: Path, declared: Sequence[str]) -> tuple:
    """`(present, gone)` merge-moved paths the caller did not declare and git resolved cleanly (not unmerged).

    Land them with the declared resolution; the pre-commit gates never see them. `([], [])` when no
    merge is in progress or its state is unreadable (the landing refuses on its own)."""
    from coordinator_core.git import merge_state

    try:
        state = merge_state.read_merge_state(worktree_root)
    except merge_state.MergeStateError:
        return [], []
    if state is None:
        return [], []
    named = {p.replace("\\", "/") for p in declared} | set(state.unmerged)
    present: list = []
    gone: list = []
    for p in state.merge_paths:
        if p in named:
            continue
        (present if (worktree_root / p).exists() else gone).append(p)
    return present, gone


def _split_gone_tracked(worktree_root: Path, paths: list) -> tuple:
    """(kept, deleted): `paths` entries absent from disk but tracked at HEAD move to
    `deleted`. Never raises; an unresolvable HEAD spine leaves `paths` untouched."""
    absent = [p for p in paths if not (worktree_root / p).exists()]
    if not absent:
        return list(paths), []
    partition = partition_declared_deletions(worktree_root, absent)
    if partition is None:
        return list(paths), []
    gone = set(partition[0])
    return [p for p in paths if p not in gone], [p for p in paths if p in gone]


def _ignored_untracked(worktree_root: Path, paths: list, head_absent: Optional[set] = None) -> list:
    """`paths` that are gitignored and untracked. `head_absent` is `_index_classify`'s HEAD-absent
    set for the same landing: it replaces the stat pass and HEAD spine walk here."""
    if head_absent is not None:
        candidates = [p for p in paths if p in head_absent]
    else:
        present = [p for p in paths if (worktree_root / p).is_file()]
        partition = partition_declared_deletions(worktree_root, present)
        if partition is None:
            return []
        candidates = partition[1]
    if not candidates:
        return []
    locally_ignored: set = set()
    if head_absent is not None:
        # The in-process matcher answers when it reproduces git's verdict; only a shape it declines
        # (`None`) still reaches the spawn. `head_absent` callers pass index-untracked paths, so no
        # tracked path (which check-ignore never reports) is judged here.
        from coordinator_core.git.ignore_match import IgnoreMatcher

        unresolved: list = []
        try:
            matcher = IgnoreMatcher(worktree_root)
        except Exception:  # noqa: BLE001 -- the spawn answers
            matcher = None
        for p in candidates:
            try:
                verdict = None if matcher is None else matcher.ignored(p.replace("\\", "/"), False)
            except Exception:  # noqa: BLE001
                verdict = None
            if verdict is None:
                unresolved.append(p)
            elif verdict:
                locally_ignored.add(p)
        if not unresolved:
            return [p for p in candidates if p in locally_ignored]
        decided = candidates
        candidates = unresolved
    else:
        decided = candidates
    # Per-use spawn: ignore rules (.gitignore stack, info/exclude, core.excludesFile) have no
    # in-process evaluator for every shape; one batched spawn for the candidates the matcher declined,
    # skipped when the caller supplies `ignored_untracked` (terminal_commit does, from its status snapshot).
    result = run_git(
        ["-C", str(worktree_root), "--no-optional-locks", "check-ignore", "-z", "--stdin"],
        input=b"\0".join(p.replace("\\", "/").encode("utf-8") for p in candidates),
        binary=True,
    )
    if result.timed_out or result.returncode not in (0, 1):
        return [p for p in decided if p in locally_ignored]
    ignored = {s.decode("utf-8", "surrogateescape") for s in result.stdout_bytes.split(b"\0") if s}
    return [p for p in decided if p in locally_ignored or p.replace("\\", "/") in ignored]


#: Retired carry params and the owner of the job each did: a true value refuses naming the owner.
_RETIRED_CARRY_PARAMS = {
    "carry_own_left_behind": "land own left-behind paths with own_carry.own_carry_params",
    "carry_stopped_runs": "dispatch.reap_abandoned_runs lands a stopped run's residue",
}


#: Every params key this op reads; any other key refuses `unknown-param` so a dropped key never
#: degrades to worktree bytes. `repo` is listed so its own refusal message fires.
_KNOWN_PARAMS = frozenset(
    {
        "repo", "repo_root", "paths", "deleted_paths", "untracked_paths", "message",
        "prefer_staged", "prefer_deliberate_stage", "allow_empty", "finish_merge", "session_id",
        "one_commit", "declared_reverts", "expected_blobs", "expected_content_sha256", "supplied_blobs",
        "skip_missing", "gone_tracked_as_deleted", "on_main_reason", "force_ignored",
        "drop_ignored", "ignored_untracked", "full_reply", "run_id", "blobs_from", "gate_check",
        *_RETIRED_CARRY_PARAMS,
    }
)


def _read_stored_object(common_dir: Path, sha: str):
    """`_read_object` that never trusts a cached miss: the object cache stores absence, and a
    blob written after an earlier refusal (a retry in the warm engine) must be seen."""
    found = _read_object(common_dir, sha)
    if found is None:
        _OBJECT_CACHE.pop((str(common_dir), sha.lower()), None)
        found = _read_object(common_dir, sha)
    return found


def _error(message: str, **extra: object) -> dict:
    """Build the structured-error result envelope for this op.

    Purpose: uniform fail-loud shape -- contract fields present with
    "committed" false and "sha" null, plus "error" naming what happened.
    """
    result: dict = {"committed": False, "sha": None, "error": message}
    result.update(extra)
    return result


_FENCED_MESSAGE = (
    "This dispatch was reported killed; its commit is refused. "
    "Read `warm.request_status`, then re-run the op."
)


def _fenced_error() -> dict:
    return _error(_FENCED_MESSAGE, refused="dispatch-fenced")


_RETRY_LANDED_WINDOW_COMMITS = 20
_RETRY_LANDED_WINDOW_SECS = 900  # a retry follows its timeout within seconds; bounds adopting an old commit


def _message_identity(text: str) -> list:
    return [
        ln.rstrip()
        for ln in text.splitlines()
        if ln.strip() and not ln.startswith(ABSORBED_PEER_CLAIM_PREFIX)
    ]


def _landed_by_predecessor(worktree_root: Path, message: str) -> Optional[str]:
    """Sha of a recent commit whose message equals `message`, else None; never raises."""
    want = _message_identity(message)
    try:
        # Per-use spawn: runs only after NothingToCommit (a retried landing), where one bounded
        # `git log` message read is the sole way to find the predecessor commit.
        result = run_git(
            ["log", f"-n{_RETRY_LANDED_WINDOW_COMMITS}", "--format=%x1e%H%x1f%ct%x1f%B", "HEAD"],
            cwd=str(worktree_root),
        )
    except Exception:  # noqa: BLE001 -- the plain refusal is the fallback
        return None
    if result.returncode != 0:
        return None
    now = time.time()
    for record in result.stdout.split("\x1e"):
        parts = record.split("\x1f", 2)
        if len(parts) != 3:
            continue
        sha, committed_at, body = parts
        try:
            age = now - int(committed_at)
        except ValueError:
            continue
        if age > _RETRY_LANDED_WINDOW_SECS:
            return None
        if _message_identity(body) == want:
            return sha.strip()
    return None


_PROCESS_SUBJECT_SUFFIX = " (process files)"


class _Landing(NamedTuple):
    """One `commit_paths` attempt. `error` is set on a refusal; `predecessor` names a recent
    commit carrying this exact message when the attempt found nothing left to commit."""

    outcome: Optional[CommitOutcome]
    stale_warning: Optional[str]
    stale_paths: list
    error: Optional[dict]
    predecessor: Optional[str]


def _process_message(message: str) -> str:
    """`message` with `_PROCESS_SUBJECT_SUFFIX` on its subject line; trailers untouched."""
    subject, sep, rest = message.partition("\n")
    return subject.rstrip() + _PROCESS_SUBJECT_SUFFIX + sep + rest


def _whole_deletion_refusal(worktree_root: Path, removed: list, message: str) -> Optional[str]:
    """`commit_paths`' undeclared-deletion refusal over both halves of a split call, or None.

    Only HEAD-tracked members count: a path HEAD never carried, or one an earlier half already
    removed, is not a deletion."""
    from coordinator_core.git import action_guard
    from coordinator_core.git.git_state import head_blobs

    norm = [p.replace("\\", "/") for p in removed]
    tracked = head_blobs(worktree_root, norm) if norm else {}
    try:
        action_guard.assert_no_undeclared_staged_deletion([p for p in norm if p in tracked], message)
    except CommitRefused as exc:
        return str(exc)
    return None


def _half_expectations(
    expected: dict, h_paths: list, half_index: int, mixed: bool, all_paths: list
) -> dict:
    """The expectation keys one commit half owns. A key in no half's paths goes to the first,
    where `commit_paths` refuses it as outside the pathspec."""
    if not mixed or not expected:
        return expected
    own = {p.replace("\\", "/") for p in h_paths}
    if half_index == 0:
        known = {p.replace("\\", "/") for p in all_paths}
        return {k: v for k, v in expected.items() if k in own or k not in known}
    return {k: v for k, v in expected.items() if k in own}


def _withheld_reasons(withheld: list, reasons: dict, site: str) -> dict:
    """`{posix path: reason}` for every path in `withheld`. A path with no recorded reason reads
    `unrecorded: <site>`, naming the emitter; only paths in `withheld` are keyed."""
    recorded = {str(p).replace("\\", "/"): r for p, r in reasons.items()}
    out: dict = {}
    for p in withheld:
        norm = str(p).replace("\\", "/")
        why = recorded.get(norm)
        out[norm] = why if isinstance(why, str) and why.strip() else f"unrecorded: {site}"
    return out


def _name_withheld(error: dict, withheld: list, reasons: dict) -> dict:
    """`error` naming each checkpoint-withheld path and why, when the landing found nothing to commit.

    Trap: the paths left after a withhold can all match HEAD while a withheld path is the real diff;
    a bare "already match HEAD" then reads as delivery to a caller that landed nothing.
    """
    if not (withheld and error.get("nothing_to_commit")):
        return error
    full = _withheld_reasons(withheld, reasons, "_name_withheld")
    named = "; ".join(f"{p}: {full[p.replace(chr(92), '/')]}" for p in withheld)
    return {
        **error,
        "error": f"{error.get('error', '')} Withheld from this checkpoint, still differing from HEAD: {named}",
        "checkpoint_withheld_paths": withheld,
        "checkpoint_withheld_reasons": full,
    }


def _journal_intent(worktree_root: Path, params: dict, message: str) -> None:
    """Write the keyed `safe_commit` land record once per op, carrying the op's params as the
    exact re-run and the message's `Attempt-Id:` trailer as the attribution key. A no-op for an
    unkeyed (cold) call, and for a call nested under another kind's record (a halted-record or
    landing commit), whose record this op never replaces."""
    held = land_intent.current()
    if held is not None and held[2].get("kind") != land_intent.KIND_SAFE_COMMIT:
        return
    land_intent.record(
        worktree_root,
        params,
        kind=land_intent.KIND_SAFE_COMMIT,
        retry_params=dict(params),
        attempt_id=land_intent.parse_attempt_id(message),
    )


def _holds_safe_commit_record() -> bool:
    """True when the record this process holds is a `safe_commit` one, so marking it is this op's to do."""
    held = land_intent.current()
    return held is not None and held[2].get("kind") == land_intent.KIND_SAFE_COMMIT


def _journal_committed(sha: Optional[str]) -> None:
    """Mark the held `safe_commit` record "committed"; a no-op for a cold call or another kind's record."""
    if _holds_safe_commit_record():
        land_intent.mark(land_intent.PHASE_COMMITTED, sha)


def _journal_committing(
    worktree_root: Path, paths: list, removed: list, expectations: dict, *, mixed: bool,
) -> None:
    """Mark the record "committing" with base = HEAD now and the value each landed path must hold.
    Reads HEAD only when a `safe_commit` record is held, so a cold call adds no work and a call
    nested under another kind's record leaves that record as its owner wrote it."""
    if not _holds_safe_commit_record():
        return
    supplied = {**expectations.get("expected_blobs", {}), **expectations.get("supplied_blobs", {})}
    digests = expectations.get("expected_content_sha256", {})
    wanted: dict = {}
    for path in paths:
        norm = path.replace("\\", "/")
        if supplied.get(norm):
            wanted[norm] = {"blob": supplied[norm]}
        elif digests.get(norm):
            wanted[norm] = {"sha256": digests[norm]}
    # A subset can match a peer's commit. The record has one blob map for the whole op.
    if mixed or len(wanted) != len(paths):
        wanted = {}
    else:
        wanted.update({path.replace("\\", "/"): None for path in removed})
    land_intent.mark(
        land_intent.PHASE_COMMITTING, base=head_sha(worktree_root, fresh=True), expected_blobs=wanted
    )


_ATLAS_FILE_INDEX = "docs/architecture/file-index.md"
_LOG = logging.getLogger(__name__)


class _AtlasRecount:
    """One landing's atlas recount: `prepare` before `commit_paths`, this object as its
    `derived_pages` hook, `settle` once it lands.

    `skip` is every path the whole call names; `paths` the ones this landing names.
    """

    def __init__(self, root: Path, skip: Sequence[str], paths: Sequence[str]) -> None:
        self.root = root
        self.skip = {p.replace("\\", "/") for p in skip}
        self.paths = [p.replace("\\", "/") for p in paths]
        self._reset()

    def _reset(self) -> None:
        self.parent_sha: Optional[str] = None
        self.added: list = []
        self.removed: list = []
        self.corrections = None
        self.failure = ""
        self.used = False

    def prepare(self, paths: Sequence[str], removing: Sequence[str], finish_merge: bool) -> None:
        """Recount against the HEAD seen now; all the listing this landing does happens here.
        Never raises."""
        from coordinator_core.cartography import atlas_catchup, atlas_freshness
        from coordinator_core.git.git_state import read_commit

        self._reset()
        try:
            if finish_merge and (resolve_git_dir(self.root) / "MERGE_HEAD").exists():
                return
            # fresh: a memo primed here would become `commit_paths`' own parent.
            parent = head_sha(self.root, fresh=True)
            if parent is None:
                return
            gone = [_index_key(self.root, p) for p in removing]
            named = [p for p in (_index_key(self.root, p) for p in paths) if p not in set(gone)]
            commit = read_commit(self.root, parent)
            spine = (
                read_tree_spine(self.root, [*named, *gone], root_tree_sha=commit.tree)
                if commit else None
            )
            if spine is None:
                self.parent_sha, self.failure = parent, "the atlas recount could not read HEAD"
                return

            def _in_head(p: str) -> bool:
                head_dir, _, head_name = p.rpartition("/")
                return head_name in spine.get(head_dir, {})

            added = [p for p in named if not _in_head(p)]
            removed = [p for p in gone if _in_head(p)]
            if not atlas_catchup.atlas_recount_needed(self.root, added, removed):
                return
            self.parent_sha, self.added, self.removed = parent, added, removed
            self.corrections = atlas_freshness.page_corrections(
                self.root, parent, added, removed, self.skip
            )
            if self.corrections is None:
                self.failure = "the atlas recount could not read the parent tree"
        except Exception as exc:  # noqa: BLE001 -- a recount never blocks a commit
            self.failure = f"{type(exc).__name__}: {exc}"[:300]
            _LOG.warning("atlas recount failed for %s", self.root, exc_info=True)

    def __call__(self, parent_sha: str, added: Sequence[str], removed: Sequence[str]) -> dict:
        # A count taken on another parent or another change is dropped, never retaken.
        self.used = parent_sha == self.parent_sha and (
            bool(self.failure)
            or (set(added) == set(self.added) and set(removed) == set(self.removed))
        )
        if not self.used or self.corrections is None:
            return {}
        return self.corrections.pages

    def settle(self, sha: str, derived: Sequence[str]) -> None:
        """Record the acted facts and settle the queue for landed `sha`; a no-op, leaving the
        commit to catch-up, when this landing did not use a recount. Never raises."""
        unplaced = self.parent_sha is None and bool(self.failure)
        if not (self.used or unplaced):
            return
        from coordinator_core.cartography import atlas_catchup, atlas_freshness

        try:
            if unplaced:
                atlas_freshness.record_acted(
                    self.root,
                    [atlas_freshness.ActedFact(_ATLAS_FILE_INDEX, "", "fold_error", self.failure)],
                    sha,
                )
                return
            facts = atlas_freshness.plan_repair(self.root, self.paths, self.removed, self.added)
            if self.corrections is None:
                facts.append(atlas_freshness.ActedFact(_ATLAS_FILE_INDEX, "", "fold_error", self.failure))
                atlas_freshness.record_acted(self.root, facts, sha)
                return
            counts = self.corrections.counts
            facts += [
                atlas_freshness.ActedFact(page, "", "repaired", f"files: {counts[page]}")
                for page in derived
            ]
            atlas_freshness.record_acted(self.root, facts, sha)
            # New mapping rules landed: these counts used the parent's, so catch-up reads the commit.
            if _ATLAS_FILE_INDEX in self.paths:
                return
            # Only a page the caller named, or one the landing dropped, can still be wrong.
            unsure = {
                page: count
                for page, count in counts.items()
                if page not in derived and (page in self.skip or page in self.corrections.pages)
            }
            behind = atlas_catchup.differences(self.root, sha, unsure) if unsure else {}
            atlas_catchup.settle_commit(self.root, behind, sha, self.parent_sha)
        except Exception:  # noqa: BLE001 -- catch-up re-derives from the range
            _LOG.warning("atlas settle failed for %s", sha, exc_info=True)


def _land(
    worktree_root: Path,
    paths: list,
    message: str,
    *,
    deleted: list,
    untracked: list,
    prefer_staged: list,
    deliberate_stage: bool,
    declared_reverts: list,
    expected_blobs: Optional[dict] = None,
    expected_content_sha256: Optional[dict] = None,
    supplied_blobs: Optional[dict] = None,
    allow_empty: bool = False,
    finish_merge: bool = False,
    derived_pages: Optional[Callable] = None,
) -> _Landing:
    """One `commit_paths` attempt; `allow_empty` is tried only after `NothingToCommit` with no predecessor."""

    def _attempt(empty_ok: bool) -> CommitOutcome:
        if dispatch_fence.current_dispatch_fenced():
            raise CommitRefused(_FENCED_MESSAGE, cause="dispatch-fenced")
        return commit_paths(
            worktree_root,
            paths,
            message,
            deleted_paths=deleted,
            untracked_paths=untracked,
            prefer_staged=prefer_staged,
            prefer_deliberate_stage=deliberate_stage,
            allow_empty=empty_ok,
            finish_merge=finish_merge,
            blob_fallback=partial(hash_worktree_blobs_via_spawn, cwd=worktree_root),
            detect_rollback=True,
            declared_reverts=declared_reverts,
            expected_blobs=expected_blobs or None,
            expected_content_sha256=expected_content_sha256 or None,
            supplied_blobs=supplied_blobs or None,
            derived_pages=derived_pages,
        )

    try:
        try:
            outcome = _attempt(False)
        except NothingToCommit:
            if not allow_empty or _landed_by_predecessor(worktree_root, message) is not None:
                raise
            outcome = _attempt(True)
    except BlobDriftRefused as exc:
        return _Landing(None, None, [], _error(
            str(exc),
            refused="blob-drift",
            blob_drift=[
                {"path": d.path, "basis": d.basis, "expected": d.expected, "actual": d.actual}
                for d in exc.drift
            ],
        ), None)
    except NothingToCommit as exc:
        # `already_landed_sha`: a recent commit with this exact message (Session-Id included).
        landed = _landed_by_predecessor(worktree_root, message)
        if landed is not None:
            return _Landing(None, None, [], _error(
                f"{exc} The same message already landed as {landed}; an earlier call of "
                "this op committed it.",
                nothing_to_commit=True,
                already_landed_sha=landed,
            ), landed)
        return _Landing(None, None, [], _error(str(exc), nothing_to_commit=True), None)
    except IndexStaleAfterCommit as exc:
        # THE COMMIT LANDED. An error here (`committed: False`) makes the caller commit twice;
        # a peer holding `.git/index.lock` lands here routinely. Recovered as a SUCCESS with a warning.
        # `cast`: `IndexStaleAfterCommit.outcome` is typed `object` to avoid an import cycle.
        if exc.outcome is None:
            # No raiser omits it; if one does, say so rather than invent a sha -- never `_error`.
            return _Landing(None, None, [], _error(
                f"{exc} (the outcome was not carried out of the raise site, so "
                "no sha can be reported -- resolve it with `git log -1`)"
            ), None)
        return _Landing(cast(CommitOutcome, exc.outcome), str(exc), list(exc.paths), None, None)
    except IndexParseError as exc:
        return _Landing(None, None, [], _error(
            f"{exc}. Nothing committed; resolve any unmerged path, or convert a v4 "
            "index with `git update-index --index-version 2`."
        ), None)
    except (CommitRefused, FilterUnsupported) as exc:
        cause = getattr(exc, "cause", "")
        if cause == "dispatch-fenced":
            return _Landing(None, None, [], _fenced_error(), None)
        return _Landing(None, None, [], _error(str(exc), **({"cause": cause} if cause else {})), None)
    return _Landing(outcome, None, [], None, None)


def _record_ledger(worktree_root: Path, paths: list, sha: str, message: str) -> None:
    # Local import for the module-cycle reason the sibling call sites document.
    from coordinator_core.contract.apply_base import record_ledger_entry
    from coordinator_core.git.commit_trailers import extract_closure_facts_from_text

    # Line-anchored read of the committed message, so a demoted `Closes:` still records (C1).
    closes, reverts_sha = extract_closure_facts_from_text(message)
    # The message is the committed fact: an explicit session_id is already applied here.
    from coordinator_core.git.commit_trailers import _extract_trailer_block

    committer = next((line.partition(":")[2].strip() for line in _extract_trailer_block(message)
                      if line.partition(":")[0].lower() == "session-id"), "")
    record_ledger_entry(worktree_root, paths, sha, committer_id_override=committer or None,
                        closes=closes, reverts_sha=reverts_sha)


REPLY_LIST_CAP = 20


def _cap_list(items: list) -> tuple:
    return items[:REPLY_LIST_CAP], len(items)


def _cap_mapping_lists(block: dict) -> dict:
    out: dict = {}
    for key, value in block.items():
        if isinstance(value, list) and len(value) > REPLY_LIST_CAP:
            out[key], out[f"{key}_total"] = _cap_list(value)
        elif isinstance(value, dict) and len(value) > REPLY_LIST_CAP:
            out[key] = dict(list(value.items())[:REPLY_LIST_CAP])
            out[f"{key}_total"] = len(value)
        else:
            out[key] = value
    return out


def cap_reply(result: dict) -> dict:
    """Cap every reply list at REPLY_LIST_CAP with a `<key>_total` sibling; `full_reply: true` skips it."""
    if not isinstance(result, dict):
        return result
    return _cap_mapping_lists(result)


@register_op("ceremony.commit_v2")
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    from coordinator_core.ops.workflow_fire.finalizer import require_session
    finalizer_sid = require_session(params)
    if finalizer_sid is not None:
        params = {**params, 'session_id': finalizer_sid}
    from coordinator_core import ipc

    ledger = PhaseLedger(corr_id=ipc.current_corr_id())
    spawn_start = spawn_counter.spawn_count()
    t0 = time.thread_time()
    try:
        reply = _handler_body(params, repo_root, ledger)
        if isinstance(params, dict) and params.get("full_reply") is True:
            return reply
        return cap_reply(reply)
    finally:
        with contextlib.suppress(Exception):
            total_ms = (time.thread_time() - t0) * 1000.0
            ledger._ms["unbracketed"] = max(0.0, total_ms - sum(ledger._ms.values()))
            declared = params.get("paths") if isinstance(params, dict) else None
            ledger.emit(
                repo_root,
                abandoned=dispatch_abandon.is_abandoned(),
                paths=len(declared) if isinstance(declared, list) else 0,
                spawns=spawn_counter.spawn_count() - spawn_start,
            )


def _record_reparse_advisories(lines: list, repo_root: Optional[Path]) -> None:
    """Persist the `reparse<TAB><path> -> <target>` advisory lines as an op-latency sink row; never raises."""
    with contextlib.suppress(Exception):
        from coordinator_core.telemetry import op_latency

        op_latency._write_entry(
            {"kind": "reparse_advisory", "op": "ceremony.commit_v2", "t_start": time.time(), "lines": list(lines)},
            repo_root,
        )


class _Parsed(NamedTuple):
    """Validated, normalised params of one call."""

    paths: list
    deleted: list
    untracked: list
    message: str
    prefer_staged: list
    deliberate_stage: bool
    allow_empty: bool
    finish_merge: bool
    session_id: Optional[str]
    declared_reverts: list
    expectations: dict
    skip_missing: bool
    gone_as_deleted: bool
    on_main_reason: Optional[str]
    exempt: set
    drop_ignored: bool
    supplied_ignored: Optional[list]


def _rederive_unlandable(
    repo_root: Path, run_id: str, paths: list, recorded: dict, unlandable: list,
) -> tuple:
    """`({path: blob sha}, {path: reason})` for each of `paths` (a record's `unlandable` paths) whose own
    image the run's journal, baseline or base-diff names against the live tree now; the image is stored as a
    blob. A path with no nameable image is absent from the first map and carries the derive reason in the
    second. In-process, no spawn; never raises."""
    if not paths:
        return {}, {}
    from coordinator_core.git.git_objects import write_object
    from coordinator_core.ops.dispatch_emit import kept_work, own_delta_live
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    root = main_worktree_root(repo_root)
    blobs: dict = {}
    why: dict = {}
    try:
        declared = {*recorded, *unlandable, *kept_work.kept_fingerprints(record_dir(root, run_id))}
        for path in paths:
            key = own_delta_live._norm(path)
            # Base-diff cannot tell an unclaimed peer hunk from the run's own, so it runs after the journal and baseline rules.
            delta = own_delta_live.derive_own_delta(root, run_id, [path]).get(key)
            if delta is None or delta.image is None:
                delta = own_delta_live.derive_own_delta(root, run_id, [path], declared=declared).get(key)
            if delta is not None and delta.image is not None:
                blobs[path] = write_object(repo_root, b"blob", delta.image)
            else:
                why[path] = (delta.reason if delta is not None else "") or "no own image is nameable"
    except Exception as exc:  # noqa: BLE001 -- an unreadable record or tree names no image
        for path in paths:
            if path not in blobs:
                why[path] = f"own image unavailable: {type(exc).__name__}: {exc}"
    return blobs, why


def _parse_params(params: dict, repo_root: Optional[Path]) -> "_Parsed | dict":
    """Validate `params` of "ceremony.commit_v2": a `_Parsed`, or the structured-error dict.

    Mutating, sync handler contract.

    Sync (not async): `commit_paths` does synchronous filesystem I/O only
    (zero git spawns on the common shapes); ipc.py offloads sync handlers via
    asyncio.to_thread (commit_exec_bit / commit_anchors pattern).

    Params:
        repo_root (str, optional)   -- D3 consistency assertion only
                                       (check_repo_root); NEVER the
                                       worktree-resolution source.
        paths     (list[str], required) -- repo-relative paths to commit.
                                       At least one of `paths`/`deleted_paths`
                                       must be non-empty (an empty pathspec is
                                       refused by `commit_paths` itself --
                                       it commits the WHOLE INDEX otherwise).
        deleted_paths (list[str], optional) -- repo-relative paths to record
                                       as removed in this commit. A path still
                                       present in the worktree is refused.
        untracked_paths (list[str], optional) -- paths this commit removes from HEAD and the index
                                       while the worktree keeps the file (`git rm --cached`).
                                       Declared, never inferred: the phantom-deletion refusal cannot
                                       tell this from a stale shared index.
        message   (str, required)   -- the commit message.
        prefer_staged (list[str], optional) -- paths whose STAGED bytes are
                                       committed in preference to differing
                                       worktree bytes (commit_paths invariant
                                       1 -- a deliberate partial stage,
                                       declared, never inferred).
        prefer_deliberate_stage (bool, optional, DEFAULT FALSE) -- the
                                       blanket form of `prefer_staged`
                                       (DR-379): preserve the staged bytes of
                                       every path in this call that has them,
                                       without naming the paths up front. The
                                       shared-branch case, where the diverging
                                       content is a peer's and cannot be
                                       enumerated in advance. Default stays
                                       False -- see the backlog row
                                       `commit-v2-prefers-worktree-over-index`
                                       for why it is not flipped.
        allow_empty (bool, optional, DEFAULT FALSE) -- land ONE marker commit (tree equal to
                                       HEAD's) when every declared path already matches HEAD.
                                       Tried only after nothing-to-commit and no recent commit
                                       carries this message. A mixed set lands at most one marker.
        finish_merge (bool, optional, DEFAULT FALSE) -- with MERGE_HEAD present and every conflict
                                       resolved, land the merge as one two-parent commit over
                                       `paths`, never split into halves; reply has `merge_parent`.
        one_commit (bool, optional, DEFAULT FALSE) -- land a mixed product/process set as ONE
                                       commit under `message`, skipping the process split.
        session_id (str, optional)  -- canonical UUID (8-4-4-4-12 hex,
                                       case-insensitive) threaded into
                                       `apply_missing_trailers` as
                                       `session_id_override`, taking
                                       precedence over the env-ladder
                                       resolution for the Session-Id trailer.
                                       Malformed (present but not UUID-
                                       shaped) refuses the whole call rather
                                       than silently falling back to the env
                                       ladder. Absent -- behaviour unchanged
                                       from before this parameter existed.
                                       Exists because dispatched git-commit-
                                       agent commits were landing with no
                                       Session-Id trailer under the env-
                                       ladder alone, blinding the review-
                                       brightline gate (coordinator-claude#52a).
        declared_reverts (list[str], optional) -- paths deliberately reverted to an older exact blob;
                                       excluded from `commit_paths`'s staged-rollback check
                                       (`detect_rollback=True`), which otherwise raises
                                       `StagedRollbackRefused`, returned as a structured refusal.
        ignored_untracked (list[str], optional) -- caller-read subset of `paths` that is gitignored and
                                       untracked; when present no `check-ignore` runs.
    Returns:
        {"committed": True, "sha": str, "tree": str|None (tree of the landed commit), "staged_preferred": [str, ...],
         "worktree_over_staged": [str, ...], "warnings": [str, ...],
         "guard_class_relay": {"transitions": [...], "skips": [...]}} on
        success -- `warnings` is non-empty exactly when
        `worktree_over_staged` is, and says the same thing in the register
        an operator reads. `guard_class_relay` is the C2 step (docs/plans/
        2026-08-29-a-guard-class-flip-announces-itself.md): a detected
        `write_guards` module CLASS transition in this commit, per path
        under `coordinator_core/write_guards/`. It never gates or delays
        the commit above -- a step failure degrades to a `skips` entry.
        `warnings` also carries one entry per named path a live peer session holds a touch-claim on;
        never a refusal (see `_peer_claim_warnings`).
        Or
        {"committed": False, "sha": None, "error": str} on any
        structured refusal (an empty pathspec, a directory in `paths`, an unresolvable CAS ref, a lost
        CAS race, or a path needing a checkin conversion neither this module nor its `blob_fallback` can reproduce).

    on_main_reason (str, optional) -- the one explicit door past the refusal of a commit while HEAD is
    `main` and a remote is configured; a non-empty reason admits, never ambient. In-process callers of
    `_handler` (bookkeeping commits) get the same refusal on a remote-backed `main` unless they pass it.

    carry_own_left_behind, carry_stopped_runs (bool): retired; absent or false is accepted, true refuses.
    skip_missing (bool, default false) drops `paths` absent from disk and HEAD, as `skipped_missing`.
    gone_tracked_as_deleted (bool, default false) reclassifies `paths` entries gone from the worktree
    but tracked at HEAD as declared deletions. For a caller whose `paths` is itself the declaration
    (a wave's landed rows' writes); a caller with undeclared entries must not set it.
    Gitignored-untracked `paths` refuse; `force_ignored` (list) commits them, `drop_ignored` (bool) drops them.

    expected_blobs ({path: git blob sha}, optional) -- the blob the caller reviewed for each path.
    expected_content_sha256 ({path: sha256 of the file bytes}, optional) -- the bytes the caller
    recorded writing. `commit_paths` compares both before any write. A path that drifted refuses
    the call with {"committed": False, "sha": None, "error": str, "refused": "blob-drift",
    "blob_drift": [{"path", "basis", "expected", "actual"}, ...]}; `actual` is null when the
    committed bytes are not worktree bytes read here. A mixed process/product call gives each
    half only the keys in its own paths. Absent, the reply is unchanged.
    supplied_blobs ({path: git blob sha}, optional, in-process callers) -- committed in place of the
    worktree bytes for each path, forwarded to `commit_paths`; split per half like the expectations.

    supplied_blobs ({path: git blob sha}, optional) -- the blob to commit for each path in place of
    its worktree bytes; the worktree is left byte-identical. Each sha must already be a stored blob,
    else the call refuses {"refused": "supplied-blob-missing"} before any write.

    run_id (string) + blobs_from ("withheld-own-delta") -- lands exactly the blobs the run's
    `withheld-own-delta.json` records, with no worktree read. `paths` absent commits every recorded
    path; `paths` present must each be recorded, else {"refused": "blobs-from-path-unrecorded"}. A run
    with no readable record refuses "blobs-from-record-missing". An explicit `supplied_blobs` entry wins.
    blobs_from "measured-rev-overlay" -- the same, from the run's `measured-rev.json` (a peer_hunks path
    takes the overlay tree's blob); `paths` is required, each must be recorded, and nothing is
    rederived.

    Keying scope: common_dir -- repo_root arg is the .git common dir; the
    caller's worktree is main_worktree_root(repo_root).
    """
    unknown = sorted(set(params) - _KNOWN_PARAMS)
    if unknown:
        return _error(
            f"unknown params: {', '.join(unknown)}",
            refused="unknown-param",
        )

    if "repo" in params:
        return _error(
            "params.repo is not a parameter of this op. The target repo is keyed "
            "from the calling worktree (_OP_KEY_SCOPE \"common_dir\"), never from "
            "params; `repo_root` is a consistency assertion only. Dispatch from "
            "the target repo instead. Accepted silently, `repo` committed against "
            "the caller's own tree while naming another."
        )

    if repo_root is None:
        return _error(
            "ceremony.commit_v2 requires a common_dir-keyed dispatch; "
            "repo_root (git common dir) was not supplied"
        )

    # `ops.fleet._common` is a heavy closure; an absent `repo_root` param needs none of it.
    if params.get("repo_root") is not None:
        from coordinator_core.ops.fleet._common import check_repo_root

        d3_mismatch = check_repo_root(params.get("repo_root"), repo_root)
        if d3_mismatch is not None:
            return _error(d3_mismatch)

    raw_paths = params.get("paths") or []
    if not isinstance(raw_paths, list) or not all(isinstance(p, str) for p in raw_paths):
        return _error("params.paths must be a list of strings")

    raw_deleted = params.get("deleted_paths") or []
    if not isinstance(raw_deleted, list) or not all(isinstance(p, str) for p in raw_deleted):
        return _error("params.deleted_paths must be a list of strings")

    raw_untracked = params.get("untracked_paths") or []
    if not isinstance(raw_untracked, list) or not all(
        isinstance(p, str) for p in raw_untracked
    ):
        return _error("params.untracked_paths must be a list of strings")

    message = params.get("message")
    if not isinstance(message, str) or not message.strip():
        return _error("params.message is required and must be a non-empty string")

    # Before trailers are appended, or a trailer-only message would pass.
    if message_missing_subject(message):
        return _error(
            "commit message has no subject line (first line is a trailer). "
            "Put a one-line subject first."
        )

    raw_prefer_staged = params.get("prefer_staged") or []
    if not isinstance(raw_prefer_staged, list) or not all(
        isinstance(p, str) for p in raw_prefer_staged
    ):
        return _error("params.prefer_staged must be a list of strings")

    raw_prefer_deliberate_stage = params.get("prefer_deliberate_stage", False)
    if not isinstance(raw_prefer_deliberate_stage, bool):
        return _error("params.prefer_deliberate_stage must be a boolean")
    raw_allow_empty = params.get("allow_empty", False)
    if not isinstance(raw_allow_empty, bool):
        return _error("params.allow_empty must be a boolean")
    raw_finish_merge = params.get("finish_merge", False)
    if not isinstance(raw_finish_merge, bool):
        return _error("params.finish_merge must be a boolean")
    if not isinstance(params.get("one_commit", False), bool):
        return _error("params.one_commit must be a boolean")

    session_id_override = params.get("session_id")
    if session_id_override is not None:
        if not isinstance(session_id_override, str) or not _UUID_RE.fullmatch(
            session_id_override
        ):
            return _error("params.session_id must be a canonical UUID string")

    raw_declared_reverts = params.get("declared_reverts") or []
    if not isinstance(raw_declared_reverts, list) or not all(
        isinstance(p, str) for p in raw_declared_reverts
    ):
        return _error("params.declared_reverts must be a list of strings")

    expectations: dict = {}
    for name in ("expected_blobs", "expected_content_sha256", "supplied_blobs"):
        raw = params.get(name)
        if raw is None:
            expectations[name] = {}
            continue
        if not isinstance(raw, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in raw.items()
        ):
            return _error(f"params.{name} must be an object of string path to string sha")
        expectations[name] = {k.replace("\\", "/"): v for k, v in raw.items()}
    blobs_from = params.get("blobs_from")
    if blobs_from is not None:
        run_id = params.get("run_id")
        if blobs_from not in ("withheld-own-delta", "measured-rev-overlay") or not isinstance(run_id, str) or not run_id:
            return _error(
                "params.blobs_from must be \"withheld-own-delta\" or \"measured-rev-overlay\""
                " and needs params.run_id (a run id string)"
            )
        if blobs_from == "measured-rev-overlay":
            from coordinator_core.ops.dispatch_emit.hunk_provenance import recorded_overlay_blobs

            if not raw_paths:
                return _error(
                    "params.blobs_from \"measured-rev-overlay\" needs params.paths: the measured record"
                    " can span more than the reviewed set"
                )
            try:
                recorded = recorded_overlay_blobs(main_worktree_root(repo_root), run_id)
            except Exception:  # noqa: BLE001 -- an unreadable record is none
                recorded = {}
            if not recorded:
                return _error(
                    f"params.blobs_from: run {run_id} has no readable measured-rev.json record",
                    refused="blobs-from-record-missing",
                )
            wanted = [p.rstrip("\r").replace("\\", "/") for p in raw_paths]
            absent = sorted(p for p in wanted if p not in recorded)
            if absent:
                return _error(
                    f"params.blobs_from: run {run_id} records no overlay blob for {', '.join(absent)}",
                    refused="blobs-from-path-unrecorded",
                )
            raw_paths = list(wanted)
            for p in wanted:
                expectations["supplied_blobs"].setdefault(p, recorded[p])
    if blobs_from == "withheld-own-delta":
        from coordinator_core.ops.dispatch_emit.hunk_provenance import recorded_own_delta, recorded_unlandable

        try:
            recorded = recorded_own_delta(main_worktree_root(repo_root), run_id)
            unlandable = recorded_unlandable(main_worktree_root(repo_root), run_id)
        except Exception:  # noqa: BLE001 -- an unreadable record is none
            recorded, unlandable = {}, []
        if not recorded and not unlandable:
            return _error(
                f"params.blobs_from: run {run_id} has no readable withheld-own-delta.json record",
                refused="blobs-from-record-missing",
            )
        explicit = [p.rstrip("\r").replace("\\", "/") for p in raw_paths]
        wanted = explicit or [*sorted(recorded), *(p for p in unlandable if p not in recorded)]
        rederived, why = _rederive_unlandable(
            repo_root, run_id, [p for p in wanted if p not in recorded and p in unlandable], recorded, unlandable,
        )
        recorded = {**recorded, **rederived}
        if not explicit:
            wanted = [p for p in wanted if p in recorded]
        absent = sorted(p for p in wanted if p not in recorded)
        if absent:
            named = "; ".join(f"{p}: {why[p]}" for p in absent if p in why)
            return _error(
                f"params.blobs_from: run {run_id} records no own-delta blob for {', '.join(absent)}"
                + (f" ({named})" if named else ""),
                refused="blobs-from-path-unrecorded",
            )
        raw_paths = list(wanted)
        for p in wanted:
            expectations["supplied_blobs"].setdefault(p, recorded[p])
    # A supplied blob is landed as-is and never re-hashed from the worktree, so it must already
    # be a stored blob; an absent object refuses rather than falling back to the worktree bytes.
    for path, sha in expectations["supplied_blobs"].items():
        stored = (
            _read_stored_object(repo_root, sha)
            if len(sha) in (40, 64) and all(c in "0123456789abcdef" for c in sha)
            else None
        )
        if stored is None or stored[0] != "blob":
            return _error(
                f"params.supplied_blobs[{path}] is not a stored blob object: {sha}",
                refused="supplied-blob-missing",
            )

    # A list copied from CRLF output carries a trailing CR no path can end in.
    raw_paths = [p.rstrip("\r") for p in raw_paths]
    raw_deleted = [p.rstrip("\r") for p in raw_deleted]
    raw_untracked = [p.rstrip("\r") for p in raw_untracked]
    raw_prefer_staged = [p.rstrip("\r") for p in raw_prefer_staged]
    raw_declared_reverts = [p.rstrip("\r") for p in raw_declared_reverts]

    # A supplied blob for a path no list commits would be dropped silently.
    named = {
        p.replace("\\", "/")
        for p in (*raw_paths, *raw_deleted, *raw_untracked, *raw_prefer_staged)
    }
    stray = sorted(k.rstrip("\r") for k in expectations["supplied_blobs"] if k.rstrip("\r") not in named)
    if stray:
        return _error(
            f"unknown params: supplied_blobs[{', '.join(stray)}] names no committed path",
            refused="unknown-param",
        )

    raw_skip_missing = params.get("skip_missing", False)
    if not isinstance(raw_skip_missing, bool):
        return _error("params.skip_missing must be a boolean")

    for name, owner in _RETIRED_CARRY_PARAMS.items():
        value = params.get(name, False)
        if not isinstance(value, bool):
            return _error(f"params.{name} must be a boolean")
        if value:
            return _error(f"params.{name} is retired; {owner}.")

    raw_gone_as_deleted = params.get("gone_tracked_as_deleted", False)
    if not isinstance(raw_gone_as_deleted, bool):
        return _error("params.gone_tracked_as_deleted must be a boolean")

    on_main_reason = params.get("on_main_reason")
    if on_main_reason is not None and not isinstance(on_main_reason, str):
        return _error("params.on_main_reason must be a string")

    force_ignored = params.get("force_ignored") or []
    if not isinstance(force_ignored, list) or not all(isinstance(p, str) for p in force_ignored):
        return _error("params.force_ignored must be a list of strings")
    raw_drop_ignored = params.get("drop_ignored", False)
    if not isinstance(raw_drop_ignored, bool):
        return _error("params.drop_ignored must be a boolean")
    supplied_ignored = params.get("ignored_untracked")
    if supplied_ignored is not None and (
        not isinstance(supplied_ignored, list) or not all(isinstance(p, str) for p in supplied_ignored)
    ):
        return _error("params.ignored_untracked must be a list of strings")

    return _Parsed(
        raw_paths, raw_deleted, raw_untracked, message, raw_prefer_staged,
        raw_prefer_deliberate_stage, raw_allow_empty, raw_finish_merge, session_id_override,
        raw_declared_reverts, expectations, raw_skip_missing, raw_gone_as_deleted, on_main_reason,
        {p.replace("\\", "/") for p in force_ignored}, raw_drop_ignored, supplied_ignored,
    )


def _handler_body(params: dict, repo_root: Optional[Path], ledger: PhaseLedger) -> dict:
    """JSON-RPC "ceremony.commit_v2" handler: params in `_parse_params`, landing through `commit_paths`."""
    if dispatch_fence.current_dispatch_fenced():
        return _fenced_error()
    with ledger.phase("param_validation"):
        parsed = _parse_params(params, repo_root)
    if isinstance(parsed, dict):
        return parsed
    (
        raw_paths, raw_deleted, raw_untracked, message, raw_prefer_staged,
        raw_prefer_deliberate_stage, raw_allow_empty, raw_finish_merge, session_id_override,
        raw_declared_reverts, expectations, raw_skip_missing, raw_gone_as_deleted, on_main_reason,
        exempt, raw_drop_ignored, supplied_ignored,
    ) = parsed
    assert repo_root is not None

    worktree_root = main_worktree_root(repo_root)
    with ledger.phase("main_commit_refusal"):
        main_refusal = main_commit_refusal(worktree_root, override_reason=on_main_reason)
    if main_refusal is not None:
        return _error(main_refusal)

    gate_check = params.get("gate_check") is True
    if not gate_check:
        _journal_intent(worktree_root, params, message)

    reclassified: list = []
    skipped_missing: list = []
    dropped_ignored: list = []
    with ledger.phase("head_classification"):
        if raw_gone_as_deleted and raw_paths:
            raw_paths, reclassified = _split_gone_tracked(worktree_root, raw_paths)
            raw_deleted = list(raw_deleted) + [p for p in reclassified if p not in raw_deleted]

        if raw_skip_missing and raw_paths:
            raw_paths, skipped_missing = _drop_missing(worktree_root, raw_paths)
            if not (raw_paths or raw_deleted or raw_untracked):
                return _error(
                    "every declared path is absent from disk and HEAD, nothing to commit.",
                    nothing_to_commit=True,
                    skipped_missing=skipped_missing,
                )

        head_absent: set = set()
        stat_present: set = set()
        raw_paths, index_untracked, in_index = _index_classify(worktree_root, raw_paths, head_absent, stat_present)
        raw_untracked = list(raw_untracked) + [p for p in index_untracked if p not in raw_untracked]
        raw_untracked = _expand_untracked_dirs(worktree_root, raw_untracked)

        if supplied_ignored is None:
            probe = (
                raw_paths if in_index is None
                else [p for p in raw_paths if p.replace("\\", "/") not in in_index]
            )
            found_ignored = (
                _ignored_untracked(worktree_root, probe) if in_index is None
                else _ignored_untracked(worktree_root, probe, head_absent)
            )
        else:
            supplied = {p.replace("\\", "/") for p in supplied_ignored}
            found_ignored = [p for p in raw_paths if p.replace("\\", "/") in supplied]
        ignored = [p for p in found_ignored if p not in exempt]
        if ignored and raw_drop_ignored:
            dropped_ignored = ignored
            raw_paths = [p for p in raw_paths if p not in set(ignored)]
            if not (raw_paths or raw_deleted or raw_untracked):
                shown = ", ".join(ignored[:5]) + (", ..." if len(ignored) > 5 else "")
                return _error(
                    f"every path is gitignored and untracked, nothing left to commit: {shown}.",
                    dropped_ignored=dropped_ignored,
                )
            ignored = []
        if ignored:
            shown = ", ".join(ignored[:5]) + (", ..." if len(ignored) > 5 else "")
            return _error(
                f"{len(ignored)} path(s) are gitignored and untracked: {shown}. "
                "Drop them from `paths`, or `git add -f` one deliberately."
            )

        # An untracked path leaves HEAD like a deleted one: downstream consumers read the union.
        raw_removed = list(raw_deleted) + list(raw_untracked)

        # Filter FIRST: no path under `_GUARD_MODULE_DIR` means zero work.
        guard_paths = _guard_module_paths(raw_paths, raw_removed)
        pre_commit_guard_sources = (
            _pre_commit_guard_sources(worktree_root, guard_paths) if guard_paths else {}
        )

    with ledger.phase("resolve_session_id"):
        own_sid = session_id_override
        if own_sid is None:
            try:
                own_sid = session_core.resolve_session_id(str(worktree_root))
            except Exception:  # noqa: BLE001
                own_sid = None

    # A live peer holding a named path is reported, never refused.
    peer_holds: list = []
    abandoned_holds: list = []
    # `own_sid or ""`: an already-resolved sid (even none) stops `_peer_claim_warnings` re-resolving it.
    with ledger.phase("claim_lookup"):
        peer_claim_warnings = _peer_claim_warnings(
            worktree_root, list(raw_paths) + raw_removed, peer_holds, own_sid=own_sid or "",
            abandoned_holds=abandoned_holds,
        )

    reparse_advisories: list = []
    grandfathered_state_blobs: list = []
    checkpoint_withheld: list = []
    checkpoint_reasons: dict = {}
    checkpoint_run: Optional[str] = None
    checkpoint_unresolved: Optional[dict] = None
    is_checkpoint = checkpoint_guard.is_checkpoint_commit(message)
    if is_checkpoint:
        from coordinator_core.git import checkpoint_hunks

        with ledger.phase("checkpoint_own_hunks"):
            checkpoint_run = checkpoint_hunks.checkpoint_run_id(worktree_root, message, own_sid)
            if checkpoint_run is None:
                _res = checkpoint_hunks.resolve_checkpoint_run(worktree_root, message, own_sid)
                checkpoint_unresolved = {
                    "condition": _res.condition, "candidates": list(_res.candidates), "reason": _res.reason,
                }
            from coordinator_core.ops.dispatch_emit import checkpoint_candidate

            vouched = checkpoint_candidate.vouched_paths()
            own_blobs, checkpoint_withheld = checkpoint_hunks.checkpoint_own_blobs(
                worktree_root, checkpoint_run, [p for p in raw_paths if p.replace("\\", "/") not in vouched],
                message, checkpoint_reasons,
                **({"unresolved": checkpoint_unresolved["reason"]} if checkpoint_unresolved else {}),
            )
            own_blobs, reduced = checkpoint_hunks.withhold_head_equal(
                worktree_root, own_blobs, checkpoint_reasons
            )
            checkpoint_withheld = sorted({*checkpoint_withheld, *reduced})
            for path, sha in own_blobs.items():
                expectations["supplied_blobs"].setdefault(path, sha)
            early = checkpoint_hunks.tests_exercising_withheld_code(
                worktree_root, [*raw_paths, *raw_untracked], checkpoint_withheld, expectations["supplied_blobs"],
            ) if own_blobs else {}
            if early:
                gone_early = {p.replace("\\", "/") for p in early}
                raw_paths = [p for p in raw_paths if p.replace("\\", "/") not in gone_early]
                raw_untracked = [p for p in raw_untracked if p.replace("\\", "/") not in gone_early]
                raw_removed = list(raw_deleted) + list(raw_untracked)
                for p in list(expectations["supplied_blobs"]):
                    if p.replace("\\", "/") in gone_early:
                        del expectations["supplied_blobs"][p]
                checkpoint_withheld = sorted({*checkpoint_withheld, *gone_early})
                for p, why in early.items():
                    checkpoint_reasons.setdefault(p.replace("\\", "/"), f"test exercises withheld code: {why}")
    # Gates run BEFORE the commit lands -- they are refusals, and a refusal after the fact is not one.
    gate_report: list = []
    gate_mark = (time.process_time(), spawn_counter.spawn_count())
    with ledger.phase("pre_commit_gates"):
        read_source = post_commit_reader(
            worktree_root,
            resolve_git_common_dir(worktree_root),
            paths=raw_paths,
            deleted_paths=raw_removed,
            prefer_staged=raw_prefer_staged,
            prefer_deliberate_stage=raw_prefer_deliberate_stage,
            supplied_blobs=dict(expectations["supplied_blobs"]),
        )
        gate_refusal = _pre_commit_gates(
            worktree_root, raw_paths, raw_removed, read_source,
            prefer_staged=raw_prefer_staged,
            deliberate_stage=raw_prefer_deliberate_stage,
            advisories=reparse_advisories,
            known_present=stat_present,
            fast_worktree_read=True,
            supplied_blobs=list(expectations["supplied_blobs"]),
            grandfathered=grandfathered_state_blobs,
            report=gate_report if gate_check else None,
        )
    if gate_check:
        # Read-only: nothing below this point (index, objects, ref, ledger) runs.
        return {
            "gate_check": True,
            "committed": False,
            "sha": None,
            "passed": gate_refusal is None,
            "refusal": gate_refusal,
            "gates": gate_report,
            "advisories": list(reparse_advisories),
            "process_ms": round((time.process_time() - gate_mark[0]) * 1000.0, 3),
            "spawns": spawn_counter.spawn_count() - gate_mark[1],
        }
    if gate_refusal is not None:
        return _error(gate_refusal)
    reparse_lines = [line for line in reparse_advisories if line.startswith("reparse\t")]
    if reparse_lines:
        _record_reparse_advisories(reparse_lines, repo_root)

    # EOL repair (`docs/reference/eol-drift-detection.md`) runs BEFORE the commit and never refuses; a
    # repair-side exception is worse than the drift. `prefer_staged` paths are excluded.
    with ledger.phase("eol_drift"):
        try:
            prefer_staged_set = set(raw_prefer_staged)
            eol_candidates = [p for p in raw_paths if p not in prefer_staged_set]
            eol_drifts = find_declared_eol_drift(worktree_root, eol_candidates)
            eol_repaired = (
                repair_declared_eol_drift(worktree_root, eol_drifts) if eol_drifts else []
            )
        except Exception:
            eol_drifts = []
            eol_repaired = []

    # Session-Id / Deliverable-Id attach here: this route's object-write plumbing fires no git hooks.
    # Never blocks. A `commit_paths` signing failure lands unsigned; `outcome.sign_warning` surfaces below.
    message = _disclose_peer_holds(message, peer_holds + abandoned_holds)
    message = _disclose_gone_deletions(message, reclassified)
    with ledger.phase("apply_missing_trailers"):
        message = apply_missing_trailers(
            message,
            worktree_root,
            list(raw_paths) + raw_removed,
            session_id_override=session_id_override,
        )
    with ledger.phase("governed_by_stamp"):
        message = governed_by.stamp(message, worktree_root)

    with ledger.phase("skill_weight_check"):
        skill_weight_refusal, skill_weight_note = skill_weight_check_worktree(
            worktree_root, raw_paths, raw_deleted
        )
    if skill_weight_refusal is not None:
        return _error(skill_weight_refusal)

    with ledger.phase("publish_allowlist_drift"):
        allowlist_drift = publish_allowlist_drift_refusal(
            worktree_root, {p: ("", "") for p in [*raw_paths, *raw_untracked]}
        )
    if allowlist_drift is not None:
        return _error(allowlist_drift)

    with ledger.phase("derived_artifact"):
        derived_artifact = derived_artifact_admission_refusal(
            worktree_root,
            worktree_assembled(worktree_root, [*raw_paths, *raw_untracked], raw_deleted),
        )
    if derived_artifact is not None:
        return _error(f"commit_v2: refused -- {derived_artifact}")

    # A wave checkpoint lands the run's own hunks only and never removes a symbol an outside caller uses.
    if is_checkpoint:
        with ledger.phase("checkpoint_refusal"):
            # Judged over the declared set first: a withheld path must not hide a closed or moved one.
            declared_refusal = checkpoint_guard.checkpoint_refusal(
                worktree_root, resolve_git_common_dir(worktree_root), head_sha(worktree_root),
                message, list(raw_paths),
            )
        if declared_refusal:
            return _error(declared_refusal)
        # `dropped_ignored` left raw_paths before the branch; a path that left earlier is still the caller's.
        _entered = {
            p.replace("\\", "/") for p in [*raw_paths, *raw_deleted, *raw_untracked, *dropped_ignored]
        }
        for p in dropped_ignored:
            checkpoint_reasons.setdefault(
                p.replace("\\", "/"), "gitignored and untracked: dropped before the checkpoint"
            )
        with ledger.phase("checkpoint_own_hunks_apply"):
            run_id = checkpoint_run
            if checkpoint_withheld:
                held = {p.replace("\\", "/") for p in checkpoint_withheld}
                raw_paths = [p for p in raw_paths if p.replace("\\", "/") not in held]
            from coordinator_core.ops.dispatch_emit import halted_hunk_attribution

            if run_id and halted_hunk_attribution._baseline(worktree_root, run_id) is not None:
                # Trap: own_blobs only splits paths HEAD tracks; a new file stages whole, so the
                # unproduced-hunk check the halt-record commit uses gates it. A run with no
                # write_baseline cannot be judged: unchanged. A new file the baseline omits is withheld.
                from coordinator_core.git.git_state import head_blobs
                from coordinator_core.ops.dispatch_emit import hunk_provenance

                in_head = head_blobs(worktree_root, [p.replace("\\", "/") for p in raw_paths])
                new_paths = [
                    p for p in raw_paths
                    if p.replace("\\", "/") not in in_head and (worktree_root / p).is_file()
                    and p.replace("\\", "/") not in vouched
                ]
                foreign_new: dict = {}
                if new_paths:
                    # Joins an enclosing landing's invariants scope, else opens one for this call.
                    with hunk_provenance.invariants_scope(worktree_root, run_id):
                        foreign_new = {
                            f.path: f.detail for f in hunk_provenance.unproduced_hunks(
                                worktree_root, run_id, new_paths,
                                own_plan=checkpoint_hunks._message_plan(message) or None,
                            )
                        }
                if foreign_new:
                    raw_paths = [p for p in raw_paths if p.replace("\\", "/") not in foreign_new]
                    checkpoint_withheld = sorted({*checkpoint_withheld, *foreign_new})
                    for p, detail in foreign_new.items():
                        reason = "new file holds content no run baseline attributes to this run"
                        checkpoint_reasons.setdefault(p, f"{reason}; {detail}" if detail else reason)
            # A row's tests never land without the row's withheld code.
            # A staged consumer of a withheld producer's new definition waits with the producer.
            from coordinator_core.ops.dispatch_emit import own_hunk_candidate

            closed = own_hunk_candidate.close_over(
                worktree_root, [*raw_paths, *raw_deleted, *raw_untracked], checkpoint_withheld,
                blobs=expectations["supplied_blobs"], message=message, pair_by_stem=False,
            ) if checkpoint_withheld else {}
            if closed:
                gone = {p.replace("\\", "/") for p in closed}
                raw_paths = [p for p in raw_paths if p.replace("\\", "/") not in gone]
                raw_deleted = [p for p in raw_deleted if p.replace("\\", "/") not in gone]
                raw_untracked = [p for p in raw_untracked if p.replace("\\", "/") not in gone]
                for p in list(expectations["supplied_blobs"]):
                    if p.replace("\\", "/") in gone:
                        del expectations["supplied_blobs"][p]
                checkpoint_withheld = sorted({*checkpoint_withheld, *gone})
                for p, why in closed.items():
                    checkpoint_reasons.setdefault(p.replace("\\", "/"), why)
            # A staged or untracked test that imports or names withheld code waits with it.
            exercising = checkpoint_hunks.tests_exercising_withheld_code(
                worktree_root, [*raw_paths, *raw_untracked], checkpoint_withheld, expectations["supplied_blobs"],
            ) if checkpoint_withheld or expectations["supplied_blobs"] else {}
            if exercising:
                gone = {p.replace("\\", "/") for p in exercising}
                raw_paths = [p for p in raw_paths if p.replace("\\", "/") not in gone]
                raw_untracked = [p for p in raw_untracked if p.replace("\\", "/") not in gone]
                for p in list(expectations["supplied_blobs"]):
                    if p.replace("\\", "/") in gone:
                        del expectations["supplied_blobs"][p]
                checkpoint_withheld = sorted({*checkpoint_withheld, *gone})
                for p, why in exercising.items():
                    checkpoint_reasons.setdefault(p.replace("\\", "/"), f"test exercises withheld code: {why}")
        # Invariant: every path that entered the branch ends in the commit set or in the named withheld set.
        _still = {p.replace("\\", "/") for p in [*raw_paths, *raw_deleted, *raw_untracked]}
        _named = {p.replace("\\", "/") for p in checkpoint_withheld}
        _lost = sorted(_entered - _still - _named)
        if _lost:
            checkpoint_withheld = sorted({*checkpoint_withheld, *_lost})
            for p in _lost:
                checkpoint_reasons.setdefault(p, "dropped from the checkpoint commit set without a recorded reason")
        checkpoint_reasons.update(_withheld_reasons(checkpoint_withheld, checkpoint_reasons, "commit_v2.checkpoint_withheld"))
        if not (raw_paths or raw_deleted or raw_untracked):
            _full = _withheld_reasons(checkpoint_withheld, checkpoint_reasons, "commit_v2.checkpoint_all_withheld")
            return _error(
                "every checkpoint path holds hunks outside this run or the run is unresolved, nothing to commit: "
                + "; ".join(f"{p}: {_full[p.replace(chr(92), '/')]}" for p in checkpoint_withheld),
                nothing_to_commit=True,
                checkpoint_withheld_paths=checkpoint_withheld,
                checkpoint_withheld_reasons=_full,
                **({"checkpoint_run_unresolved": checkpoint_unresolved} if checkpoint_unresolved else {}),
            )
        from coordinator_core.ops.dispatch_emit.checkpoint_stamp import (
            checkpoint_message_naming_carried_rows,
            checkpoint_withheld_trailer_lines,
        )

        if checkpoint_withheld:
            # Same `message` reaches stamp_checkpoint, which skips rows declaring a withheld path.
            message = checkpoint_message_naming_carried_rows(worktree_root, message, checkpoint_withheld)
            message = f"{message.rstrip(chr(10))}\n" + "\n".join(
                checkpoint_withheld_trailer_lines(checkpoint_withheld)
            ) + "\n"
        from coordinator_core.ops.dispatch_emit.checkpoint_stamp import parse_checkpoint as _parse_checkpoint

        _parsed = _parse_checkpoint(message)
        if _parsed is not None and not _parsed.row_ids:
            _prod_paths, _proc_paths = split_process_paths(worktree_root, raw_paths)
            _unchanged = _paths_equal_to_head(worktree_root, _prod_paths)
            _prod_paths = [p for p in _prod_paths if p not in _unchanged]
            raw_paths = [*_proc_paths, *_unchanged]
            _prod_deleted, raw_deleted = split_process_paths(worktree_root, raw_deleted)
            _prod_untracked, raw_untracked = split_process_paths(worktree_root, raw_untracked)
            _gone = {p.replace("\\", "/") for p in [*_prod_paths, *_prod_deleted, *_prod_untracked]}
            if _gone:
                for p in list(expectations["supplied_blobs"]):
                    if p.replace("\\", "/") in _gone:
                        del expectations["supplied_blobs"][p]
                checkpoint_withheld = sorted({*checkpoint_withheld, *_gone})
                for p in sorted(_gone):
                    checkpoint_reasons.setdefault(p, "0-row checkpoint lands no product code")
                _new_lines = [ln for ln in checkpoint_withheld_trailer_lines(sorted(_gone)) if ln not in message]
                if _new_lines:
                    message = f"{message.rstrip(chr(10))}\n" + "\n".join(_new_lines) + "\n"
                if not (raw_paths or raw_deleted or raw_untracked):
                    _full0 = _withheld_reasons(checkpoint_withheld, checkpoint_reasons, "commit_v2.zero_row_checkpoint")
                    return _error(
                        "a 0-row checkpoint lands no product code, nothing to commit: "
                        + "; ".join(f"{p}: {_full0[p.replace(chr(92), '/')]}" for p in checkpoint_withheld),
                        nothing_to_commit=True,
                        checkpoint_withheld_paths=checkpoint_withheld,
                        checkpoint_withheld_reasons=_full0,
                    )
        with ledger.phase("checkpoint_symbols"):
            symbol_refusal = _checkpoint_symbol_refusal(
                worktree_root, raw_paths, raw_deleted, expectations["supplied_blobs"]
            )
        if symbol_refusal is not None:
            return _error(symbol_refusal)
        with ledger.phase("checkpoint_imports"):
            import_refusal = _checkpoint_import_refusal(
                worktree_root, raw_paths, raw_deleted, raw_untracked, expectations["supplied_blobs"]
            )
        if import_refusal is not None:
            return _error(import_refusal)

    # Process files (see `_PROCESS_PREFIXES`) never ride in a
    # product commit on a non-DoE repo: a mixed call lands product first, process second.
    with ledger.phase("split_process_paths"):
        prod_paths, proc_paths = split_process_paths(worktree_root, raw_paths)
        prod_deleted, proc_deleted = split_process_paths(worktree_root, raw_deleted)
        prod_untracked, proc_untracked = split_process_paths(worktree_root, raw_untracked)
        mixed = bool(prod_paths or prod_deleted or prod_untracked) and bool(
            proc_paths or proc_deleted or proc_untracked
        )
        # A merge is one commit: a finish_merge over a live MERGE_HEAD never splits.
        if mixed and raw_finish_merge and (resolve_git_dir(worktree_root) / "MERGE_HEAD").exists():
            mixed = False
        if params.get("one_commit") is True:
            mixed = False
        if mixed:
            proc_set = set(proc_paths) | set(proc_deleted) | set(proc_untracked)
            halves = [
                (prod_paths, prod_deleted, prod_untracked, message),
                (proc_paths, proc_deleted, proc_untracked, _process_message(message)),
            ]
        else:
            proc_set = set()
            land_paths, land_deleted = raw_paths, raw_deleted
            if raw_finish_merge:
                side_paths, side_deleted = _merge_side_paths(
                    worktree_root, [*raw_paths, *raw_deleted, *raw_untracked]
                )
                land_paths = [*raw_paths, *side_paths]
                land_deleted = [*raw_deleted, *side_deleted]
            halves = [(land_paths, land_deleted, raw_untracked, message)]
    if mixed:
        # Each half is checkpoint-checked inside its own landing; judged here over the whole
        # set so a refusal in the second half cannot follow a landed first.
        with ledger.phase("checkpoint_refusal"):
            whole_refusal = checkpoint_guard.checkpoint_refusal(
                worktree_root, resolve_git_common_dir(worktree_root), head_sha(worktree_root),
                message, list(raw_paths),
            )
        if whole_refusal:
            return _error(whole_refusal)
        deletion_refusal = _whole_deletion_refusal(
            worktree_root, [*raw_deleted, *raw_untracked], message
        )
        if deletion_refusal:
            return _name_withheld(_error(deletion_refusal), checkpoint_withheld, checkpoint_reasons)

    # (paths + removed, message, landing outcome or None, sha, process half?)
    landed_halves: list = []
    index_stale_warnings: list = []
    index_stale_paths: list = []
    last_error: Optional[dict] = None
    all_half_paths = [p for h in halves for p in h[0]]
    for half_index, (h_paths, h_deleted, h_untracked, h_message) in enumerate(halves):
        is_process = mixed and half_index == 1
        half_expectations = {
            name: _half_expectations(exp, h_paths, half_index, mixed, all_half_paths)
            for name, exp in expectations.items()
        }
        _journal_committing(
            worktree_root, h_paths, [*h_deleted, *h_untracked], half_expectations, mixed=mixed,
        )
        atlas = (
            _AtlasRecount(
                worktree_root,
                skip=[*raw_paths, *raw_deleted, *raw_untracked],
                paths=[*h_paths, *h_deleted, *h_untracked],
            )
            if (worktree_root / _ATLAS_FILE_INDEX).is_file()
            else None
        )
        with ledger.phase("land.process" if is_process else "land.product"):
            if atlas is not None:
                atlas.prepare(h_paths, [*h_deleted, *h_untracked], raw_finish_merge)
            landing = _land(
                worktree_root,
                h_paths,
                h_message,
                deleted=h_deleted,
                untracked=h_untracked,
                prefer_staged=(
                    [p for p in raw_prefer_staged if (p in proc_set) == is_process]
                    if mixed else raw_prefer_staged
                ),
                deliberate_stage=raw_prefer_deliberate_stage,
                allow_empty=raw_allow_empty and not landed_halves and half_index == len(halves) - 1,
                finish_merge=raw_finish_merge,
                declared_reverts=(
                    [p for p in raw_declared_reverts if (p in proc_set) == is_process]
                    if mixed else raw_declared_reverts
                ),
                derived_pages=atlas,
                **half_expectations,
            )
        h_all = list(h_paths) + list(h_deleted) + list(h_untracked)
        if landing.error is None:
            assert landing.outcome is not None
            _journal_committed(landing.outcome.sha)
            # Before the next half lands: `settle_commit` only applies while HEAD is this sha.
            if atlas is not None:
                atlas.settle(landing.outcome.sha, landing.outcome.derived)
            landed_halves.append((h_all, h_message, landing.outcome, landing.outcome.sha, is_process))
            if landing.stale_warning is not None:
                index_stale_warnings.append(landing.stale_warning)
                index_stale_paths.extend(landing.stale_paths)
        elif mixed and landing.predecessor is not None:
            # A retry of a mixed call whose half already landed: report it as landed.
            _journal_committed(landing.predecessor)
            landed_halves.append((h_all, h_message, None, landing.predecessor, is_process))
        elif mixed and landing.error.get("nothing_to_commit"):
            last_error = landing.error
        elif landed_halves:
            unlanded_all = list(h_paths) + list(h_deleted) + list(h_untracked)
            unlanded = ", ".join(unlanded_all[:5])
            cause = landing.error.get("cause", "")
            follow_up = (
                "Retry the same call to land them."
                if cause == "timed out"
                else (f"Fix the cause ({cause}) before retrying." if cause else "Fix the cause above before retrying.")
            )
            for done_paths, done_message, _o, done_sha, _p in landed_halves:
                with ledger.phase("record_ledger"):
                    _record_ledger(worktree_root, done_paths, done_sha, done_message)
                with ledger.phase("release_committed_claims"):
                    _release_committed_claims_step(worktree_root, done_paths, done_sha)
            half_error = str(landing.error["error"]).replace(" Nothing was written.", "").rstrip()
            result = _error(
                f"Partial landing: {half_error} The product commit {landed_halves[0][3]} landed; "
                f"{len(unlanded_all)} process path(s) did not land (first: {unlanded}). {follow_up}",
                landed_sha=landed_halves[0][3],
                landed_paths=[p for h in landed_halves for p in h[0]],
                unlanded_paths=unlanded_all,
                **{k: landing.error[k] for k in ("refused", "blob_drift") if k in landing.error},
            )
            result.update(partial=True, sha=landed_halves[0][3])
            return result
        else:
            return _name_withheld(landing.error, checkpoint_withheld, checkpoint_reasons)
    if not landed_halves:
        assert last_error is not None
        return _name_withheld(last_error, checkpoint_withheld, checkpoint_reasons)

    outcomes = [h[2] for h in landed_halves if h[2] is not None]
    sha = landed_halves[0][3]
    process_sha = next((h[3] for h in landed_halves[1:] if h[4]), None)
    if index_stale_paths:
        # A peer's index lock lasts one write: a single batched retry after the landings usually heals it.
        from coordinator_core.git import commit as _git_commit

        if _git_commit._reset_index_paths(worktree_root, sorted(set(index_stale_paths))):
            index_stale_paths = []
            index_stale_warnings = []
    index_stale_warning = " ".join(index_stale_warnings) or None

    # A FIELD IS NOT A SIGNAL: a commit that sets one side aside still owes the operator a warning.
    warnings = []
    from coordinator_core.git.agent_provenance import admission_advisory, detect_caller_agent_provenance
    import os

    agent_advisory = admission_advisory(worktree_root, detect_caller_agent_provenance(os.environ))
    if agent_advisory:
        warnings.append(agent_advisory)
    if dropped_ignored:
        shown = ", ".join(dropped_ignored[:5]) + (", ..." if len(dropped_ignored) > 5 else "")
        warnings.append(
            f"dropped {len(dropped_ignored)} gitignored-untracked path(s) from `paths`: {shown}."
        )
    warnings.extend(peer_claim_warnings)
    warnings.extend(reparse_advisories)
    atlas_pages = [p for o in outcomes for p in o.derived]
    if atlas_pages:
        shown = ", ".join(atlas_pages[:5]) + (", ..." if len(atlas_pages) > 5 else "")
        warnings.append(
            f"also committed {len(atlas_pages)} atlas page(s) with corrected `files:` counts: {shown}."
        )
    if grandfathered_state_blobs:
        warnings.append(
            "state_blob_gate grandfathered oversize state blob(s) no larger than HEAD, pending migration: "
            + ", ".join(grandfathered_state_blobs)
        )
    if skill_weight_note is not None:
        warnings.append(skill_weight_note)
    staged_preferred = [p for o in outcomes for p in o.staged_preferred]
    worktree_over_staged = [p for o in outcomes for p in o.worktree_over_staged]
    no_delta = [p for o in outcomes for p in o.no_delta]
    # First-class: the only warning meaning "this commit is not what the branch's protection expects."
    warnings.extend(o.sign_warning for o in outcomes if o.sign_warning is not None)
    if index_stale_warning is not None:
        # First: the commit landed and the index did not, so `git status` misreports these paths.
        warnings.append(index_stale_warning)
    if worktree_over_staged:
        paths = ", ".join(worktree_over_staged[:5])
        if len(worktree_over_staged) > 5:
            paths += ", ..."
        warnings.append(
            f"committed worktree content for {len(worktree_over_staged)} "
            f"path(s) whose index held different content: {paths}. "
            "Pass prefer_staged to name those paths, or "
            "prefer_deliberate_stage=true to preserve every staged blob in "
            "this call -- the latter is the shared-branch answer, where the "
            "differing content is a peer's and you cannot name it up front."
        )

    if no_delta:
        # The k-of-N face of the zero-delta bug: named paths absent from the commit read as delivery
        # on the success line alone, so they belong in `warnings`. Bounded at five.
        # `PhantomDeletionDeclared` is raised before any write, so `no_delta` is only "already at HEAD".
        matched = list(no_delta)
        declared = len(raw_paths) + len(raw_removed)

        if matched:
            paths = ", ".join(matched[:5])
            if len(matched) > 5:
                paths += ", ..."
            warnings.append(
                f"{len(matched)} of {declared} declared path(s) contributed "
                f"nothing -- already at HEAD: {paths}. If you expected a "
                "change there, it landed elsewhere or never landed."
            )

    # Reported because a launcher's bytes changing under an operator is owed disclosure; bounded at five.
    if eol_drifts:
        shown = "; ".join(d.describe() for d in eol_drifts[:5])
        if len(eol_drifts) > 5:
            shown += "; ..."
        unfixed = len(eol_drifts) - len(eol_repaired)
        warnings.append(
            f"repaired declared-vs-actual line endings on {len(eol_repaired)} of "
            f"{len(eol_drifts)} executable path(s): {shown}."
            + (f" {unfixed} could not be written." if unfixed else "")
        )

    # Post-commit: cannot refuse, delay, or fail the landed commit (NEGATIVE SPEC).
    guard_class_relay = _guard_class_relay_step(
        worktree_root, guard_paths, pre_commit_guard_sources, sha,
        repo_root=repo_root,
    )

    # Post-commit, same negative spec. Release set includes outcome.no_delta members.
    with ledger.phase("release_committed_claims"):
        release_note = _release_committed_claims_step(
            worktree_root, list(raw_paths) + raw_removed, sha
        )
    if release_note is not None:
        warnings.append(release_note)

    for done_paths, done_message, _o, done_sha, _p in landed_halves:
        with ledger.phase("record_ledger"):
            _record_ledger(worktree_root, done_paths, done_sha, done_message)

    checkpoint_stamp: dict = {}
    with ledger.phase("post_land_reply"):
        if "Checkpoint-Plan: " in message:
            # Literal mirrors checkpoint_stamp.CHECKPOINT_NOT_LANDED_TRAILER: that module is imported lazily.
            if "\nCheckpoint-Not-Landed: " in message:
                checkpoint_stamp = {"stamp_deferred": "run-open"}
            else:
                try:
                    from coordinator_core.ops.dispatch_emit.checkpoint_stamp import stamp_checkpoint

                    checkpoint_stamp = stamp_checkpoint(
                        worktree_root, message, sha, session_id=session_id_override
                    )
                except Exception as exc:  # noqa: BLE001 -- the landed checkpoint stands
                    checkpoint_stamp = {"stamp_error": repr(exc)}

        landed = commit_meta(resolve_git_common_dir(worktree_root), sha)
    result = {
        "committed": True,
        "sha": sha,
        "tree": landed["tree"] if landed else None,
        "staged_preferred": staged_preferred,
        "worktree_over_staged": worktree_over_staged,
        "no_delta": no_delta,
        "warnings": warnings,
        "guard_class_relay": guard_class_relay,
        "index_stale": index_stale_paths,
        "dropped_ignored": dropped_ignored,
        "skipped_missing": skipped_missing,
    }
    if atlas_pages:
        result["atlas_pages"] = atlas_pages
    sync_refused = [p for o in outcomes for p in o.sync_refused]
    if sync_refused:
        result.update({"worktree_sync_refused": sync_refused, "sync_incomplete": True})
    if grandfathered_state_blobs:
        result["grandfathered_state_blobs"] = list(grandfathered_state_blobs)
    if checkpoint_stamp:
        result["checkpoint_stamp"] = checkpoint_stamp
    if checkpoint_unresolved:
        result["checkpoint_run_unresolved"] = checkpoint_unresolved
    if checkpoint_withheld:
        result["checkpoint_withheld_paths"] = checkpoint_withheld
        result["checkpoint_withheld_reasons"] = _withheld_reasons(
            checkpoint_withheld, checkpoint_reasons, "commit_v2.landed_reply"
        )
    if process_sha is not None:
        result["process_sha"] = process_sha
        result["split_reason"] = (
            f"landed as two commits: product {sha}, then process files {process_sha} "
            f"(subject suffixed '{_PROCESS_SUBJECT_SUFFIX.strip()}'), because process paths "
            f"({', '.join(_PROCESS_PREFIXES)}) never ride in a product "
            "commit on a non-DoE repo. Pass one_commit=true for a single commit."
        )
    merge_parent = next((o.merge_parent for o in outcomes if o.merge_parent), None)
    if merge_parent is not None:
        result["merge_parent"] = merge_parent
    return result
