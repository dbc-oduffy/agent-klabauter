"""``dispatch.land_run`` halted mode: land a halted run's record and the product it finished.

``land(worktree_root, repo_root, params)`` writes the halt marker, then commits the run's record dir,
its ``run_artifacts`` candidates, its superseded predecessors' record dirs and the declared writes of
every chunk it finished, in one ``git.commit.commit_paths`` commit with the halt in the message.
Membership is closed: a path enters only as a finished chunk's declared write, a run-artifact
candidate or a superseded predecessor's record file, so a peer run's dirty file is never read, never
staged and never listed. Differences from HEAD are read in process from the object store: no
``git status``, no spawn. After the commit, one plan-only commit codes the halt's ``Lands-Chunks``
rows at its sha. The run token is only checked, never spent, so the resumed run's product
landing can still redeem it.
"""

from __future__ import annotations

import json
from functools import partial
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence, TypeVar

T = TypeVar("T")

from coordinator_core import dispatch_abandon
from coordinator_core.ops._path_guard import contained_path, safe_id
from coordinator_core.ops.dispatch_emit import land_deadline, process_artifact_policy, run_artifacts
from coordinator_core.ops.dispatch_emit.ask_contract import (
    HALT_PLAN_FIELD,
    HALT_REASON_FIELDS,
    HALTED_RECORD_PARAM,
    RECORD_DIR_ROOT,
    delivery_note_rel,
    RUN_OUTCOME_FILE,
    LedgerHalt,
    halted_naming_existing_plan,
    halted_record_message,
    ledger_halt_path,
    write_ledger_halt,
    write_run_outcome,
)
from coordinator_core.ops.dispatch_emit.commit_request import parse_prefix_claims
from coordinator_core.ops.dispatch_emit.grind_commit_contract import ALREADY_LANDED_KEY
from coordinator_core.ops.dispatch_emit import row_returns
from coordinator_core.ops.dispatch_emit.row_returns import CONSUMED_RETURNS_PARAM
from coordinator_core.ops.review_test_blocker import TEST_BLOCKER

# One report grammar for both landing modes: `land_run` imports this module lazily, so no cycle.
from coordinator_core.ops.dispatch_emit.land_run import (
    _DELIVERED_REPORT_RE,
    _UNDELIVERED_REPORT_RE,
    restore_unlaunched_reports,
)

#: ``withheld`` reason for a finished chunk's product when the halt lands the record only.
HALT_RECORD_ONLY = "halt-record-only"
#: ``withheld`` reason for a declared path whose peer claim could not be read.
PEER_INDETERMINATE = "peer-claim-indeterminate"
#: ``withheld`` reason for a path a live peer session holds.
PEER_HELD = "peer-held"

#: ``refused`` value when a halt finds this run's own merge open: nothing is committed, the reply names the routes out.
HALT_ON_RUN_OWNED_MERGE = "halt-on-run-owned-merge"

_EVIDENCE_CAP_BYTES = 2000


def _error(message: str, **extra: object) -> dict:
    return {"committed": False, "sha": None, "error": message, **extra}


# ---- reading the tree in process --------------------------------------------------------------


def _stat_and_blob(root: Path, rel: str, want_blob: bool) -> tuple[bool, Optional[str]]:
    """``(is_regular_file, check-in blob id or None)`` for ``root/rel``: one stat, then the hash only
    when ``want_blob`` and the path is a file. Runs on a ``bounded_io`` worker."""
    import os
    from stat import S_ISREG

    from coordinator_core.git.commit import _checkin_blob_sha_read

    try:
        if not S_ISREG(os.stat(root / rel).st_mode):
            return False, None
    except OSError:
        return False, None
    return True, _checkin_blob_sha_read(root, rel) if want_blob else None


def _watched(body: Callable[[Callable[[str], None]], T]) -> T:
    """``body(tick)`` on ONE worker thread, however many reads it makes (a thread per read costs
    more than the 500ms bar over thousands). ``tick(path)`` runs before each read; no tick for a
    halt read deadline raises ``bounded_io.IoIndeterminate`` naming the path in flight (a stalled
    path is neither absent nor changed). The stalled worker is left to return late."""
    import contextvars
    import threading
    import time

    from coordinator_core.bounded_io import IoIndeterminate
    from coordinator_core.git import call_io_scope

    deadline = call_io_scope.bounded_deadline()
    deadline = call_io_scope.HALT_READ_DEADLINE_SECS if deadline is None else deadline
    ctx = contextvars.copy_context()
    t0 = time.monotonic()
    last = [t0]
    inflight = [""]
    done = threading.Event()
    out: list = []

    def tick(path: str) -> None:
        inflight[0] = path
        last[0] = time.monotonic()

    def work() -> None:
        try:
            out.append((True, ctx.run(body, tick)))
        except BaseException as exc:  # noqa: BLE001 -- handed to the caller's thread
            out.append((False, exc))
        finally:
            done.set()

    threading.Thread(target=work, daemon=True, name="halt-watched-reads").start()
    while True:
        left = deadline - (time.monotonic() - last[0])
        if left <= 0 and not done.is_set():
            raise IoIndeterminate(inflight[0], int((time.monotonic() - last[0]) * 1000))
        if done.wait(max(left, 0)):
            break
    ok, value = out[0]
    if not ok:
        raise value
    return value


def _differs(root: Path, entries: dict, rels: Sequence[str]) -> tuple[set, set]:
    """``(differ, gone)`` over ``rels`` against ``entries`` (``{rel: (mode, sha)}`` of a tree):
    ``differ`` are files on disk absent from the tree or with other bytes; ``gone`` are tree entries
    missing on disk. One bounded stat per path (and one bounded hash when the tree names it);
    ``IoIndeterminate`` escapes on a stalled path."""
    def scan(tick: Callable[[str], None]) -> tuple[set, set]:
        differ: set = set()
        gone: set = set()
        for rel in rels:
            entry = entries.get(rel)
            tick(str(root / rel))
            is_file, blob = _stat_and_blob(root, rel, entry is not None)
            if is_file:
                if entry is None or blob != entry[1]:
                    differ.add(rel)
            elif entry is not None:
                gone.add(rel)
        return differ, gone

    return _watched(scan)


def _entries_at(root: Path, tree_sha: Optional[str], rels: Sequence[str]) -> Optional[dict]:
    """``{rel: (mode, sha)}`` of the blobs ``rels`` name in tree ``tree_sha`` (HEAD's when None);
    None when a tree object on the way is unreadable."""
    from coordinator_core.git.git_state import read_tree_spine

    spine = read_tree_spine(root, list(rels), root_tree_sha=tree_sha)
    if spine is None:
        return None
    out: dict = {}
    for rel in rels:
        head, _, name = rel.rpartition("/")
        entry = spine.get(head, {}).get(name)
        if entry is not None and entry[0] != 0o40000:
            out[rel] = entry
    return out


#: Private reply key a halt ``_land`` sets to the run's declared code writes; the entry point pops it
#: (``not_landed_reply``) before the reply leaves, so it never reaches a caller.
CODE_WRITES_KEY = "_declared_code_writes"


def missing_code_writes(root: Path, sha: str, writes: Sequence[str]) -> list:
    """The declared code ``writes`` present in the worktree but absent from commit ``sha``'s tree and
    from HEAD's: one batched tree-spine read per tree, no per-path spawn. A write with no file on disk
    (a finished deletion) is never missing. Empty when a tree is unreadable (nothing is proven)."""
    from coordinator_core.git import commit_walk
    from coordinator_core.git.git_dir import resolve_git_common_dir

    present = sorted({p for p in writes if (root / p).is_file()})
    if not present:
        return []
    meta = commit_walk.commit_meta(resolve_git_common_dir(root), sha)
    tree = (meta or {}).get("tree")
    in_commit = _entries_at(root, tree, present) if tree else None
    if in_commit is None:
        return []
    absent = [p for p in present if p not in in_commit]
    if not absent:
        return []
    in_head = _entries_at(root, None, absent)
    return [p for p in absent if p not in (in_head or {})] if in_head is not None else []


def unlanded_code_writes(root: Path, reply: dict, sha: str, writes: Sequence[str]) -> list:
    """``missing_code_writes`` plus, for a records-only ``reply`` (``holds`` "records"), each declared write
    named in its ``left_out`` whose file on disk differs from HEAD's. A deletion is never counted. Sorted."""
    missing = set(missing_code_writes(root, sha, writes))
    left = sorted(set(writes) & set(reply.get("left_out") or ()))
    if left and reply.get("holds") == "records":
        entries = _entries_at(root, None, left)
        if entries is not None:
            missing |= _differs(root, entries, left)[0]
    return sorted(missing)


def not_landed_reply(root: Path, reply: dict, writes: Optional[Sequence[str]]) -> dict:
    """``reply`` unchanged unless it reports a commit that landed no code (no ``committed_product``) while a
    declared code write of the run is unlanded (``unlanded_code_writes``); a commit that landed some rows' code and
    left others out is a landing, and names the rest in ``left_out``. Otherwise ``committed`` false and ``sha`` None, ``ok``/``landed`` false, the records
    commit under ``halt_commit``, ``missing_code_writes`` and an ``error`` naming them, ``already_landed``
    dropped."""
    sha = reply.get("sha")
    if not writes or not reply.get("committed") or not isinstance(sha, str) or reply.get("committed_product"):
        return reply
    missing = unlanded_code_writes(root, reply, sha, writes)
    if not missing:
        return reply
    out = {k: v for k, v in reply.items() if k not in (ALREADY_LANDED_KEY, "committed", "sha")}
    names = ", ".join(missing)
    return {
        **out, "committed": False, "sha": None, "ok": False, "landed": False, "committed_product": False,
        "holds": "records", "left_out": reply.get("left_out") or {}, "rows_left": reply.get("rows_left") or {},
        "halt_commit": {"committed": True, "sha": sha, "paths": list(reply.get("paths") or [])},
        "missing_code_writes": missing,
        "error": f"not landed: the halt commit {sha[:10]} holds the run's records only; declared code write(s) "
                 f"absent or stale in its tree: {names}",
    }


#: The one existing call that lands a halted run's code writes once its ledger is met.
RESEND_LANDS_CALL = (
    "re-send dispatch.land_run with the run's run_id, run_token and script_path and a ledger_verdict "
    "whose every row is met"
)


def ledger_met(verdict: object) -> bool:
    """True when ``verdict`` lists at least one item and every item reads ``met``."""
    items = verdict.get("items") if isinstance(verdict, dict) else None
    return isinstance(items, list) and bool(items) and all(
        isinstance(i, dict) and i.get("status") == "met" for i in items
    )


def _only_stale_unmet(verdict: object) -> bool:
    """True when `verdict` has at least one item not met and every such item's reason starts with
    `STALE_TESTS_REASON` (mirrors `land_run._only_stale_tests`)."""
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import STALE_TESTS_REASON

    items = verdict.get("items") if isinstance(verdict, dict) else None
    unmet = [i for i in items if not (isinstance(i, dict) and i.get("status") == "met")] if isinstance(items, list) else []
    return bool(unmet) and all(
        isinstance(i, dict) and str(i.get("reason") or "").startswith(STALE_TESTS_REASON) for i in unmet
    )


