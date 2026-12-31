"""Read-only join from a plan's sizing to the warp run working on it, or the last one that did.

Runs and sizings are keyed on the sizing file's stem, so a flat record matches a month-foldered
plan. Nothing here writes: no index fill, no marker, no run token.

`live` means "not shown to have ended": a run whose owner cannot be judged counts as live.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.halted_hold_release import _MINT_STAMP, _load_sizing_runs
from coordinator_core.session.record_homes import home_rel

#: Most unmapped runs whose records are opened per index build.
UNMAPPED_READ_CAP = 2000

_EVIDENCE_ROOT = home_rel("run-evidence")
_WARP_PREFIX = "warp-"
_UNREADABLE = object()


@dataclass
class RunIndex:
    """Runs by sizing stem. `live_decided` is False when the live pass raised."""

    runs_by_stem: dict = field(default_factory=dict)
    live: set = field(default_factory=set)
    status: str = "ok"
    unread_runs: int = 0
    error: Optional[str] = None
    live_decided: bool = True

    def has_run(self, sizing_rel: Optional[str]) -> bool:
        return bool(sizing_rel) and _stem(sizing_rel) in self.runs_by_stem


def _stem(sizing_rel: str) -> str:
    name = sizing_rel.replace("\\", "/").rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[0] if "." in name else name


def _read_record(path: str) -> object:
    """The JSON object at `path`, None when absent, `_UNREADABLE` when present and not one."""
    try:
        with open(path, "rb") as handle:
            data = json.loads(handle.read())
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError):
        return _UNREADABLE
    return data if isinstance(data, dict) else _UNREADABLE


def _sizing_of(record) -> Optional[str]:
    value = record.get("sizing_rel") if isinstance(record, dict) else None
    return value if isinstance(value, str) and value else None


def _list_runs(path: str) -> tuple[dict, Optional[str]]:
    """`({run_id: mint stamp}, error)`; a missing directory is empty, not an error."""
    out: dict = {}
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                match = _MINT_STAMP.search(entry.name)
                if match is not None:
                    out[entry.name] = match.group()
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        return out, f"{type(exc).__name__}: {exc}"
    return out, None


def _opened_sizing(warp_dir: Optional[str], evidence_dir: str) -> tuple[Optional[str], bool]:
    """`(sizing_rel, unread)` from `run.json` then `halted.json`, or `outcome.json` for a run with no warp dir."""
    paths = (
        (os.path.join(warp_dir, "run.json"), os.path.join(warp_dir, "halted.json"))
        if warp_dir is not None
        else (os.path.join(evidence_dir, "outcome.json"),)
    )
    bad = False
    for path in paths:
        record = _read_record(path)
        if record is _UNREADABLE:
            bad = True
            continue
        sizing = _sizing_of(record)
        if sizing:
            return sizing, False
    return None, bad


def build_run_index(repo_root: Path) -> RunIndex:
    """Index every run under `state/warp` and `state/run-evidence` by sizing stem, newest mint stamp
    first, plus the live run ids. Never raises for an unreadable listing, record or live pass."""
    root = str(repo_root)
    warp_base = os.path.join(root, RECORD_DIR_ROOT)
    evidence_base = os.path.join(root, _EVIDENCE_ROOT)
    warp_runs, warp_error = _list_runs(warp_base)
    evidence_runs, evidence_error = _list_runs(evidence_base)
    index = RunIndex()
    errors = [e for e in (warp_error, evidence_error) if e]
    if errors:
        index.status = "failed" if len(errors) == 2 else "partial"

    stamps = {**evidence_runs, **warp_runs}
    mapped = _load_sizing_runs(Path(repo_root))
    bound: dict = {}
    unmapped: list = []
    for run_id, stamp in stamps.items():
        sizing = mapped.get(run_id)
        if sizing:
            bound[run_id] = _stem(sizing)
        elif run_id.startswith(_WARP_PREFIX):
            stem = run_id[len(_WARP_PREFIX):-len(stamp) - 1]
            if stem:
                bound[run_id] = stem
        else:
            unmapped.append(run_id)

    unmapped.sort(key=stamps.__getitem__, reverse=True)
    capped = max(0, len(unmapped) - UNMAPPED_READ_CAP)
    for run_id in unmapped[:UNMAPPED_READ_CAP]:
        warp_dir = os.path.join(warp_base, run_id) if run_id in warp_runs else None
        sizing, bad = _opened_sizing(warp_dir, os.path.join(evidence_base, run_id))
        if sizing:
            bound[run_id] = _stem(sizing)
        elif bad:
            index.unread_runs += 1
    if index.unread_runs:
        errors.append(f"{index.unread_runs} runs with unreadable records")
    if capped:
        index.unread_runs += capped
        errors.append(f"{capped} runs unread above the cap of {UNMAPPED_READ_CAP}")
    if index.unread_runs and index.status == "ok":
        index.status = "partial"

    by_stem = index.runs_by_stem
    for run_id in sorted(bound, key=lambda r: (stamps[r], r), reverse=True):
        by_stem.setdefault(bound[run_id], []).append(run_id)

    try:
        from coordinator_core.ops.dispatch_emit import live_run_writes

        index.live = set(live_run_writes.live_footprints(Path(repo_root), exclude_run_id=None))
    except Exception as exc:  # noqa: BLE001 -- reported in the index, never raised
        index.live_decided = False
        index.status = "failed"
        errors.append(f"live pass: {type(exc).__name__}: {exc}")
    index.error = "; ".join(errors) or None
    return index


class _Run:
    """One run's records, read once."""

    def __init__(self, repo_root: Path, run_id: str) -> None:
        self.run_id = run_id
        self.warp_dir = os.path.join(str(repo_root), RECORD_DIR_ROOT, run_id)
        self.run_json = _read_record(os.path.join(self.warp_dir, "run.json"))
        self.marker = _read_record(os.path.join(self.warp_dir, "halted.json"))
        self.stage = _read_record(os.path.join(self.warp_dir, "run-stage.json"))
        self.in_warp = any(r is not None for r in (self.run_json, self.marker, self.stage))
        self.outcome = None
        if not self.in_warp:
            self.outcome = _read_record(
                os.path.join(str(repo_root), _EVIDENCE_ROOT, run_id, "outcome.json")
            )

    def bound_elsewhere(self, stem: str) -> bool:
        for record in (self.run_json, self.marker, self.outcome):
            sizing = _sizing_of(record)
            if sizing:
                return _stem(sizing) != stem
        return False

    def absent(self) -> bool:
        return not self.in_warp and self.outcome is None and not os.path.isdir(self.warp_dir)


