"""Evaluate one typed stage_wait blocker (live, cleared, dead, pending) by file reads only."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, NamedTuple, Optional

from coordinator_core.ops.dispatch_emit import ask_contract, co_tenant_owner, halted_run, pending_oracle, run_token, stage_wait
from coordinator_core.ops.dispatch_emit.ask_contract import (
    HALT_DEPENDENTS_UNSTARTED,
    RECORD_DIR_ROOT,
    read_run_stage,
    record_dir,
)

LIVE = "live"
CLEARED = "cleared"
DEAD = "dead"
PENDING = "pending"
STATES = (LIVE, CLEARED, DEAD, PENDING)

_HALT_CANCELLED = "cancelled"
_SHA = re.compile(r"[0-9a-f]{40}")
_VERDICTS_MAX = 512
_VERDICTS: dict = {}

UNDRIVEN_HALT_AGE_S: float = 1800.0
_POSITIVE_DEAD_BASES = frozenset({"stable-pid", "harness-registry-superseded", "host-gone", "terminal-receipt"})

_REMOTE_CLEARED = frozenset({"ended", "landed", "cleared", "done"})
_REMOTE_DEAD = frozenset({"halted", "failed", "dead"})
_REMOTE_LIVE = frozenset({"running", "live"})


class Verdict(NamedTuple):
    """`(state, payload)`; `cleared` and `dead` read the state for callers that test a flag."""

    state: str
    payload: dict

    @property
    def cleared(self) -> bool:
        return self.state == CLEARED

    @property
    def dead(self) -> bool:
        return self.state == DEAD


def _stat_sig(path: Optional[Path]) -> Optional[tuple]:
    if path is None:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _host_dead_basis(root: Path, owner: str) -> Optional[tuple]:
    """`(session_id, basis)` when the live token's owning session reads positively dead; None for any indeterminate witness."""
    try:
        from coordinator_core.session import liveness

        sid = (run_token._read_rec(root, owner) or {}).get("session_id")
        if not (isinstance(sid, str) and sid):
            return None
        live, basis = liveness.session_live_with_basis(sid, cwd=str(root))
    except Exception:
        return None
    if live is False and basis in _POSITIVE_DEAD_BASES:
        return sid, basis
    return None


def _minted_unstarted_owner_gone(root: Path, owner: str) -> bool:
    """True inside the mint grace when the owner session's registry row is positively exited (dead pid, or no row past the startup grace), no Workflow is executing and the run-stage record shows no fire or progress past `minted`; False on any unreadable source or an absent session id."""
    try:
        from coordinator_core import warp_live

        record = run_token._read_rec(root, owner) or {}
        if run_token.is_unreadable(record):
            return False
        sid = record.get("session_id")
        minted = record.get("minted_at")
        if not (isinstance(sid, str) and sid and isinstance(minted, (int, float))):
            return False
        if not warp_live._owner_exited(sid, float(minted)):
            return False
        if co_tenant_owner._workflow_executing(root, owner):
            return False
        stage = read_run_stage(root, owner) or {}
        return stage.get("stage") in (None, "minted") and not stage.get("fire_id")
    except Exception:  # noqa: BLE001 -- an unreadable source is no evidence of death
        return False


