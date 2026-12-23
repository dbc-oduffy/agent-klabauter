"""``dispatch.clearable_runs``: which ``state/warp`` runs may lose ``prompts/`` and ``withheld-blobs/``.

A run is clearable only when it has ended and holds nothing: every blob its ``kept.json``, ``evicted.json``
and ``withheld-own-delta.json`` record is at HEAD (or at its marker's landed ``sha`` when HEAD reaches it),
no withheld path outside ``state/warp/`` lacks a recorded blob, and no ``withheld-blobs`` file is unnamed.
Any read error, unknown state or missing folder is not clearable. Writes nothing.

A run passing all of that is then held on its ``own-edits.jsonl`` (`run_clearable_journal`):
``uncommitted-own-edit`` when a journaled edit is in the working tree and not in HEAD; otherwise, when the
journal is absent, empty or has a bad line, ``no-journal`` or ``unreadable-journal`` unless there is landing
evidence. Landing evidence is exactly one record: a ``halted.json`` with status ``landed`` and a 40-hex
``sha`` that is HEAD or an ancestor of HEAD. An ended, superseded, closed or abandoned status, a ``landed``
marker with no ``sha``, a landed run stage and a tracked ``outcome.json`` are not evidence.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Iterable, NamedTuple, Optional

from coordinator_core.ipc import register_op

OP_NAME = "dispatch.clearable_runs"

#: Process time the handler spends gathering records before it returns a page.
PAGE_BUDGET_SECONDS = 0.08
#: Charged against the page budget per distinct landed commit gathered: its tree walk runs after the gathering.
LANDED_SHA_CHARGE_SECONDS = 0.02
#: Charged per distinct landed commit needed only as landing evidence: one commit read, no tree walk.
EVIDENCE_SHA_CHARGE_SECONDS = 0.001
#: Process time from the handler's start after which a page stops reading journals.
PAGE_JOURNAL_BUDGET_SECONDS = 0.35
#: Runs a page holds at most: the driver checks also run after the gathering.
PAGE_MAX_RUNS = 100

CLEARABLE = "clearable"
NOT_ENDED = "not-ended"
MISSING = "missing-run-folder"
UNSAFE_ID = "unsafe-run-id"
UNREADABLE = "unreadable-record"
READ_ERROR = "read-error"
UNLANDED_BLOB = "unlanded-blob"
NO_BLOB = "withheld-without-blob"
UNINDEXED = "unindexed-blob"
DRIVER_LIVE = "driver-live"
DRIVER_UNKNOWN = "driver-unknown"
UNCOMMITTED_EDIT = "uncommitted-own-edit"
UNREADABLE_JOURNAL = "unreadable-journal"
NO_JOURNAL = "no-journal"

_HELD_HALT_KINDS = ("parked", "commit", "ledger_check")
_SHA40 = re.compile(r"[0-9a-f]{40}")


class Verdict(NamedTuple):
    """One run's answer: ``reason`` is ``clearable`` or why it is kept; ``paths`` are the paths at issue."""

    clearable: bool
    reason: str
    paths: tuple = ()


class _Unreadable(Exception):
    pass


class _Run(NamedTuple):
    run_id: str
    record: Path
    blobs: dict  # {rel: set of recorded blob shas}
    landed_sha: Optional[str]
    marker: Optional[dict]  # set only for a `halted` marker, whose driver is still to be checked
    evidence: Optional[str] = None  # tracked outcome the ending rests on; must be at HEAD
    folder: Optional[Path] = None  # state/warp/<run_id>; may differ from `record`
    status: Optional[str] = None  # the marker's status


def _keep(reason: str, paths: Iterable[str] = ()) -> Verdict:
    return Verdict(False, reason, tuple(sorted(set(paths))))


