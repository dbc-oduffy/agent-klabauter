"""Refire the sizing of an ask or warp run that ended without landing, or say why it cannot be refired.

`tick(root, now)` is the clock the drain sweeps lack: at most once per `TICK_INTERVAL_S` per repo it examines every
run record, whatever its age, kind or phase, and takes the newest run of each sizing that ended without landing:
halt marker `halted`, a run-stage `halted` with no marker, or a non-terminal run-stage quiet past
`abandoned_runs.TOKENLESS_QUIET_SECONDS` with no active token, `run_stage_live` and `run_owner_holds` both false.

A candidate is refired through the held queue (`pending_oracle.spool_refire(queued=True)`).
An uncleared `external_gate` on the plan or a run bound to no sizing is
messaged once per (sizing, run, cause) to the submitting session, the baton's chain owner (`authoring_session`) and
the live Group EM; a plan whose gate then clears is refired. A refire is itself noticed
(cause `refired`). The submitter and chain owner are woken through the bridge mailbox (entry stamps `wake`, `own_at`);
the Group EM leg is best-effort.

Typed halts wait for durable cause clearance; a test halt recorded after the repo's cut-off (`pause_resume.retest_due`)
restarts once HEAD moved or its backoff passed. A quota-only launch also requires positive driver release.

A status notice repeats every `REMIND_EVERY_S` after its last send, through the mailbox again, until the run is landed or
closed, its sizing stops, or a later run of the sizing is live; a spool entry or a later ended run does not stop it,
and the stop checks run again before each repeat. A run held by an un-started `stage_wait` record or an open `pending_oracle`
flag for longer than `REMIND_EVERY_S` is reminded under cause `stage-wait` or `flag`, never refired. The
recipient of a repeat is the submitting session (else the newest earlier run's of the sizing). A gone or
non-reading submitter's notice is held by a same-repo EM; the holder gets it once while it remains unchanged.
A halted run whose work is landed at HEAD and whose open non-`em_run` rows are all delivered
is reminded under cause `landed-not-closed`, never refired
(`landed_work`, shared with `stranded_wait`). Before that, a halted run whose every own-delta blob is HEAD's blob
is recorded landed (`halt_auto_close`, action `auto-closed`) when no row of its plan is still open; a refused close is not retried at the same HEAD.

A run whose falsifier job died with its box or process is picked up first (`_pick_up_dead_falsifiers`), landed or not:
started again once, then recorded indeterminate.

State lives under `.coordinator-local/unlanded-ask/`: `runs.json` (stat-cached run summaries) and `state.json`
(per-sizing refire stamps, gate waits, settled runs, landed ask stems, notice stamps). File reads only, except one
bounded `git log` per tick when HEAD or the set of notified stems changed (`_settle_landed_stems`), and at most
one auto-close per tick; at most
`SCAN_BUDGET` uncached run dirs are read per tick.

Negative-spec:
  - Never records a run landed on a path touch: blob equality with its own-delta record only.
  - Never reverses a stop state: closed, superseded, retracted, landed and shipped runs and sizings stay put.
    The one stop state it writes is `superseded`, only on a halted `ask-*` run whose run-stage `warp_run` names a
    warp run whose own run-stage has left `minted` (engine-attested succession, DR-242 § 7; never a name match).
  - Never refires a run with a later run on its sizing, an outstanding spool entry for the sizing, an un-started
    `stage_wait` record or an open `pending_oracle` flag.
  - Does NOT edit `ask_spool/drain.py`, the plan or the sizing.
  - Reads no EM prose. A wait an EM wrote only in prose ("parked: refire once X lands") is covered when its run
    ended unlanded, because the run's records are read, not the prose. Not covered: a prose wait about a run
    whose record is landed, closed or superseded, or about an ask never submitted.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.git.run import run_git
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import (
    auto_resume_gate, falsifier_job, halt_pauses, halted_run, research_resume, run_hold,
)
from coordinator_core.ops.dispatch_emit.unlanded_ask_ledger import STATE_DIR
from coordinator_core.ops.dispatch_emit.unlanded_ask_ledger import STATE_FILE as _STATE_FILE
from coordinator_core.warm import idle_watch

SOURCE = "unlanded-ask"

#: Minimum seconds between ticks per repo.
TICK_INTERVAL_S = 60.0

#: Uncached run dirs read per tick.
SCAN_BUDGET = 64

#: A run dir with no activity for `_YOUNG_S` is statted on one tick in this many; a refire decision re-reads its run.
COLD_SCAN_EVERY = 10

#: Run dirs examined (live checks, refire or message) per tick.
EVAL_BUDGET = 64

#: A run ended longer ago than this refires oldest first, one outstanding per repo.
OLD_AFTER_S = 24 * 3600.0

#: Lines of the one Group EM message a repo sends per tick.
GEM_LINES_PER_TICK = 40
OLD_LINES_PER_TICK = 3

#: Seconds after a notice's last send before it is due again.
REMIND_EVERY_S = 1800.0

#: Bridge mailbox sends per tick, of which at most `OLD_LINES_PER_TICK` name a run past `OLD_AFTER_S`.
WAKES_PER_TICK = 20

_RUNS_FILE = "runs.json"
_WAKE_OK = frozenset({"delivered", "handed-off", "queued"})
_SESSION_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_AUTHORING = re.compile(r"^authoring_session:\s*[\"']?([^\"'\s#]+)", re.MULTILINE)

_STAGE_FILE = "run-stage.json"
_HALTED_FILE = "halted.json"
_RUN_FILE = "run.json"
_TERMINAL_STAGES = frozenset({"halted", "complete", "landed"})
_LANDED_STAGES = frozenset({"complete", "landed"})
_STOP_MARKERS = frozenset({"closed", "superseded", "landed"})
_STOP_SIZINGS = frozenset({"shipped", "declined", "superseded", "closed", "retracted", "landed"})
_ABANDONED = "abandoned"
_STOP_OUTCOMES = frozenset({"landed", "shipped", "closed", "superseded", _ABANDONED})
_SETTLEMENT_NOTICES = frozenset({"superseded", "landed", "shipped"})
_ENGINE_SESSIONS = frozenset({"pending-oracle", "stranded-wait", SOURCE})
_STAMP = re.compile(r"\d{8}T\d{6}-[0-9a-f]{6}")
_SIZING_STATUS = re.compile(r"^status:\s*([A-Za-z_-]+)", re.MULTILINE)
_SIZING_SHIPPED_SHA = re.compile(r"^status:\s*shipped\b[^\n]*?\blanded at\s+([0-9a-f]{7,40})", re.MULTILINE)
_SIZING_PLAN = re.compile(r"""^plan:\s*["']?([^"'\s#]+)""", re.MULTILINE)
_SIZING_DELIVERY = re.compile(r"""^deliverable_id:\s*["']?([^"'\s#]+)""", re.MULTILINE)
_YOUNG_S = 24 * 3600.0
_REASON_MAX = 300
_NO_REASON = "no reason recorded"

#: Process-time seconds one tick spends evaluating candidates before it stops and resumes at its cursor next tick.
#: trap: the warm engine ticks every recorded repo on one GIL; 2.0s per repo (~17 repos) held over half the GIL and
#: timed out every mutating op box-wide (2026-12-16). The cursor resumes, so a smaller slice only slows the drain.
TICK_CPU_BUDGET_S = 0.2

#: Seconds the registry snapshot (and its lock-holder enumeration) is shared by a tick and the next.
REGISTRY_TTL_S = 90.0

#: Notice causes of a run the engine never refires; a run holding one is not re-evaluated by the candidate sweep.
_NO_REFIRE_CAUSES = frozenset({"landed-not-closed", "shipped", "superseded", "restart-capped", "resumed-once", "plan-moved-since-halt", "sizing-done-by-another-run",
                               "research-needs-em", auto_resume_gate.OLD_CAUSE})

#: Notice cause of a hand-landed halted run whose plan is not shown complete: neither closed nor refired by the engine.
LANDED_ROWS_UNCLEAR_CAUSE = "landed-rows-unclear"
_CLOSE_NOTICES = frozenset({"landed-not-closed", LANDED_ROWS_UNCLEAR_CAUSE, auto_resume_gate.LANDED_CAUSE})
_NO_RESUME = _CLOSE_NOTICES | _SETTLEMENT_NOTICES

#: Notice cause of a halt on a diverged land ref whose refire is withheld until the ref is reconciled.
DIVERGED_REF_CAUSE = "diverged-ref"

#: invariant: a held run is never settled, since a cleared hold makes it eligible again.
HELD = "held"

#: The one list of runs from before the switch-on: `{rows, sent: {owner: epoch}, tried, open}`.
_BACKLOG_FILE = "auto-resume-backlog.json"
#: The same for runs made and never started; a list of its own, since a box may have sent the first one long ago.
_UNSTARTED_FILE = "auto-resume-unstarted.json"
_backlog_done: set = set()

#: invariant: an unreadable `held.json` is never settled and never absent: the run keeps eligibility, launches
#: nothing, and the next sweep re-reads it.
HOLD_UNREADABLE = "hold-unreadable"

#: Notice cause of a queued refire that has no successor run after `SUCCESSOR_DEADLINE_S`.
SILENT_REFIRE_CAUSE = "refire-silent"
WITHDRAWN_REFIRE_CAUSE = "refire-withdrawn"
RESTART_CAPPED_CAUSE = "restart-capped"
SAME_HALT_REFIRE_CAP = 3
RESUMED_ONCE_CAUSE = "resumed-once"
#: Causes whose owner gets one notice and no reminder.
#: Notice causes of a halted research run with no sizing that the engine does not re-run.
RESEARCH_NEEDS_EM_CAUSE = "research-needs-em"
RESEARCH_NO_RESET_CAUSE = "research-no-reset"
RESEARCH_REFUSED_CAUSE = "research-refused"
_TOLD_ONCE = (RESTART_CAPPED_CAUSE, WITHDRAWN_REFIRE_CAUSE, RESUMED_ONCE_CAUSE, RESEARCH_NEEDS_EM_CAUSE,
              RESEARCH_NO_RESET_CAUSE, RESEARCH_REFUSED_CAUSE, *auto_resume_gate.OWNER_TEXT)

#: Seconds a queued refire may go without a successor run before it is reported.
SUCCESSOR_DEADLINE_S = 3600.0

#: Age of a queued refire past which its withdrawal sends no notice; `dispatch.paused_runs` still lists the run.
WITHDRAWN_NOTICE_MAX_AGE_S = 86400.0

#: A halt kind or reason naming a land ref that is diverged from (or behind) its upstream.
_DIVERGED_HALT = re.compile(r"land-ref-diverged|land-ref-behind-upstream|\d+ ahead of and \d+ behind|has unique local commits")

_cpu_clock = time.process_time


def _is_abandoned(kind: object, reason: object) -> bool:
    from coordinator_core.ops.dispatch_emit import halted_run

    return halted_run.abandon_is_final(kind, reason)


_last_tick: dict = {}
_repos: dict = {}
_sizing_cache: dict = {}
_entry_cache: dict = {}
_refire_entries: dict = {}
_cursor: dict = {}
#: `(repo, run_id) -> ended` of each candidate this process has examined at that ending.
_examined: dict = {}
#: Repos whose last tick had time for one run of the rotation only; their next tick starts with a new halt.
_early_due: set = set()
_baton_memo: dict = {}
_land_verdicts: dict = {}
_sizing_tick: dict = {}
_tick_open: list = []
#: `(repo, run_id, HEAD)` of each auto-close that did not record; not retried until HEAD moves.
_close_refused: set = set()


def reset() -> None:
    """Drop every in-memory cache and tick stamp; the next tick reloads state from disk."""
    _cursor.clear()
    _examined.clear()
    _early_due.clear()
    _baton_memo.clear()
    _land_verdicts.clear()
    _sizing_tick.clear()
    from coordinator_core.ops.dispatch_emit import ask_contract

    ask_contract._RESEARCH_INDEX.clear()
    _last_tick.clear()
    _repos.clear()
    _sizing_cache.clear()
    _entry_cache.clear()
    _refire_entries.clear()
    _landed_cache.clear()
    _backlog_done.clear()
    _sizing_landed_cache.clear()
    _close_refused.clear()
    new_landed_window()


def _read_json(path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _epoch(stamp: object) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _norm(rel: str) -> str:
    return rel.replace("\\", "/")


def _stamp_of(run_id: str) -> str:
    found = _STAMP.findall(run_id)
    return found[-1] if found else ""


def _mtime_ns(path) -> int:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return 0


class _Repo:
    """One repo's on-disk state, loaded once and written atomically when it changes."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.dir = root / STATE_DIR
        self.runs: dict = _read_json(self.dir / _RUNS_FILE).get("runs") or {}
        state = _read_json(self.dir / _STATE_FILE)
        self.sizings: dict = state.get("sizings") or {}
        self.notified: dict = state.get("notified") or {}
        self.settled: dict = state.get("settled") or {}
        self.landed: dict = state.get("landed") or {}
        self.landed_scan: dict = state.get("landed_scan") or {}
        self.refused: dict = state.get("refused") or {}
        self._dirty_runs = False
        self._dirty_state = False
        self.dir_sig: Optional[tuple] = None
        self.seen_names: tuple = ()
        self.scan_turn = 0
        self.runs_version = 0
        self.grouped: Optional[tuple] = None
        for entry in self.notified.values():
            if not isinstance(entry, dict):
                continue
            for field in ("line", "base"):
                if isinstance(entry.get(field), str) and _NO_REASON in entry[field]:
                    entry[field] = _fill_reason(self, entry, entry[field])
                    self._dirty_state = True

    def touch_runs(self) -> None:
        self._dirty_runs = True
        self.runs_version += 1

    def touch_state(self) -> None:
        self._dirty_state = True

    def save(self) -> None:
        try:
            if self._dirty_runs:
                atomic_write_bytes(
                    self.dir / _RUNS_FILE,
                    json.dumps({"runs": self.runs}, separators=(",", ":")).encode("utf-8"),
                    preserve_mode=False,
                )
            if self._dirty_state:
                atomic_write_bytes(
                    self.dir / _STATE_FILE,
                    json.dumps(
                        {
                            "sizings": self.sizings,
                            "notified": self.notified,
                            "settled": self.settled,
                            "landed": self.landed,
                            "landed_scan": self.landed_scan,
                            "refused": self.refused,
                        },
                        separators=(",", ":"),
                    ).encode("utf-8"),
                    preserve_mode=False,
                )
        except OSError:
            return
        self._dirty_runs = self._dirty_state = False


def _halt_kind_of(marker: dict) -> Optional[str]:
    """The marker's `HALT_REMEDY` key: `review_blocked` blocked only by failing tests reads as
    `review_blocked-failing_test`."""
    from coordinator_core.ops.dispatch_emit.halt_remedy_class import review_blocked_kind

    kind = marker.get("halted")
    if not isinstance(kind, str):
        return None
    return review_blocked_kind(marker) if kind == "review_blocked" else kind


def _summarise(state_dir: Path, scratch_dir: Path) -> dict:
    """The fields of one run's records the sweep decides on; three small reads, no spawn."""
    base = state_dir if any((state_dir / name).exists() for name in (_STAGE_FILE, _RUN_FILE, _HALTED_FILE)) else scratch_dir
    stage_path = base / _STAGE_FILE
    stage = _read_json(stage_path)
    marker = _read_json(base / _HALTED_FILE)
    run = _read_json(base / _RUN_FILE)
    rs = _mtime_ns(stage_path)
    act = _epoch(stage.get("last_activity_at")) or _epoch(stage.get("started_at")) or (rs / 1e9 if rs else 0.0)
    sizing = marker.get("sizing_rel") or run.get("sizing_rel")
    session = None
    for intake_dir in (state_dir, scratch_dir):
        caller = _read_json(intake_dir / "fire-intake.json").get("caller_session_id")
        if isinstance(caller, str) and caller:
            session = caller
            break
    session = session or stage.get("submitter_session_id") or stage.get("session_id")
    summary: dict = {
        "rs": rs,
        "st": stage.get("stage") if isinstance(stage.get("stage"), str) else None,
        "act": act,
        "sz": _norm(sizing) if isinstance(sizing, str) and sizing else None,
        "hs": marker.get("status") if isinstance(marker.get("status"), str) else None,
        "hm": bool(marker),
        "wb": marker.get(halted_run.HALT_WRITER_FIELD) if isinstance(marker.get(halted_run.HALT_WRITER_FIELD), str) else None,
        "hk": _halt_kind_of(marker),
        "hr": str(marker.get("reason") or "")[:_REASON_MAX],
        "hat": _mtime_ns(base / _HALTED_FILE) / 1e9 if marker else 0.0,
        "ret": bool(marker.get("retracted_at")),
        "ses": session if isinstance(session, str) and session and session not in _ENGINE_SESSIONS else None,
        "par": run.get("chain_parent") if isinstance(run.get("chain_parent"), str) else None,
        "wr": stage.get("warp_run").strip() if isinstance(stage.get("warp_run"), str) else None,
        "fire": stage.get("fire_id"),
    }
    if _read_json(state_dir / falsifier_job.JOB_FILE).get("state") == "running":
        summary["fj"] = True
    return summary


def _scan(repo: _Repo, now: float) -> None:
    """Refresh `repo.runs` for run dirs whose directory stat changed (newest stamp first, `SCAN_BUDGET` per tick),
    for young non-terminal runs whose run-stage stat changed, and drop vanished dirs with their sent notices and settled stamps."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT

    bases = ((str(repo.root / RECORD_DIR_ROOT), "m"), (str(repo.root / RUN_DIR_ROOT), "sm"))
    for base, _ in bases:
        idle_watch.note_path(base)
    sig = tuple(_mtime_ns(base) for base, _ in bases)
    seen: dict = {}
    if repo.dir_sig == sig:
        repo.scan_turn += 1
        for name in repo.seen_names:
            cached = repo.runs.get(name)
            if (
                cached is not None and "fire" in cached and "hm" in cached
                and now - float(cached.get("act") or 0.0) >= _YOUNG_S
                and zlib.crc32(name.encode("utf-8")) % COLD_SCAN_EVERY != repo.scan_turn % COLD_SCAN_EVERY
            ):
                for base, _ in bases:
                    idle_watch.note_path(os.path.join(base, name))
                seen[name] = {"m": cached.get("m", 0), "sm": cached.get("sm", 0)}
                continue
            for base, slot in bases:
                idle_watch.note_path(os.path.join(base, name))
                mtime = _mtime_ns(os.path.join(base, name))
                if mtime:
                    seen.setdefault(name, {})[slot] = mtime
    else:
        for base, slot in bases:
            try:
                with os.scandir(base) as it:
                    for entry in it:
                        try:
                            if not entry.is_dir() or not safe_id(entry.name):
                                continue
                            idle_watch.note_path(entry.path)
                            seen.setdefault(entry.name, {})[slot] = entry.stat().st_mtime_ns
                        except OSError:
                            continue
            except OSError:
                continue
        repo.dir_sig, repo.seen_names = sig, tuple(seen)
    stale = [name for name in repo.runs if name not in seen]
    for name in stale:
        del repo.runs[name]
        repo.touch_runs()
    gone_notices = [k for k, e in repo.notified.items() if e.get("run") not in seen and e.get("gem") is not None]
    gone_settled = [run for run in repo.settled if run not in seen]
    for key in gone_notices:
        del repo.notified[key]
    for run in gone_settled:
        del repo.settled[run]
    if gone_notices or gone_settled:
        repo.touch_state()
    todo = []
    for name, stats in seen.items():
        cached = repo.runs.get(name)
        if cached is None or "fire" not in cached or "hm" not in cached or cached.get("m", 0) != stats.get("m", 0) or cached.get("sm", 0) != stats.get("sm", 0):
            todo.append(name)
        elif cached.get("st") not in _TERMINAL_STAGES and now - float(cached.get("act") or 0.0) < _YOUNG_S:
            stage_path = repo.root / RECORD_DIR_ROOT / name / _STAGE_FILE
            idle_watch.note_path(stage_path)
            if not stage_path.exists():
                stage_path = repo.root / RUN_DIR_ROOT / name / _STAGE_FILE
                idle_watch.note_path(stage_path)
            if _mtime_ns(stage_path) != cached.get("rs"):
                todo.append(name)
    todo.sort(key=lambda n: (_stamp_of(n), n), reverse=True)
    for name in todo[:SCAN_BUDGET]:
        stats = seen[name]
        summary = _summarise(repo.root / RECORD_DIR_ROOT / name, repo.root / RUN_DIR_ROOT / name)
        summary["m"], summary["sm"] = stats.get("m", 0), stats.get("sm", 0)
        repo.runs[name] = summary
        repo.touch_runs()


def _ended_kind(summary: dict) -> Optional[str]:
    """`halted` for a run ended by a halt, `quiet` for a non-terminal run-stage, None for a landed, stopped or
    stage-less run. Quietness is the caller's age test."""
    if summary.get("ret") or summary.get("hs") in _STOP_MARKERS or _is_abandoned(summary.get("hk"), summary.get("hr")):
        return None
    if summary.get("st") in _LANDED_STAGES:
        return None
    if summary.get("hs") == "resumed":
        return None
    if summary.get("hs") == "halted" or summary.get("st") == "halted":
        return "halted"
    if summary.get("st") is None:
        return None
    return "quiet"


def _ended_at(summary: dict) -> float:
    return max(float(summary.get("act") or 0.0), float(summary.get("hat") or 0.0))


def _group(repo: _Repo) -> tuple:
    """`(newest, earlier)`: the newest run id per sizing key (the sizing, else the run itself) and the count of
    earlier runs on that sizing, a chain parent not counted. Kept until `repo.runs` changes (`touch_runs`)."""
    if repo.grouped is not None and repo.grouped[0] == repo.runs_version:
        return repo.grouped[1]
    parents = {s["par"] for s in repo.runs.values() if s.get("par")}
    newest: dict = {}
    counts: dict = {}
    for run_id, summary in repo.runs.items():
        key = summary.get("sz") or f"run:{run_id}"
        counts[key] = counts.get(key, 0) + (0 if run_id in parents else 1)
        held = newest.get(key)
        if held is None or (_stamp_of(run_id), run_id) > (_stamp_of(held), held):
            newest[key] = run_id
    earlier = {key: max(counts[key] - (0 if newest[key] in parents else 1), 0) for key in newest}
    repo.grouped = (repo.runs_version, (newest, earlier))
    return repo.grouped[1]


def _sizing_info(root: Path, sizing: str) -> Optional[dict]:
    """`_read_sizing_info`, answered once per sizing within a tick."""
    if not _tick_open:
        return _read_sizing_info(root, sizing)
    key = (str(root), sizing)
    if key not in _sizing_tick:
        _sizing_tick[key] = _read_sizing_info(root, sizing)
    return _sizing_tick[key]


def _read_sizing_info(root: Path, sizing: str) -> Optional[dict]:
    """`{status, plan, delivery, rel}` of the sizing file, None when it is absent or unreadable; cached on its stat.
    `rel` is the path that stats: `sizing`, or its relocated or archived copy when the recorded path is gone."""
    path, rel = root / sizing, sizing
    try:
        st = os.stat(path)
    except OSError:
        from coordinator_core.ops._sizing_citation import resolve_sizing_citation

        try:
            path = resolve_sizing_citation(root, sizing)
            if path is None:
                return None
            rel = path.relative_to(root.resolve()).as_posix()
            st = os.stat(path)
        except (OSError, ValueError):
            return None
    sig = (st.st_mtime_ns, st.st_size)
    held = _sizing_cache.get(str(path))
    if held is not None and held[0] == sig:
        return held[1]
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    status, plan, delivery = _SIZING_STATUS.search(text), _SIZING_PLAN.search(text), _SIZING_DELIVERY.search(text)
    info = {
        "status": status.group(1) if status else None,
        "plan": _norm(plan.group(1)) if plan else None,
        "delivery": delivery.group(1) if delivery else sizing,
        "rel": rel,
        "sha": (_SIZING_SHIPPED_SHA.search(text) or [None, None])[1],
    }
    _sizing_cache[str(path)] = (sig, info)
    return info


def _shipped_sha(root: Path, sizing: str, info: dict) -> Optional[str]:
    """Shipping sha of a shipped sizing: the sha its status line records, else the one on the newest commit's
    `Sizing-Shipped: <sizing> <sha>` trailer (the sizing schema has no sha field). One `git log` per call, made
    only when a halted run closes on a shipped archived sizing; None when no commit carries the trailer."""
    if info.get("sha"):
        return info["sha"]
    prefix = f"Sizing-Shipped: {sizing} "
    done = run_git(
        ["-C", str(root), "--no-optional-locks", "log", "-1", "--fixed-strings", f"--grep={prefix}", "--format=%B"],
    )
    if done.returncode != 0:
        return None
    for line in done.stdout.splitlines():
        if line.startswith(prefix):
            sha = line[len(prefix):].strip()
            if re.fullmatch(r"[0-9a-f]{7,40}", sha):
                return sha
    return None


def _alias_sizing(repo: "_Repo", run_id: str) -> Optional[str]:
    """The sizing of the newest later run whose `ask.md` is byte-identical to `run_id`'s, for a run whose own
    records name no sizing; None when it has no `ask.md`, no later run names a sizing, or a read fails."""
    from coordinator_core.ops.dispatch_emit.ask_contract import ASK_TEXT_FILE, record_dir

    try:
        mine = (record_dir(repo.root, run_id) / ASK_TEXT_FILE).read_bytes()
    except (OSError, ValueError):
        return None
    if not mine:
        return None
    floor = (_stamp_of(run_id), run_id)
    later = sorted(
        ((_stamp_of(rid), rid) for rid, other in repo.runs.items() if other.get("sz") and (_stamp_of(rid), rid) > floor),
        reverse=True,
    )
    for _, rid in later:
        try:
            if (record_dir(repo.root, rid) / ASK_TEXT_FILE).read_bytes() == mine:
                return repo.runs[rid]["sz"]
        except (OSError, ValueError):
            continue
    return None


_sizing_landed_cache: dict = {}


def _research_run_of(root: Path, run_id: str, sizing: str, info: dict) -> Optional[str]:
    """The `pipeline-research-<stamp>` run emitted from the sizing, stamped no earlier than `run_id`; file reads only."""
    from coordinator_core.ops.dispatch_emit.ask_contract import _ask_research_run

    stamp = run_id[4:] if run_id.startswith("ask-") else _stamp_of(run_id)
    for rel in dict.fromkeys((sizing, info.get("rel") or sizing)):
        research = _ask_research_run(root, stamp, rel)
        if research:
            return research
    return None


def _sizing_landed_sha(root: Path, sizing: str, research: Optional[str]) -> Optional[tuple]:
    """`(landed, evidence)` from one `git log` over the commits naming the sizing's `Sizing-Shipped` trailer or
    its research run with a synthesis path in the commit; `(False, "")` when none does, None when git cannot answer."""
    prefix = f"Sizing-Shipped: {sizing} "
    greps = [f"--grep={prefix}"]
    if research:
        greps.append(f"--grep={research}")
    done = run_git(
        ["-C", str(root), "--no-optional-locks", "log", "--fixed-strings", "--name-only",
         "--format=%x1e%H%x1f%B%x1f", *greps],
    )
    if done.returncode != 0:
        return None
    for chunk in done.stdout.split("\x1e"):
        parts = chunk.split("\x1f", 2)
        if len(parts) != 3:
            continue
        sha, body, files = parts[0].strip(), parts[1], parts[2]
        if any(line.startswith(prefix) for line in body.splitlines()):
            return True, f"Sizing-Shipped trailer at {sha[:12]}"
        if research and research in body and any("synthesis" in f.lower() for f in files.split()):
            return True, f"research run {research} closed at {sha[:12]}"
    return False, ""


def sizing_landed(repo: "_Repo", run_id: str, sizing: str, info: dict, alias: bool = False) -> Optional[tuple]:
    """`(True, evidence)` when the sizing's work is already landed (a stopped sizing status, a landing marker, a
    `Sizing-Shipped` trailer, or a research close naming the sizing's run with its synthesis checked in);
    `(False, "")` when none is found; None when this window's one uncached git read is spent (retry next tick).
    Cached per (sizing, run, HEAD)."""
    if info.get("status") in _STOP_SIZINGS:
        return True, f"sizing status {info['status']}"
    stem = Path(sizing).stem
    for name in (run_id, stem):
        if repo.landed.get(name):
            return True, f"landing marker {repo.landed[name]}"
    key = (str(repo.root), sizing, run_id, _head(repo.root) or "")
    held = _sizing_landed_cache.get(key)
    if held is not None:
        return held
    research = _research_run_of(repo.root, run_id, sizing, info)
    if not alias and not research:
        return False, ""
    if _landed_window[0] <= 0:
        return None
    _landed_window[0] -= 1
    verdict = _sizing_landed_sha(repo.root, sizing, research)
    if verdict is None:
        return False, ""
    if len(_sizing_landed_cache) > 256:
        _sizing_landed_cache.clear()
    _sizing_landed_cache[key] = verdict
    return verdict


def _settle_landed_sizing(repo: "_Repo", run_id: str, stem: str, sizing: Optional[str], summary: dict, *, notify: bool) -> Optional[bool]:
    """Settle `run_id` as complete when its sizing (its own, else the alias a byte-identical later ask names) is
    landed: the run is stamped settled, its open notices dropped, and, when `notify`, one `landed` notice names
    the evidence. True when settled, False when not landed or no sizing is known, None when the git budget is spent."""
    alias = not sizing
    sizing = sizing or _alias_sizing(repo, run_id)
    if not sizing:
        return False
    info = _sizing_info(repo.root, sizing)
    if info is None:
        return False
    found = sizing_landed(repo, run_id, sizing, info, alias)
    if found is None:
        return None
    if not found[0]:
        return False
    repo.settled[run_id] = "sizing-landed"
    for stale in [k for k, e in repo.notified.items() if e.get("run") == run_id]:
        del repo.notified[stale]
    repo.touch_state()
    if notify:
        line = f"ask {stem} run {run_id} closed: its sizing {Path(sizing).stem} landed ({found[1]}); no refire."
        _enqueue_notice(repo, f"{stem}|{run_id}|landed", stem, run_id, "landed", "unlanded_ask_landed", line, summary)
    return True


def _gate_entries(root: Path, plan_rel: Optional[str], *, cleared: bool = False) -> list:
    """Return recorded open-row gates matching the requested clearance state."""
    if not plan_rel:
        return []
    try:
        text = (root / plan_rel).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return []
    from coordinator_core.execute_plan_assemble.row_spans import _row_disposition
    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.ops.plan_tasks_render import load_rows

    loaded = load_rows(text)
    if loaded.status is not LocateStatus.LOCATED:
        return []
    out = []
    for row in loaded.rows:
        if _row_disposition(row) != "open":
            continue
        gates = row.get("external_gate")
        if gates is None:
            continue
        for gate in gates if isinstance(gates, list) else [gates]:
            is_cleared = isinstance(gate, dict) and gate.get("cleared") is True
            if is_cleared != cleared:
                continue
            owner = gate.get("owner_repo") if isinstance(gate, dict) else None
            condition = gate.get("condition") if isinstance(gate, dict) else None
            out.append(f"{owner or 'unnamed'}: {condition or 'uncleared'}")
    return out


def _spooled(root: Path, *, include_minted: bool = False) -> tuple:
    """Return spooled sizings (a research re-run as its `research:<origin>` key), whether any entry is ours, and
    predecessors with a published recovery."""
    from coordinator_core.ask_spool import record as spool

    directory = spool.spool_dir(str(root))
    idle_watch.note_path(directory)
    try:
        names = os.listdir(directory)
    except OSError:
        return set(), False, set()
    sizings: set = set()
    recovering: set = set()
    ours = False
    for name in names:
        minted = name.endswith(spool.MINTED_SUFFIX)
        if minted and not include_minted:
            continue
        if not minted and not name.endswith((spool.PENDING_SUFFIX, spool.CLAIMED_SUFFIX)):
            continue
        path = os.path.join(directory, name)
        idle_watch.note_path(path)
        try:
            sig = os.stat(path).st_mtime_ns
        except OSError:
            continue
        held = _entry_cache.get(path)
        if held is None or held[0] != sig:
            try:
                header, payload = spool.read_entry(path)
                body = json.loads(payload)
                args = (body.get("tool_input") or {}).get("args") or {}
                our_entry = str(header.get("reason") or "").startswith(SOURCE + ":")
                our_entry = our_entry or str(body.get("tool_use_id") or "").startswith(SOURCE + "-")
                predecessor = args.get("resume_run_id") if header.get("recovery_event") else None
                queued = _norm(str(args.get("sizing") or ""))
                if not queued and args.get("research_rerun"):
                    queued = _research_key((header.get("recovery_event") or {}).get("research_origin"))
                held = (sig, queued, our_entry, predecessor)
            except (OSError, ValueError, AttributeError):
                held = (sig, "", False, None)
            _entry_cache[path] = held
        if isinstance(held[3], str):
            recovering.add(held[3])
        if not minted and held[1]:
            sizings.add(held[1])
        if not minted and held[2]:
            ours = True
    return sizings, ours, recovering


def _live_token(root: Path, run_id: str, summary: dict, now: float, held: list) -> bool:
    from coordinator_core.ops.dispatch_emit import abandoned_runs

    newest = {run_id: float(summary.get("act") or 0.0)}
    return any(
        r.get("run_id") == run_id and abandoned_runs._token_active(root, r, newest, now) for r in held
    )


def _held_reason(root: Path, run_id: str, flags: dict, summary: dict) -> Optional[tuple]:
    """Return cause, detail, onset, owner and evidence when a typed wait owns the run: an open oracle flag
    (`flag`, the flag to resolve) or an un-started `stage_wait` record (`stage-wait`, its typed blockers)."""
    flag = flags.get(run_id)
    if flag is not None:
        from coordinator_core.ops.dispatch_emit import pending_oracle

        path = pending_oracle.flag_path(root, run_id, str(flag.get("row")))
        try:
            since = path.stat().st_mtime
        except (OSError, ValueError):
            since = _ended_at(summary)
        detail = f"open pending_oracle flag {run_id}.{flag.get('row')}; resolve it by removing that flag"
        return "flag", detail, since, flag.get("owner") or "pending oracle", path.as_posix()
    from coordinator_core.ops.dispatch_emit import stage_wait

    record = stage_wait.read(root, run_id)
    if record is None or record.get("started"):
        return None
    typed = stage_wait.typed_blockers(record)
    blockers = ", ".join(f"{b['kind']} {b['ref']}" for b in typed) or "none typed"
    owners = ", ".join(dict.fromkeys(b["ref"] for b in typed)) or "stage wait"
    return (
        "stage-wait",
        f"un-started stage wait on {blockers}; the engine resumes it when they clear",
        float(record.get("parked_at") or _ended_at(summary)),
        owners,
        stage_wait._path(root, run_id).as_posix(),
    )


_landed_cache: dict = {}
_landed_window = [1]


def new_landed_window() -> None:
    """Allow one more uncached `landed_work` verdict; called once per tick or sweep."""
    _landed_window[0] = 1


def _head(root: Path) -> Optional[str]:
    from coordinator_core.git.git_state import head_sha

    return head_sha(root)


_STEM_TAG = re.compile(r"(?:^|-)([0-9a-f]{6})(?=-|$)")
_HEX6 = re.compile(r"(?<![0-9a-f])[0-9a-f]{6}(?![0-9a-f])")


def _note_head(root: Path) -> None:
    """Record, for `idle_watch`, the files `_head` reads: HEAD, the ref it names, and `packed-refs`."""
    from coordinator_core.git.git_dir import resolve_git_common_dir, resolve_git_dir

    try:
        head_file = resolve_git_dir(root) / "HEAD"
        common = resolve_git_common_dir(root)
        idle_watch.note_path(head_file)
        text = head_file.read_text(encoding="utf-8").strip()
    except OSError:
        idle_watch.note_unknown()
        return
    if text.startswith("ref:"):
        idle_watch.note_path(common / text[len("ref:"):].strip())
        idle_watch.note_path(common / "packed-refs")


def _landed_log(root: Path, since: Optional[float], after: Optional[str] = None) -> Optional[list]:
    """`(sha, subject, body)` for every commit since epoch `since`, or reachable from HEAD and not from `after`,
    newest first; None when git cannot answer."""
    window = [f"{after}..HEAD"] if after else [f"--since=@{int(since or 0)}"]
    done = run_git(
        ["-C", str(root), "--no-optional-locks", "log", *window, "--format=%x1e%H%x1f%s%x1f%b"],
    )
    if done.returncode != 0:
        return None
    rows = []
    for chunk in done.stdout.split("\x1e"):
        parts = chunk.split("\x1f", 2)
        if len(parts) == 3:
            rows.append((parts[0].strip(), parts[1], parts[2]))
    return rows


#: Refusal recorded in `repo.refused[stem]` for a marker commit that names a stem's tag but carries none of its runs' writes.
MARKER_LACKS_WRITES = "landing-marker-lacks-run-writes"

_RUN_TRAILER = re.compile(r"^(?:Run-Id|Sizing|Sizing-Shipped):\s*(\S+)", re.MULTILINE)


def _declared_writes(root: Path, run_id: str) -> set:
    """Repo-relative product paths the run's manifest declares (row writes and review paths); empty when none is recoverable."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        manifest = _read_json(record_dir(root, run_id) / "manifest.json")
    except (OSError, ValueError):
        return set()
    paths: set = set()
    for row in manifest.get("rows") or ():
        if isinstance(row, dict):
            paths.update(_norm(p) for p in row.get("writes") or () if isinstance(p, str))
    paths.update(_norm(p) for p in manifest.get("review_declared_paths") or () if isinstance(p, str))
    return paths


def _commit_files(root: Path, sha: str) -> Optional[set]:
    """Paths the commit touches, None when git cannot answer."""
    done = run_git(["-C", str(root), "--no-optional-locks", "diff-tree", "--root", "-r", "-m", "--no-commit-id", "--name-only", sha])
    if done.returncode != 0:
        return None
    return {_norm(line.strip()) for line in done.stdout.splitlines() if line.strip()}


def _marker_verdict(repo: _Repo, stem: str, runs: set, sha: str, body: str, files: dict) -> Optional[str]:
    """None when commit `sha` may stand as `stem`'s landing marker, else the refusal naming why not. A marker stands
    when it carries a run's own `Run-Id`/`Sizing` trailer or touches a path a run declares; a stem with no run
    declaring recoverable writes is refused, a bare tag mention is never a marker. One `git diff-tree`
    per sha, shared by every stem the sha names."""
    trailers = set(_RUN_TRAILER.findall(body))
    if trailers & (runs | {stem}) or any(Path(t).stem == stem for t in trailers):
        return None
    declared = {run: writes for run in runs if (writes := _declared_writes(repo.root, run))}
    if not declared:
        return f"{MARKER_LACKS_WRITES}: {sha[:12]} no declared writes recoverable"
    if sha not in files:
        files[sha] = _commit_files(repo.root, sha)
    touched = files[sha]
    if touched is None:
        return f"{MARKER_LACKS_WRITES}: {sha[:12]} files unreadable"
    if any(touched & writes for writes in declared.values()):
        return None
    return f"{MARKER_LACKS_WRITES}: {sha[:12]} touches none of the run's declared writes"


def _settle_landed_stems(repo: _Repo) -> None:
    """Record in `repo.landed` every notified ask stem whose 6-hex tag a landed commit names: in its subject (a
    hand-landed commit) or anywhere in a body carrying `Lands-Chunks:`. 'checkpoint' and 'warp: record halted'
    commits never count. One `git log` per tick, skipped while HEAD and the stem set match the last scan.

    invariant: only commits since the last scanned HEAD are read unless a stem is new to the scan; a full
    window back to the oldest open ask costs ~600ms process time on this repo's history (the 500ms brightline)."""
    tags: dict = {}
    ended_of: dict = {}
    runs_of: dict = {}
    files: dict = {}
    for key, entry in repo.notified.items():
        stem = key.split("|", 1)[0]
        if stem not in repo.landed:
            if isinstance(entry, dict) and isinstance(entry.get("run"), str):
                runs_of.setdefault(stem, set()).add(entry["run"])
            for tag in _STEM_TAG.findall(stem):
                tags.setdefault(tag, set()).add(stem)
            if isinstance(entry, dict) and isinstance(entry.get("ended"), (int, float)) and not isinstance(entry.get("ended"), bool):
                ended_of[stem] = min(float(entry["ended"]), ended_of.get(stem, float("inf")))
    _note_head(repo.root)
    head = _head(repo.root)
    if not head:
        idle_watch.note_unknown()
    if not tags or not head:
        return
    scan = {"head": head, "stems": sorted(s for group in tags.values() for s in group)}
    if repo.landed_scan == scan:
        return
    prev_head = repo.landed_scan.get("head") if isinstance(repo.landed_scan.get("head"), str) else None
    fresh = set(scan["stems"]) - set(repo.landed_scan.get("stems") or ())
    if prev_head and not fresh:
        if prev_head == head:
            repo.landed_scan = scan
            repo.touch_state()
            return
        rows = _landed_log(repo.root, None, after=prev_head)
    else:
        ended = [ended_of[s] for s in (fresh if prev_head else scan["stems"]) if s in ended_of]
        if not ended and not prev_head:
            return
        rows = _landed_log(repo.root, min(ended) - 86400.0) if ended else []
        if rows is not None and prev_head and prev_head != head:
            since_prev = _landed_log(repo.root, None, after=prev_head)
            seen = {r[0] for r in rows}
            rows = None if since_prev is None else rows + [r for r in since_prev if r[0] not in seen]
    if rows is None:
        idle_watch.note_unknown()
        return
    for sha, subject, body in rows:
        if "checkpoint" in subject.lower() or subject.lstrip().lower().startswith("warp: record halted"):
            continue
        text = subject + "\n" + body if "Lands-Chunks:" in body else subject
        for tag in set(_HEX6.findall(text)) & tags.keys():
            for stem in tags[tag]:
                if stem in repo.landed:
                    continue
                refusal = _marker_verdict(repo, stem, runs_of.get(stem, set()), sha, body, files)
                if refusal:
                    repo.refused[stem] = refusal
                else:
                    repo.landed[stem] = sha[:12]
                    repo.refused.pop(stem, None)
    repo.landed_scan = scan
    repo.touch_state()


def _open_plan_rows(root: Path, plan_rel: str) -> Optional[list]:
    """The plan's open rows that are not `em_run`, None when the plan or its task spine is unreadable."""
    try:
        text = (root / plan_rel).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    from coordinator_core.execute_plan_assemble.row_spans import _row_disposition
    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.ops.plan_tasks_render import load_rows

    loaded = load_rows(text)
    if loaded.status is not LocateStatus.LOCATED:
        return None
    return [
        r for r in loaded.rows
        if isinstance(r.get("id"), str) and _row_disposition(r) == "open" and r.get("em_run") is not True
    ]


def _landed_verdict(root: Path, run_id: str, plan_rel: str) -> bool:
    try:
        from coordinator_core.ops.dispatch_emit import checkpoint_stamp, co_tenant_owner

        if not co_tenant_owner.work_landed_at_head(root, run_id):
            return False
        rows = _open_plan_rows(root, plan_rel)
        if rows is None:
            return False
        ids = frozenset(r["id"] for r in rows)
        if not ids:
            return True
        landed = checkpoint_stamp.rows_landed_at_head(root, plan_rel, ids)
        rest = {r["id"]: r.get("writes") if isinstance(r.get("writes"), list) else () for r in rows if r["id"] not in landed}
        return ids <= (landed | checkpoint_stamp.rows_delivered_at_head(root, plan_rel, rest))
    except Exception:  # noqa: BLE001 -- an unreadable record proves nothing landed
        return False


def landed_work(root: Path, run_id: str, plan_rel: Optional[str]) -> Optional[bool]:
    """True when the run's work is landed at HEAD and every open non-`em_run` row of its plan is delivered, so it must
    not be refired; False otherwise; None when this window's one uncached verdict is spent (retry next tick).
    Cached per (run, HEAD, plan stat); a run with no manifest or plan is False without a read."""
    if not plan_rel:
        return False
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        if not (record_dir(root, run_id) / "manifest.json").is_file():
            return False
    except ValueError:
        return False
    head = _head(root)
    if not head:
        return False
    key = (str(root), run_id, head, plan_rel, tuple(_plan_sig(root, plan_rel) or ()))
    held = _landed_cache.get(key)
    if held is not None:
        return held
    if _landed_window[0] <= 0:
        return None
    _landed_window[0] -= 1
    if len(_landed_cache) > 256:
        _landed_cache.clear()
    _landed_cache[key] = _landed_verdict(root, run_id, plan_rel)
    return _landed_cache[key]


def _auto_close(root: Path, run_id: str, plan: Optional[str]) -> Optional[dict]:
    """`halt_auto_close.close_if_landed` for a halted candidate, at most one attempt per `landed_work` window.

    `{"sha"}` when the marker was recorded landed; `{}` when the run is a candidate but the window is spent
    (leave it for the next tick, never refire it); None when there is nothing to close or the close did not
    record at this HEAD. Never raises.
    """
    try:
        from coordinator_core.ops.dispatch_emit import halt_auto_close

        key = (str(root), run_id, _head(root))
        if key[2] is None or key in _close_refused or not halt_auto_close.candidate_paths(root, run_id):
            return None
        if _landed_window[0] <= 0:
            return {}
        _landed_window[0] -= 1
        _close_refused.add(key)
        got = halt_auto_close.close_if_landed(root, run_id, plan)
        return {"sha": got["sha"]} if got and got["recorded"] else None
    except Exception:  # noqa: BLE001 -- a failed close leaves the marker halted and the notice path in charge
        return None


def _recorded_stop(root: Path, run_id: str, summary: dict, *, close_notice: bool = False) -> Optional[str]:
    """Re-read the run's own terminal records before giving advice or considering a restart."""
    from coordinator_core.ops.dispatch_emit import pause_resume, run_artifacts, run_cancel
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        rd = record_dir(root, run_id)
    except ValueError:
        return "unsafe-run-id"
    marker = _read_json(rd / _HALTED_FILE)
    if marker.get("retracted_at"):
        return "retracted"
    if marker.get("status") in _STOP_MARKERS:
        return str(marker["status"])
    if marker.get("halted") == run_cancel.CANCELLED or summary.get("hk") == run_cancel.CANCELLED:
        return run_cancel.CANCELLED
    if _is_abandoned(marker.get("halted"), marker.get("reason")) or _is_abandoned(summary.get("hk"), summary.get("hr")):
        return _ABANDONED
    kind = marker.get("halted")
    if isinstance(kind, str) and kind.startswith(_ABANDONED) and not pause_resume.died_since_cutoff(root, marker):
        return _ABANDONED
    if close_notice:
        # A landed outcome can be the reason for asking the owner to close an open halt.
        return None
    stage = _read_json(rd / _STAGE_FILE).get("stage")
    if stage in _LANDED_STAGES:
        return "landed"
    state = run_artifacts.read_tracked_outcome(root, run_id).get("state")
    if state in _STOP_OUTCOMES:
        return str(state)
    return None


def _fresh_stop(root: Path, run_id: str, summary: dict) -> Optional[str]:
    stop = _recorded_stop(root, run_id, summary)
    if stop:
        return stop
    hold = _hold_state(root, run_id)
    if hold.kind == run_hold.ACTIVE:
        return HELD
    if hold.kind == run_hold.UNREADABLE:
        return HOLD_UNREADABLE
    return None


def _hold_state(root: Path, run_id: str) -> run_hold.HoldState:
    """The `run_hold.HoldState` (absent | held | unreadable) of the run or its nearest lineage member that is held.

    Walks `LINEAGE_KEYS` in run.json (depth-bounded, cycle-safe); any held member answers held, else any
    unreadable-hold member answers unreadable (detail names a non-own member). An unsafe run id reads absent."""
    from coordinator_core.ops.dispatch_emit import ask_contract as ac

    unreadable: Optional[run_hold.HoldState] = None
    seen: set = set()
    frontier = [run_id]
    for _ in range(ac._LINEAGE_MAX_DEPTH):
        nxt = []
        for rid in frontier:
            if not isinstance(rid, str) or not rid or rid in seen:
                continue
            seen.add(rid)
            try:
                dir_ = ac.record_dir(root, rid)
            except ValueError:
                continue
            state = run_hold.read_hold_state(dir_)
            if state.kind == run_hold.ACTIVE:
                return state
            if state.kind == run_hold.UNREADABLE and unreadable is None:
                detail = state.detail if rid == run_id else f"lineage member {rid}: {state.detail}"
                unreadable = run_hold.HoldState(run_hold.UNREADABLE, detail=detail)
            run = ac._read_json_object(dir_ / "run.json") or {}
            nxt.extend(v for k in ac.LINEAGE_KEYS if isinstance(v := run.get(k), str))
        if not nxt:
            break
        frontier = nxt
    return unreadable or run_hold.HoldState(run_hold.ABSENT)


def _run_hold(root: Path, run_id: str) -> Optional[object]:
    """The run's active `run.hold` record (`held.json`), or None when it is not held, unreadable or its id is unsafe."""
    return _hold_state(root, run_id).hold


def _record_hold_unreadable(repo: _Repo, stem: str, run_id: str, detail: str, now: float, via: Optional[str] = None) -> bool:
    """Record once on the sizing's queue record (`hold_unreadable`) that `run_id`'s (or its research run `via`'s)
    `held.json` cannot be read; True when the record changed. The run is neither refired nor settled."""
    sstate = repo.sizings.setdefault(stem, {})
    record = {"run": run_id, "detail": detail[:200]}
    if via:
        record["via"] = via
    previous = sstate.get("hold_unreadable") or {}
    if {k: v for k, v in previous.items() if k != "at"} == record:
        return False
    sstate["hold_unreadable"] = {**record, "at": now}
    repo.touch_state()
    return True


def _record_held(repo: _Repo, stem: str, run_id: str, hold, now: float, via: Optional[str] = None) -> bool:
    """Record once on the sizing's queue record (`held`) that `run_id` (or its research run `via`) is held, and
    return True when the record changed. A held run is never refired; the record names the holder and release."""
    sstate = repo.sizings.setdefault(stem, {})
    record = {"run": run_id, "holder": hold.holder_session, "release": hold.release_condition}
    if via:
        record["via"] = via
    previous = sstate.get("held") or {}
    if {k: v for k, v in previous.items() if k != "at"} == record:
        return False
    sstate["held"] = {**record, "at": now}
    repo.touch_state()
    return True


def _own_refire_entries(directory: str, suffix: str) -> list:
    """`(name, fields)` of each `suffix` spool entry under `directory` that is a recovery entry this module queued;
    `fields` holds `run_id`, `sizing`, `origin` (a research re-run, which has no sizing), `fire_indeterminate` and
    `withdraw_reason`. An entry is read once per file
    stat; an unreadable one is skipped and read again next time."""
    from coordinator_core.ask_spool import record as spool

    idle_watch.note_path(directory)
    try:
        with os.scandir(directory) as it:
            found = [(e.name, e.path) for e in it if e.name.endswith(suffix)]
    except OSError:
        found = []
    held = _refire_entries.get((directory, suffix), {})
    fresh: dict = {}
    out = []
    for name, path in found:
        idle_watch.note_path(path)
        try:
            st = os.stat(path)
            sig = (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
            known = held.get(name)
            if known is None or known[0] != sig:
                header, payload = spool.read_entry(path)
                args = ((json.loads(payload).get("tool_input") or {}).get("args")) or {}
                own = header.get("recovery_event") and str(header.get("reason") or "").startswith(SOURCE + ":")
                known = (sig, {
                    "run_id": args.get("resume_run_id"), "sizing": args.get("sizing"),
                    "origin": header["recovery_event"].get("research_origin") if args.get("research_rerun") else None,
                    "fire_indeterminate": header.get("fire_indeterminate"),
                    "withdraw_reason": header.get("withdraw_reason"),
                } if own else None)
        except (OSError, ValueError, AttributeError):
            continue
        fresh[name] = known
        if known[1] is not None:
            out.append((name, known[1]))
    _refire_entries[(directory, suffix)] = fresh
    return out


def _cancel_held_refires(repo: _Repo, root: Path, now: float) -> list:
    """Withdraw each pending refire entry of ours whose predecessor run is held, and record the cancellation on the
    sizing's queue record (`refire_cancelled_held`). An entry whose launch may already have started
    (`fire_indeterminate`, or a recovery-launch receipt in the run's record dir) is left to the drain's reconcile
    branch and never recorded as cancelled. Returns the cancelled `{run_id, spool_id}` pairs."""
    from coordinator_core.ask_spool import record as spool
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    cancelled = []
    for name, entry in _own_refire_entries(str(spool.spool_dir(str(root))), spool.PENDING_SUFFIX):
        run_id, sizing = entry["run_id"], entry["sizing"]
        idle_watch.note_unknown()
        if not isinstance(run_id, str) or entry["fire_indeterminate"]:
            continue
        origin = entry["origin"]
        hold = _run_hold(root, run_id) or (_run_hold(root, origin) if origin else None)
        if hold is None:
            continue
        try:
            if (record_dir(root, run_id) / "recovery-launch.jsonl").exists():
                continue
        except ValueError:
            continue
        spool_id = name[: -len(spool.PENDING_SUFFIX)]
        reason = f"held: run {run_id} is held by {hold.holder_session}; releases when: {hold.release_condition}"
        try:
            if not spool.withdraw(str(root), spool_id, reason, by="hook")["withdrawn"]:
                continue
        except (OSError, ValueError):
            continue
        stem = Path(_norm(sizing)).stem if isinstance(sizing, str) and sizing else (
            _research_key(origin) or run_id
        )
        repo.sizings.setdefault(stem, {})["refire_cancelled_held"] = {
            "run": run_id, "spool_id": spool_id, "reason": reason[:400], "at": now,
        }
        repo.touch_state()
        cancelled.append({"run_id": run_id, "spool_id": spool_id})
    return cancelled


def _reconcile_unlinked_notices(repo: _Repo, now: float, flags: dict, tokens: list, spooled: set) -> None:
    from coordinator_core.ops.dispatch_emit.unlanded_ask_ledger import recover_sizing

    remaining = 4
    for key, entry in list(repo.notified.items()):
        if entry.get("cause") != "no-sizing":
            continue
        run_id = entry["run"]
        summary = repo.runs.get(run_id) or {}
        if summary and not summary.get("sz") and research_resume.candidate(repo.root, run_id):
            del repo.notified[key]
            repo.touch_state()
            continue
        if not summary or summary.get("sz") or _ended_kind(summary) != "halted" or not _own_halt(summary):
            continue
        sizing = entry.get("recovered_sizing")
        if not sizing and now >= entry.get("recovery_checked_at", 0) + REMIND_EVERY_S and remaining:
            remaining -= 1
            sizing = recover_sizing(repo.root, run_id)
            entry["recovery_checked_at"] = now
            repo.touch_state()
        if not sizing:
            continue
        info = _sizing_info(repo.root, sizing)
        if (info and info["status"] in _STOP_SIZINGS) or sizing in spooled or _held_reason(
            repo.root, run_id, flags, summary
        ) or _successor_live(
            repo, repo.root, run_id, {**summary, "sz": sizing}, now, tokens
        ):
            del repo.notified[key]
            repo.touch_state()
            continue
        recovered = sizing if info and info["status"] == "routed" else None
        if entry.get("recovered_sizing") == recovered:
            continue
        _, text = _kind_text(summary, "halted", now)
        line = f"ask {run_id} ended without landing ({text})"
        if recovered:
            call = "Workflow coordinator:engine-ask " + json.dumps({"sizing": sizing})
            line += f"; refire existing sizing with {call}."
        else:
            call = _resume_call(None, run_id)
            line += f" and names no readable sizing. Instead: {call}."
        sent = entry.get("wake") is not None and _last_sent(entry) > 0
        entry.update(line=line, base=line, call=call, recovered_sizing=recovered)
        if sent:
            entry.pop("holder", None)
            _rearm(repo, entry, now)
        repo.touch_state()


def _notice_current(repo: _Repo, key: str) -> bool:
    """An old failure can still matter. Drop advice only on evidence that its own run ended."""
    entry = repo.notified[key]
    if entry.get("cause") in _SETTLEMENT_NOTICES and not entry.get("rem"):
        return True
    run = entry["run"]
    close_notice = entry.get("cause") in _CLOSE_NOTICES
    if close_notice and entry.get("call"):
        # Older queues appended a restart call even to a request to close the run.
        entry["call"] = None
        entry["line"] = entry["base"] = (
            f"Run {run} has landed work and an open halt. Check the remaining rows and close the run."
        )
        repo.touch_state()
    try:
        stop = _recorded_stop(repo.root, run, repo.runs.get(run) or {}, close_notice=close_notice)
    except (OSError, TypeError, ValueError, RecursionError):
        return True
    if stop is None:
        return True
    del repo.notified[key]
    repo.touch_state()
    return False


def _notify(repo: _Repo, now: float) -> list:
    """Hand each unsent notice to its recipient and stamp the recipient that took it. The submitter gets a halt
    notice and a wake, the chain owner a wake; no other session is ever woken (a non-owner session, even one in the run's repo, is never a
    recipient). invariant: the Group EM gets a line only once the submitter and chain-owner wakes were tried and neither took one. invariant: a "holding for" reminder (`hold`) never reaches the box-wide Group EM; with its owner unreachable it stays pending and is retried each tick. Returns the actions."""
    from coordinator_core.agent_pipe import unreached
    from coordinator_core.ask_spool import notice
    from coordinator_core.ops.dispatch_emit.halt_split_tree import send_live_gem
    from coordinator_core.ops.workflow_fire import completion

    actions: list = []
    pending_gem = []
    wakes = old_wakes = 0
    started = _cpu_clock()
    for key, entry in sorted(repo.notified.items(), key=lambda kv: (_last_sent(kv[1]), kv[1].get("ended", 0.0))):
        if entry.get("cause") == "budget-spent" or now <= entry.get("send_after", 0):
            continue
        if _cpu_clock() - started >= TICK_CPU_BUDGET_S:
            break
        if not _own_halt(repo.runs.get(entry.get("run"))):
            del repo.notified[key]
            repo.touch_state()
            continue
        if entry.get("sub") is None:
            session = entry.get("ses")
            if not session or entry.get("rem"):
                entry["sub"] = -1.0
                repo.touch_state()
            elif not _notice_current(repo, key):
                continue
            elif notice.append_halt_notice(str(repo.root), session, entry["run"], entry["halted"], entry["line"]):
                entry["sub"] = now
                repo.touch_state()
        old = now - float(entry.get("ended", now)) > OLD_AFTER_S
        legs = [("wake", None if entry.get("hold") else entry.get("ses"))]
        if entry.get("own"):
            legs.append(("own_at", entry["own"] if entry["own"] != entry.get("ses") else None))
        for stamp, target in legs:
            if entry.get(stamp) is not None:
                continue
            if not target:
                entry[stamp] = -1.0
                repo.touch_state()
            elif unreached.state(str(target)) == unreached.GONE:  # asks nobody, so no budget: its lines go out as one message
                if not entry.get("hold") or completion.recipient_ended(str(target)):
                    entry[stamp] = -1.0
                    repo.touch_state()
            # trap: each wake routes through the bridge's session-registry snapshot; unbudgeted, 20 wakes x 17 repos
            # held the warm GIL for seconds and timed out peers' ops. An unsent leg stays None and goes next tick.
            elif (
                wakes < WAKES_PER_TICK
                and not (old and old_wakes >= OLD_LINES_PER_TICK)
                and _cpu_clock() - started < TICK_CPU_BUDGET_S
            ):
                if not _notice_current(repo, key):
                    break
                wakes += 1
                old_wakes += 1 if old else 0
                sent = _wake(str(target), entry)
                if sent is False and entry.get("hold") and not completion.recipient_ended(str(target)):
                    sent = None  # nobody else gets a reminder, so it waits for its owner's return
                if sent is not None:
                    entry[stamp] = now if sent else -1.0
                    if sent and stamp == "own_at":
                        entry["holder"] = target
                    repo.touch_state()
        if key in repo.notified and entry.get("gem") is None:
            em_legs = [entry.get("wake")] + ([entry.get("own_at")] if entry.get("own") else [])
            if any(v is None for v in em_legs):
                continue
            if not any(v > 0 for v in em_legs) and entry.get("em_at") is None:
                if entry.get("hold"):
                    continue
                entry["em_at"] = -1.0
                repo.touch_state()
            if any(v > 0 for v in em_legs + [entry.get("em_at") or -1.0]):
                entry["gem"] = -1.0
                repo.touch_state()
                continue
            if entry.get("hold"):
                continue
            if len(pending_gem) < GEM_LINES_PER_TICK:
                pending_gem.append(key)
    pending_gem = [key for key in pending_gem if _notice_current(repo, key)]
    if pending_gem and send_live_gem(repo.root, "\n".join(repo.notified[k]["line"] for k in pending_gem)):
        for key in pending_gem:
            repo.notified[key]["gem"] = now
            actions.append({"action": "message", "run_id": repo.notified[key]["run"], "cause": repo.notified[key]["cause"]})
        repo.touch_state()
    return actions


def _wake(target: str, entry: dict) -> Optional[bool]:
    """One bridge mailbox message to `target` naming the run and its resume call. True when delivered, False when the
    session has ended or cannot be reached (`unreached.GONE`), None when a later tick retries. Never raises."""
    try:
        from coordinator_core.agent_pipe import bridge, unreached
        from coordinator_core.ops.workflow_fire import completion, notify

        if completion.recipient_ended(target):
            return False
        known = unreached.state(target)
        if known:
            return False if known == unreached.GONE else None
        line = str(entry["line"])
        informational = entry.get("cause") in _NO_RESUME
        text = line if informational or "Resume:" in line else f"{line}\nResume: {entry.get('call')}"
        delivery = bridge.route(bridge.make_message(notify.FROM_IDENTITY, target, text))
        if delivery.status in _WAKE_OK:
            unreached.record(target, delivery.status, None)
            return True
        return False if unreached.record(target, delivery.status, delivery.reason) == unreached.GONE else None
    except Exception:  # noqa: BLE001 -- the ledger entry is the truth; an undelivered wake is retried next tick
        return None


def _last_sent(entry: dict) -> float:
    return max(
        0.0, float(entry.get("sub") or 0.0), float(entry.get("gem") or 0.0), float(entry.get("last") or 0.0),
        float(entry.get("wake") or 0.0), float(entry.get("own_at") or 0.0), float(entry.get("em_at") or 0.0),
    )


def _last_reminder_check(entry: dict) -> float:
    return max(_last_sent(entry), float(entry.get("holder_checked_at") or 0.0))


def _due(entry: dict, now: float) -> bool:
    """True when the submitter's spool notice and mailbox wake (and the chain owner's, when one is recorded) of the
    entry's last round were handled and `REMIND_EVERY_S` has passed. The Group EM leg is best-effort and never gates."""
    if entry.get("cause") in ("refired", "budget-spent") or entry.get("sub") is None or entry.get("wake") is None:
        return False
    if entry.get("own") and entry.get("own_at") is None:
        return False
    if entry.get("hold") and entry.get("gem") is None:
        return False
    last = _last_reminder_check(entry)
    return last > 0.0 and now - last >= REMIND_EVERY_S


def _ago(seconds: float) -> str:
    minutes = int(max(seconds, 0.0) // 60)
    return f"{minutes // 60}h{minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"


def _submitter(repo: _Repo, run_id: str) -> Optional[str]:
    """The session that submitted `run_id`; for an engine-fired run, the newest earlier run of its sizing with one."""
    summary = repo.runs.get(run_id) or {}
    if summary.get("ses"):
        return summary["ses"]
    sizing = summary.get("sz")
    if not sizing:
        # A re-run is emitted by the engine; its owner is the first run's submitter.
        origin = research_resume.origin_of(repo.root, run_id)
        return (repo.runs.get(origin) or {}).get("ses") if origin and origin != run_id else None
    mine = (_stamp_of(run_id), run_id)
    earlier = [
        (_stamp_of(rid), rid, s["ses"]) for rid, s in repo.runs.items()
        if rid != run_id and s.get("sz") == sizing and s.get("ses") and (_stamp_of(rid), rid) < mine
    ]
    return max(earlier)[2] if earlier else None


def _cwd_key(path: object) -> str:
    """`path` as a comparable key: forward slashes, no trailing slash, case-folded when it opens with a drive letter."""
    text = str(path or "").replace("\\", "/").rstrip("/")
    return text.casefold() if re.match(r"^[A-Za-z]:", text) else text


def _in_repo(cwd: object, root: Path) -> bool:
    """True when `cwd` is `root` or under it; a Windows drive-letter and a posix spelling of one repo compare alike."""
    key = _cwd_key(cwd)
    if not key:
        return False
    bases = {_cwd_key(root)}
    try:
        bases.add(_cwd_key(Path(root).resolve()))
    except OSError:
        pass
    return any(base and (key == base or key.startswith(base + "/")) for base in bases)


def _live_repo_ems(root: Path) -> list:
    """Session ids of the live sessions whose cwd is in `root`'s repo, sorted; `[]` when the roster cannot be read."""
    try:
        from coordinator_core.group_em.read_pass import fetch_live_agents

        return sorted(
            {str(r["sessionId"]) for r in fetch_live_agents(str(root)) if r.get("sessionId") and _in_repo(r.get("cwd"), root)}
        )
    except Exception:  # noqa: BLE001 -- an unreadable roster leaves the Group EM as the fallback
        return []


def _session_live(root: Path, session: str) -> bool:
    from coordinator_core.session import liveness

    try:
        return bool(liveness.session_live(session, str(root)))
    except Exception:  # noqa: BLE001 -- an unreadable session record reads as gone, so the Group EM is told
        return False


def _abandon_call(run_id: str) -> str:
    """The one runnable close of a run no one will resume; the abandon marker ends every later reminder."""
    return f"""coordinator-invoke dispatch.minted_run '{{"run_id":"{run_id}","action":"abandon"}}'"""


def _research_key(origin: object) -> str:
    """The `state.json` and spool key of every re-run of one research run; empty without an origin."""
    return f"research:{origin}" if isinstance(origin, str) and origin else ""


def _rerun_call(run_id: str) -> str:
    return f"""coordinator-invoke research.rerun_emit '{json.dumps({"run_id": run_id})}'"""


def _resume_call(sizing: Optional[str], run_id: str, kind: Optional[str] = None, rerun: bool = False) -> str:
    """The `Resume:` clause of a notice. A run bound to no sizing names re-submit or the abandon close; a paused
    kind that waits on a human answer names the revise call that answers it; every other run resumes by itself."""
    from coordinator_core.ops.dispatch_emit.halt_remedy_class import CAUSE_CLEARED

    if not sizing and rerun:
        return f"{_rerun_call(run_id)}, or close it for good with {_abandon_call(run_id)}"
    if not sizing:
        return f"re-submit the ask, or close it for good with {_abandon_call(run_id)}"
    if kind and CAUSE_CLEARED.get(kind) == "human-answer-recorded":
        return f"answer it with workflow.revise run_id={run_id}; the engine resumes it on the answer"
    return "none needed; dispatch.paused_runs lists it"


def _pause_line(stem: str, run_id: str, kind: str, text: str, cause: str) -> str:
    """The notice of a pause the engine holds: its halt kind, the predicate it waits on, and that the engine resumes it."""
    return f"ask {stem} run {run_id} paused: {kind}, waiting on {cause}. ({text})"


_own_box_memo: list = []


def _own_halt(summary: Optional[dict]) -> bool:
    """True when the run's halt marker names this box as its writer, or the run has no marker (its run-stage record
    is never committed, so it ran here). A marker with no writer or another box's writer is a halt that arrived by
    git and is never announced. Reads only the cached summary and this box's ids, once per tick; spawns nothing."""
    if not summary or not summary.get("hm"):
        return True
    from coordinator_core.group_em import box_registry

    if not _own_box_memo:
        _own_box_memo.append(box_registry.own_box_ids())
    return any(box_registry.same_box(own, summary.get("wb")) for own in _own_box_memo[0])


def _enqueue_notice(
    repo: _Repo, key: str, stem: str, run_id: str, cause: str, halted: str, line: str, summary: dict,
    since: Optional[float] = None,
) -> None:
    if key in repo.notified or not _own_halt(summary):
        return
    submitter = _submitter(repo, run_id)
    owner = _chain_owner(repo.root, summary.get("sz"))
    rerun = not summary.get("sz") and research_resume.candidate(repo.root, run_id) is not None
    repo.notified[key] = {
        "run": run_id, "cause": cause, "halted": halted, "line": line, "ses": submitter,
        "own": owner if owner != submitter else None, "wake": None, "own_at": None,
        "ended": _ended_at(summary), "sub": None, "gem": None, "since": since or _ended_at(summary),
        "call": (
            None if cause in _NO_RESUME
            else "none needed; the queued successor fire resumes it" if cause == "refired"
            else _resume_call(None if cause == "no-sizing" else summary.get("sz"), run_id, summary.get("hk"), rerun)
        ),
        "rem": 0,
    }
    repo.touch_state()


def _record_wait_status(repo: _Repo, key: str, kind: str, sizing: Optional[str], cause: str, owner: str, evidence: str) -> None:
    status = {"halt_kind": kind, "sizing_rel": sizing, "cause": cause, "owner": owner, "evidence": evidence}
    entry = repo.notified.get(key)  # absent for a halt another box wrote: no notice was recorded
    if entry is not None and entry.get("status") != status:
        entry["status"] = status
        repo.touch_state()


def _chain_owner(root: Path, sizing: Optional[str]) -> Optional[str]:
    """The `authoring_session` of the newest handoff whose `sizing_object` is `sizing`, None when there is none, it
    names no session, or the baton index is unreadable."""
    if not sizing:
        return None
    memo_key = (str(root), sizing)
    if memo_key in _baton_memo:
        return _baton_memo[memo_key]
    owner = _chain_owner_uncached(root, sizing)
    _baton_memo[memo_key] = owner
    return owner


def _baton_rows(root: Path) -> dict:
    """The newest-first `(created, rel)` handoffs of each normalised `sizing_object`, from one baton-index scan per tick."""
    key = (str(root), None)
    rows = _baton_memo.get(key)
    if rows is None:
        from coordinator_core import baton_index

        rows = {}
        try:
            handoffs = baton_index.load(root).handoffs
        except Exception:  # noqa: BLE001 -- an unreadable baton index is read once per tick, not once per ask
            handoffs = {}
        for rel, row in handoffs.items():
            rows.setdefault(_norm(row.sizing_object or ""), []).append((row.created, rel))
        for found in rows.values():
            found.sort(reverse=True)
        _baton_memo[key] = rows
    return rows


def _chain_owner_uncached(root: Path, sizing: str) -> Optional[str]:
    try:
        for _, rel in _baton_rows(root).get(sizing, ()):
            head = (Path(root) / rel).read_text(encoding="utf-8")[:4096]
            found = _AUTHORING.search(head)
            if found and _SESSION_TOKEN.match(found.group(1)) and found.group(1) not in _ENGINE_SESSIONS:
                return found.group(1)
    except Exception:  # noqa: BLE001 -- an unreadable baton leaves the submitter leg as the only wake
        return None
    return None


def _fill_reason(repo: _Repo, entry: dict, text: str) -> str:
    """`text` with "no reason recorded" replaced by the reason for the run's halt kind.

    trap: the halt kind is the run summary's `hk`; `entry["halted"]` is the notice kind."""

    summary = repo.runs.get(entry.get("run"))
    named = re.search(r"\(halted ([^\s:()]+): " + re.escape(_NO_REASON), text)
    kind = (summary.get("hk") if isinstance(summary, dict) else None) or (named.group(1) if named else "halted")
    return text.replace(_NO_REASON, halted_run.halt_reason_for(str(kind)))


def _rearm(repo: _Repo, entry: dict, now: float) -> None:
    """Re-arm for a reading submitter, or let a same-repo EM take custody of an unchanged notice once."""
    from coordinator_core.ask_spool import notice

    count = int(entry.get("rem") or 0) + 1
    session = entry.get("ses")
    live = bool(session) and _session_live(repo.root, session)
    unread = live and notice.halt_notice_unread(str(repo.root), session, entry["run"])
    to_submitter = live and not unread
    holder_session = entry.get("holder")
    if not to_submitter and holder_session and _session_live(repo.root, holder_session):
        entry["holder_checked_at"] = now
        repo.touch_state()
        return
    base = entry.setdefault("base", entry["line"])
    if _NO_REASON in base:
        base = entry["base"] = _fill_reason(repo, entry, base)
    holder = ""
    if not to_submitter:
        state = "has not read its last reminder" if unread else ("is gone" if session else "was not recorded")
        holder = f"[holding for session {session or 'unknown'}, which {state}] "
    waited = _ago(now - float(entry.get("since") or entry.get("ended") or now))
    suffix = "" if entry.get("cause") in _NO_RESUME else f" Resume: {entry.get('call')}"
    entry["line"] = f"{holder}Reminder {count}, unresolved for {waited}: {base}{suffix}"
    entry["rem"] = count
    entry["hold"] = not to_submitter
    entry.pop("holder", None)
    entry.pop("holder_checked_at", None)
    entry["last"] = _last_sent(entry)
    entry["wake"] = entry["own_at"] = entry["em_at"] = None
    entry["sub"], entry["gem"] = (None, -1.0) if to_submitter else (-1.0, None)
    repo.touch_state()


def _kind_text(summary: dict, kind: str, now: float) -> tuple:
    if kind == "halted":
        halted = summary.get("hk") or "halted"
        reason = summary.get("hr") or halted_run.halt_reason_for(str(halted))
        return str(halted), f"halted {halted}: {reason}"
    age = int(now - float(summary.get("act") or now))
    return "quiet", f"quiet {age}s at stage {summary.get('st')} with no live token or worker"


def _cause_open(main: Path, entry: dict, summary: dict, flags: dict) -> Optional[bool]:
    """Whether the entry's own cause still holds for its run; None when it cannot be told this tick."""
    cause, sizing, run_id = entry.get("cause"), summary.get("sz"), entry["run"]
    if cause == "no-sizing":
        return not sizing or _sizing_info(main, sizing) is None
    info = _sizing_info(main, sizing) if sizing else None
    # A research re-run has no sizing, and its unanswered queue entry is still a live cause.
    if info is None and (sizing or cause != SILENT_REFIRE_CAUSE):
        return False
    if cause == "pause":
        return True
    if cause == "gate":
        return bool(_gate_entries(main, info.get("plan")))
    if cause in ("flag", "stage-wait"):
        held = _held_reason(main, run_id, flags, summary)
        return held is not None and held[0] == cause
    if cause == "landed-not-closed":
        return landed_work(main, run_id, info.get("plan"))
    if cause == LANDED_ROWS_UNCLEAR_CAUSE:
        return _refire_refused_as_landed(main, run_id)
    if cause == DIVERGED_REF_CAUSE:
        state = _land_ref_state(main, run_id)
        return None if state == "unknown" else state == "diverged"
    if cause == SILENT_REFIRE_CAUSE:
        return not halt_pauses.withdrawn_refire(main, run_id, float(entry.get("since") or 0.0))
    if cause == WITHDRAWN_REFIRE_CAUSE:
        return True
    return False


def _refire_refused_as_landed(main: Path, run_id: str) -> bool:
    """Whether the drain's recovery gate refuses this run as landed."""
    from coordinator_core.ask_spool import drain

    return drain._landed_evidence(main, run_id) is not None


def _land_verdict(main: Path, run_id: str):
    """The land ref's `upstream_behind.Verdict` for `run_id`, read once per tick through the state-keyed memo; None when the check could not answer."""
    from coordinator_core.ops.dispatch_emit import upstream_behind

    memo_key = (str(main), run_id)
    if memo_key in _land_verdicts:
        return _land_verdicts[memo_key]
    try:
        verdict = upstream_behind.check_cached(main, run_id)
    except Exception:  # noqa: BLE001 -- an unanswerable check never suppresses a refire
        verdict = None
    _land_verdicts[memo_key] = verdict
    return verdict


def _land_ref_state(main: Path, run_id: str) -> str:
    """`diverged`, `unknown` (the check could not answer) or `clear`: the land ref's state against its upstream now."""
    from coordinator_core.ops.dispatch_emit import upstream_behind

    verdict = _land_verdict(main, run_id)
    if verdict is None:
        return "unknown"
    if verdict.state == upstream_behind.DIVERGED:
        return "diverged"
    return "unknown" if verdict.state == upstream_behind.UNKNOWN else "clear"


def _stored_diverged(main: Path, run_id: str, sstate: dict) -> Optional[dict]:
    """The `suppressed` record when it was taken for `run_id` at the land ref's current state key; else None (the remedy is recomputed)."""
    from coordinator_core.ops.dispatch_emit import upstream_behind

    stored = sstate.get("suppressed")
    if not (isinstance(stored, dict) and stored.get("run") == run_id and stored.get("state_key") and stored.get("reason")):
        return None
    key = upstream_behind.state_key(main)
    if key is None or list(key) != list(stored["state_key"]):
        return None
    return stored


def _diverged_halt_suppressed(
    repo: _Repo, main: Path, stem: str, run_id: str, sizing: Optional[str], sstate: dict, halted: str, text: str,
    summary: dict, now: float,
) -> bool:
    """True when `run_id` halted on a diverged land ref and the land ref is still diverged: the refire is withheld, the
    reason is recorded on the sizing's queue record (`suppressed`, with its remedy and the state key it was taken at)
    and a `diverged-ref` notice names the reconcile route. While the state key is unchanged the stored verdict and
    remedy are reused and nothing is probed. A halt of another kind, or a land ref no longer diverged, is False and
    refires as before."""
    if not _DIVERGED_HALT.search(f"{halted} {text}"):
        return False
    from coordinator_core.ops.dispatch_emit import upstream_behind

    stored = _stored_diverged(main, run_id, sstate)
    if stored is not None:
        reason = stored["reason"]
        route = ((stored.get("remedy") or {}).get("next_action")) or "reconcile the land ref in the run's isolated checkout"
    else:
        verdict = _land_verdict(main, run_id)
        if verdict is None or verdict.state != upstream_behind.DIVERGED:
            if sstate.pop("suppressed", None) is not None:
                repo.touch_state()
            return False
        route = ((verdict.remedy or {}).get("next_action")) or "reconcile the land ref in the run's isolated checkout"
        reason = (
            f"land ref {verdict.ahead or '?'} ahead of and {verdict.behind or '?'} behind {verdict.upstream or 'its upstream'}"
            f"; no automatic refire until it is reconciled in the run's isolated checkout"
        )
    record = {"run": run_id, "cause": DIVERGED_REF_CAUSE, "reason": reason}
    if stored is None:
        key = upstream_behind.state_key(main)
        record = {**record, "remedy": verdict.remedy or {}, "state_key": list(key) if key else None}
    else:
        record = {**record, "remedy": stored.get("remedy") or {}, "state_key": stored["state_key"]}
    if sstate.get("suppressed") != {**record, "at": (sstate.get("suppressed") or {}).get("at", now)}:
        sstate["suppressed"] = {**record, "at": now}
        repo.touch_state()
    line = f"ask {stem} run {run_id} ended without landing ({text}); the engine holds the re-run: {reason}. Instead: {route}"
    key = f"{stem}|{run_id}|{DIVERGED_REF_CAUSE}"
    _enqueue_notice(repo, key, stem, run_id, DIVERGED_REF_CAUSE, "unlanded_ask_diverged_ref", line, summary)
    _record_wait_status(repo, key, halted, sizing, reason, "dispatch", (record_dir_of(main, run_id) / _HALTED_FILE).as_posix())
    return True


def record_dir_of(main: Path, run_id: str) -> Path:
    """The run's record dir (the halt record the suppression names as its evidence)."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    return record_dir(main, run_id)


def _limit_reset_at(main: Path, run_id: str) -> Optional[float]:
    """The epoch a provider usage-limit halt records as its reset (`usage_limit`'s trailing ISO stamp, or a rejected
    `quotaLimits.resetsAt` in the reason); None when the marker carries none."""
    from coordinator_core.quota_limits import rejected_resets_at

    marker = _read_json(record_dir_of(main, run_id) / _HALTED_FILE)
    reason = marker.get("reason")
    if not isinstance(reason, str):
        return None
    if marker.get("halted") == "usage_limit" and reason.split():
        try:
            moment = datetime.fromisoformat(reason.split()[-1].replace("Z", "+00:00"))
        except ValueError:
            return None
        return moment.timestamp() if moment.tzinfo else moment.replace(tzinfo=timezone.utc).timestamp()
    return rejected_resets_at(reason)


def _count_same_halt(repo: _Repo, sstate: dict, run_id: str, summary: dict, *, kind_only: bool = False) -> int:
    """Consecutive runs of the sizing (this one included) that halted for the same reason, numbers and ids ignored. Halts on
    red or unrun tests all count as one reason: the kind and the test names vary from run to run."""
    from coordinator_core.ops.dispatch_emit.halt_remedy_class import CAUSE_CLEARED

    kind = summary.get("hk")
    retest = CAUSE_CLEARED.get(kind) == "retest-green"
    if retest:
        signature = "retest-green"
    elif kind_only:
        # A research stage words its `decision_required` anew each run.
        signature = f"research|{kind}"
    else:
        signature = re.sub(r"\b[0-9a-f]{6,}\b|\d+", "#", f"{kind}|{summary.get('hr')}")[:240]
    streak = sstate.get("halt_streak")
    if not isinstance(streak, dict) or streak.get("sig") != signature:
        streak = {"sig": signature, "count": 1, "run": run_id}
    elif streak.get("run") != run_id:
        streak = {"sig": signature, "count": int(streak.get("count") or 0) + 1, "run": run_id}
    if sstate.get("halt_streak") != streak:
        sstate["halt_streak"] = streak
        repo.touch_state()
    return int(streak["count"])


def _report_restart_capped(
    repo: _Repo, stem: str, run_id: str, halted: str, text: str, sizing: Optional[str], sstate: dict, summary: dict,
    main: Path,
) -> None:
    """Record the sizing (with no `sizing`, the research run) paused for its repeated halt and notice its owner once (submitter, chain owner, then the
    live EM or Group EM through the notice routes)."""
    key = f"{stem}|{run_id}|{RESTART_CAPPED_CAUSE}"
    count = (sstate.get("halt_streak") or {}).get("count")
    subject = "the sizing" if sizing else "the research run"
    line = (
        f"ask {stem} run {run_id} ended without landing ({text}); {subject} halted for this same reason {count} runs in "
        f"a row, so the engine stops restarting it. Instead: fix the cause, then resume it."
    )
    _enqueue_notice(repo, key, stem, run_id, RESTART_CAPPED_CAUSE, "unlanded_ask_restart_capped", line, summary)
    entry = repo.notified.get(key) or {}
    owner = entry.get("own") or entry.get("ses") or "EM"
    _record_wait_status(repo, key, halted, sizing, f"restart cap: {count} runs halted the same way; {text}"[:300], owner,
                        (record_dir_of(main, run_id) / _HALTED_FILE).as_posix())


def _launched_and_halted_again(root: Path, run_id: str, summary: dict, queued_at: float) -> bool:
    """True when the resume queued at `queued_at` really launched `run_id` (a bound line of its refire log) and the run's
    halt marker was written after that launch."""
    from coordinator_core.ops.dispatch_emit import halt_resume_record
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    launched = halt_resume_record._latest_logged_launcher(record_dir(root, run_id)) or {}
    at = launched.get("launched_at")
    return isinstance(at, (int, float)) and queued_at <= at < float(summary.get("hat") or 0.0)


def _report_silent_refire(
    repo: _Repo, stem: str, run_id: str, sstate: dict, summary: dict, now: float, rerun: Optional[str] = None,
) -> None:
    """Notice, once per attempt, a refire queued for `run_id` that has produced no successor run `SUCCESSOR_DEADLINE_S`
    after it was queued: the run is still the newest of its sizing, so no successor fire id exists."""
    published = sstate.get("published")
    queued_at = float(sstate.get("last_refire_at") or 0.0)
    if not (isinstance(published, list) and published and published[0] == run_id and queued_at):
        return
    if _launched_and_halted_again(repo.root, run_id, summary, queued_at):
        halted_at = float(summary.get("hat") or 0.0)
        if halted_at < (auto_resume_gate.since() or 0.0):
            return  # over before the switch-on: `_tell_backlog` is the one place that names such runs
        resumed, halted = (datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%MZ") for t in (queued_at, halted_at))
        line = (
            f"ask {stem} run {run_id} halted again on {halted} after the engine resumed it once on {resumed}, so the "
            "engine does not resume it a second time. Instead: fix the cause, then resume it."
        )
        _enqueue_notice(repo, f"{stem}|{run_id}|{RESUMED_ONCE_CAUSE}", stem, run_id, RESUMED_ONCE_CAUSE,
                        "unlanded_ask_resumed_once", line, summary)
        return
    attempt = int(sstate.get("attempts") or 0)
    withdrawn = halt_pauses.withdrawn_refire(repo.root, run_id, queued_at)
    if withdrawn:
        if now - queued_at > WITHDRAWN_NOTICE_MAX_AGE_S:
            return
        remedy = f"run {rerun} yourself" if rerun else "resume the run or re-ask"
        line = f"ask {stem} run {run_id}: the engine's queued re-run (attempt {attempt}) ended: {withdrawn}. Instead: {remedy}."
        _enqueue_notice(repo, f"{stem}|{run_id}|{WITHDRAWN_REFIRE_CAUSE}|{attempt}", stem, run_id, WITHDRAWN_REFIRE_CAUSE, "unlanded_ask_refire_withdrawn", line, summary)
        return
    if now - queued_at < SUCCESSOR_DEADLINE_S:
        return
    line = (
        f"ask {stem} run {run_id}: the engine re-runs it (attempt {attempt}, queued {int(now - queued_at)}s ago) and no "
        f"successor fire id exists. Instead: read the spool entry and the bridge for that "
        f"{'run' if rerun else 'sizing'} to find what stalled it."
    )
    _enqueue_notice(repo, f"{stem}|{run_id}|{SILENT_REFIRE_CAUSE}|{attempt}", stem, run_id, SILENT_REFIRE_CAUSE, "unlanded_ask_silent_refire", line, summary)


def _successor_live(repo: _Repo, main: Path, run_id: str, summary: dict, now: float, tokens: list) -> bool:
    """True when a later run of the sizing is live (a token, a live stage or owner, or activity inside the quiet
    window) or has landed; an outstanding spool entry or a later ended run does not count."""
    from coordinator_core.warm.live_runs import run_owner_holds, run_stage_live

    sizing = summary.get("sz")
    if not sizing:
        return False
    mine = (_stamp_of(run_id), run_id)
    for rid, other in repo.runs.items():
        if rid == run_id or other.get("sz") != sizing or (_stamp_of(rid), rid) <= mine:
            continue
        if other.get("st") in _LANDED_STAGES:
            return True
        if other.get("st") is None or _ended_kind(other) is None:
            continue
        if now - float(other.get("act") or 0.0) <= _quiet_after() and other.get("hs") != "halted" and other.get("st") != "halted":
            return True
        if _live_token(main, rid, other, now, tokens) or run_stage_live(main, rid) or run_owner_holds(main, rid):
            return True
    return False


def sizing_overtaken(root: Path, run_id: str) -> Optional[str]:
    """Another run of `run_id`'s sizing that landed or is live, else None. A run minted to resume `run_id` is not another.

    Reads the scanned run summaries, then the stage record of each run of that sizing; spawns nothing."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir
    from coordinator_core.warm.live_runs import run_owner_holds, run_stage_live

    main = main_worktree_root(Path(root))
    known = _repos.get(str(main))
    runs = dict(known.runs if known is not None else _read_json(main / STATE_DIR / _RUNS_FILE).get("runs") or {})
    try:
        sizing = (runs.get(run_id) or {}).get("sz") or _norm((halted_run._read(record_dir(main, run_id)) or {}).get("sizing_rel") or "")
    except ValueError:
        return None
    if not sizing:
        return None
    name = Path(sizing).name
    for rid, other in runs.items():
        if rid == run_id or not other.get("sz") or Path(other["sz"]).name != name:
            continue
        if (_read_json(record_dir(main, rid) / "run.json")).get("resumed_from") == run_id:
            continue
        stage = (read_run_stage(main, rid) or {}).get("stage") or other.get("st")
        if stage in _LANDED_STAGES or other.get("hs") == "landed":
            return rid
        if _ended_kind(other) is not None and (run_stage_live(main, rid) or run_owner_holds(main, rid)):
            from coordinator_core.ask_spool.drain import own_unstarted_restart

            if not own_unstarted_restart(main, rid, (run_id,)):
                return rid
    return None


def _backlog_rows(repo: _Repo, main: Path, newest: dict) -> list:
    """The halted runs of this box that stopped between `LISTED_SINCE` and the switch-on and still have work to do."""
    rows = []
    for run_id in newest.values():
        summary = repo.runs[run_id]
        if (
            _ended_kind(summary) != "halted" or repo.settled.get(run_id) or not _own_halt(summary)
            or float(summary.get("hat") or 0.0) < auto_resume_gate.LISTED_SINCE
        ):
            continue
        stopped = auto_resume_gate.stopped_at(main, run_id)
        if stopped is None or stopped < auto_resume_gate.LISTED_SINCE or not auto_resume_gate.too_old(main, run_id):
            continue
        sizing = summary.get("sz")
        info = _sizing_info(main, sizing) if sizing else None
        if (
            info is None or info["status"] in _STOP_SIZINGS or not _ran_here(main, run_id) or _fresh_stop(main, run_id, summary)
            or sizing_overtaken(main, run_id) or _refire_refused_as_landed(main, run_id)
        ):
            continue
        rows.append({"run": run_id, "plan": info.get("plan") or "none", "stopped": stopped, "sizing": info["rel"],
                     "owner": _submitter(repo, run_id)})
    return sorted(rows, key=lambda row: -row["stopped"])


def _unstarted_rows(repo: _Repo, main: Path, newest: dict) -> list:
    """The runs made in this box between `LISTED_SINCE` and the switch-on that nobody started and only their age bars."""
    from coordinator_core.ask_spool import drain, notice
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    rows = []
    now = time.time()
    tokens: list = []

    def held() -> list:
        if not tokens:
            tokens.append(run_token.held_records(main))
        return tokens[0]

    for run_id in newest.values():
        summary = repo.runs[run_id]
        if summary.get("st") != "minted" or summary.get("hm") or repo.settled.get(run_id):
            continue
        made = auto_resume_gate.stopped_at(main, run_id)
        if made is None or made < auto_resume_gate.LISTED_SINCE:
            continue
        info = _sizing_info(main, summary["sz"]) if summary.get("sz") else None
        if (
            info is None or info["status"] in _STOP_SIZINGS or not _ran_here(main, run_id) or _fresh_stop(main, run_id, summary)
            or sizing_overtaken(main, run_id)
            or not drain._never_launched_candidate(main, run_id, read_run_stage(main, run_id) or {})
        ):
            continue
        why = drain.why_not_started(main, run_id, now, held)
        # trap: engines before 4.12.4 made a resume, took their own mint for the end of its reason and turned its start down untold.
        void = str(why).endswith(notice.RECOVERY_WITNESS_VOID) and auto_resume_gate.too_old(main, run_id)
        if why != auto_resume_gate.OLD_CAUSE and not void:
            continue
        rows.append({"run": run_id, "plan": info.get("plan") or "none", "stopped": made, "sizing": info["rel"],
                     "owner": _submitter(repo, run_id), "kind": "made",
                     "note": " | the engine made it to resume a halted run and, by a fault of its own, did not start it" if void else ""})
    return sorted(rows, key=lambda row: -row["stopped"])


def _backlog_text(main: Path, rows: list) -> str:
    made = rows[0].get("kind") == "made"
    lines = [
        f"{len(rows)} runs in {main} were made before this box began to start runs by itself, and nobody started them; the "
        "engine starts none of them. Runs made from now on are started. Start: only what is still needed, with the call in its line."
        if made else
        f"{len(rows)} halted runs in {main} stopped before this box began to resume runs by itself; the engine starts none of "
        "them. Runs that halt from now on resume by themselves. Resume: only what is still needed, with the call in its line."
    ]
    for row in rows:
        when = datetime.fromtimestamp(row["stopped"], timezone.utc).strftime("%Y-%m-%d %H:%MZ")
        call = json.dumps({"sizing": row["sizing"]}, separators=(",", ":"))
        lines.append(f"- {row['run']} | plan {row['plan']} | {row.get('kind', 'stopped')} {when} | coordinator-invoke engine_ask.submit '{call}'{row.get('note', '')}")
    return "\n".join(lines)


def _tell_backlog(repo: _Repo, main: Path, newest: dict, now: float, name: str = _BACKLOG_FILE) -> None:
    """Send the runs from before the switch-on once: one list to each owner session that is live, and one per repo to the
    Group EM for the owners that are gone. The list is fixed on disk before the first send; an undelivered part is tried
    again after `REMIND_EVERY_S`."""
    from coordinator_core.ops.dispatch_emit.halt_split_tree import send_live_gem

    path = repo.dir / name
    if (str(main), name) in _backlog_done or not auto_resume_gate.list_due(now):
        return
    held = _read_json(path)
    if not isinstance(held.get("rows"), list):
        held = {"rows": (_backlog_rows if name == _BACKLOG_FILE else _unstarted_rows)(repo, main, newest), "sent": {}, "tried": 0.0}
    elif now - float(held.get("tried") or 0.0) < REMIND_EVERY_S and held.get("open"):
        return
    sent = held["sent"]
    gone = []
    open_parts = 0
    by_owner: dict = {}
    for row in held["rows"]:
        by_owner.setdefault(row.get("owner") or "", []).append(row)
    held.update(tried=now, open=True)
    atomic_write_bytes(path, json.dumps(held).encode("utf-8"), preserve_mode=False)
    for owner, rows in by_owner.items():
        if owner in sent:
            continue
        told = _wake(owner, {"line": _backlog_text(main, rows)}) if owner else False
        if told:
            sent[owner] = now
        elif told is None:
            open_parts += 1
        else:
            gone.extend(rows)
    if gone:
        if send_live_gem(main, _backlog_text(main, sorted(gone, key=lambda row: -row["stopped"]))):
            sent.update({row.get("owner") or "": now for row in gone})
        else:
            open_parts += 1
    held["open"] = bool(open_parts)
    atomic_write_bytes(path, json.dumps(held).encode("utf-8"), preserve_mode=False)
    if not open_parts:
        _backlog_done.add((str(main), name))


def _started_successor(root: Path, run_id: str, summary: dict) -> Optional[str]:
    """The warp run an `ask-*` run's own run-stage stamped as `warp_run`, when that run's run-stage `stage` is present
    and past `minted`; None for any other run, an absent or unsafe name, or a minted-only or unreadable successor."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    wr = summary.get("wr")
    if not run_id.startswith("ask-") or not isinstance(wr, str) or not safe_id(wr):
        return None
    try:
        stage = _read_json(record_dir(root, wr) / _STAGE_FILE).get("stage")
    except ValueError:
        return None
    return wr if isinstance(stage, str) and stage and stage != "minted" else None


def _supersede(root: Path, run_id: str, successor: str, now: float) -> bool:
    """Stamp `run_id`'s halt marker superseded by `successor`; False when the marker is absent, changed or not halted."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    rd = record_dir(root, run_id)
    expected = _read_json(rd / _HALTED_FILE)
    if not expected:
        return False
    at = datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds")
    evidence = {"kind": halted_run.SUPERSEDED_BY_SUCCESSOR, "successor": successor, "at": at, "kept_credit": False}
    return halted_run.mark_superseded(rd, expected=expected, evidence=evidence)


def _remind(repo: _Repo, main: Path, now: float, flags: dict, tokens: list) -> None:
    """Re-arm each sent notice that is due until its run is refired, landed, closed or live again, or a later run of
    its sizing is live; the entry's own cause is checked again before each repeat. A spool entry or a later ended
    run does not stop the repeat."""
    from coordinator_core.warm.live_runs import run_owner_holds, run_stage_live

    due = sorted(
        ((k, e) for k, e in repo.notified.items() if _due(e, now) and e.get("cause") not in _TOLD_ONCE),
        key=lambda kv: _last_reminder_check(kv[1]),
    )
    if due:
        idle_watch.note_unknown()
    for key, entry in due[:EVAL_BUDGET]:
        run_id = entry["run"]
        summary = repo.runs.get(run_id)
        if summary is None:
            continue
        sizing = summary.get("sz")
        keep = _ended_kind(summary) is not None
        if keep and repo.settled.get(run_id):
            keep = False
        stop = _fresh_stop(main, run_id, summary) if keep else None
        if stop in (HELD, HOLD_UNREADABLE):
            keep = False
        elif stop:
            repo.settled[run_id] = stop
            keep = False
        if keep and sizing:
            info = _sizing_info(main, sizing)
            if info is not None and info["status"] in _STOP_SIZINGS:
                repo.settled[run_id] = f"sizing-{info['status']}"
                keep = False
        if keep and _ended_kind(summary) == "halted" and _settle_landed_sizing(
            repo, run_id, Path(sizing).stem if sizing else run_id, sizing, summary, notify=False
        ):
            continue
        if keep and _successor_live(repo, main, run_id, summary, now, tokens):
            keep = False
        if keep and _ended_kind(summary) == "halted" and _started_successor(main, run_id, summary):
            keep = False
        if keep and _live_token(main, run_id, summary, now, tokens):
            keep = False
        if keep and _ended_kind(summary) == "quiet" and (run_stage_live(main, run_id) or run_owner_holds(main, run_id)):
            keep = False
        if keep:
            holds = _cause_open(main, entry, summary, flags)
            if holds is None:
                continue
            keep = holds
        if keep:
            if entry.get("cause") == "no-sizing" and not entry.get("recovered_sizing"):
                entry["call"] = _resume_call(None, run_id)
            else:
                entry.setdefault("call", _resume_call(sizing, run_id, summary.get("hk")))
            _rearm(repo, entry, now)
        else:
            del repo.notified[key]
            repo.touch_state()


def tick(root: Path, now: Optional[float] = None) -> list:
    """One sweep of `root`: refire or message each sizing whose newest run ended without landing.

    Returns the actions taken (`refire`, `gate-refire`, `gate-wait`, `message`, `auto-closed`), each naming its `run_id`; `[]`
    when the repo ticked less than `TICK_INTERVAL_S` ago. Never raises."""
    moment = time.time() if now is None else now
    try:
        return _tick(Path(root), moment)
    except Exception:  # noqa: BLE001 -- the idle tick must survive a sweep failure; the next tick retries
        idle_watch.note_unknown()
        return []


def _tick(root: Path, now: float) -> list:
    from coordinator_core.session import liveness

    _baton_memo.clear()
    _land_verdicts.clear()
    _own_box_memo.clear()
    _tick_open.append(True)
    try:
        with liveness.registry_snapshot_ttl(REGISTRY_TTL_S):
            return _tick_body(root, now)
    finally:
        _tick_open.clear()
        _sizing_tick.clear()
        _own_box_memo.clear()
        _baton_memo.clear()
        _land_verdicts.clear()


def _examine_order(key: str, cands: list, now: float) -> tuple:
    """`(order, walk)`: the oldest-first rotation from the cursor gives the first run; runs that ended recently and are
    not yet examined follow, newest first; `walk` is the rotation without them.

    invariant: the rotation's first run stays first, so a stream of new halts never stops the rotation. After a tick that
    had time for that run only, the new ones go first once."""
    resume = _cursor.pop(key, None)
    at = next((i for i, c in enumerate(cands) if c[1] == resume), 0)
    turn = cands[at:] + cands[:at]
    early = [
        c for c in reversed(cands)
        if c is not turn[0] and now - c[0] <= OLD_AFTER_S and _examined.get((key, c[1])) != c[0]
    ]
    fresh = {c[1] for c in early}
    walk = [c for c in turn if c[1] not in fresh]
    due = key in _early_due
    _early_due.discard(key)
    return (early + walk if due else walk[:1] + early + walk[1:]), walk


def _research_rerun(
    repo: _Repo, main: Path, run_id: str, origin: str, summary: dict, halted: str, text: str, now: float, *,
    old_slot_taken: bool, spooled: set, recovering: set, actions: list,
) -> bool:
    """Publish the re-run of a halted research run with no sizing, or tell its owner why not; True when published."""
    from coordinator_core.ops.dispatch_emit import pending_oracle, stranded_wait

    # Trap: ids of one second end in random hex, so only the receipts order the runs of an origin.
    # The id test comes first: a repo holds some ten thousand halted runs, and `is_newer` reads the disk.
    if any(
        other.get("hm") and rid.startswith(research_resume.RUN_ID_PREFIX)
        and research_resume.is_newer(main, rid, run_id) and research_resume.origin_of(main, rid) == origin
        for rid, other in repo.runs.items()
    ):
        repo.settled[run_id] = "research-rerun-replaced"
        repo.touch_state()
        return False
    key = _research_key(origin)
    sstate = repo.sizings.setdefault(key, {})
    state = _hold_state(main, origin)
    if state.kind == run_hold.ACTIVE:
        if _record_held(repo, key, run_id, state.hold, now, via=origin):
            actions.append({"action": "held", "run_id": run_id, "sizing": None})
        return False
    if state.kind == run_hold.UNREADABLE:
        if _record_hold_unreadable(repo, key, run_id, state.detail, now, via=origin):
            actions.append({"action": HOLD_UNREADABLE, "run_id": run_id, "sizing": None})
        return False
    for stale in ("held", "hold_unreadable"):
        if sstate.get(stale, {}).get("run") == run_id:
            del sstate[stale]
            repo.touch_state()

    call = _rerun_call(run_id)
    ended = f"ask {origin} run {run_id} ended without landing ({text})"

    def tell(cause: str, line: str) -> None:
        notice_key = f"{origin}|{run_id}|{cause}"
        _enqueue_notice(repo, notice_key, origin, run_id, cause, "unlanded_ask_" + cause.replace("-", "_"), line, summary)

    why = research_resume.needs_em(_read_json(record_dir_of(main, run_id) / _HALTED_FILE))
    if why:
        tell(RESEARCH_NEEDS_EM_CAUSE, f"{ended}; {why}, so the engine does not re-run it. Instead: decide it, then run {call}.")
        return False
    _report_silent_refire(repo, origin, run_id, sstate, summary, now, rerun=call)
    if key in spooled:
        return False
    old = now - _ended_at(summary) > OLD_AFTER_S
    if (old and old_slot_taken) or now - float(sstate.get("last_refire_at") or 0.0) < stranded_wait.REFIRE_COOLDOWN_S:
        return False
    reset_at = _limit_reset_at(main, run_id)
    if halted == "usage_limit" and reset_at is None:
        tell(RESEARCH_NO_RESET_CAUSE,
             f"{ended}; no usage-limit reset time is recorded, so the engine does not re-run it. Instead: run {call}.")
        return False
    if reset_at is not None and now < reset_at:
        return False
    if _count_same_halt(repo, sstate, run_id, summary, kind_only=True) >= SAME_HALT_REFIRE_CAP:
        _report_restart_capped(repo, origin, run_id, halted, text, None, sstate, summary, main)
        actions.append({"action": "restart-capped", "run_id": run_id, "sizing": None})
        return False
    if not research_resume.ran_here(main, run_id):
        return False
    witness = {"kind": "run_ended", "ref": run_id}
    bar = auto_resume_gate.barred(main, run_id, witness)
    if bar:
        tell(bar, f"{ended}; {auto_resume_gate.OWNER_TEXT[bar]}. Instead: run {call}, or close it.")
        return False
    if sstate.get("published") == [run_id, witness] or research_resume.later_rerun(main, origin, run_id):
        return False
    # The publisher asks this too; asked here so a held checkout does not recompute the call every tick.
    if auto_resume_gate.held(main, run_id, origin):
        return False
    halted_at = summary.get("hat")
    refused = sstate.get("rerun_refused") or {}
    if refused.get("run") == run_id and refused.get("halted_at") == halted_at:
        return False

    def refuse(reason: str, what: str) -> None:
        sstate["rerun_refused"] = {"run": run_id, "halted_at": halted_at, "reason": reason[:400]}
        repo.notified.pop(f"{origin}|{run_id}|{RESEARCH_REFUSED_CAUSE}", None)
        repo.touch_state()
        tell(RESEARCH_REFUSED_CAUSE,
             f"{ended}; {what}: {reason[:_REASON_MAX]}. Instead: fix that, then run {call}.")

    try:
        research_resume.recompute(main, run_id)
    except research_resume.RerunRefused as exc:
        if exc.transient:
            sstate["last_refire_at"] = now  # retried after the cooldown
            repo.touch_state()
        else:
            refuse(exc.reason, "research.rerun_emit refused its re-run")
        return False
    attempt = int(sstate.get("attempts") or 0) + 1
    event = {"repo": str(main.resolve()), "research_origin": origin, "clearing_witness": witness}
    reason = f"unlanded-ask: {halted}: {text}"[:400]
    made = pending_oracle.spool_research_rerun(main, run_id, origin, reason=reason, recovery_event=event)
    if not made:
        # Only a `SpoolRefusal` is a decision; a plain False is retried after the cooldown.
        if isinstance(made, pending_oracle.SpoolRefusal):
            refuse(made.reason, "the engine did not queue its re-run")
        else:
            sstate["last_refire_at"] = now
            repo.touch_state()
        return False
    sstate.update(attempts=attempt, last_refire_at=now, published=[run_id, witness])
    sstate.pop("rerun_refused", None)
    repo.touch_state()
    for stale in [k for k, e in repo.notified.items() if e.get("run") == run_id]:
        del repo.notified[stale]
    tell("refired", f"{ended}; the engine re-runs it (attempt {attempt}). A successor fire is pending.")
    repo.notified.get(f"{origin}|{run_id}|refired", {})["gem"] = -1.0
    spooled.add(key)
    recovering.add(run_id)
    actions.append({"action": "refire", "run_id": run_id, "sizing": None, "attempt": attempt})
    return True


def _tick_body(root: Path, now: float) -> list:
    from coordinator_core.ops.dispatch_emit import pause_resume, pending_oracle, run_token, stage_wait, stranded_wait
    from coordinator_core.ops.dispatch_emit.ask_contract import SAME_REASON_REHALT, record_dir
    from coordinator_core.ops.dispatch_emit.halt_remedy_class import CAUSE_CLEARED
    from coordinator_core.warm.live_runs import run_owner_holds, run_stage_live

    main = main_worktree_root(root)
    key = str(main)
    last = _last_tick.get(key)
    if last is not None and 0 <= now - last < TICK_INTERVAL_S:
        idle_watch.note_due(last + TICK_INTERVAL_S)
        return []
    _last_tick[key] = now
    repo = _repos.get(key)
    if repo is None:
        repo = _repos[key] = _Repo(main)
    new_landed_window()
    actions: list = []
    _scan(repo, now)
    if repo.runs:
        pause_resume.stamp_retest_since(main, now)
    actions.extend(_pick_up_dead_falsifiers(repo, main, now))
    _settle_landed_stems(repo)
    newest, earlier = _group(repo)

    try:
        for name in (_BACKLOG_FILE, _UNSTARTED_FILE):
            _tell_backlog(repo, main, newest, now, name)
    except Exception:  # noqa: BLE001 -- a list that cannot go out never stops the tick
        logging.getLogger(__name__).warning("auto-resume backlog list failed for %s", main, exc_info=True)
    cands = []
    for gkey, run_id in newest.items():
        summary = repo.runs[run_id]
        kind = _ended_kind(summary)
        if kind is None or repo.settled.get(run_id):
            continue
        if kind == "quiet" and not summary.get("fire") and now - float(summary.get("act") or 0.0) <= _quiet_after():
            idle_watch.note_due(float(summary.get("act") or 0.0) + _quiet_after())
            continue
        if any(e.get("run") == run_id and e.get("cause") in _NO_REFIRE_CAUSES for e in repo.notified.values()):
            continue
        cands.append((_ended_at(summary), run_id, gkey, kind))
    cands.sort()
    order, walk = _examine_order(key, cands, now)
    spent_from = _cpu_clock()

    for cancelled in _cancel_held_refires(repo, main, now):
        actions.append({"action": "cancel-held", **cancelled})
    sizings_spooled, ours_outstanding, recovering = _spooled(main)
    flags = {f["run_id"]: f for f in pending_oracle.open_flags(main) if isinstance(f.get("run_id"), str)}
    tokens = run_token.held_records(main)
    _remind(repo, main, now, flags, tokens)
    old_taken = False
    evaluated = 0
    walked: set = set()
    for ended, run_id, gkey, kind in order:
        if evaluated >= EVAL_BUDGET or _cpu_clock() - spent_from >= TICK_CPU_BUDGET_S:
            # A run of the walk before one taken early, else the rotation restarts there.
            waiting = next((c[1] for c in (*walk, *order) if c[1] not in walked), None)
            if waiting is not None:
                _cursor[key] = waiting
            if evaluated == 1 and order[0] is walk[0]:
                _early_due.add(key)
            idle_watch.note_unknown()
            break
        walked.add(run_id)
        _examined[(key, run_id)] = ended
        summary = repo.runs[run_id]
        sizing = summary.get("sz")
        stem = Path(sizing).stem if sizing else run_id
        sstate = repo.sizings.setdefault(stem, {}) if sizing else {}
        halted, text = _kind_text(summary, kind, now)
        missing_key = next((
            k for k in (f"{stem}|{run_id}|no-sizing", f"{run_id}|{run_id}|no-sizing") if k in repo.notified
        ), None)
        origin = research_resume.candidate(main, run_id) if not sizing and kind == "halted" else None
        if missing_key is not None:
            idle_watch.note_unknown()
            if not origin and (not sizing or _sizing_info(main, sizing) is None):
                continue
            del repo.notified[missing_key]
            repo.touch_state()
        gate_wait = sstate.get("gate")
        if sizing and gate_wait and gate_wait.get("run") == run_id:
            plan = gate_wait.get("plan")
            if plan:
                idle_watch.note_path(main / plan)
            sig = _plan_sig(main, plan)
            if sig and sig == gate_wait.get("sig"):
                if "gates" not in gate_wait:
                    original = _gate_entries(main, plan)
                    if original and _plan_sig(main, plan) == sig:
                        gate_wait["gates"] = original
                        repo.touch_state()
                continue
        evaluated += 1
        idle_watch.note_unknown()
        stop = _fresh_stop(main, run_id, summary)
        if stop == HELD:
            if _record_held(repo, stem, run_id, _run_hold(main, run_id), now):
                actions.append({"action": "held", "run_id": run_id, "sizing": sizing})
            continue
        if stop == HOLD_UNREADABLE:
            if _record_hold_unreadable(repo, stem, run_id, _hold_state(main, run_id).detail, now):
                actions.append({"action": HOLD_UNREADABLE, "run_id": run_id, "sizing": sizing})
            continue
        if stop:
            repo.settled[run_id] = stop
            repo.touch_state()
            continue
        research, research_state = None, None
        if sizing:
            research = _research_run_of(main, run_id, sizing, _sizing_info(main, sizing) or {})
            research_state = _hold_state(main, research) if research else None
        if research_state is not None and research_state.kind == run_hold.ACTIVE:
            if _record_held(repo, stem, run_id, research_state.hold, now, via=research):
                actions.append({"action": "held", "run_id": run_id, "sizing": sizing})
            continue
        if research_state is not None and research_state.kind == run_hold.UNREADABLE:
            if _record_hold_unreadable(repo, stem, run_id, research_state.detail, now, via=research):
                actions.append({"action": HOLD_UNREADABLE, "run_id": run_id, "sizing": sizing})
            continue
        for stale in ("held", "hold_unreadable"):
            if sstate.get(stale, {}).get("run") == run_id:
                del sstate[stale]
                repo.touch_state()
        if sizing:
            info = _sizing_info(main, sizing)
            if info is not None and info["status"] in _STOP_SIZINGS:
                repo.settled[run_id] = f"sizing-{info['status']}"
                repo.touch_state()
                if info["status"] == "shipped" and kind == "halted" and info["rel"] != sizing:
                    sha = _shipped_sha(main, sizing, info)
                    at = f" at {sha}" if sha else " (no shipping sha recorded)"
                    line = f"ask {stem} run {run_id} closed: its sizing shipped{at}; no refire."
                    _enqueue_notice(repo, f"{stem}|{run_id}|shipped", stem, run_id, "shipped", "unlanded_ask_shipped", line, summary)
                continue
        successor = _started_successor(main, run_id, summary) if kind == "halted" else None
        if successor:
            if _supersede(main, run_id, successor, now):
                repo.settled[run_id] = "superseded"
                repo.touch_state()
                line = f"ask {stem} run {run_id} superseded by warp run {successor}; no refire."
                _enqueue_notice(repo, f"{stem}|{run_id}|superseded", stem, run_id, "superseded", "unlanded_ask_superseded", line, summary)
                actions.append({"action": "message", "run_id": run_id, "cause": "superseded"})
            continue
        fire_id = summary.get("fire")
        quota = halt_pauses.quota_wait(main, run_id, fire_id, marked=halted == "usage_limit", refresh=True) if (
            fire_id or halted == "usage_limit"
        ) else None
        if not quota and kind == "quiet" and summary.get("fire"):
            # A launch that has no journal may still own this work.
            continue
        if quota is None and (
            _live_token(main, run_id, summary, now, tokens)
            or (kind == "quiet" and (run_stage_live(main, run_id) or run_owner_holds(main, run_id)))
        ):
            continue
        if quota and quota.witness and run_owner_holds(main, run_id):
            continue
        held = _held_reason(main, run_id, flags, summary)
        if held is not None:
            line = f"ask {stem} run {run_id} ended without landing ({text}); it is held by an {held[1]}."
            notice_key = f"{stem}|{run_id}|{held[0]}"
            _enqueue_notice(repo, notice_key, stem, run_id, held[0], f"unlanded_ask_{held[0].replace('-', '_')}", line, summary, held[2])
            repo.notified.get(notice_key, {})["send_after"] = held[2] + REMIND_EVERY_S
            _record_wait_status(repo, notice_key, halted, sizing, held[1], held[3], held[4])
            continue
        if kind == "halted":
            settled = _settle_landed_sizing(repo, run_id, stem, sizing, summary, notify=True)
            if settled is None:
                continue
            if settled:
                continue
        if origin:
            old = now - ended > OLD_AFTER_S
            if _research_rerun(
                repo, main, run_id, origin, summary, halted, text, now,
                old_slot_taken=old and (old_taken or ours_outstanding), spooled=sizings_spooled,
                recovering=recovering, actions=actions,
            ):
                old_taken = old_taken or old
                ours_outstanding = ours_outstanding or old
            continue
        if not sizing or _sizing_info(main, sizing) is None:
            line = (
                f"ask {stem} run {run_id} ended without landing ({text}) and names no readable sizing. "
                "Instead: re-submit the ask."
            )
            _enqueue_notice(repo, f"{stem}|{run_id}|no-sizing", stem, run_id, "no-sizing", "unlanded_ask_no_sizing", line, summary)
            continue
        _report_silent_refire(repo, stem, run_id, sstate, summary, now)
        if _diverged_halt_suppressed(repo, main, stem, run_id, sizing, sstate, halted, text, summary, now):
            actions.append({"action": "suppressed", "run_id": run_id, "sizing": sizing, "reason": DIVERGED_REF_CAUSE})
            continue
        if _DIVERGED_HALT.search(f"{halted} {text}") and _land_ref_state(main, run_id) == "clear":
            text = f"halted {halted}: the land ref was re-read live at this fire and is no longer diverged"
        if sizing in sizings_spooled:
            continue
        info = _sizing_info(main, sizing) or {}
        if info.get("rel", sizing) in sizings_spooled:
            continue
        if kind == "halted":
            closed = _auto_close(main, run_id, info.get("plan"))
            if closed is not None:
                if closed:
                    repo.settled[run_id] = "landed"
                    repo.touch_state()
                    actions.append({"action": "auto-closed", "run_id": run_id, "sha": closed["sha"]})
                continue
        if kind == "halted" or quota:
            landed = landed_work(main, run_id, info.get("plan"))
            if landed is None:
                continue
            if landed:
                line = (
                    f"ask {stem} run {run_id} ended without landing ({text}) but its work is landed at HEAD and its "
                    "plan's open rows are delivered, so the engine does not refire it. Instead: close the run, "
                    "or run its EM-owed rows."
                )
                _enqueue_notice(repo, f"{stem}|{run_id}|landed-not-closed", stem, run_id, "landed-not-closed", "unlanded_ask_landed_not_closed", line, summary)
                continue
        if kind == "halted" and halted == "research":
            if research:
                repo.settled[run_id] = "research-continuation-linked"
                repo.touch_state()
                continue
            line = _pause_line(stem, run_id, halted, text, "its research continuation fire")
            notice_key = f"{stem}|{run_id}|pause"
            _enqueue_notice(repo, notice_key, stem, run_id, "pause", "unlanded_ask_pause", line, summary)
            _record_wait_status(repo, notice_key, halted, sizing, "research-continuation-fire", "dispatch",
                                (record_dir(main, run_id) / _HALTED_FILE).as_posix())
            continue
        old = now - ended > OLD_AFTER_S
        plan = info.get("plan")
        notice_key = f"{stem}|{run_id}|gate"
        required_gates = []
        if gate_wait and gate_wait.get("run") == run_id:
            required_gates = gate_wait.get("gates")
            if gate_wait.get("plan") != plan or not required_gates:
                cause = "original external gate identity unverified"
                _enqueue_notice(repo, notice_key, stem, run_id, "gate", "unlanded_ask_gate_uncleared",
                                _pause_line(stem, run_id, halted, text, cause), summary)
                _record_wait_status(repo, notice_key, halted, sizing, cause, "dispatch",
                                    (repo.dir / _STATE_FILE).as_posix())
                continue
        gates = _gate_entries(main, plan)
        if gates:
            sstate["gate"] = {"plan": plan, "sig": _plan_sig(main, plan), "run": run_id,
                              "gates": list(dict.fromkeys([*required_gates, *gates]))}
            repo.touch_state()
            line = (
                f"ask {stem} run {run_id} ended without landing ({text}); its plan waits on external gate "
                f"{'; '.join(gates)}. The engine refires it when the gate clears."
            )
            _enqueue_notice(repo, notice_key, stem, run_id, "gate", "unlanded_ask_gate_uncleared", line, summary)
            owners = ", ".join(dict.fromkeys(gate.split(": ", 1)[0] for gate in gates))
            _record_wait_status(repo, notice_key, halted, sizing, "; ".join(gates), owners, (main / info["plan"]).as_posix())
            actions.append({"action": "gate-wait", "run_id": run_id, "sizing": sizing})
            continue
        gate_cleared = False
        if required_gates:
            cleared = _gate_entries(main, plan, cleared=True)
            gate_cleared = set(required_gates).issubset(cleared)
            if not gate_cleared:
                continue
        prior = int(earlier.get(gkey, 0))
        pause_cause = quota.cause if quota else CAUSE_CLEARED.get(halted)
        if halted == SAME_REASON_REHALT:
            pause_cause = "a new cause or remedy"
        witness = None
        if quota:
            witness = quota.witness
        elif pause_cause or not summary.get("hs"):
            witness = halt_pauses.halt_clearance(main, run_id, summary.get("hk"))
        if pause_cause and not witness:
            pause_kind = "usage_limit" if quota else halted
            line = _pause_line(stem, run_id, pause_kind, text, pause_cause)
            notice_key = f"{stem}|{run_id}|pause"
            previous = repo.notified.get(notice_key, {}).get("status") or {}
            if quota and previous and previous.get("cause") != pause_cause:
                del repo.notified[notice_key]
            _enqueue_notice(repo, notice_key, stem, run_id, "pause", "unlanded_ask_pause", line, summary)
            if quota:
                _record_wait_status(repo, notice_key, pause_kind, sizing, quota.cause, quota.owner, quota.evidence)
            else:
                owner = "dispatch"
                if pause_cause == "human-answer-recorded":
                    owner = repo.notified.get(notice_key, {}).get("own") or summary.get("ses") or "EM"
                evidence = (record_dir(main, run_id) / _HALTED_FILE).as_posix()
                _record_wait_status(repo, notice_key, pause_kind, sizing, pause_cause, owner, evidence)
            continue
        if (old and (old_taken or ours_outstanding)
                or now - float(sstate.get("last_refire_at") or 0.0) < stranded_wait.REFIRE_COOLDOWN_S):
            continue
        if not witness and not gate_cleared and summary.get("hs") != "halted":
            continue
        if not quota and not gate_cleared and (not witness or witness["kind"] in ("run_ended", "host_gone")):
            wait = stage_wait.read(main, run_id)
            if wait is not None:
                witness = stage_wait.recovery_witness(main, run_id, stage_wait.recovery_blockers(wait))
                if witness is None:
                    continue
        refusal = _recorded_refusal(main, run_id, now)
        if refusal:
            line = (
                f"ask {stem} run {run_id} ended without landing ({text}); its resume was refused ({refusal}) and "
                "no successor fire started."
            )
            _enqueue_notice(repo, f"{stem}|{run_id}|refused", stem, run_id, "refused", "unlanded_ask_refused", line, summary)
            repo.notified.get(f"{stem}|{run_id}|refused", {})["call"] = _resume_call(None, run_id)
            continue
        reset_at = _limit_reset_at(main, run_id)
        if reset_at is not None and now < reset_at:
            continue
        if sizing and _count_same_halt(repo, sstate, run_id, summary) >= SAME_HALT_REFIRE_CAP:
            _report_restart_capped(repo, stem, run_id, halted, text, sizing, sstate, summary, main)
            actions.append({"action": "restart-capped", "run_id": run_id, "sizing": sizing})
            continue
        if not _ran_here(main, run_id):
            continue
        bar = auto_resume_gate.barred(main, run_id, witness)
        if bar in (auto_resume_gate.OLD_CAUSE, auto_resume_gate.LOGIN_CAUSE):
            continue
        if bar:
            if bar == auto_resume_gate.LANDED_CAUSE:
                line = f"Run {run_id} landed before the failure was recorded. Check the remaining rows and close the run."
            else:
                line = (
                    f"ask {stem} run {run_id} ended without landing ({text}); {auto_resume_gate.OWNER_TEXT[bar]}. "
                    "Instead: resume it yourself, or close it."
                )
            _enqueue_notice(repo, f"{stem}|{run_id}|{bar}", stem, run_id, bar, "unlanded_ask_" + bar.replace("-", "_"), line, summary)
            continue
        attempt = int(sstate.get("attempts") or 0) + 1
        witness = witness or ({"kind": "external_gate_cleared", "ref": info["plan"], "run_id": run_id,
                               "gates": sorted(set(required_gates))} if gate_cleared
                              else {"kind": "run_ended", "ref": run_id})
        event = {"repo": str(main.resolve()), "delivery_id": info["delivery"], "clearing_witness": witness}
        if sstate.get("published") == [run_id, witness]:
            continue
        reason = f"unlanded-ask: {halted}: {text}"[:400]
        made = pending_oracle.spool_refire(
            main, run_id, info.get("rel", sizing), attempt, source=SOURCE, reason=reason, queued=True, prior=prior,
            recovery_event=event,
        )
        if made:
            sstate["attempts"] = attempt
            sstate["last_refire_at"] = now
            sstate["published"] = [run_id, witness]
            sstate.pop("gate", None)
            repo.touch_state()
            for stale in [k for k, e in repo.notified.items() if e.get("run") == run_id]:
                del repo.notified[stale]
            line = (
                f"ask {stem} run {run_id} ended without landing ({text}); the engine re-runs it (attempt {attempt}). "
                "A successor fire is pending."
            )
            _enqueue_notice(repo, f"{stem}|{run_id}|refired", stem, run_id, "refired", "unlanded_ask_refired", line, summary)
            repo.notified.get(f"{stem}|{run_id}|refired", {})["gem"] = -1.0
            sizings_spooled.add(sizing)
            recovering.add(run_id)
            old_taken = old_taken or old
            ours_outstanding = ours_outstanding or old
            action = "resume" if pause_cause else "gate-refire" if gate_cleared else "refire"
            actions.append({"action": action, "run_id": run_id, "sizing": sizing, "attempt": attempt})
        elif kind == "halted" and _refire_refused_as_landed(main, run_id):
            line = (
                f"ask {stem} run {run_id} ended without landing ({text}); its work is landed at HEAD, but its plan is not "
                "shown complete, so the engine neither closes nor refires it. "
                "Check the open rows before you close the run."
            )
            _enqueue_notice(repo, f"{stem}|{run_id}|{LANDED_ROWS_UNCLEAR_CAUSE}", stem, run_id, LANDED_ROWS_UNCLEAR_CAUSE,
                            "unlanded_ask_landed_rows_unclear", line, summary)
    refused = _reconcile_refused_refires(repo, main, sizings_spooled)
    for notice_key, entry in list(repo.notified.items()):
        run_id = entry["run"]
        summary = repo.runs.get(run_id)
        cause = entry.get("cause")
        if cause == "refired" and run_id in refused:
            entry["rem"] = 1
        obsolete_refire = cause == "refired" and (entry.get("rem") or run_id not in recovering)
        stopped = repo.settled.get(run_id) or (summary is not None and _ended_kind(summary) is None)
        if obsolete_refire or (stopped and cause != "budget-spent" and cause not in _NO_RESUME):
            del repo.notified[notice_key]
            repo.touch_state()
    _reconcile_unlinked_notices(repo, now, flags, tokens, sizings_spooled)
    actions += _notify(repo, now) if repo.notified else []
    _note_settled(repo, now, actions)
    repo.save()
    return actions


def _note_settled(repo: _Repo, now: float, actions: list) -> None:
    """Record what the next pass depends on once this one only read: a pass that acted or changed state, or holds a
    notice with unsent legs, a due reminder or an unrecovered sizing, runs again; otherwise only time can change it."""
    if actions or repo._dirty_state or repo._dirty_runs:
        idle_watch.note_unknown()
        return
    for entry in repo.notified.values():
        if not isinstance(entry, dict):
            idle_watch.note_unknown()
            return
        cause = entry.get("cause")
        if cause == "budget-spent":
            continue
        if cause == "no-sizing":
            idle_watch.note_unknown()
            return
        send_after = float(entry.get("send_after") or 0.0)
        if now <= send_after:
            idle_watch.note_due(send_after + 1.0)
            continue
        unsent = (
            entry.get("sub") is None or entry.get("wake") is None or entry.get("gem") is None
            or (entry.get("own") and entry.get("own_at") is None)
        )
        if unsent:
            idle_watch.note_unknown()
            return
        if cause == "refired" or cause in _TOLD_ONCE:
            continue
        if _due(entry, now):
            idle_watch.note_unknown()
            return
        last = _last_reminder_check(entry)
        if last > 0.0:
            idle_watch.note_due(last + REMIND_EVERY_S)


def _pick_up_dead_falsifiers(repo: _Repo, main: Path, now: float) -> list:
    """`falsifier_job.restart_dead` for each run of this box whose job file says running and whom nobody holds."""
    actions: list = []
    for run_id in [r for r, summary in repo.runs.items() if summary.get("fj")]:
        # A process that ends changes no file: look again next tick.
        idle_watch.note_due(now + TICK_INTERVAL_S)
        if not _ran_here(main, run_id) or _hold_state(main, run_id).kind != run_hold.ABSENT:
            continue
        try:
            job = falsifier_job.restart_dead(main, record_dir_of(main, run_id))
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if job is not None:
            actions.append({"action": "falsifier-gave-up" if job.get("died_twice") else "falsifier-restarted", "run_id": run_id})
    return actions


def _ran_here(main: Path, run_id: str) -> bool:
    """True when this box holds the stage record of the run and of every ancestor it resumes or supersedes that has a halt record here.

    `run-stage.json` is never committed, so a halt record that arrived by git from another box (its run ran there)
    has none here, and this box must not refire that run, nor a retry it minted of one before this check existed."""
    from coordinator_core.ops.dispatch_emit.ask_contract import _RESUME_KEYS, read_run_stage, record_dir

    seen: set = set()
    frontier = [run_id]
    for depth in range(16):
        nxt: list = []
        for rid in frontier:
            if not isinstance(rid, str) or not rid or rid in seen:
                continue
            seen.add(rid)
            try:
                dir_ = record_dir(main, rid)
                if depth and not (dir_ / "halted.json").is_file():
                    continue
                if not read_run_stage(main, rid):
                    return False
                run = json.loads((dir_ / "run.json").read_text(encoding="utf-8")) if (dir_ / "run.json").is_file() else {}
            except Exception:  # noqa: BLE001 - unreadable is not proof the run ran here
                return False
            nxt.extend(v for k in (*_RESUME_KEYS, "supersedes") if isinstance(v := (run if isinstance(run, dict) else {}).get(k), str))
        if not nxt:
            return True
        frontier = nxt
    return True


def _recorded_refusal(root: Path, run_id: str, now: float) -> Optional[str]:
    """The refusal reason when the run's `resume.json` records a `SizingFireRefused` halt still inside its retry
    backoff (a refire now is refused again, so no successor can start); None otherwise or when unreadable."""
    from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        record = hrr.read(record_dir(root, run_id), hrr.JSON_READ_DEADLINE_MS)
        if not isinstance(record, dict):
            return None
        halt = (record.get("gate_verdict") or {}).get("halt") or {}
        if halt.get("kind") != "SizingFireRefused" or not hrr.in_backoff(record, now):
            return None
        return f"SizingFireRefused: {halt.get('reason') or 'no reason recorded'}"[:300]
    except (OSError, ValueError, AttributeError):
        return None


def _reconcile_refused_refires(repo: _Repo, root: Path, active: set) -> dict:
    """Record each withdrawn refire entry of ours in `state.json` (`sizings[stem]["refire_refused"]`) and return
    `{run_id: reason}`, so a refused queued refire never reads as a pending one.

    The `refired` notice of such a run is retired by the caller; the durable record names the withdrawal reason
    (a `SizingFireRefused` text rides in the drain's `unfireable:` reason). An entry still pending or claimed
    is not refused and is left alone; a sizing in `active` (a later entry outstanding) keeps no refusal record.
    Returns `{run_id: withdraw reason}`."""
    from coordinator_core.ask_spool import record as spool

    out: dict = {}
    for name, entry in _own_refire_entries(str(spool.spool_dir(str(root))), spool.WITHDRAWN_SUFFIX):
        run_id, sizing = entry["run_id"], entry["sizing"]
        reason = str(entry["withdraw_reason"] or "").strip()
        if isinstance(sizing, str):
            queued, stem = _norm(sizing), Path(_norm(sizing)).stem
        else:
            queued = stem = _research_key(entry["origin"])
        if not isinstance(run_id, str) or not stem or not reason:
            continue
        if queued in active:
            if repo.sizings.get(stem, {}).pop("refire_refused", None) is not None:
                repo.touch_state()
            continue
        out[run_id] = reason
        record = {"run_id": run_id, "reason": reason[:400], "spool_id": name[: -len(spool.WITHDRAWN_SUFFIX)]}
        sstate = repo.sizings.setdefault(stem, {})
        if sstate.get("refire_refused") != record:
            sstate["refire_refused"] = record
            repo.touch_state()
    return out


def _quiet_after() -> float:
    from coordinator_core.ops.dispatch_emit import abandoned_runs

    return float(abandoned_runs.TOKENLESS_QUIET_SECONDS)


def _plan_sig(root: Path, plan_rel: Optional[str]) -> Optional[list]:
    if not plan_rel:
        return None
    try:
        st = os.stat(root / plan_rel)
    except OSError:
        return None
    return [st.st_mtime_ns, st.st_size]