def _leg_artifacts(root: Path, owner: str) -> bool:
    """True when the run's record dir holds a non-empty edit journal, write prints or leg bindings, of any age; an unreadable file counts as present."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal, run_write_prints

    rdir = record_dir(root, owner)
    for name in (own_edit_journal.JOURNAL_FILE, run_write_prints.PRINTS_FILE, run_write_prints.AGENT_RUNS_FILE):
        try:
            if (rdir / name).stat().st_size > 0:
                return True
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return True
    return False


def _never_fired(root: Path, owner: str) -> bool:
    """True for a live token minted past the heartbeat window with no executing Workflow and no recent run-stage heartbeat; a run whose legs left artifacts needs `producers_dead` instead. False on any unreadable source."""
    try:
        minted = run_token.minted_at(root, owner)
        if minted is None:
            return False
        if time.time() - minted <= co_tenant_owner._HEARTBEAT_WINDOW_S:
            return _minted_unstarted_owner_gone(root, owner)
        # trap: `_recent_heartbeat` reads a `minted` stage as a heartbeat at any age, so past the window only the owner-gone witness releases an unstarted mint.
        if _minted_unstarted_owner_gone(root, owner):
            return True
        if _leg_artifacts(root, owner):
            return co_tenant_owner.producers_dead(root, owner)
        return not co_tenant_owner._workflow_executing(root, owner) and not co_tenant_owner._recent_heartbeat(root, owner)
    except Exception:  # noqa: BLE001 -- an unreadable source is no evidence of death
        return False


def orphan_fires_terminal(root: Path, run_id: str) -> bool:
    """True only when the run has at least one fire record, no fire of it is live, every record's driver reads GONE (the
    witness `halted_run.reconcile_terminal_fire_stage` uses), no Workflow is executing it and its run-stage shows no
    recent heartbeat. False on any exception or unreadable source: an unknown is never a death verdict."""
    try:
        from coordinator_core.ops.dispatch_emit import staged_stall
        from coordinator_core.ops.dispatch_emit.halt_driver_liveness import GONE, halt_driver_state

        records = staged_stall.fire_records_for_run(root, run_id)
        if not records or halted_run.fire_live(root, run_id):
            return False
        for _path, record in records:
            fire_id = record.get(halted_run.HALT_FIRE_FIELD) if isinstance(record, dict) else None
            if not (isinstance(fire_id, str) and fire_id):
                return False
            if halt_driver_state(root, run_id, {halted_run.HALT_FIRE_FIELD: fire_id}, record=record)["state"] != GONE:
                return False
        return not co_tenant_owner._workflow_executing(root, run_id) and not co_tenant_owner._recent_heartbeat(root, run_id)
    except Exception:  # noqa: BLE001 -- an unreadable source is no evidence of death
        return False


def _never_launched(root: Path, owner: str) -> bool:
    """True when the run's stage record is a bare `minted` (no `plan_started_at`, no `phase`) and no workflow executes; False on any unreadable source."""
    try:
        stage = ask_contract.read_run_stage(root, owner) or {}
        if stage.get("stage") != "minted" or stage.get("plan_started_at") or "phase" in stage:
            return False
        return not co_tenant_owner._workflow_executing(root, owner)
    except Exception:  # noqa: BLE001 -- an unreadable source is no evidence of death
        return False


def _with_undriven(verdict: Verdict) -> Verdict:
    mtime = verdict.payload.get("marker_mtime")
    if verdict.state != LIVE or not isinstance(mtime, (int, float)):
        return verdict
    return Verdict(LIVE, {**verdict.payload, "undriven_s": max(0.0, time.time() - mtime)})


_FOLLOW_MAX = 4

UNFIRED_ORPHAN_BOUND_S: float = 600.0


def _unfired_orphan(root: Path, owner: str, now: float) -> bool:
    """True for a live token minted over `UNFIRED_ORPHAN_BOUND_S` ago whose run never fired: no executing workflow, no halt marker, no run-stage record. Any read failure is False (stays live)."""
    try:
        minted = run_token.minted_at(root, owner)
        if minted is None or now - minted <= UNFIRED_ORPHAN_BOUND_S:
            return False
        if ask_contract.read_run_stage(root, owner) is not None:
            return False
        if halted_run.read_strict(record_dir(root, owner)) is not None:
            return False
        return not co_tenant_owner._workflow_executing(root, owner)
    except Exception:  # noqa: BLE001 -- an unreadable source never kills a holder
        return False


unfired_orphan = _unfired_orphan


def _spooled_behind_waiter(root: Path, owner: str) -> bool:
    """True when `owner` has no executing workflow and its only continuation is a refire held in the ask spool behind a run whose stage-wait parks on `owner`: a circular wait. Any read failure is False (stays live)."""
    try:
        from coordinator_core.ask_spool import held

        behind_runs = held.waiting_on(root, owner)
        if not behind_runs or co_tenant_owner._workflow_executing(root, owner):
            return False
        return any(owner in ((stage_wait.read(root, behind) or {}).get("blockers") or ()) for behind in behind_runs)
    except Exception:  # noqa: BLE001 -- an unreadable source never kills a holder
        return False