def _load_object(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _Unreadable(path.name) from exc
    if not isinstance(data, dict):
        raise _Unreadable(path.name)
    return data


def _mapping(value: object, name: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise _Unreadable(name)
    return value


def _rel(value: object, name: str) -> str:
    from coordinator_core.ops.dispatch_emit.kept_work import _norm

    rel = _norm(value)
    if rel is None:
        raise _Unreadable(name)
    return rel


def _add(blobs: dict, rel: object, sha: object, name: str) -> None:
    if not isinstance(sha, str) or not _SHA40.fullmatch(sha):
        raise _Unreadable(name)
    blobs.setdefault(_rel(rel, name), set()).add(sha)


def _held_records(record: Path, names: set, marker: Optional[dict]) -> tuple:
    """``({rel: {blob}}, {withheld rel})`` over the three record files and the marker's withheld list."""
    from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
    from coordinator_core.ops.dispatch_emit.halt_tree_evict import EVICTED_FILE
    from coordinator_core.ops.dispatch_emit.kept_work import KEPT_FILE, POST_CHECKPOINT_KEY

    blobs: dict = {}
    withheld: set = set()
    if KEPT_FILE in names:
        doc = _load_object(record / KEPT_FILE)
        for entry in _mapping(doc.get("chunks"), KEPT_FILE).values():
            for rel, sha in _mapping(_mapping(entry, KEPT_FILE).get("paths"), KEPT_FILE).items():
                _add(blobs, rel, sha, KEPT_FILE)
        for rel, sha in _mapping(doc.get(POST_CHECKPOINT_KEY), KEPT_FILE).items():
            _add(blobs, rel, sha, KEPT_FILE)
    if EVICTED_FILE in names:
        for rel, entry in _load_object(record / EVICTED_FILE).items():
            _add(blobs, rel, _mapping(entry, EVICTED_FILE).get("blob"), EVICTED_FILE)
    if WITHHELD_OWN_DELTA_FILE in names:
        doc = _load_object(record / WITHHELD_OWN_DELTA_FILE)
        for rel, entry in _mapping(doc.get("paths"), WITHHELD_OWN_DELTA_FILE).items():
            _add(blobs, rel, _mapping(entry, WITHHELD_OWN_DELTA_FILE).get("blob"), WITHHELD_OWN_DELTA_FILE)
        # Named without a blob: never landed. `unchanged` equals HEAD and is not collected.
        for key in ("unlandable", "excluded"):
            listed = doc.get(key)
            if listed is None:
                continue
            if not isinstance(listed, (list, dict)):
                raise _Unreadable(WITHHELD_OWN_DELTA_FILE)
            withheld.update(_rel(rel, WITHHELD_OWN_DELTA_FILE) for rel in listed)
    if marker is not None:
        artifacts = _mapping(marker.get("run_artifacts"), "halted.json")
        listed = artifacts.get("withheld")
        if listed is not None:
            if not isinstance(listed, (list, dict)):
                raise _Unreadable("halted.json")
            withheld.update(_rel(rel, "halted.json") for rel in listed)
    return blobs, withheld


def _ended_without_marker(root: Path, run_id: str, record: Path, names: set) -> "bool | str":
    """True, False, or the evidence path the ending rests on (ended only if HEAD tracks it)."""
    from coordinator_core.ops.dispatch_emit import ask_contract
    from coordinator_core.ops.dispatch_emit.land_run import _RECORDED_EXIT_OUTCOMES
    from coordinator_core.ops.dispatch_emit.run_artifacts import outcome_rel

    stage = None
    if ask_contract.RUN_STAGE_FILE in names:
        stage = _load_object(record / ask_contract.RUN_STAGE_FILE).get("stage")
    if stage in ("staged", "executing"):
        return False
    if ask_contract.RUN_OUTCOME_FILE in names:
        loop = _load_object(record / ask_contract.RUN_OUTCOME_FILE).get("objective_loop")
        if isinstance(loop, dict) and loop.get("outcome") in _RECORDED_EXIT_OUTCOMES:
            return True
    if stage == "landed":
        return True
    rel = outcome_rel(run_id)
    if not (root / rel).is_file():
        return False
    state = _load_object(root / rel).get("state")
    return rel if state in ("landed", "shipped", "abandoned") else False


def _gather(root: Path, run_id: str) -> "_Run | Verdict":
    """A `_Run` still to be checked, or the `Verdict` already settled for it."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run
    from coordinator_core.ops.dispatch_emit.halt_tree_evict import BLOBS_DIR

    if not safe_id(run_id):
        return _keep(UNSAFE_ID)
    try:
        folder = root / ask_contract.RECORD_DIR_ROOT / run_id
        if not folder.is_dir():
            return _keep(MISSING)
        record = ask_contract.record_dir(root, run_id)
        with os.scandir(record) as entries:
            names = {e.name for e in entries}

        marker = None
        landed_sha = None
        halted = None
        evidence = None
        status = None
        if halted_run.HALTED_FILE in names:
            try:
                marker = halted_run.read_strict(record)
            except ValueError:
                return _keep(UNREADABLE)
        if marker is None:
            ended = _ended_without_marker(root, run_id, record, names)
            if not ended:
                return _keep(NOT_ENDED)
            if isinstance(ended, str):
                evidence = ended
        else:
            status = marker.get("status")
            if status == halted_run.STATUS_HALTED:
                kind = marker.get("halted")
                if kind in _HELD_HALT_KINDS or halted_run.halt_is_resumable(kind):
                    return _keep(NOT_ENDED)
                halted = marker
            elif status not in (halted_run.STATUS_LANDED, halted_run.STATUS_SUPERSEDED, halted_run.STATUS_CLOSED):
                return _keep(NOT_ENDED)
            sha = marker.get("sha")
            if isinstance(sha, str) and _SHA40.fullmatch(sha):
                landed_sha = sha

        blobs, withheld = _held_records(record, names, marker)
        bare = [p for p in withheld if p not in blobs and not p.startswith(ask_contract.RECORD_DIR_ROOT + "/")]
        if bare:
            return _keep(NO_BLOB, bare)

        named = set().union(*blobs.values())
        for base in {folder, record}:
            try:
                with os.scandir(base / BLOBS_DIR) as entries:
                    stray = [f"{BLOBS_DIR}/{e.name}" for e in entries if e.name not in named]
            except FileNotFoundError:
                continue
            if stray:
                return _keep(UNINDEXED, stray)
        return _Run(run_id, record, blobs, landed_sha, halted, evidence, folder, status)
    except _Unreadable:
        return _keep(UNREADABLE)
    except (OSError, ValueError):
        return _keep(READ_ERROR)


def _landed(root: Path, run: _Run, rel: str, sha: str, committed: Optional[str]) -> bool:
    """True when `committed` is the recorded blob `sha`, or the checkin form of the run's own copy of it."""
    from coordinator_core.ops.dispatch_emit.halt_tree_evict import BLOBS_DIR
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha, checkin_form

    if committed is None:
        return False
    if committed == sha:
        return True
    try:
        data = (run.record / BLOBS_DIR / sha).read_bytes()
        if blob_sha(data) != sha:
            return False
        form = checkin_form(root, rel, data)
    except (OSError, ValueError):
        return False
    return form is not None and blob_sha(form) == committed


def _reachable_trees(root: Path, shas: set) -> dict:
    """``{commit sha: tree sha}`` for each of `shas` HEAD is or descends from; empty on any failed read.

    At most one git process, none when every readable sha is HEAD itself."""
    from coordinator_core.git.commit_walk import commit_meta
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_state import head_sha
    from coordinator_core.git_ancestry import ancestors_of

    try:
        common = resolve_git_common_dir(root)
        head = head_sha(root)
        if head is None:
            return {}
        metas = {sha: commit_meta(common, sha) for sha in sorted(shas)}
        readable = [sha for sha, meta in metas.items() if meta is not None and meta["tree"]]
        ok, reached = ancestors_of([sha for sha in readable if sha != head], head, cwd=str(root))
    except Exception:  # noqa: BLE001 -- an unproven ancestor holds its runs
        return {}
    at_head = {head} if head in readable else set()
    return {sha: metas[sha]["tree"] for sha in at_head | (reached if ok else set())}


def _head_shas(root: Path, runs: list) -> dict:
    """``{rel: blob sha}`` at HEAD for every recorded and evidence path; empty when HEAD is unreadable."""
    from coordinator_core.git.git_state import head_blobs

    wanted = {rel for run in runs for rel in run.blobs}
    wanted.update(run.evidence for run in runs if run.evidence)
    try:
        return {rel: sha for rel, (_mode, sha) in head_blobs(root, sorted(wanted)).items()}
    except Exception:  # noqa: BLE001 -- an unreadable HEAD lands nothing
        return {}


def _not_at_head(root: Path, runs: list, heads: dict) -> dict:
    """``{run_id: (run, [(rel, sha)])}`` for each run with a recorded blob HEAD does not carry."""
    open_: dict = {}
    for run in runs:
        left = [
            (rel, sha)
            for rel, shas in run.blobs.items()
            for sha in shas
            if not _landed(root, run, rel, sha, heads.get(rel))
        ]
        if left:
            open_[run.run_id] = (run, left)
    return open_


def _unlanded(root: Path, open_: dict, trees: dict) -> dict:
    """``{run_id: [rel]}`` for each run of `open_` whose landed commit does not carry its blobs either.
    `trees` is `_reachable_trees`' answer."""
    from coordinator_core.git.git_state import read_tree_spine

    by_commit: dict = {}
    for run, left in open_.values():
        if run.landed_sha is not None:
            by_commit.setdefault(run.landed_sha, []).append((run, left))
    if by_commit:
        for commit, tree in trees.items():
            if commit not in by_commit:
                continue
            rels = sorted({rel for _run, left in by_commit[commit] for rel, _sha in left})
            try:
                spine = read_tree_spine(root, rels, root_tree_sha=tree)
            except Exception:  # noqa: BLE001 -- an unreadable tree holds its runs
                spine = None
            if spine is None:
                continue
            for run, left in by_commit[commit]:
                still = []
                for rel, sha in left:
                    parent, _, leaf = rel.rpartition("/")
                    entry = spine.get(parent, {}).get(leaf)
                    if not _landed(root, run, rel, sha, entry[1] if entry else None):
                        still.append((rel, sha))
                open_[run.run_id] = (run, still)
    return {run_id: sorted({rel for rel, _sha in left}) for run_id, (_run, left) in open_.items() if left}


def _registry_scan(root: Path, owners: dict) -> Optional[object]:
    """The fire-registry scan, or None when unreadable; made once per `owners`."""
    from coordinator_core.ops.workflow_fire import session_runs

    if None not in owners:
        owners[None] = session_runs._scan_registry(root)[0]
    return owners[None]


def _driver_verdict(root: Path, run: _Run, owners: dict) -> Verdict:
    """The verdict of a `halted` run that holds nothing: clearable only when terminal with no driver.

    `owners` caches one fire-registry scan per call for markers that name no fire."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.halt_driver_liveness import LIVE, UNKNOWN, halt_driver_state
    from coordinator_core.ops.dispatch_emit.run_terminality import classify_marker

    try:
        marker, record = run.marker, None
        if not marker.get(halted_run.HALT_FIRE_FIELD):
            from coordinator_core.ops.workflow_fire import session_runs

            scan = _registry_scan(root, owners)
            owner = None
            if scan is not None and run.run_id in scan.by_run:
                owner = session_runs._ownership(root, run.run_id, scan)
            if owner is None or owner.fire_id is None:
                return _keep(DRIVER_UNKNOWN)
            marker = {**marker, halted_run.HALT_FIRE_FIELD: owner.fire_id}
            record = owner.record
        state = halt_driver_state(root, run.run_id, marker, record=record)["state"]
        if state == LIVE:
            return _keep(DRIVER_LIVE)
        if state == UNKNOWN:
            return _keep(DRIVER_UNKNOWN)
        answer = classify_marker(root, run.run_id, marker, reconcile=False)
    except Exception:  # noqa: BLE001 -- an unclassified run is kept
        return _keep(READ_ERROR)
    if not answer["terminal"] or answer["resumable"]:
        return _keep(NOT_ENDED)
    return Verdict(True, CLEARABLE)


def _run_ids(root: Path) -> list:
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import ask_contract

    try:
        with os.scandir(root / ask_contract.RECORD_DIR_ROOT) as entries:
            return sorted(e.name for e in entries if e.is_dir() and safe_id(e.name))
    except FileNotFoundError:
        return []


def _journal_verdict(root: Path, run: _Run, check, landed: bool) -> Verdict:
    """The verdict of an otherwise-clearable run on its journal; `landed` is its landing evidence."""
    from coordinator_core.ops.dispatch_emit.own_edit_journal import journal_path

    folders = list(dict.fromkeys((run.folder, run.record)))
    result = check.read(folders)
    if result.paths:
        return _keep(UNCOMMITTED_EDIT, result.paths)
    if result.state == "read" or landed:
        return Verdict(True, CLEARABLE)
    if result.state == "bad":
        found = [journal_path(f) for f in folders]
        return _keep(UNREADABLE_JOURNAL, [Path(os.path.relpath(p, root)).as_posix() for p in found if os.path.lexists(p)])
    return _keep(NO_JOURNAL)


def _verdicts(
    root: Path, names: list, deadline: Optional[float] = None, journal_deadline: Optional[float] = None
) -> dict:
    """Verdicts for a name-ordered prefix of `names`, at least one.

    The prefix is all of them unless gathering passes `deadline`, or a journal is still to be read after
    `journal_deadline` (both process time)."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.run_clearable_journal import JournalCheck

    out: dict = {}
    pending: list = []
    landed: set = set()
    owners: dict = {}
    evidence_shas: set = set()
    for name in names:
        if deadline is not None and out and (
            len(out) >= PAGE_MAX_RUNS
            or time.process_time()
            + len(landed) * LANDED_SHA_CHARGE_SECONDS
            + len(evidence_shas - landed) * EVIDENCE_SHA_CHARGE_SECONDS
            >= deadline
        ):
            break
        got = _gather(root, name)
        if isinstance(got, _Run):
            pending.append(got)
            if got.blobs and got.landed_sha:
                landed.add(got.landed_sha)
            elif got.status == halted_run.STATUS_LANDED and got.landed_sha:
                evidence_shas.add(got.landed_sha)
            # Scan here, not after gathering, so its cost counts against the page's deadline.
            if deadline is not None and got.marker is not None and not got.marker.get(halted_run.HALT_FIRE_FIELD):
                try:
                    _registry_scan(root, owners)
                except Exception:  # noqa: BLE001 -- `_driver_verdict` retries and keeps the run
                    pass
            out[name] = None
        else:
            out[name] = got

    heads = _head_shas(root, pending) if pending else {}
    ended = [run for run in pending if run.evidence is None or run.evidence in heads]
    open_ = _not_at_head(root, ended, heads)
    landing_shas = {r.run_id: r.landed_sha for r in ended if r.status == halted_run.STATUS_LANDED and r.landed_sha}
    shas = {run.landed_sha for run, _left in open_.values() if run.landed_sha}
    shas.update(landing_shas.values())
    trees = _reachable_trees(root, shas) if shas else {}
    held = _unlanded(root, open_, trees)

    by_name = {run.run_id: run for run in pending}
    check = None
    verdicts: dict = {}
    for name, settled in out.items():
        run = by_name.get(name)
        if run is None:
            verdicts[name] = settled
            continue
        if run.evidence is not None and run.evidence not in heads:
            verdict = _keep(NOT_ENDED)
        elif name in held:
            verdict = _keep(UNLANDED_BLOB, held[name])
        elif run.marker is not None:
            verdict = _driver_verdict(root, run, owners)
        else:
            verdict = Verdict(True, CLEARABLE)
        if verdict.clearable:
            if journal_deadline is not None and verdicts and time.process_time() >= journal_deadline:
                break
            try:
                check = check or JournalCheck(root)
                verdict = _journal_verdict(root, run, check, landing_shas.get(name) in trees)
            except Exception:  # noqa: BLE001 -- an unjudged journal holds its run
                verdict = _keep(READ_ERROR)
        verdicts[name] = verdict
    return verdicts


def clearable_runs(root: Path, run_ids: Optional[Iterable[str]] = None) -> dict:
    """``{run_id: Verdict}`` for `run_ids`, or every run under ``state/warp``, in name order.

    `root` is the worktree root. Only a `Verdict` with ``clearable`` true permits removing a run's
    ``prompts/`` or ``withheld-blobs/``. Read-only, at most one git process, no time stop."""
    root = Path(root)
    names = _run_ids(root) if run_ids is None else sorted(set(run_ids))
    return _verdicts(root, names)


def _refuse(error: str) -> dict:
    return {"ok": False, "error": error}


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.clearable_runs": one page of `clearable_runs` in name order.

    Params: ``run_ids`` (list, narrows), ``after`` (run id, exclusive), ``detail`` (bool). Reply:
    ``{ok, clearable, held_counts, examined, next_after}``; ``detail`` adds ``held``."""
    from coordinator_core.lifecycle import main_worktree_root
    from coordinator_core.ops._path_guard import safe_id

    started = time.process_time()
    if repo_root is None:
        return _refuse(f"{OP_NAME} requires repo_root")
    # The engine keys this op `show_top`: repo_root is the worktree root. `main_worktree_root` also takes `<repo>/.git`.
    try:
        root = Path(main_worktree_root(Path(repo_root)))
    except ValueError as exc:
        return _refuse(f"{OP_NAME}: {exc}")
    params = params if isinstance(params, dict) else {}
    run_ids = params.get("run_ids")
    if run_ids is not None:
        if not isinstance(run_ids, list) or not all(isinstance(r, str) and safe_id(r) for r in run_ids):
            return _refuse(f"{OP_NAME}: run_ids must be a list of run ids")
    after = params.get("after")
    if after is not None and not (isinstance(after, str) and safe_id(after)):
        return _refuse(f"{OP_NAME}: after must be a run id")

    try:
        names = _run_ids(root) if run_ids is None else sorted(set(run_ids))
    except OSError as exc:
        return _refuse(f"{OP_NAME}: cannot list runs: {exc}")
    if after is not None:
        names = [n for n in names if n > after]
    verdicts = _verdicts(
        root,
        names,
        deadline=started + PAGE_BUDGET_SECONDS,
        journal_deadline=started + PAGE_JOURNAL_BUDGET_SECONDS,
    )

    counts: dict = {}
    for verdict in verdicts.values():
        if not verdict.clearable:
            counts[verdict.reason] = counts.get(verdict.reason, 0) + 1
    reply = {
        "ok": True,
        "clearable": [n for n, v in verdicts.items() if v.clearable],
        "held_counts": counts,
        "examined": len(verdicts),
        "next_after": names[len(verdicts) - 1] if len(verdicts) < len(names) else None,
    }
    if params.get("detail") is True:
        reply["held"] = [
            {"run_id": n, "reason": v.reason, "paths": list(v.paths)}
            for n, v in verdicts.items() if not v.clearable
        ]
    return reply