def _stale_tests_note(worktree_root: Path, run_id: str, missing: Sequence[str]) -> Optional[str]:
    """None when the run's scoped tests are fresh or re-run green for `missing` (the writes may land);
    else why they are not. A test record newer than the writes already on record counts as the fresh one.
    A green re-run does not override a red wider test record (`wider_red_note`)."""
    from coordinator_core.ops.dispatch_emit import ledger_stale_rerun, ledger_test_freshness
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        if ledger_test_freshness.stale_tests_refusal(worktree_root, list(missing), {}, run_id) is None:
            return None
        with land_deadline.excepted():
            rerun = ledger_stale_rerun.rerun_stale_tests(worktree_root, record_dir(worktree_root, run_id), run_id, list(missing))
        if rerun.get("green"):
            return ledger_test_freshness.wider_red_note(worktree_root, run_id)
    except Exception as exc:  # noqa: BLE001 -- tests that cannot be measured are not green
        return f"the scoped tests could not be re-run: {type(exc).__name__}: {exc}"
    failing = ", ".join(rerun.get("failing") or []) or "none named"
    return f"the scoped tests re-run was not green: {rerun.get('detail')}; failing: {failing}"


def _refire_call(worktree_root: Path, run_id: str) -> str:
    """The `Workflow coordinator:engine-ask` refire call for the run's sizing."""
    from coordinator_core.ops.warp_run_deliverable import record_sizing_rel
    from coordinator_core.warp_fire import fire_command

    try:
        return fire_command(record_sizing_rel(worktree_root, run_id) or None)
    except Exception:  # noqa: BLE001 -- a run without a readable sizing still names the route
        return fire_command(None)


def resend_reply(worktree_root: Path, params: dict, answer: dict) -> dict:
    """``answer`` (a re-sent halted run's reply that reports a commit) shaped against the run's declared
    code writes: unchanged when its tree carries them all. Else, when ``params.ledger_verdict`` is met,
    the missing writes land in one further commit (``committed`` true, that commit's ``sha``, the records
    commit under ``halt_commit``); otherwise ``not_landed_reply`` with ``RESEND_LANDS_CALL`` named in the
    ``error``. Never reports a records-only commit as a landing."""
    sha = answer.get("sha")
    run_id = params.get("run_id")
    if not answer.get("committed") or not isinstance(sha, str) or not isinstance(run_id, str) or not safe_id(run_id):
        return answer
    writes = declared_code_writes(worktree_root, params, run_id)
    shaped = _answer_contents(worktree_root, answer, sha, writes)
    missing = unlanded_code_writes(worktree_root, shaped, sha, writes) if writes else []
    if not missing:
        return shaped
    refused = not_landed_reply(worktree_root, shaped, writes)
    rows = _resend_rows(worktree_root, params, run_id, missing)
    verdict = params.get("ledger_verdict")
    if not ledger_met(verdict):
        refused.update(_resend_contents(None, {p: LEDGER_NOT_MET for p in missing}, {r: LEDGER_NOT_MET for r in rows.affected}))
        stale_only = _only_stale_unmet(verdict)
        rerun_note = _stale_tests_note(worktree_root, run_id, missing) if stale_only else None
        if not stale_only or rerun_note is not None:
            refused["error"] += (
                "; the ledger is not met, so nothing more lands (re-sending dispatch.land_run commits the "
                f"records again and lands nothing). Refire the run: {_refire_call(worktree_root, run_id)}"
                + (f" ({rerun_note})" if rerun_note else "")
            )
            return refused
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.dispatch_emit import halt_commit_contents as hcc
    from coordinator_core.ops.dispatch_emit.halted_record_commit import _commit_v2_unchecked

    try:
        plan = _resend_landing(worktree_root, params, run_id, sha, rows)
    except Exception as exc:  # noqa: BLE001 -- a row that cannot be read lands nothing, named
        plan = None
        refused["error"] += f"; the run's rows could not be read ({type(exc).__name__}: {exc}). To land it: {RESEND_LANDS_CALL}"
    if plan is None:
        return refused
    land, gone, left_out, rows_left = plan
    refused.update(_resend_contents(None, left_out, rows_left))
    if not (land or gone):
        names = ", ".join(sorted(left_out)) or ", ".join(missing)
        refused["error"] += f"; no row could land whole, left out: {names}. To land it: {RESEND_LANDS_CALL}"
        return refused
    commit_params: dict = {
        "paths": [*land, *gone],
        "message": "\n\n".join([
            hcc.code_subject(run_id, left_out),
            "\n".join(hcc.body_lines(hcc.HOLDS_CODE, left_out, rows_left)),
        ]),
        "carry_stopped_runs": False,
    }
    if gone:
        commit_params["deleted_paths"] = list(gone)
        commit_params["declared_reverts"] = list(gone)
    try:
        second = _commit_v2_unchecked(worktree_root, resolve_git_common_dir(worktree_root), commit_params)
    except Exception as exc:  # noqa: BLE001 -- a commit that cannot run is the not-landed answer, named
        second = {"committed": False, "error": f"{type(exc).__name__}: {exc}"}
    reply = second if isinstance(second, dict) else {}
    new_sha = reply.get("sha")
    if not (reply.get("committed") and isinstance(new_sha, str)):
        why = reply.get("error") or reply.get("refused") or "no commit"
        refused["error"] += f"; landing them failed ({why}). To land it: {RESEND_LANDS_CALL}"
        return refused
    landed = sorted([*land, *gone])
    return {
        **{k: v for k, v in answer.items() if k != ALREADY_LANDED_KEY},
        "sha": new_sha, "committed_product": True, "landed_code_writes": landed,
        "paths": [*(answer.get("paths") or []), *landed],
        "halt_commit": {"committed": True, "sha": sha, "paths": list(answer.get("paths") or [])},
        **_resend_contents(hcc.HOLDS_CODE, left_out, rows_left),
    }


#: ``left_out`` and ``rows_left`` reason for a re-send whose ledger is not met.
LEDGER_NOT_MET = "ledger-not-met"


def _is_code(path: str) -> bool:
    from coordinator_core.ops.dispatch_emit.halted_record_commit import is_halt_record_path

    return not is_halt_record_path(path)


def _resend_contents(holds: Optional[str], left_out: Mapping[str, str], rows_left: Mapping[str, str]) -> dict:
    return {"holds": holds or "records", "left_out": dict(sorted(left_out.items())), "rows_left": dict(sorted(rows_left.items()))}


def _commit_message(root: Path, sha: str) -> str:
    from coordinator_core.git import commit_walk
    from coordinator_core.git.git_dir import resolve_git_common_dir

    return (commit_walk.commit_meta(resolve_git_common_dir(root), sha) or {}).get("message") or ""


def _rows_left_from_message(message: str) -> dict:
    """The ``Row-Left: <row>: <reason>`` lines of a commit message as ``{row id: reason}``."""
    from coordinator_core.ops.dispatch_emit.halt_commit_contents import ROW_LEFT_TRAILER

    found: dict = {}
    prefix = f"{ROW_LEFT_TRAILER}: "
    for line in (message or "").splitlines():
        if line.startswith(prefix):
            row, _, reason = line[len(prefix):].partition(": ")
            if row:
                found[row] = reason
    return found


def _answer_contents(root: Path, answer: dict, sha: str, writes: Optional[Sequence[str]] = None) -> dict:
    """``answer`` carrying ``holds``, ``left_out`` and ``rows_left``: what its own reply already says, else read
    back from the commit ``sha`` (its paths, then its ``Left-Out:`` and ``Row-Left:`` lines). A left-out file
    that no longer differs from HEAD is dropped; ``writes`` bounds it to the run's declared writes."""
    from coordinator_core.ops.dispatch_emit.halt_commit_contents import left_out_from_message

    out = dict(answer)
    if "holds" not in out:
        holds_code = any(_is_code(p) for p in out.get("paths") or ()) or (
            "Holds: code" in _commit_message(root, sha).splitlines()
        )
        out["holds"] = "code" if holds_code else "records"
    if "left_out" not in out or "rows_left" not in out:
        message = _commit_message(root, sha)
        prior = {
            p: why for p, why in left_out_from_message(message).items()
            if _is_code(p) and (writes is None or p in set(writes))
        }
        if prior:
            entries = _entries_at(root, None, sorted(prior))
            if entries is not None:
                differ, gone = _differs(root, entries, sorted(prior))
                prior = {p: why for p, why in prior.items() if p in differ or p in gone}
        out.setdefault("left_out", prior)
        out.setdefault("rows_left", _rows_left_from_message(message))
    return out


class _ResendRows:
    """The run's rows as a re-send reads them: ``rows`` ``{row id: paths}`` for every chunk, ``done`` the
    finished ids and ``affected`` the finished rows that declare a missing write."""

    def __init__(self, rows: dict, done: set, affected: set) -> None:
        self.rows, self.done, self.affected = rows, done, affected


def _resend_rows(root: Path, params: dict, run_id: str, missing: Sequence[str]) -> _ResendRows:
    try:
        _owner, done_ids, cache, _inband = _done_owners(root, params)
        request, _held, _staged = _run_request(root, params.get("script_path"))
        rows = _row_paths(root, request, cache, f"{RECORD_DIR_ROOT}/{run_id}")
    except Exception:  # noqa: BLE001 -- unreadable rows leave the re-send to the files it was given
        return _ResendRows({}, set(), set())
    affected = {cid for cid, ps in rows.items() if cid in done_ids and set(ps) & set(missing)}
    return _ResendRows(rows, set(done_ids), affected)


def _resend_blocker(reason: Optional[str]) -> Optional[str]:
    """The reason a halt commit's ``Left-Out:`` line gives that still stops a re-send from landing the file;
    None for none, the halt's record-only parking, a peer hold, a row held back for a sibling and a claim the
    delivery note made."""
    from coordinator_core.ops.dispatch_emit.halt_note_claims import CLAIM_REASON

    if not reason or reason in (HALT_RECORD_ONLY, PEER_HELD) or reason.startswith(CLAIM_REASON):
        return None
    if reason.startswith("row ") and " lands whole: " in reason:
        return None
    return reason


def _resend_landing(root: Path, params: dict, run_id: str, sha: str, found: _ResendRows) -> Optional[tuple]:
    """``(land, gone, left_out, rows_left)`` for a re-send whose ledger is met: each finished row declaring a
    missing write lands every code file that differs from HEAD, or none of them. A file is held back by a live
    peer now, by a reason the halt commit's ``Left-Out:`` line gives, or by an unfinished row's changed file;
    a row with any file held back lands none (rows sharing a file are judged together). None when the rows are unreadable."""
    from coordinator_core.ops.ceremony import commit_v2
    from coordinator_core.ops.dispatch_emit.halt_commit_contents import close_rows, left_out_from_message

    if not found.rows:
        return None
    scope = {cid: ps for cid, ps in found.rows.items() if cid in found.affected or cid not in found.done}
    code = sorted({p for ps in scope.values() for p in ps if _is_code(p)})
    entries = _entries_at(root, None, code)
    if entries is None:
        return None
    differ, gone = _differs(root, entries, code)
    changed = differ | gone
    prior = left_out_from_message(_commit_message(root, sha))
    blocked: dict = {}
    for p in sorted(changed):
        why = _resend_blocker(prior.get(p))
        if why:
            blocked[p] = why
    for cid, ps in scope.items():
        if cid not in found.done:
            blocked.update({p: f"row {cid} did not finish" for p in ps if p in changed and p not in blocked})
    session_id = params.get("session_id")
    holds: list = []
    commit_v2._peer_claim_warnings(
        root, sorted(changed - set(blocked)), holds, own_sid=session_id if isinstance(session_id, str) else None
    )
    blocked.update({p: PEER_HELD for p, _sid in holds})
    landing, reasons = close_rows(scope, changed - set(blocked), changed, blocked)
    left_out = {p: reasons.get(p) or "not landed" for p in sorted(changed - landing)}
    rows_left = {}
    for cid, ps in sorted(scope.items()):
        held = [p for p in ps if p in left_out]
        if cid not in found.done or held:
            rows_left[cid] = left_out[held[0]] if held else "did not finish"
    return sorted(landing & differ), sorted(landing & gone), left_out, rows_left