def _marker_dead(root: Path, owner: str, marker: dict) -> bool:
    """True when `dispatch.run_terminality`'s read-only classifier calls the marker terminal and not resumable, and a halted one is no `commit` pause (parked for a resume) and withheld nothing. A live driver, a resumable halt or any withheld work keeps it live."""
    from coordinator_core.ops.dispatch_emit import run_terminality

    reply = run_terminality.classify_marker(root, owner, marker, reconcile=False)
    if not reply["terminal"] or reply["resumable"]:
        return False
    if marker.get("status") != halted_run.STATUS_HALTED:
        return True
    return marker.get("halted") != "commit" and not halted_run._withheld_of(marker)


def _run_end(root: Path, owner: str, home: Optional[Path] = None, _depth: int = 0) -> Verdict:
    """The owner's end state; a halted, token-less run keeps its verdict while its token record and `halted.json` keep their stat signature."""
    key = (str(root), owner)
    live_path = run_token._record_path(root, owner, home=home)
    held = _VERDICTS.get(key)
    if held is not None and held[0] == (_stat_sig(live_path), _stat_sig(held[1])):
        return _with_undriven(held[2])
    try:
        token_live = run_token.is_live(root, owner)
        live = token_live
        gone = _host_dead_basis(root, owner) if live else None
        if gone is not None:
            live = False
        if live and gone is None and _unfired_orphan(root, owner, time.time()):
            return Verdict(DEAD, {"basis": "unfired-orphan"})
        if live and gone is None and _spooled_behind_waiter(root, owner):
            return Verdict(DEAD, {"basis": "spooled-behind-waiter"})
        if live and (_never_fired(root, owner) or orphan_fires_terminal(root, owner)):
            # trap: a token minted long ago with no fire record, no owner-session launch and no run-stage
            # heartbeat is the positive artifact fact "never fired", not a recency verdict on a run that
            # started (docs/decisions/2026-12-02-a-positive-host-gone-witness-is-a-death-verdict.md,
            # 2026-08-19-abandonment-is-not-a-death-verdict.md). The minted_at grace keeps the mint->fire gap
            # live. `never-fired` stays out of _POSITIVE_DEAD_BASES: it does not feed the host-gone path.
            live = False
        if live and not co_tenant_owner._launcherless_halted(root, owner):
            return Verdict(LIVE, {})
        rdir = record_dir(root, owner)
        marker = halted_run.read_strict(rdir)
    except (ValueError, OSError):
        return Verdict(LIVE, {})
    if marker is None:
        from coordinator_core.ops.dispatch_emit import live_run_index

        # trap: a landing run has no live token and no halt marker yet; it must not read as cleared.
        if run_token.landing_held(root, owner) and not live_run_index.run_is_stale(root, owner):
            return Verdict(LIVE, {})
        if gone is not None:
            if _never_launched(root, owner):
                return Verdict(DEAD, {"basis": "dead-submitter-orphan", "session_id": gone[0]})
            return Verdict(CLEARED, {"basis": gone[1], "session_id": gone[0]})
        return Verdict(CLEARED, {})
    status = marker.get("status")
    sizing_rel = marker.get("sizing_rel")
    if status == halted_run.STATUS_RESUMED:
        # trap: a resume that minted a new run id leaves this marker `resumed` forever; the hold follows
        # the newest later run of the sizing, else an entry behind it never wakes.
        later = [] if token_live or _depth >= _FOLLOW_MAX else co_tenant_owner._later_runs(root, owner, sizing_rel)
        return _run_end(root, later[-1], home, _depth + 1) if later else Verdict(PENDING, {})
    if status == halted_run.STATUS_SUPERSEDED and co_tenant_owner.landed_successor(root, owner, sizing_rel):
        return Verdict(CLEARED, {})
    if status not in (halted_run.STATUS_HALTED, halted_run.STATUS_SUPERSEDED):
        return Verdict(CLEARED, {})
    if not (isinstance(sizing_rel, str) and sizing_rel):
        return Verdict(CLEARED, {})
    marker_path = rdir / halted_run.HALTED_FILE
    try:
        mtime = marker_path.stat().st_mtime
    except OSError:
        mtime = 0.0
    halt = marker.get("halted")
    payload = {"halted": halt, "sizing_rel": sizing_rel, "marker_mtime": mtime}
    if gone is not None:
        payload["host_gone"] = True
    dead = not (token_live and status == halted_run.STATUS_HALTED) and _marker_dead(root, owner, marker)
    if dead and halt == "abandoned_at_minted":
        payload["basis"] = "abandoned-at-minted"
    verdict = Verdict(DEAD if dead else LIVE, payload)
    if dead and not token_live and status == halted_run.STATUS_HALTED \
            and rdir.parent.as_posix().endswith(RECORD_DIR_ROOT):
        if len(_VERDICTS) >= _VERDICTS_MAX:
            _VERDICTS.clear()
        _VERDICTS[key] = ((_stat_sig(live_path), _stat_sig(marker_path)), marker_path, verdict)
    return _with_undriven(verdict)