def _utc_iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _halted_at(run: _Run) -> tuple[Optional[str], str]:
    for record, key, source in (
        (run.marker, "halted_at", "marker"),
        (run.stage, "last_activity_at", "run_stage"),
    ):
        value = record.get(key) if isinstance(record, dict) else None
        if isinstance(value, str) and value:
            return value, source
    if run.marker is not None:
        try:
            return _utc_iso(os.stat(os.path.join(run.warp_dir, "halted.json")).st_mtime), "marker_mtime"
        except OSError:
            pass
    return None, "not_recorded"


def _unknown(reason: str) -> dict:
    return {"state": "unknown", "reason": reason}


def _ended(repo_root: Path, index: RunIndex, run: _Run) -> dict:
    from coordinator_core.ops.dispatch_emit.phase_ledger import halt_kind_of

    if run.marker is _UNREADABLE:
        return _unknown(f"halted.json of {run.run_id} is unreadable")
    out = {"state": "ended", "run_id": run.run_id, "record": home_rel("warp")}
    if not run.in_warp and run.outcome is not None:
        if run.outcome is _UNREADABLE:
            return _unknown(f"outcome.json of {run.run_id} is unreadable")
        halt = run.outcome.get("halt_kind")
        out.update(record=home_rel("run-evidence"), status=run.outcome.get("state"),
                   halt_kind=halt_kind_of(halt), halted_at=None, halted_at_source="not_recorded")
        return out
    if run.marker is not None:
        status, halt = run.marker.get("status"), run.marker.get("halted")
    elif not index.live_decided:
        return _unknown(index.error or "liveness undecided")
    else:
        status, halt = "unrecorded", None
        try:
            from coordinator_core.ops.dispatch_emit import halted_run

            found = halted_run.unrecorded_halt(Path(repo_root), run.run_id, Path(run.warp_dir))
            halt = found["halted"] if found else None
        except Exception:  # noqa: BLE001 -- the records hold no readable halt
            pass
    halted_at, source = _halted_at(run)
    out.update(status=status, halt_kind=halt_kind_of(halt), halted_at=halted_at, halted_at_source=source)
    return out


def run_state(repo_root: Path, index: RunIndex, sizing_rel: Optional[str]) -> dict:
    """The `run` field for a plan citing `sizing_rel`: live, ended, no_run_record or unknown.

    A confirmed live run wins over a newer ended one. A run whose records name another sizing is
    skipped for the next newest."""
    if sizing_rel:
        stem = _stem(sizing_rel)
        run_ids = index.runs_by_stem.get(stem, ())
        for run_id in run_ids:
            if run_id in index.live and not _Run(repo_root, run_id).bound_elsewhere(stem):
                return {"state": "live", "run_id": run_id}
        for run_id in run_ids:
            if run_id in index.live:
                continue
            run = _Run(repo_root, run_id)
            if run.bound_elsewhere(stem) or run.absent():
                continue
            return _ended(repo_root, index, run)
    if index.status == "ok":
        return {"state": "no_run_record"}
    return _unknown(index.error or f"run lookup {index.status}")