def _land_deferred(
    root: Path, run_id: str, paths: Sequence[str], deleted: Sequence[str], supplied: Mapping[str, str],
    left_out: Mapping[str, str], rows_left: Mapping[str, str], withheld: Mapping[str, str] = {},
) -> tuple:
    """``(code_sha, notes_sha, failed)``: the run's landing and run-doc paths that sit outside the halt-record
    allow-set, committed on their own: the notes and plan files as ``halted: land the notes and plan files of
    <run> (records only...)``, then the code as ``halted: land the verified code writes of <run>``, so a title
    never covers both. A sha is None when that commit did not land or had no paths; ``failed`` maps each path of
    a commit that did not land to its error. The record commit never carries these paths. The delivery note in
    the batch names each file it claims that neither commit nor HEAD holds; when the code commit fails after it,
    one more commit corrects the note."""
    from coordinator_core.ops.dispatch_emit import halt_commit_contents as hcc
    from coordinator_core.ops.dispatch_emit import halt_note_claims

    every = [*paths, *deleted]
    note_rel = delivery_note_rel(run_id)
    if note_rel in paths:
        named, rewritten = halt_note_claims.settle(root, note_rel, landing=every, deleted=deleted, withheld=withheld)
        left_out = {**named, **left_out}
        if rewritten:
            supplied = {p: s for p, s in supplied.items() if p != note_rel}
    batches = (
        ("notes", hcc.records_subject(run_id, left_out), hcc.HOLDS_RECORDS, [p for p in every if not _is_code(p)]),
        ("code", hcc.code_subject(run_id, left_out), hcc.HOLDS_CODE, [p for p in every if _is_code(p)]),
    )
    shas: dict = {}
    failed: dict = {}
    for name, subject, holds, batch in batches:
        if not batch:
            continue
        message = subject + "\n\n" + "\n".join(hcc.body_lines(holds, left_out, rows_left))
        sha, error = _commit_deferred(
            root, message, batch, [p for p in deleted if p in batch], {p: s for p, s in supplied.items() if p in batch}
        )
        if sha is None:
            failed.update({p: error or HALT_RECORD_ONLY for p in batch})
        shas[name] = sha
    if shas.get("notes") and "code" in shas and shas["code"] is None and note_rel in paths:
        named, rewritten = halt_note_claims.settle(
            root, note_rel, landing=[note_rel], deleted=[p for p in deleted if p not in failed], withheld={**withheld, **failed},
        )
        if rewritten:
            message = hcc.records_subject(run_id, named) + "\n\n" + "\n".join(hcc.body_lines(hcc.HOLDS_RECORDS, named, {}))
            shas["notes"] = _commit_deferred(root, message, [note_rel], [], {})[0] or shas["notes"]
    return shas.get("code"), shas.get("notes"), failed


def _commit_deferred(
    root: Path, message: str, paths: Sequence[str], deleted: Sequence[str], supplied: Mapping[str, str]
) -> tuple:
    """``(sha, error)`` of one ``commit_v2`` over ``paths``; ``sha`` None with the reason in ``error``."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.dispatch_emit.halted_record_commit import _commit_v2_unchecked

    params: dict = {"paths": list(paths), "message": message, "carry_stopped_runs": False}
    if deleted:
        params["deleted_paths"] = list(deleted)
        params["declared_reverts"] = list(deleted)
    if supplied:
        params["supplied_blobs"] = dict(supplied)
    try:
        reply = _commit_v2_unchecked(root, resolve_git_common_dir(root), params)
    except Exception as exc:  # noqa: BLE001 -- a commit that cannot run is a withheld landing, named
        return None, f"{type(exc).__name__}: {exc}"
    sha = reply.get("sha") if isinstance(reply, dict) else None
    if isinstance(reply, dict) and reply.get("committed") and isinstance(sha, str):
        return sha, None
    why = (reply.get("error") or reply.get("refused")) if isinstance(reply, dict) else None
    return None, str(why or "no commit")


def _tracked_names_in(root: Path, dir_rel: str) -> list:
    """Top-level file paths the HEAD tree holds under ``dir_rel``; empty when unreadable."""
    from coordinator_core.git.git_state import read_tree_spine

    spine = read_tree_spine(root, [f"{dir_rel}/x"])
    listing = spine.get(dir_rel) if spine else None
    return [f"{dir_rel}/{n}" for n, (mode, _sha) in sorted((listing or {}).items()) if mode != 0o40000]


# ---- reading the run's promises ---------------------------------------------------------------


def within_handoffs_home(worktree_root: Path, artifacts: run_artifacts.RunArtifacts) -> run_artifacts.RunArtifacts:
    """``artifacts`` without any ``baton`` candidate outside the handoffs home: a sizing's
    ``baton:`` naming another directory is never landed."""
    from coordinator_core.session.record_homes import home_dir

    home = [Path(home_dir(str(worktree_root), "handoffs"))]
    batons = artifacts.by_class.get("baton", ())
    kept = tuple(p for p in batons if contained_path(worktree_root / p, home) is not None)
    if kept == batons:
        return artifacts
    return run_artifacts.RunArtifacts(
        run_id=artifacts.run_id,
        by_class={**artifacts.by_class, "baton": kept},
        record_dirs=artifacts.record_dirs,
        root=artifacts.root,
    )


def _run_request(worktree_root: Path, script_path: object):
    """``(commit request, manifest-withheld chunk ids, manifest staged rows)`` an emitted script
    promises; ``(None, set(), ())`` when nothing is readable. An inline marker has no rows."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, StageManifest
    from coordinator_core.ops.dispatch_emit.commit_request import (
        MalformedCommitRequestError,
        parse_manifest_marker,
        parse_marker,
    )

    if not isinstance(script_path, str) or not script_path:
        return None, set(), ()
    script = contained_path(worktree_root / script_path, [worktree_root])
    if script is None:
        return None, set(), ()
    try:
        text = script.read_text(encoding="utf-8")
        manifest_rel = parse_manifest_marker(text)
        if manifest_rel is None:
            return parse_marker(text), set(), ()
        manifest_abs = contained_path(
            worktree_root / manifest_rel, [worktree_root / RECORD_DIR_ROOT, worktree_root / RUN_DIR_ROOT]
        )
        if manifest_abs is None:
            return None, set(), ()
        manifest = StageManifest.from_json(json.loads(manifest_abs.read_text(encoding="utf-8")))
        marker = contained_path(worktree_root / manifest.marker_path, [worktree_root / RUN_DIR_ROOT])
        if marker is None:
            return None, set(), ()
        withheld = {g.id for g in manifest.gated} | {o.id for o in manifest.owed}
        return parse_marker(marker.read_text(encoding="utf-8")), withheld, tuple(manifest.rows)
    except (OSError, ValueError, KeyError, TypeError, MalformedCommitRequestError):
        return None, set(), ()


def _staged_request(worktree_root: Path, script_path: object, record_dir_rel: str) -> tuple:
    """``(request, staged rows)``: the script's manifest rows, else the record dir's ``manifest.json``."""
    from coordinator_core.ops.dispatch_emit.ask_contract import StageManifest

    request, _withheld, rows = _run_request(worktree_root, script_path)
    if request is not None and not rows:
        try:
            doc = json.loads((worktree_root / record_dir_rel / "manifest.json").read_text(encoding="utf-8"))
            rows = tuple(StageManifest.from_json(doc).rows)
        except (OSError, ValueError, KeyError, TypeError):
            rows = ()
    return request, rows


def restore_halted_reports(
    worktree_root: Path, run_id: str, script_path: object, record_dir_rel: str
) -> dict[str, str]:
    """`land_run.restore_unlaunched_reports` for a halted run; call before the halt first reads a report."""
    request, rows = _staged_request(worktree_root, script_path, record_dir_rel)
    return restore_unlaunched_reports(worktree_root, run_id, request, rows)


def unexecuted_withholds(
    worktree_root: Path, script_path: object, halted: dict, record_dir_rel: str,
    inband: Optional[Mapping[str, str]] = None, refused: Optional[Mapping[str, str]] = None,
) -> dict:
    """``{path: message}`` for every request chunk's product path while a staged row never ran.

    A row ran when its report file exists (any status), ``inband`` (``row_returns.inband_reports``) holds
    its reply or the halt lists it in ``stopped_rows``.
    Staged rows come from the script's manifest, else the record dir's ``manifest.json``.
    Empty when no staged row is unexecuted.
    """
    from coordinator_core.ops.dispatch_emit import unexecuted_plan_rows as upr

    request, rows = _staged_request(worktree_root, script_path, record_dir_rel)
    if request is None or not rows:
        return {}
    inband = inband or {}
    ran = {c.id for c in request.chunks if c.id in inband or (c.report and (worktree_root / c.report).is_file())}
    ran.update(i for i in (halted.get("stopped_rows") or ()) if isinstance(i, str))
    read = row_returns.report_reader(lambda rel: _report_text(worktree_root, rel, {}), request.chunks, inband)
    freed = upr.satisfied_blocks(request.chunks, read)
    ids = upr.unexecuted_plan_rows(rows, ran, freed)
    if not ids:
        return {}
    text = upr.message(ids)
    text += "".join(f"; {refused[i]}" for i in ("", *ids) if refused and i in refused)
    return {p: text for c in request.chunks for p in c.paths}


def _report_text(worktree_root: Path, rel: str, cache: dict) -> Optional[str]:
    if rel not in cache:
        target = contained_path(worktree_root / rel, [worktree_root]) if rel else None
        try:
            cache[rel] = target.read_text(encoding="utf-8") if target is not None else None
        except OSError:
            cache[rel] = None
    return cache[rel]


def _own_prefix_files(worktree_root: Path, chunk, cache: dict) -> list:
    """Files ``chunk``'s own report claims under its own declared prefixes (whole path segments);
    empty when it declares no prefix, claims none or its report is unreadable."""
    if not chunk.prefixes:
        return []
    text = _report_text(worktree_root, chunk.report, cache)
    if text is None:
        return []
    claims = parse_prefix_claims(text) or []
    bounded = [(p, p if p.endswith("/") else p + "/") for p in chunk.prefixes]
    return [c for c in claims if any(c == p or c.startswith(under) for p, under in bounded)]


def done_chunks(worktree_root: Path, params: dict) -> list:
    """The chunks a halted run finished. With ``params.incomplete_chunks`` the rest are done; without
    it a chunk is done only when its own report reads DONE and not PARTIAL/BLOCKED. A
    manifest-withheld chunk and an unreadable request are never done. A chunk with no report file whose
    in-band reply (``params[CONSUMED_RETURNS_PARAM]``) status head reads DONE is done."""
    request, withheld, _rows = _run_request(worktree_root, params.get("script_path"))
    if request is None:
        return []
    listed = params.get("incomplete_chunks")
    incomplete = set(listed) if isinstance(listed, list) else None
    cache: dict = {}
    out: list = []
    for chunk in request.chunks:
        if chunk.id in withheld or (incomplete is not None and chunk.id in incomplete):
            continue
        if incomplete is None:
            text = _report_text(worktree_root, chunk.report, cache)
            if text is None or not _DELIVERED_REPORT_RE.search(text) or _UNDELIVERED_REPORT_RE.search(text):
                continue
        out.append(chunk)
    skip = withheld | (incomplete or set()) | {c.id for c in out}
    return out + row_returns.inband_done_chunks(worktree_root, request.chunks, params, skip)