def run_terminal(root: Path, run_id: str) -> bool:
    """True when the run's `halted.json` shows it ended and will not land its footprint: a terminal status
    (landed, superseded, closed: `halted_run.payload_is_terminal`), or a halt of kind cancelled,
    `abandoned_at_minted` or `criterion_not_met` with no live fire. A token inside its TTL does not
    make it live. False on no marker or any unreadable source: an unknown is never a death verdict."""
    try:
        from coordinator_core.ops.warp_run_deliverable import ABANDONED_AT_MINTED

        marker = halted_run.read_strict(record_dir(root, run_id))
        if marker is None:
            return False
        if halted_run.payload_is_terminal(marker):
            return True
        kinds = (_HALT_CANCELLED, ABANDONED_AT_MINTED, "criterion_not_met")
        return (
            marker.get("status") == halted_run.STATUS_HALTED
            and marker.get("halted") in kinds
            and not halted_run.fire_live(root, run_id)
        )
    except Exception:  # noqa: BLE001 -- an unreadable marker keeps the run a blocker
        return False


def _run_landed(root: Path, run_id: str) -> Verdict:
    """Cleared only on a `landed` marker carrying a 40-hex `sha`, returned as payload; an unreadable or sha-less marker is pending."""
    try:
        marker = halted_run.read_strict(record_dir(root, run_id))
    except (OSError, ValueError):
        return Verdict(PENDING, {})
    if marker is None or marker.get("status") != halted_run.STATUS_LANDED:
        return _run_end_when_unlanded(root, run_id, marker)
    sha = marker.get("sha")
    if isinstance(sha, str) and _SHA.fullmatch(sha):
        return Verdict(CLEARED, {"sha": sha})
    return Verdict(PENDING, {})


def _run_end_when_unlanded(root: Path, run_id: str, marker: Optional[dict]) -> Verdict:
    """A run that has not landed: still running or marker trailing is pending; a dead run is dead, and it never lands."""
    verdict = _run_end(root, run_id)
    if verdict.state == DEAD:
        return verdict
    return Verdict(PENDING, {})


def _file_state(root: Path, blocker: Mapping) -> Verdict:
    """`ref` is a repo-relative path; `expect` is `exists` (default) or `absent`; `mtime_after` (epoch seconds) additionally requires a newer mtime."""
    ref = str(blocker["ref"]).replace("\\", "/")
    pure = PurePosixPath(ref)
    if pure.is_absolute() or ".." in pure.parts or re.match(r"^[A-Za-z]:", ref):
        return Verdict(PENDING, {"reason": "path-not-repo-relative"})
    try:
        st = (Path(root) / pure).stat()
    except OSError:
        st = None
    expect = blocker.get("expect", "exists")
    if expect == "absent":
        return Verdict(CLEARED if st is None else LIVE, {})
    if st is None:
        return Verdict(LIVE, {})
    after = blocker.get("mtime_after")
    if isinstance(after, (int, float)) and not isinstance(after, bool) and st.st_mtime <= after:
        return Verdict(LIVE, {})
    return Verdict(CLEARED, {"mtime": st.st_mtime})


def _oracle_check(root: Path, blocker: Mapping) -> Verdict:
    """Cleared when the PM flag for (`ref` run id, `row`) is absent; `row` names the flag's row id."""
    row = blocker.get("row")
    if not isinstance(row, str) or not row:
        return Verdict(PENDING, {"reason": "row-missing"})
    try:
        flag = pending_oracle.flag_path(root, str(blocker["ref"]), row)
    except (OSError, ValueError):
        return Verdict(PENDING, {})
    return Verdict(LIVE if flag.exists() else CLEARED, {})


def remote_result_path(root: Path, ref: str) -> Optional[Path]:
    """Where the background drain writes a `remote_run` blocker's cached result, beside the wait records; None for an unsafe ref."""
    directory = stage_wait._wait_dir(root)
    if directory is None or not re.fullmatch(r"[A-Za-z0-9._-]+", ref or ""):
        return None
    return directory / f"remote-{ref}.json"


def _remote_run(root: Path, blocker: Mapping) -> Verdict:
    """Maps the cached result's `status` (`ended|landed|cleared|done`, `halted|failed|dead`, `running|live`); no result yet is pending."""
    import json

    path = remote_result_path(root, str(blocker["ref"]))
    if path is None:
        return Verdict(PENDING, {})
    try:
        result: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Verdict(PENDING, {})
    status = result.get("status") if isinstance(result, dict) else None
    if status in _REMOTE_CLEARED:
        return Verdict(CLEARED, {k: v for k, v in result.items() if k == "sha"})
    if status in _REMOTE_DEAD:
        return Verdict(DEAD, {"status": status})
    if status in _REMOTE_LIVE:
        return Verdict(LIVE, {})
    return Verdict(PENDING, {})


COMMIT_CACHE_NAME = "commit-landed.cache"
SPOOL_REF_PREFIX = "spool:"
_SPOOL_ID = re.compile(r"[A-Za-z0-9._-]+")


def commit_ref_path(ref: str) -> Optional[str]:
    """`ref` as a normalised repo-relative posix path, None when absolute, escaping or empty."""
    text = str(ref).replace("\\", "/")
    pure = PurePosixPath(text)
    if pure.is_absolute() or ".." in pure.parts or re.match(r"^[A-Za-z]:", text):
        return None
    norm = pure.as_posix()
    return None if norm in ("", ".") else norm


def commit_ref_problem(ref: object) -> Optional[str]:
    """Why `ref` is no `commit_landed` ref (a 40-hex sha or a repo-relative path), else None."""
    if not isinstance(ref, str) or not ref:
        return "commit_landed ref must be a 40-hex sha or a repo-relative path"
    if _SHA.fullmatch(ref) or commit_ref_path(ref) is not None:
        return None
    return f"commit_landed ref {ref!r} is neither a 40-hex sha nor a repo-relative path"


def commit_identity(blocker: Mapping) -> Optional[str]:
    """The cache key of one `commit_landed` blocker; None for a path blocker with no `base` or an unusable ref."""
    ref = blocker.get("ref")
    if not isinstance(ref, str) or not ref:
        return None
    if _SHA.fullmatch(ref):
        return f"sha:{ref}"
    path = commit_ref_path(ref)
    base = blocker.get("base")
    if path is None or not (isinstance(base, str) and _SHA.fullmatch(base)):
        return None
    return f"path:{base}:{path}"


def commit_cache_path(root: Path) -> Optional[Path]:
    """Where `held.refresh_commits` writes the `commit_landed` results, beside the wait records."""
    directory = stage_wait._wait_dir(root)
    return None if directory is None else directory / COMMIT_CACHE_NAME


def read_commit_cache(root: Path) -> dict:
    """The cache's `{sig, checked_at, entries}` object; empty when absent or unreadable."""
    import json

    path = commit_cache_path(root)
    if path is None:
        return {}
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return cache if isinstance(cache, dict) else {}


def _commit_landed(root: Path, blocker: Mapping) -> Verdict:
    """Reads the cache only: a blocker `refresh_commits` has not yet judged, or cannot judge, is pending."""
    ident = commit_identity(blocker)
    if ident is None:
        return Verdict(PENDING, {"reason": "ref-or-base-unusable"})
    entries = read_commit_cache(root).get("entries")
    entry = entries.get(ident) if isinstance(entries, dict) else None
    if not isinstance(entry, dict):
        return Verdict(PENDING, {"reason": "not-refreshed"})
    if entry.get("state") == "cleared":
        return Verdict(CLEARED, {"sha": entry["sha"]} if entry.get("sha") else {})
    return Verdict(LIVE if entry.get("state") == "live" else PENDING, {})