def _done_owners(worktree_root: Path, params: dict) -> tuple:
    """``(owner, done_ids, report_cache, inband)``: ``owner`` maps each path a finished chunk declares
    to its first declaring chunk id."""
    owner: dict = {}
    cache: dict = {}
    inband = row_returns.inband_reports(params)
    done_ids: set = set()
    for chunk in done_chunks(worktree_root, params):
        done_ids.add(chunk.id)
        row_returns.seed_report_cache(worktree_root, [chunk], inband, cache)
        for path in [*chunk.paths, *_own_prefix_files(worktree_root, chunk, cache)]:
            owner.setdefault(path, chunk.id)
    return owner, done_ids, cache, inband


_ROW_CLOSURE_PASSES = 8


def _row_paths(worktree_root: Path, request, cache: dict, record_dir_rel: str) -> dict:
    """``{chunk id: sorted paths}`` for every chunk of ``request`` (finished or not): its declared paths and its
    own prefix files, outside the run's record dir and any sibling repo. Empty when ``request`` is None."""
    from coordinator_core.ops.dispatch_emit.cross_repo_write_refusal import split_sibling_paths

    out: dict = {}
    for chunk in (request.chunks if request is not None else ()):
        home, _siblings = split_sibling_paths([*chunk.paths, *_own_prefix_files(worktree_root, chunk, cache)], worktree_root)
        out[chunk.id] = sorted({p for p in home if not p.startswith(record_dir_rel + "/")})
    return out


def _unfinished_changed(
    root: Path, run_id: str, plan_rel: object, run_base: Optional[str], rows: Mapping[str, Sequence[str]],
    done_ids: set, known: set,
) -> dict:
    """``{path: row id}`` for the code paths of rows that did not finish which the run changed and ``known``
    (the finished rows' changed paths) lacks: on disk against HEAD, less a path the run left at its baseline
    or one a peer's edit after the checkpoint explains. Empty when HEAD's tree is unreadable."""
    owner: dict = {}
    for cid, paths in sorted(rows.items()):
        if cid not in done_ids:
            for p in paths:
                if _is_code(p) and p not in known:
                    owner.setdefault(p, cid)
    if not owner:
        return {}
    entries = _entries_at(root, None, sorted(owner))
    if entries is None:
        return {}
    differ, gone = _differs(root, entries, sorted(owner))
    changed = sorted(differ | gone)
    idle = _run_left_nothing(root, run_id, changed)
    idle |= _peer_only_after_checkpoint(root, run_id, plan_rel, run_base, [p for p in changed if p not in idle])
    return {p: owner[p] for p in changed if p not in idle}


def _close_whole_rows(
    root: Path, landing: set, removed: Sequence[str], own: set, withheld: Mapping[str, str],
    rows: Mapping[str, Sequence[str]], changed: set, unfinished: Mapping[str, str], prior: Optional[tuple] = None,
) -> tuple:
    """``(landing, reasons)``: ``landing`` closed so each row lands all of its changed code files or none
    (``close_rows``), alternating with ``close_landing`` until neither moves it. ``reasons`` is ``withheld``
    plus the reason each path that left was given, and ``row <id> did not finish`` for an unfinished row's
    changed file that had none. ``prior`` is ``(landing in, withheld in, landing out, withheld out)`` of the
    caller's last ``close_landing`` call, reused while its inputs come round again."""
    from coordinator_core.ops.dispatch_emit.halt_commit_contents import close_rows
    from coordinator_core.ops.dispatch_emit.halt_landed_closure import close_landing

    view = {**{p: f"row {cid} did not finish" for p, cid in unfinished.items()}, **withheld}
    kept = set(landing)
    for _ in range(_ROW_CLOSURE_PASSES):
        before = set(kept)
        kept, view = close_rows(rows, kept, changed, view)
        if prior is not None and set(kept) == prior[0] and view == prior[1]:
            kept, view = set(prior[2]), dict(prior[3])
        else:
            inputs = (set(kept), dict(view))
            kept, _pulled, view = close_landing(root, kept, removed, own, view)
            prior = (*inputs, set(kept), dict(view))
        if kept == before:
            break
    return kept, view


def _rows_left(
    rows: Mapping[str, Sequence[str]], done_ids: set, changed: set, landed: set, view: Mapping[str, str],
    held_back: set,
) -> dict:
    """``{row id: reason}`` for each row that did not land whole: unfinished, held back at staging, or with a
    changed code file not in ``landed`` (the reason ``view`` gives that file)."""
    out: dict = {}
    for cid in sorted(rows):
        left = [p for p in rows[cid] if _is_code(p) and p in changed and p not in landed]
        if cid in held_back:
            out[cid] = "held back at staging"
        elif cid not in done_ids or left:
            out[cid] = next((view[p] for p in left if view.get(p)), "did not finish")
    for cid in sorted(held_back):
        out.setdefault(cid, "held back at staging")
    return out


def declared_code_writes(worktree_root: Path, params: dict, run_id: str) -> list:
    """The code writes the run's finished chunks declare in this worktree: sorted, outside the run's
    record dir and any sibling repo."""
    from coordinator_core.ops.dispatch_emit.cross_repo_write_refusal import split_sibling_paths

    owner = _done_owners(worktree_root, params)[0]
    home, _siblings = split_sibling_paths(list(owner), worktree_root)
    return sorted(p for p in home if not p.startswith(f"{RECORD_DIR_ROOT}/{run_id}/"))


def _held_reason(halted: dict) -> Optional[str]:
    for field in HALT_REASON_FIELDS:
        text = " ".join(str(halted.get(field) or "").split())
        if text:
            return text
    return None


def _with_unattributed(
    root: Path, run_id: str, run_base: Optional[str], session_id: Optional[str], reason: Optional[str]
) -> Optional[str]:
    """``reason`` plus the files and lines the run's stored review prep could not attribute, less any the reason
    already names. An absent or unreadable prep record leaves ``reason`` as it was; never raises."""
    try:
        from coordinator_core.ops.review_prep import stored_reply_for_run, unattributed_summary
        from coordinator_core.session.core import resolve_session_id

        session = session_id or resolve_session_id()
        stored = stored_reply_for_run(root, session, run_base, run_key=run_id) if session else None
        entries = [e for e in (stored or {}).get("unattributed_edits") or [] if e["path"] not in (reason or "")]
        if not entries:
            return reason
        note = f"unattributed shell edits: {unattributed_summary(entries)}"
    except Exception:  # noqa: BLE001 -- the halt marker is written whatever the prep record holds
        return reason
    return f"{reason}; {note}" if reason else note


# ---- halt-side record writes ------------------------------------------------------------------


def _capped(text: str) -> str:
    return text.encode("utf-8")[:_EVIDENCE_CAP_BYTES].decode("utf-8", "ignore")


def _blocking_items(items: list) -> list:
    out = []
    for i in items:
        if not isinstance(i, dict) or not isinstance(i.get("id"), str):
            continue
        rem, evidence = i.get("remaining"), i.get("evidence")
        out.append({
            "id": i["id"],
            "remaining": [r for r in rem if isinstance(r, str)] if isinstance(rem, list) else [],
            "evidence": _capped(evidence) if isinstance(evidence, str) else "",
        })
    return out


def _ledger_halt_plan_and_blocking(repo_root: Path, halted: dict) -> tuple:
    """``(plan_rel, blocking ids, blocking items)`` of a halt naming a relative, contained plan;
    ``(None, (), [])`` otherwise."""
    plan_rel = halted.get(HALT_PLAN_FIELD)
    if not isinstance(plan_rel, str) or not plan_rel or Path(plan_rel).is_absolute():
        return None, (), []
    if contained_path(repo_root / plan_rel, [repo_root]) is None:
        return None, (), []
    raw = halted.get("items")
    items = _blocking_items(raw if isinstance(raw, list) else [])
    return plan_rel, tuple(i["id"] for i in items), items


def _persist_run_outcome(repo_root: Path, run_id: str, halted: dict, params: dict) -> Optional[str]:
    """Write the run's review outcome into its record dir for an all-landed ``commit`` halt (a dict
    ``params.run_outcome`` with a dict ``inline_review`` and no incomplete chunk); its repo-relative
    path, else None."""
    outcome = params.get("run_outcome")
    if halted.get("halted") != "commit" or not isinstance(outcome, dict):
        return None
    if not isinstance(outcome.get("inline_review"), dict) or outcome.get("incomplete_chunks"):
        return None
    write_run_outcome(repo_root, run_id, outcome)
    return f"{RECORD_DIR_ROOT}/{run_id}/{RUN_OUTCOME_FILE}"


_TEST_BLOCKER_HALTS = frozenset({"review_blocked", "criterion_not_met"})


def is_test_blocker_halt(halted: dict) -> bool:
    """A ``review_blocked`` or ``criterion_not_met`` halt whose blocker is a failing repo test."""
    return halted.get("halted") in _TEST_BLOCKER_HALTS and halted.get("blocker") == TEST_BLOCKER


#: ``withheld`` reason for an own path whose changed hunks a peer's cannot be told apart from.
FOREIGN_HUNKS = "peer-hunks-unattributed"


def lands_own_set(halted: dict) -> bool:
    """True for a ``review_blocked`` halt whose blocker is a failing test: the review measured the run's
    whole own write set, so the halt commit lands that same set."""
    return halted.get("halted") == "review_blocked" and halted.get("blocker") == TEST_BLOCKER


def _peer_named(root: Path, run_id: str, rels: Sequence[str]) -> set:
    """The ``rels`` a live sibling declares or another run recorded a hunk of, from one read of each for the
    whole set. When the declarations cannot be read every one reads as shared; when the batched record query
    fails each path is asked alone, so only a path that fails itself reads as shared."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, review_edits

    if not rels:
        return set()
    try:
        declared = {review_edits.norm(p) for p in review_edits.live_sibling_declared(root, run_id)}
    except Exception:  # noqa: BLE001 -- peers unknown: the path is shared
        return set(rels)
    try:
        recorded = co_tenant_owner.peer_hunk_runs_many(root, rels, exclude_run_id=run_id)
        return {r for r in rels if r in declared or recorded.get(r)}
    except Exception:  # noqa: BLE001 -- one path's records may be unreadable: ask path by path
        pass

    def named(rel: str) -> bool:
        try:
            return bool(co_tenant_owner.peer_hunk_runs(root, rel, exclude_run_id=run_id))
        except Exception:  # noqa: BLE001 -- peers unknown: the path is shared
            return True

    return {r for r in rels if r in declared or named(r)}


def own_set_landing(
    root: Path, run_id: str, landing: set, removed: Sequence[str], own: set, withheld: dict
) -> tuple:
    """``(landing, supplied, foreign)`` for a halt that lands the measured own set.

    A tracked path a peer also changed lands as HEAD plus the run's own hunks (``supplied`` maps it to that
    blob sha, ``foreign`` names the peer hunks left in the tree); one whose own hunks cannot be told from
    a peer's leaves whole. Then a test, importer or consumer (a call site passing a keyword only a
    withheld own path defines included) of an own path that did not land leaves too, so the set lands
    whole or not at all. Every path that leaves is added to ``withheld`` with its reason."""
    from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate

    landing = set(landing)
    supplied: dict = {}
    foreign: dict = {}
    tracked = _entries_at(root, None, sorted(p for p in landing if p not in removed)) or {}
    asked = sorted(p for p in landing if p in tracked)
    shared = _peer_named(root, run_id, asked)
    hrc.seed_head_entries(root, {p: tracked[p] for p in asked})
    for p in asked:
        # A path no peer names is the run's whole; a shared one needs a recorded block for every own hunk.
        res = hrc._candidate_for(root, run_id, p, declared=p not in shared)
        if not res or res.get("error") or "bytes" not in res:
            withheld[p] = FOREIGN_HUNKS
            landing.discard(p)
        elif res.get("excluded"):
            if not hrc._supply(root, p, res, supplied):
                withheld[p] = FOREIGN_HUNKS
                landing.discard(p)
            else:
                foreign[p] = res["excluded"]
    while True:
        held = sorted(p for p in own if p not in landing)
        found = own_hunk_candidate.close_over(root, sorted(landing), held, own_sources=sorted(own))
        found = {p: why for p, why in found.items() if p in landing}
        if not found:
            break
        for p, why in found.items():
            withheld[p] = why
            landing.discard(p)
    return landing, {p: s for p, s in supplied.items() if p in landing}, {p: h for p, h in foreign.items() if p in landing}


def marker_kind(halted: dict) -> str:
    """The kind a halt's marker records: a failing-test halt is recorded as ``ledger-check`` so the
    halt record carries its blocking items to the refire's remaining-work leg."""
    return "ledger-check" if is_test_blocker_halt(halted) else halted["halted"]