def _served_root(repo: object) -> Optional[Path]:
    """The absolute directory a blocker's `repo` names, None when it is not one."""
    if not isinstance(repo, str) or not os.path.isabs(repo):
        return None
    path = Path(repo)
    return path if path.is_dir() else None


def spool_minted_run(root: Path, ref: str) -> Optional[str]:
    """The `run_id` the `.minted` header of the `spool:<id>` ref's entry holds; None for any other ref, an unsafe id, or an entry not minted (or unreadable)."""
    from coordinator_core.ask_spool import record

    if not ref.startswith(SPOOL_REF_PREFIX):
        return None
    spool_id = ref[len(SPOOL_REF_PREFIX):]
    if not _SPOOL_ID.fullmatch(spool_id):
        return None
    try:
        run_id = record.read_entry(record.entry_path(str(root), spool_id, record.MINTED_SUFFIX))[0].get("run_id")
    except (OSError, ValueError):
        return None
    return run_id if isinstance(run_id, str) and run_id else None


def _spool_ref(root: Path, blocker: Mapping, ref: str) -> Verdict:
    """`spool:<id>` is the run its entry minted; pending until the header holds a `run_id`, dead once withdrawn or unknown."""
    from coordinator_core.ask_spool import record

    spool_id = ref[len(SPOOL_REF_PREFIX):]
    if not _SPOOL_ID.fullmatch(spool_id):
        return Verdict(PENDING, {"reason": "spool-id-unsafe"})
    repo = str(root)
    run_id = spool_minted_run(root, ref)
    if run_id:
        return evaluate(root, {k: v for k, v in blocker.items() if k != "repo"} | {"ref": run_id})
    if os.path.exists(record.entry_path(repo, spool_id, record.MINTED_SUFFIX)):
        return Verdict(PENDING, {})
    if any(
        os.path.exists(record.entry_path(repo, spool_id, suffix))
        for suffix in (record.WITHDRAWN_SUFFIX, record.LEGACY_WITHDRAWN_SUFFIX)
    ):
        return Verdict(DEAD, {"reason": "spool-withdrawn"})
    if any(
        os.path.exists(record.entry_path(repo, spool_id, suffix))
        for suffix in (record.PENDING_SUFFIX, record.CLAIMED_SUFFIX)
    ):
        return Verdict(PENDING, {})
    return Verdict(DEAD, {"reason": "spool-unknown"})


def evaluate(root: Path, blocker: Mapping) -> Verdict:
    """`(state, payload)` of one typed blocker: `live` (still running), `cleared`, `dead` (will never clear) or `pending` (undecidable now).

    A blocker `repo` (an absolute directory) is evaluated against that root, read-only; a `run_end` or `run_landed`
    ref of the form `spool:<id>` is the run that spool entry minted."""
    root = Path(root)
    kind = blocker.get("kind", "run_end")
    ref = blocker.get("ref")
    if not isinstance(ref, str) or not ref:
        return Verdict(PENDING, {})
    if blocker.get("repo") is not None:
        served = _served_root(blocker.get("repo"))
        if served is None:
            return Verdict(PENDING, {"reason": "repo-not-a-directory"})
        root = served
    if kind in ("run_end", "run_landed") and ref.startswith(SPOOL_REF_PREFIX):
        return _spool_ref(root, blocker, ref)
    if kind == "commit_landed":
        return _commit_landed(root, blocker)
    if kind == "run_end":
        return _run_end(root, ref)
    if kind == "run_landed":
        return _run_landed(root, ref)
    if kind == "file_state":
        return _file_state(root, blocker)
    if kind == "oracle_check":
        return _oracle_check(root, blocker)
    if kind == "remote_run":
        return _remote_run(root, blocker)
    raise ValueError(f"blocker_check: unknown blocker kind {kind!r}; one of {stage_wait.BLOCKER_KINDS}")