def held_rows_for(repo_root: Path, run_id: str, plan_rel: Optional[str]) -> Optional[list]:
    """``[{id, reason}, ...]`` the run's resume snapshot holds back, less the rows the plan's spine
    and evidence.yaml now close; None when the plan is unknown or no snapshot exists (the marker
    then carries no ``held_rows`` key)."""
    return held_rows_split(repo_root, run_id, plan_rel)[0]


def held_rows_split(repo_root: Path, run_id: str, plan_rel: Optional[str]) -> tuple:
    """``(held_rows_for result, resolved ids)``: the snapshot's held rows re-derived against the
    plan's spine, and the ids that re-derivation dropped."""
    if not plan_rel:
        return None, []
    from coordinator_core.ops.dispatch_emit import halt_live_legs, resume_snapshot

    snap = resume_snapshot.read(repo_root, run_id, plan_rel)
    if snap is None:
        return None, []
    held = [{"id": i, "reason": r} for i, r in snap.held]
    kept, resolved = halt_live_legs.rederive_held_rows(repo_root, plan_rel, held)
    return list(kept), list(resolved)


def _settle_ledger_pointer(
    repo_root: Path, run_id: str, halted: dict, sizing_rel: Optional[str], outcome_rel: Optional[str] = None
) -> None:
    """A landed ``ledger-check`` halt, or a ``review_blocked``/``criterion_not_met`` halt whose blocker is a failing test,
    writes its plan's ledger-halt pointer (``remaining`` is filled at resume from the halt record's
    items); a ``commit`` halt with a persisted outcome writes a ``halted="commit"`` pointer naming
    it; any other landed halt for a known plan unlinks a stale pointer. A halt without a relative,
    contained plan touches nothing. The one implementation for both halt-landing paths."""
    plan_rel, blocking, _items = _ledger_halt_plan_and_blocking(repo_root, halted)
    if plan_rel is None:
        return
    path = ledger_halt_path(repo_root, plan_rel)
    if halted["halted"] == "commit" and outcome_rel and sizing_rel:
        write_ledger_halt(path, LedgerHalt(run_id, plan_rel, sizing_rel, (), halted="commit", outcome=outcome_rel))
    elif is_test_blocker_halt(halted) and blocking:
        if sizing_rel:
            write_ledger_halt(path, LedgerHalt(run_id, plan_rel, sizing_rel, blocking))
    elif halted["halted"] != "ledger-check":
        path.unlink(missing_ok=True)
    elif sizing_rel:
        write_ledger_halt(path, LedgerHalt(run_id, plan_rel, sizing_rel, blocking))


def _stamp_run_baton(
    worktree_root: Path, run_id: str, kind: str, reason: Optional[str]
) -> tuple[Optional[str], Optional[dict]]:
    """Stamp the run's recorded baton with ``status_reason`` naming the halt; ``status`` stays as it
    is, so a refire still picks it up. ``(baton_rel, error)``: ``baton_rel`` is None when the run
    recorded no readable baton in the handoffs home, ``error`` is ``{path, error}`` for a refused write."""
    from coordinator_core.frontmatter.primitives import (
        insert_fm_field,
        read_fm_field,
        rebuild,
        replace_fm_field,
        split_frontmatter,
    )
    from coordinator_core.locked_write import LockTimeout, locked_rmw
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_baton
    from coordinator_core.session.record_homes import home_dir

    rel = read_run_baton(worktree_root, run_id)
    if rel is None:
        return None, None
    abs_path = contained_path(worktree_root / rel, [Path(home_dir(str(worktree_root), "handoffs"))])
    if abs_path is None or not abs_path.is_file():
        return None, None
    # One line: a wrapped scalar makes the baton unreadable to the line-based lineage scan.
    value = " ".join((f"run {run_id} halted: {kind}" + (f": {reason}" if reason else "")).split())

    def compose(old: str) -> str:
        split = split_frontmatter(old)
        if split is None:
            raise ValueError("baton has no frontmatter")
        fm = split.fm_text
        fm = insert_fm_field(fm, "status_reason", value) if read_fm_field(fm, "status_reason") is None \
            else replace_fm_field(fm, "status_reason", value)
        return old if fm == split.fm_text else rebuild(split, fm)

    try:
        locked_rmw(abs_path, compose, repo_root=worktree_root)
    except (LockTimeout, OSError, ValueError) as exc:
        return rel, {"path": rel, "error": str(exc)}
    return rel, None


def _docs_to_artifact_lane(
    artifacts: run_artifacts.RunArtifacts, declared: list, sizing_rel: Optional[str], baton_rel: Optional[str]
) -> tuple:
    """``(artifacts, declared)`` with each declared run-doc path (sizing, baton, or any path in a
    ``HALT_LANDABLE_CLASSES`` class) moved from the declared lane into ``artifacts``, so what stays
    declared is product only."""
    docs = [
        p for p in declared
        if p == sizing_rel or p == baton_rel or artifacts.class_of(p) in run_artifacts.HALT_LANDABLE_CLASSES
    ]
    if not docs:
        return artifacts, declared
    by_class = {c: list(ps) for c, ps in artifacts.by_class.items()}
    for p in docs:
        if artifacts.class_of(p) is None:
            by_class.setdefault("sizing" if p == sizing_rel else "baton", []).append(p)
    moved = run_artifacts.RunArtifacts(
        run_id=artifacts.run_id,
        by_class={c: tuple(sorted(set(ps))) for c, ps in by_class.items()},
        record_dirs=artifacts.record_dirs, root=artifacts.root, notes=artifacts.notes,
    )
    return moved, [p for p in declared if p not in docs]


def _live_run_ids(repo_root: Path) -> list:
    from coordinator_core.ops.dispatch_emit import abandoned_runs

    try:
        return [r["run_id"] for r in abandoned_runs._token_records(repo_root)]
    except Exception:  # noqa: BLE001 -- a read failure names none live
        return []


def _superseded_candidates(root: Path, run_id: str, sizing_rel: Optional[str]) -> list:
    """Names of earlier-stamped record dirs that could be this run's superseded predecessors:
    ``warp-<sizing stem>-*`` and ``ask-*`` dirs with a stamp in ``[sizing creation day - 1, this run's)``
    (a run cannot bind a sizing before it exists). One directory name scan; an ``ask-*`` dir is kept
    only when its ``run.json`` names the sizing, so the read count follows the sizing's age, never the
    record-dir corpus. ``run_artifacts.superseded_runs`` then filters them by ``run.json``."""
    import os
    from pathlib import PurePosixPath

    from coordinator_core import bounded_io
    from coordinator_core.ops.dispatch_emit.land_run import _sizing_stamp_floor
    from coordinator_core.ops.dispatch_emit.run_artifacts import _STAMP_TAIL

    mine = _STAMP_TAIL.search(run_id)
    if mine is None or not sizing_rel:
        return []
    sizing_path = PurePosixPath(sizing_rel)
    warp_prefix = f"warp-{sizing_path.stem}-"
    needle = sizing_path.name.encode("utf-8")
    floor = _sizing_stamp_floor(sizing_path.name)
    base = root / RECORD_DIR_ROOT
    def scan(tick: Callable[[str], None]) -> list:
        names = []
        try:
            with os.scandir(base) as it:
                for entry in it:
                    if not entry.name.startswith((warp_prefix, "ask-")) or entry.name == run_id:
                        continue
                    tail = _STAMP_TAIL.search(entry.name)
                    if not tail or not floor <= tail.group(0) < mine.group(0) or not entry.is_dir():
                        continue
                    if not entry.name.startswith(warp_prefix) and needle.isascii():
                        run_json = str(base / entry.name / "run.json")
                        tick(run_json)
                        try:
                            raw = bounded_io._read_registered(run_json)
                        except OSError:  # IoIndeterminate is no OSError: a stall escapes
                            continue
                        if raw is None or needle not in raw:
                            continue
                    names.append(entry.name)
        except OSError:
            return []
        return sorted(names)

    return _watched(scan)


# ---- the landing ------------------------------------------------------------------------------


def land(worktree_root: Path, repo_root: Path, params: dict) -> dict:
    """Land a halted run's record (``params.halted_by``) and the product it finished; see the module."""
    from coordinator_core.ops.dispatch_emit import run_token

    halted = halted_naming_existing_plan(worktree_root, params[HALTED_RECORD_PARAM])
    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not safe_id(run_id):
        return _error(f"params.run_id {run_id!r} is not a single safe path segment", refused="run-id-unsafe")
    if contained_path(worktree_root / RECORD_DIR_ROOT / run_id, [worktree_root / RECORD_DIR_ROOT]) is None:
        return _error(f"record dir for {run_id!r} escapes {RECORD_DIR_ROOT}", refused="record-dir-escapes")
    record_dir_rel = f"{RECORD_DIR_ROOT}/{run_id}"

    from coordinator_core.ops.dispatch_emit.run_close import sibling_release

    siblings = sibling_release(worktree_root, run_id, None)
    token = params.get("run_token")
    script_path = params.get("script_path")
    if token is not None and not (
        run_token.admits(worktree_root, run_id, token, script_path)
        or run_token.halt_own_token(worktree_root, run_id, token, script_path)
        or run_token.spent_receipt(worktree_root, run_id, token, script_path) is not None
    ):
        refusal = _error(
            "params.run_token does not match a live, claimed, retired, spent, halted-landing or escrowed "
            "token (of any age) minted for params.run_id and this script",
            refused="run-token",
        )
        if siblings is not None:
            refusal["siblings"] = siblings
        return refusal
    if token is not None:
        run_token.release_own_ended_claim(worktree_root, run_id, token, script_path)
    from coordinator_core.ops.dispatch_emit.own_hunk_candidate import shared_imports

    with shared_imports():
        reply = _land(worktree_root, repo_root, params, run_id, record_dir_rel, halted)
    writes = reply.pop(CODE_WRITES_KEY, None)
    if token is not None:
        reply = _reconcile_landing(worktree_root, run_id, token, script_path, halted, reply)
    shaped = not_landed_reply(worktree_root, reply, writes)
    if shaped is not reply and isinstance(shaped.get("record_dir"), str):
        # The dispatcher stamps withheld prints only on a committed reply; the records commit did land.
        from coordinator_core.ops.dispatch_emit.halted_record_ledger import _record_withheld_prints

        _record_withheld_prints(worktree_root, shaped["record_dir"], shaped.get("withheld") or {}, [])
    reply = shaped
    if siblings is not None:
        reply["siblings"] = siblings
    return reply


def _reconcile_landing(
    worktree_root: Path, run_id: str, token: object, script_path: object, halted: dict, reply: dict
) -> dict:
    """Record a landed record commit beside the live token (never spending it); answer a re-run that
    finds nothing left to commit as ``already_landed`` with the recorded sha when it is on HEAD and
    the halt kind is the same."""
    from coordinator_core.ops.dispatch_emit import run_token

    kind = halted.get("halted")
    if reply.get("committed") and isinstance(reply.get("sha"), str):
        run_token.note_halt_landing(
            worktree_root, run_id, token, script_path,
            {"sha": reply["sha"], "paths": list(reply.get("paths") or []), "halted": kind},
            raise_on_stall=True,
        )
        return reply
    if reply.get("committed") is False and reply.get("nothing_to_commit") and not reply.get("error"):
        landed = run_token.halt_landing(worktree_root, run_id, token, script_path)
        sha = landed.get("sha") if landed else None
        from coordinator_core.ops.dispatch_emit.land_run import landed_on_head

        if landed and landed.get("halted") == kind and isinstance(sha, str) and landed_on_head(worktree_root, sha):
            answer = {k: v for k, v in reply.items() if k not in ("nothing_to_commit", "holds", "left_out", "rows_left")}
            return _answer_contents(worktree_root, {
                **answer, "committed": True, "sha": sha, ALREADY_LANDED_KEY: True, "paths": list(landed.get("paths") or []),
            }, sha)
    return reply


def _run_owned_merge_reply(root: Path, run_id: str, halted: dict, base: dict) -> Optional[dict]:
    """The no-commit reply when this run's own merge is open (a single-parent halt commit would be
    refused mid-merge); None otherwise. Two file reads, no spawn."""
    from coordinator_core.git import merge_owner
    from coordinator_core.git.git_dir import resolve_git_dir
    from coordinator_core.ops.dispatch_emit.halt_refire import is_refire_next_action

    if not (resolve_git_dir(root) / "MERGE_HEAD").exists() or merge_owner.owner(root) != run_id:
        return None
    action = halted.get("next_action")
    finish = action["call"] if is_refire_next_action(action) else None
    finish_hint = "Finish: refire the run. " if finish else ""
    return {
        "committed": False, "sha": None, "refused": HALT_ON_RUN_OWNED_MERGE,
        "error": (
            "this run's merge is open and the halt record is on disk uncommitted. "
            f"{finish_hint}Abort: branch.merge_into_workstream {{abort: true}}, then re-run this halt landing."
        ),
        "merge_route": {"finish": finish, "abort": "branch.merge_into_workstream {abort: true}"},
        **base,
    }


def _defer_on_peer_merge(
    root: Path, repo_root: Path, run_id: str, params: dict, base: dict, owner: str
) -> dict:
    """Record the halt-commit params for the ask_gate drain and return the deferred, sha-less reply."""
    from coordinator_core.ops.dispatch_emit import peer_merge_hold

    peer_merge_hold.write_deferral(
        root, run_id, {**params, "worktree_root": str(root), "repo_root": str(repo_root)}
    )
    return {
        "committed": False, "sha": None, "deferred": True, "refused": None, "held_by_merge": owner,
        "next_action": (
            f"a peer's merge ({owner}) is open; the halt record is on disk and its commit is deferred. "
            f"dispatch.ask_gate drains it once the merge clears: {peer_merge_hold.HALT_DEFERRED_ON_PEER_MERGE}"
        ),
        **base,
    }


def _run_baseline(root: Path, run_id: str) -> Optional[dict]:
    """``halted_hunk_attribution._baseline``, read once per open ``call_io_scope``; callers do not mutate it."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import halted_hunk_attribution as hha

    return call_io_scope.memo("halt-run-baseline", f"{root}\0{run_id}", lambda: hha._baseline(root, run_id))


def _run_left_nothing(root: Path, run_id: str, paths: list) -> set:
    """Paths whose tree bytes equal the run's own write baseline: the run left no hunk there, so
    the dirt is a peer's and is neither landed nor withheld. A path outside the baseline, or an
    unreadable baseline, is never idle."""
    if not paths:
        return set()
    from coordinator_core.ops.dispatch_emit.kept_work import fingerprint

    try:
        baseline = _run_baseline(root, run_id)
        if baseline is None:
            return set()
        return {p for p in paths if p in baseline and fingerprint(root, p) == baseline[p]}
    except Exception:  # noqa: BLE001 -- unknown is not unchanged
        return set()


def _baseline_declared_product(root: Path, run_id: str, product: list, withheld: dict, unexecuted: dict) -> list:
    """Finished chunks' product paths the run's write baseline names whose bytes moved off that
    baseline: the run's own hunk, so a halt parks it though no touch record listed it. A path
    outside the baseline, one a peer holds, or one an unexecuted row owns is never claimed."""
    if not product:
        return []
    from coordinator_core.ops.dispatch_emit.halted_record_eviction import _NOT_RUN_OWNED

    try:
        baseline = _run_baseline(root, run_id)
    except Exception:  # noqa: BLE001 -- unknown is not the run's
        return []
    if not baseline:
        return []
    return [
        p for p in product
        if p in baseline and p not in unexecuted and withheld.get(p) not in _NOT_RUN_OWNED
    ]


def _measured_own_paths(root: Path, run_id: str, record_dir_rel: str) -> list:
    """Paths ``measured-rev.json`` records as this run's change (written and removed), minus a path
    whose tree bytes still equal the run's write baseline (a peer's dirt) and any record-dir, scratch
    or out-of-worktree path. Unreadable evidence names nothing."""
    import json

    from coordinator_core.ops.dispatch_emit import halt_product_gates, review_edits
    from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

    try:
        doc = json.loads(measured_rev_record_path(root, run_id).read_text(encoding="utf-8"))
        raw = [*(doc.get("paths") or ()), *(doc.get("removed") or ())]
        rels = []
        for p in raw:
            rel = review_edits.norm(p) if isinstance(p, str) else ""
            if (
                rel and rel not in rels and not review_edits.out_of_worktree(rel)
                and not halt_product_gates.is_scratch(rel) and not rel.startswith(record_dir_rel + "/")
            ):
                rels.append(rel)
        idle = _run_left_nothing(root, run_id, rels)
        return [p for p in rels if p not in idle]
    except Exception:  # noqa: BLE001 -- unknown names no path
        return []


def _peer_only_after_checkpoint(
    root: Path, run_id: str, plan_rel: object, run_base: Optional[str], paths: list
) -> set:
    """Paths the run's own checkpoint already landed whose current bytes its own kept record does not
    fingerprint: the remaining dirt is a peer's and is neither landed nor withheld.

    Same rule as ``halted_hunk_attribution`` 2b: a blob ``kept.json`` fingerprints for the path is the
    run's. A path outside the run's baseline, a deleted path and unreadable evidence are never released.

    Trap: a hunk the run wrote after its last checkpoint, on a first halt with no prior ``kept.json``,
    reads as the peer's here.
    """
    if not paths or not isinstance(plan_rel, str) or not plan_rel:
        return set()
    from coordinator_core.ops.dispatch_emit import kept_work, own_checkpoint_paths
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        baseline = _run_baseline(root, run_id)
        if baseline is None:
            return set()
        landed = own_checkpoint_paths.checkpoint_landed_paths(
            root, plan_rel, run_base, [p for p in paths if p in baseline]
        )
        if not landed:
            return set()
        kept = kept_work.kept_fingerprints(record_dir(root, run_id))
        out = set()
        for p in landed:
            current = kept_work.fingerprint(root, p)
            if current is not None and current not in kept.get(p, frozenset()):
                out.add(p)
        return out
    except Exception:  # noqa: BLE001 -- unknown is not foreign
        return set()


def _owed_proofs(repo_root: Path, halted: dict, params: dict, done_ids: set) -> list:
    """``[{id, recheck}]`` of the installed-build proof rows a qualifying halt owes (see
    ``halt_owed_proof.owed_proof_only``), else ``[]``. Reads the halt's contained plan; never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import halt_owed_proof

        plan_rel = halted.get(HALT_PLAN_FIELD)
        if not isinstance(plan_rel, str) or not plan_rel or Path(plan_rel).is_absolute():
            return []
        plan_path = contained_path(repo_root / plan_rel, [repo_root])
        if plan_path is None:
            return []
        plan_text = Path(plan_path).read_text(encoding="utf-8")
        return halt_owed_proof.owed_proof_only(halted, plan_text, params.get("run_outcome"), frozenset(done_ids)) or []
    except Exception:  # noqa: BLE001 -- an unreadable plan owes nothing and lands nothing
        return []


def _land(
    worktree_root: Path, repo_root: Path, params: dict, run_id: str, record_dir_rel: str, halted: dict
) -> dict:
    from coordinator_core.git.commit_trailers import _UUID_RE
    from coordinator_core.ops.dispatch_emit import landing_integrity
    from coordinator_core.ops.dispatch_emit.cross_repo_write_refusal import split_sibling_paths
    from coordinator_core.ops.dispatch_emit.halted_run import record_withheld, write_halt_marker
    from coordinator_core.ops.warp_run_deliverable import journal_gate_sizing_rel, record_sizing_rel

    root = worktree_root
    base = {"record_dir": record_dir_rel, "halted": halted["halted"]}
    kind = halted["halted"]
    halt_reason = _held_reason(halted)
    land_deadline.mark("land_run_halt._land.marker_write")
    set_aside_refused = restore_halted_reports(root, run_id, params.get("script_path"), record_dir_rel)
    run_base = landing_integrity.run_base_for(root, run_id, params)
    session_id = params.get("session_id")
    if not (isinstance(session_id, str) and _UUID_RE.fullmatch(session_id)):
        session_id = None
    halt_reason = _with_unattributed(root, run_id, run_base, session_id, halt_reason)

    # Trap: the halt marker is written before any leg that reads the tree or the claims, so a land
    # that never returns still leaves the record dispatch.record_halted_run_landed accepts.
    sizing_rel = record_sizing_rel(root, run_id) or journal_gate_sizing_rel(root, run_id, session_id or "")
    outcome_rel = _persist_run_outcome(root, run_id, halted, params)
    plan_rel = None
    if (root / record_dir_rel).is_dir():
        plan_rel, blocking, blocking_items = (
            _ledger_halt_plan_and_blocking(repo_root, halted) if marker_kind(halted) == "ledger-check" else (None, (), [])
        )
        held_rows, held_resolved = held_rows_split(repo_root, run_id, plan_rel)
        write_halt_marker(
            root / record_dir_rel,
            halted=marker_kind(halted), sizing_rel=sizing_rel, plan_rel=plan_rel,
            extra={"held_rows_resolved": held_resolved} if held_resolved else None,
            blocking=blocking if plan_rel else None,
            blocking_items=blocking_items if plan_rel else None,
            run_base_sha=run_base, reason=halt_reason,
            next_action=halted.get("next_action") if isinstance(halted.get("next_action"), dict) else None,
            held_rows=held_rows,
        )

    land_deadline.mark("land_run_halt._land.artifact_probe")
    owner, done_ids, cache, inband = _done_owners(root, params)
    home, _siblings = split_sibling_paths(list(owner), root)
    declared = [p for p in home if not p.startswith(record_dir_rel + "/")]
    code_writes = {CODE_WRITES_KEY: sorted(declared)}
    if (
        sizing_rel and not Path(sizing_rel).is_absolute()
        and contained_path(root / sizing_rel, [root]) is not None
        and sizing_rel not in owner and not sizing_rel.startswith(record_dir_rel + "/")
    ):
        declared.append(sizing_rel)

    raw_docs = params.get(run_artifacts.DOC_PATHS_PARAM)
    artifacts = within_handoffs_home(root, run_artifacts.candidate_paths(
        root, run_id, sizing_rel=sizing_rel,
        plan_rel=halted.get(HALT_PLAN_FIELD) if isinstance(halted.get(HALT_PLAN_FIELD), str) else None,
        doc_paths=[d for d in raw_docs if isinstance(d, str)] if isinstance(raw_docs, list) else (),
    ))
    artifacts, process_withheld = process_artifact_policy.withhold_process_artifacts(root, artifacts)
    if process_withheld:
        declared = [p for p in declared if p != sizing_rel]
        if sizing_rel:
            process_withheld[sizing_rel] = process_artifact_policy.WITHHELD_REASON
    from coordinator_core.ops.dispatch_emit.halted_record_commit import _BATON_REASON_KINDS

    baton_reason = halt_reason if kind in _BATON_REASON_KINDS else None
    baton_rel, baton_error = _stamp_run_baton(root, run_id, kind, baton_reason)
    if process_withheld:
        if baton_rel is not None:
            process_withheld[baton_rel] = process_artifact_policy.WITHHELD_REASON
    elif baton_rel is not None and baton_rel not in artifacts.by_class.get("baton", ()) and baton_rel not in declared:
        declared.append(baton_rel)
    baton_reply = {"run_baton": baton_error} if baton_error is not None else {}
    artifacts, declared = _docs_to_artifact_lane(artifacts, declared, sizing_rel, baton_rel)

    tracked_record = _tracked_names_in(root, record_dir_rel)
    probe = sorted({*declared, *artifacts.paths(), *tracked_record})
    superseded = run_artifacts.superseded_runs(
        root, run_id, sizing_rel,
        [f"{RECORD_DIR_ROOT}/{n}/x" for n in _superseded_candidates(root, run_id, sizing_rel)],
        live_run_ids=_live_run_ids(repo_root),
    )
    artifacts = artifacts.with_superseded(superseded, RECORD_DIR_ROOT)
    artifacts, more_withheld = process_artifact_policy.withhold_process_artifacts(root, artifacts)
    process_withheld.update(more_withheld)
    extra_tracked = [p for n in superseded for p in _tracked_names_in(root, f"{RECORD_DIR_ROOT}/{n}")]
    probe = sorted({*probe, *artifacts.paths(), *extra_tracked})
    entries = _entries_at(root, None, probe)
    if entries is None:
        return _error(f"HEAD tree under {record_dir_rel} is unreadable", **base)
    from coordinator_core.ops.dispatch_emit.clean_overlay_verify import INFLIGHT_FILE

    # Trap: the overlay child releases its marker at any moment; a listed marker the commit cannot read refuses the halt commit.
    differ, gone = (
        {p for p in found if p.rpartition("/")[2] != INFLIGHT_FILE} for found in _differs(root, entries, probe)
    )
    changed = differ | gone

    paths = sorted(p for p in differ if p.startswith(record_dir_rel + "/") and "/" not in p[len(record_dir_rel) + 1:])
    deleted = sorted(p for p in gone if p.startswith(record_dir_rel + "/") and "/" not in p[len(record_dir_rel) + 1:])

    if process_withheld:
        process_withheld.update({p: process_artifact_policy.WITHHELD_REASON for p in (*paths, *deleted)})
        paths, deleted = [], []

    product = [p for p in declared if p in differ]
    removed = [p for p in declared if p in gone]
    idle = _run_left_nothing(root, run_id, product + removed)
    peer_only = _peer_only_after_checkpoint(root, run_id, halted.get(HALT_PLAN_FIELD), run_base, product + removed)
    idle |= peer_only
    product = [p for p in product if p not in idle]
    removed = [p for p in removed if p not in idle]
    own_set = lands_own_set(halted)
    measured: Optional[list] = None
    if own_set:
        # The review measured every path measured-rev.json records, declared or not: the halt lands that set.
        seen = set(declared) | set(artifacts.paths()) | set(paths) | set(deleted)
        measured = _measured_own_paths(root, run_id, record_dir_rel)
        more = [p for p in measured if p not in seen and p not in peer_only]
        more_entries = _entries_at(root, None, more) if more else {}
        if more and more_entries is not None:
            more_differ, more_gone = _differs(root, more_entries, more)
            product += sorted(more_differ)
            removed += sorted(more_gone)
    own_product = set(product) | set(removed)
    withheld: dict = dict(process_withheld)
    handled = set(paths) | set(deleted) | set(declared)
    own_record = {p for p in artifacts.paths() if artifacts.class_of(p) == "record-dir"}
    rest = run_artifacts.RunArtifacts(
        run_id=run_id,
        by_class={c: tuple(p for p in ps if p not in handled and p not in own_record) for c, ps in artifacts.by_class.items()},
        record_dirs=artifacts.record_dirs, root=artifacts.root,
    )
    extra = run_artifacts.landable(root, rest, changed, (), session_id=session_id)
    withheld.update(extra.withheld)
    art_paths, art_deleted = list(extra.present), list(extra.deleted)

    from coordinator_core.ops.ceremony import commit_v2
    from coordinator_core.ops.dispatch_emit import declared_hold_release
    from coordinator_core.ops.dispatch_emit.land_run import _withhold_reasons

    land_deadline.check("land_run_halt._land.claims")
    declared_hold_release.release_absent(root, product + removed + art_paths + art_deleted, own_run_id=run_id)
    em_withheld = _withhold_reasons(root, artifacts, record_dir_rel)
    withheld.update({
        p: em_withheld[p] for p in (*product, *removed, *art_paths, *art_deleted) if p in em_withheld
    })
    holds: list = []
    warnings = commit_v2._peer_claim_warnings(
        root, product + removed + art_paths + art_deleted, holds, own_sid=session_id
    )
    from coordinator_core.ops.dispatch_emit.halted_record_commit import indeterminate_credited, retry_indeterminate

    warnings = retry_indeterminate(root, product + removed + art_paths + art_deleted, warnings, holds, session_id)
    held = {p for p, _sid in holds}
    withheld.update({p: PEER_HELD for p in sorted(held)})
    peer_held_by: dict = {}
    if holds:
        from coordinator_core.ops.dispatch_emit import peer_claim_contract

        peer_held_by = {"peer_held_by": peer_claim_contract.group(holds)}
    indeterminate = [w for w in warnings if w.startswith("claim state indeterminate")]
    if indeterminate:
        everywhere = any(w.startswith("claim state indeterminate (") for w in indeterminate)
        unanswered = [
            p for p in product + removed
            if p not in held and (everywhere or f"claim state indeterminate for {p!r}" in indeterminate)
        ]
        own = indeterminate_credited(root, record_dir_rel, unanswered)
        withheld.update({p: PEER_INDETERMINATE for p in unanswered if p not in own})
    product = [p for p in product if p not in withheld]
    removed = [p for p in removed if p not in withheld]
    art_paths = [p for p in art_paths if p not in withheld]
    art_deleted = [p for p in art_deleted if p not in withheld]

    land_deadline.check("land_run_halt._land.integrity")
    # A halt commit carries no product: a resumed run lands it, and its bytes may be a peer's.
    unexecuted = unexecuted_withholds(
        root, params.get("script_path"), halted, record_dir_rel, inband, set_aside_refused
    )
    owed_proofs = _owed_proofs(repo_root, halted, params, done_ids)
    landing = (
        {p for p in product + removed if p not in withheld and p not in unexecuted} if owed_proofs or own_set else set()
    )
    supplied: dict = {}
    foreign: dict = {}
    if own_set and landing:
        land_deadline.mark("land_run_halt._land.own_set")
        landing, supplied, foreign = own_set_landing(root, run_id, landing, removed, own_product, withheld)
    closed_once = None
    if landing:
        from coordinator_core.ops.dispatch_emit.halt_landed_closure import close_landing

        land_deadline.mark("land_run_halt._land.close_landing")
        inputs = (set(landing), dict(withheld))
        landing, _pulled, closed_withheld = close_landing(root, landing, removed, own_product, withheld)
        withheld.update(closed_withheld)
        closed_once = (*inputs, set(landing), dict(withheld))
    land_deadline.mark("land_run_halt._land.rows")
    request, held_back_ids, _staged_rows = _run_request(root, params.get("script_path"))
    rows = _row_paths(root, request, cache, record_dir_rel)
    declared_code = {p for ps in rows.values() for p in ps if _is_code(p)} | {p for p in declared if _is_code(p)}
    unfinished = _unfinished_changed(
        root, run_id, halted.get(HALT_PLAN_FIELD), run_base, rows, done_ids, set(own_product)
    )
    changed_code = {p for p in own_product if _is_code(p)} | set(unfinished)
    if landing:
        before_rows = set(landing)
        land_deadline.mark("land_run_halt._land.whole_rows")
        landing, row_reasons = _close_whole_rows(
            root, landing, removed, own_product, withheld, rows, changed_code, unfinished, closed_once,
        )
        withheld.update({p: row_reasons[p] for p in before_rows - landing if p in row_reasons})
        foreign = {p: h for p, h in foreign.items() if p in landing}
        supplied = {p: s for p, s in supplied.items() if p in landing}
    land_deadline.mark("land_run_halt._land.run_written")
    withheld.update({
        p: unexecuted.get(p, HALT_RECORD_ONLY) for p in product + removed if p not in withheld and p not in landing
    })
    paths = paths + art_paths + [p for p in product if p in landing]
    deleted = deleted + art_deleted + [p for p in removed if p in landing]
    # Final allowlist, applied to the commit's whole path list: own record-dir files or a run-doc class.
    stray = {
        p: HALT_RECORD_ONLY for p in (*paths, *deleted)
        if not p.startswith(record_dir_rel + "/") and artifacts.class_of(p) not in run_artifacts.HALT_LANDABLE_CLASSES
        and p not in landing
    }
    withheld.update(stray)
    paths = [p for p in paths if p not in stray]
    deleted = [p for p in deleted if p not in stray]
    landed_classes: dict = {}
    for p in art_paths + art_deleted:
        cls = artifacts.class_of(p)
        if cls and p not in stray:
            landed_classes[cls] = landed_classes.get(cls, 0) + 1

    if process_withheld:
        process_artifact_policy.exclude_locally(root, process_withheld, artifacts.record_dirs)

    from coordinator_core.ops.dispatch_emit.halted_record_commit import _run_written, _withhold_run_dirt

    run_written = [p for p in _run_written(root, session_id, run_id, _live_run_ids(repo_root)) if p not in peer_only]
    if measured is None:
        measured = _measured_own_paths(root, run_id, record_dir_rel)
    run_written += [p for p in measured if p not in run_written and p not in peer_only]
    run_written += [
        p for p in _baseline_declared_product(root, run_id, product, withheld, unexecuted) if p not in run_written
    ]
    from coordinator_core.ops.dispatch_emit import review_edits
    from coordinator_core.ops.dispatch_emit.halted_record_commit import _coded_rows

    unowned = [
        (c.id, review_edits.norm(p)) for c in (request.chunks if request is not None else ())
        for p in c.paths if p not in owner and review_edits.norm(p) not in peer_only
    ]
    # the plan is loaded only when some path could be credited through a coded row
    coded = _coded_rows(root, halted)[0] if unowned else set()
    coded_uncredited = [p for cid, p in unowned if cid in coded]
    run_written += [p for p in coded_uncredited if p not in run_written]
    written_entries = _entries_at(root, None, run_written) if run_written else {}
    if written_entries is None:
        own_changed = {p for p in run_written if (root / p).exists()}
    else:
        own_differ, own_gone = _differs(root, written_entries, run_written)
        own_changed = own_differ | own_gone
    _withhold_run_dirt(withheld, run_written, own_changed, set(paths) | set(deleted))
    land_deadline.mark("land_run_halt._land.own_delta")
    own_delta_reply: dict = {}
    if (root / record_dir_rel).is_dir():
        from coordinator_core.ops.dispatch_emit.halted_record_commit import (
            _kept_paths,
            _record_withheld_own_delta,
            own_delta_receipt_reply,
        )

        own_delta_written: list = []
        try:
            own_delta_error = _record_withheld_own_delta(
                root, record_dir_rel, withheld, own_delta_written, run_id,
                kept=_kept_paths(root, record_dir_rel),
                own=sorted(own_changed - set(paths) - set(deleted)),
            )
        except Exception as exc:
            own_delta_error = f"write error: {exc}"
        own_delta_reply = own_delta_receipt_reply(
            own_delta_written[0] if own_delta_written else "", written=bool(own_delta_written),
            write_error=own_delta_error, committed=False,
        )
    land_deadline.mark("land_run_halt._land.eviction")
    from coordinator_core.ops.dispatch_emit.halted_record_eviction import plan_tree_eviction

    causes = dict(withheld)  # the plan drops a path it would land from `withheld`
    eviction = plan_tree_eviction(
        root, record_dir_rel, run_written, own_changed, [*run_written, *owner, *declared], withheld, paths,
        halt_kind=halted.get("halted") if isinstance(halted, dict) else None,
    )
    land_deadline.mark("land_run_halt._land.pathspec")

    # invariant: the eviction plan lands a run-owned path whose bytes equal a recorded blob; the halt commit stages record paths only.
    late_product = [
        p for p in (*paths, *deleted)
        if not p.startswith(record_dir_rel + "/") and artifacts.class_of(p) not in run_artifacts.HALT_LANDABLE_CLASSES
        and p not in landing
    ]
    if late_product:
        withheld.update({p: causes.get(p, HALT_RECORD_ONLY) for p in late_product})
        paths[:] = [p for p in paths if p not in late_product]
        deleted = [p for p in deleted if p not in late_product]

    from coordinator_core.ops.dispatch_emit.halt_record_pathspec import RecordPathspecError, clamp, run_record_pathspec

    try:
        allowed = run_record_pathspec(
            run_id, record_dir_rel,
            [
                p for p in (sizing_rel, baton_rel, outcome_rel, plan_rel, halted.get(HALT_PLAN_FIELD))
                if isinstance(p, str) and p
            ],
        )
    except RecordPathspecError as exc:
        return _error(f"halt-record allow-set refused: {exc}", refused="halt-record-allow-set", **base)
    kept_paths, deferred_paths = clamp(paths, allowed)
    paths[:] = kept_paths  # the eviction plan holds this list and appends the record files it writes
    deleted, deferred_deleted = clamp(deleted, allowed)
    deferred = [*deferred_paths, *deferred_deleted]
    if deferred:
        landed_classes = {}
        for p in art_paths + art_deleted:
            cls = artifacts.class_of(p)
            if cls and p not in stray and p not in deferred:
                landed_classes[cls] = landed_classes.get(cls, 0) + 1

    def stated(landed: Sequence[str], holds: Optional[str]) -> dict:
        """``holds``, ``left_out`` and ``rows_left`` as the withheld set reads now (a parked path at the
        reason it had before eviction; an unfinished row's changed file at ``row <id> did not finish``)."""
        from coordinator_core.ops.dispatch_emit import halt_commit_contents as hcc
        from coordinator_core.ops.dispatch_emit.halted_record_eviction import EVICTED_PARKED

        view = dict(eviction.kept_view(withheld) if eviction else withheld)
        for p, cid in unfinished.items():
            if view.get(p) in (None, EVICTED_PARKED):
                view[p] = f"row {cid} did not finish"
        landed_set = set(landed)
        lines = hcc.contents(landed_set, view, declared_code, _rows_left(
            rows, done_ids, changed_code, landed_set, view, set(held_back_ids),
        ))
        return {"holds": holds, "left_out": lines["left_out"], "rows_left": lines["rows_left"]}

    if not paths and not deleted and not deferred:
        _settle_ledger_pointer(repo_root, run_id, halted, sizing_rel, outcome_rel)
        return {
            "committed": False, "sha": None, "nothing_to_commit": True,
            **({"withheld": withheld} if withheld else {}), **peer_held_by,
            **baton_reply, **code_writes, **own_delta_reply, **stated([], None), **base,
        }

    land_deadline.check("land_run_halt._land.commit")
    code_deferred = [p for p in (*deferred_paths, *deferred_deleted) if _is_code(p)]
    message = halted_record_message(run_id, halted, contents=stated([], "records"))
    from coordinator_core.ops.dispatch_emit.checkpoint_stamp import run_halted_trailer_lines

    for line in run_halted_trailer_lines(landing_integrity.closing_bases(root, run_id, params)):
        message += "\n" + line
    if landed_classes:
        message += "\nLands-Artifacts: " + ", ".join(f"{c}={n}" for c, n in sorted(landed_classes.items()))
    if deleted:
        message += "\nRemoves: " + ", ".join(deleted)
    if (root / record_dir_rel).is_dir():
        record_withheld(root / record_dir_rel, withheld)
    from coordinator_core.ops.dispatch_emit.halted_record_commit import _record_kept

    kept_reply = _record_kept(
        root, record_dir_rel, owner, eviction.kept_view(withheld) if eviction else withheld,
        halted, paths, params.get(CONSUMED_RETURNS_PARAM),
    )
    if eviction is not None:
        try:
            eviction.apply()
        except OSError as exc:
            return _error(f"recording parked run bytes failed: {exc}", **base)
        kept_reply = {
            **kept_reply,
            "evicted": eviction.evicted,
            **({"unimportable": eviction.unimportable} if eviction.unimportable else {}),
        }
    left = dispatch_abandon.remaining()
    if left is not None and left - dispatch_abandon.REPLY_MARGIN_SECS <= 0:
        return _error(
            f"commit step not started: {left:.1f}s left before the dispatch deadline; nothing committed", **base
        )
    from coordinator_core.git.commit import (
        CommitRefused,
        NothingToCommit,
        commit_paths,
        hash_worktree_blobs_via_spawn,
        sync_report,
    )
    from coordinator_core.git.ref_cas_retry import retry_ref_moved_raising

    owned_merge = _run_owned_merge_reply(root, run_id, halted, base)
    if owned_merge is not None:
        return owned_merge
    from coordinator_core.ops.dispatch_emit import peer_merge_hold

    peer_owner = peer_merge_hold.peer_merge_open(root, run_id)
    if peer_owner is not None:
        return _defer_on_peer_merge(root, repo_root, run_id, params, base, peer_owner)
    deferral_rel = f"{RECORD_DIR_ROOT}/{run_id}/{peer_merge_hold.DEFERRAL_NAME}"
    paths = [p for p in paths if p != deferral_rel]
    deleted = [p for p in deleted if p != deferral_rel]
    from coordinator_core.ops.dispatch_emit.halted_record_commit import _drop_ignored_records

    ignored_excluded: list = []
    paths = _drop_ignored_records(root, paths, ignored_excluded)
    ignored_reply = {"ignored_excluded": sorted(ignored_excluded)} if ignored_excluded else {}
    outcome = None
    if not paths and not deleted and not deferred:
        return {"committed": False, "sha": None, "nothing_to_commit": True, **({"withheld": withheld} if withheld else {}), **peer_held_by, **baton_reply, **own_delta_reply, **ignored_reply, **stated([], None), **base}
    if paths or deleted:
        try:
            outcome = retry_ref_moved_raising(root, [*paths, *deleted], lambda: commit_paths(
                root, paths, message, deleted_paths=deleted, declared_reverts=deleted,
                blob_fallback=partial(hash_worktree_blobs_via_spawn, cwd=root),
                supplied_blobs={p: s for p, s in supplied.items() if p in paths} or None,
            ))
        except NothingToCommit:
            if not deferred:
                return {"committed": False, "sha": None, "nothing_to_commit": True, **({"withheld": withheld} if withheld else {}), **peer_held_by, **baton_reply, **own_delta_reply, **ignored_reply, **stated([], None), **base}
        except CommitRefused as exc:
            raced_owner = peer_merge_hold.peer_merge_open(root, run_id)
            if raced_owner is not None:
                return _defer_on_peer_merge(root, repo_root, run_id, params, base, raced_owner)
            refused = getattr(exc, "refused", None) or "commit-refused"
            return _error(str(exc), refused=refused, **base)
    _settle_ledger_pointer(repo_root, run_id, halted, sizing_rel, outcome_rel)
    record_sha = outcome.sha if outcome is not None else None
    product_sha = notes_sha = None
    deferred_failed: dict = {}
    if deferred:
        pre = stated(code_deferred, "code" if code_deferred else "records")
        product_sha, notes_sha, deferred_failed = _land_deferred(
            root, run_id, deferred_paths, deferred_deleted, {p: s for p, s in supplied.items() if p in deferred_paths},
            pre["left_out"], pre["rows_left"], withheld,
        )
        withheld.update(deferred_failed)
        if product_sha is None and notes_sha is None and record_sha is None:
            return _error(
                "landing the run's code writes failed: " + "; ".join(sorted(set(deferred_failed.values()))), **base
            )
    code_landed = code_deferred if product_sha is not None else []
    landed_sha = product_sha or notes_sha or record_sha
    owed_reply: dict = {}
    if owed_proofs and landing and landed_sha:
        from coordinator_core.ops.dispatch_emit import land_run

        land_run.record_post_land_proofs(repo_root, run_id, plan_rel or halted.get(HALT_PLAN_FIELD), owed_proofs, landed_sha=landed_sha)
        owed_reply = {"owed_post_land_proofs": [p["id"] for p in owed_proofs]}
    out: dict = {
        "committed": True, "sha": landed_sha, "error": None, "refused": None,
        **peer_held_by, **baton_reply, **kept_reply, **owed_reply, **(sync_report(outcome) if outcome is not None else {}),
        **stated(code_landed, "code" if code_landed else "records"),
    }
    if product_sha is not None:
        out["committed_product"] = True
        out["landed_code_writes"] = sorted(code_landed)
    if record_sha is not None and landed_sha != record_sha:
        out["halt_commit"] = {"committed": True, "sha": record_sha, "paths": [*paths, *deleted]}
    landed_deferred = {
        p for p in (*deferred_paths, *deferred_deleted)
        if p not in deferred_failed and (product_sha is not None if _is_code(p) else notes_sha is not None)
    }
    paths = [*paths, *(p for p in deferred_paths if p in landed_deferred)]
    deleted = [*deleted, *(p for p in deferred_deleted if p in landed_deferred)]
    left_over = run_artifacts.residue(artifacts, changed - set(paths) - set(deleted), paths + deleted, withheld)
    if left_over:
        out["run_artifact_residue"] = left_over
    out["run_artifacts"] = {"landed": sorted(paths + deleted), "withheld": withheld, **ignored_reply}
    out.update(ignored_reply)
    if withheld:
        out["withheld"] = withheld
    if foreign:
        out["foreign_hunks"] = foreign
    return {**out, "paths": paths + deleted, **code_writes, **own_delta_reply, **base}
