"""Count an ask's plan-review rounds from the records on disk, and say whether a refire keeps its plan.

A round is one review wave holding at least one review by a reviewer other than ``premise-check``: a
``blitz*`` trail directory of ``scratch/warp/<run>/`` with such a pointer file, or, for a run whose
trail is gone, the review holders of its ``halted.json`` and ``kept.json``. File reads only.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping, Optional

from coordinator_core.ops.dispatch_emit import halted_run, kept_work, requirements_ledger
from coordinator_core.ops.dispatch_emit.ask_contract import halt_carries_pivot

REVIEW_ROUND_CAPS = {"L": 1, "XL": 2, "XXL": 2}

_PREMISE_REVIEWER = "premise-check"
_PIVOT, _ABORT, _PREMISE, _UNPLANNED = "pivot", "abort", "premise_failure", "unplanned_rows"
_REASON_ORDER = (_PIVOT, _ABORT, _PREMISE)
_POINTER = re.compile(r"^(?P<baton>.+?)\.review-(?P<reviewer>.+)-pointer\.md$")
_VERDICT_LINE = re.compile(r"^[ \t]*verdict[ \t]*:[ \t]*[\"']?([A-Za-z_-]+)", re.MULTILINE)
_PREMISE_LINE = re.compile(r"^[ \t]*premiseFailure[ \t]*:[ \t]*(.*?)[ \t]*$", re.MULTILINE)
_RUN_STAMP = re.compile(r"(\d{8}T\d{6})-[0-9a-f]+$")
_PLAN_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}-")


def round_cap(tshirt: Optional[str]) -> Optional[int]:
    """The review-round cap for a size, case-insensitive; None for a size with no cap."""
    return REVIEW_ROUND_CAPS.get(str(tshirt or "").strip().upper())


def trail_name(round_no: int) -> str:
    """The trail directory of the ask's ``round_no``-th review wave: ``blitz``, then ``blitz-r<n>``."""
    return "blitz" if round_no <= 1 else f"blitz-r{round_no}"


def _review_reason(review: object) -> Optional[str]:
    if not isinstance(review, Mapping) or review.get("reviewer") == _PREMISE_REVIEWER:
        return None
    verdict = str(review.get("verdict") if review.get("verdict") is not None else "").upper()
    if verdict == "PIVOT":
        return _PIVOT
    if verdict == "ABORT":
        return _ABORT
    failure = review.get("premiseFailure")
    if verdict == "REJECTED" and failure is not None and (not isinstance(failure, (str, list)) or len(failure) > 0):
        return _PREMISE
    return None


def _reviews_of(holder: object) -> list:
    if not isinstance(holder, Mapping):
        return []
    reviews = holder.get("reviews")
    if reviews is None:
        reviews = holder.get("reviewVerdicts")
    return reviews if isinstance(reviews, list) else []


def pull_review_unsaveable(entry: Mapping) -> bool:
    """Python twin of ``ask_compose._PULL_REVIEW_UNSAVEABLE_JS`` over one pulled entry."""
    return any(_review_reason(r) for r in _reviews_of(entry))


def _counts(review: object) -> bool:
    return isinstance(review, Mapping) and bool(review.get("reviewer")) and review.get("reviewer") != _PREMISE_REVIEWER


@dataclass
class _Round:
    """One review wave of one baton set. ``reviews`` maps baton slug to its review dicts."""

    run_id: str
    at: float
    reviews: dict = field(default_factory=dict)
    pointers: dict = field(default_factory=dict)  # baton -> [repo-relative pointer path]
    applied: set = field(default_factory=set)  # batons with a findings-applied file
    from_records: bool = False


def _read_json(path: Path) -> Optional[dict]:
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) else None


def _read_pointer(path: Path, reviewer: str) -> dict:
    review: dict = {"reviewer": reviewer}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return review
    try:
        got = json.loads(text)
    except ValueError:
        got = None
    if isinstance(got, dict):
        review.update({k: got[k] for k in ("verdict", "premiseFailure") if k in got})
        return review
    verdicts = _VERDICT_LINE.findall(text)
    if verdicts:
        review["verdict"] = verdicts[-1]
    for raw in _PREMISE_LINE.findall(text):
        value = raw.strip("\"'")
        if value and value.lower() not in ("null", "none", "~", "[]"):
            review["premiseFailure"] = value
    return review


def _run_time(run_id: str) -> float:
    found = _RUN_STAMP.search(run_id)
    if not found:
        return 0.0
    try:
        return datetime.strptime(found.group(1), "%Y%m%dT%H%M%S").timestamp()
    except (ValueError, OverflowError, OSError):
        return 0.0


def _trail_rounds(root: Path, run_id: str) -> Optional[list]:
    """The rounds in the run's ``blitz*`` trails; None when the run has no trail directory."""
    try:
        trails = sorted(
            p for p in (root / "scratch" / "warp" / run_id).iterdir() if p.name.startswith("blitz") and p.is_dir()
        )
    except OSError:
        return None
    if not trails:
        return None
    out = []
    for trail in trails:
        round_ = _Round(run_id, 0.0)
        for pointer in sorted(trail.glob("wave-*/*-pointer.md")):
            found = _POINTER.match(pointer.name)
            if not found or found["reviewer"] == _PREMISE_REVIEWER:
                continue
            baton = found["baton"]
            try:
                round_.at = max(round_.at, pointer.stat().st_mtime)
            except OSError:
                continue
            round_.reviews.setdefault(baton, []).append(_read_pointer(pointer, found["reviewer"]))
            round_.pointers.setdefault(baton, []).append(pointer.relative_to(root).as_posix())
            if (pointer.parent / f"{baton}.findings-applied.json").is_file():
                round_.applied.add(baton)
        if round_.reviews:
            out.append(round_)
    return out


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _entry_baton(entry: Mapping) -> str:
    baton = entry.get("batonId") or entry.get("id")
    if isinstance(baton, str) and baton:
        return _slug(baton)
    plan = entry.get("planPath") or entry.get("plan")
    if isinstance(plan, str) and plan:
        return _slug(_PLAN_DATE.sub("", PurePosixPath(plan.replace("\\", "/")).stem))
    return ""


def _records(root: Path, run_id: str) -> tuple[dict, Optional[dict]]:
    """``(halted.json, kept.json plan_gate)`` of a run; ``({}, None)`` parts when absent or malformed."""
    record = root / halted_run.RECORD_DIR_ROOT / run_id
    halted = _read_json(record / halted_run.HALTED_FILE) or {}
    kept = _read_json(record / kept_work.KEPT_FILE) or {}
    gate = kept.get("plan_gate")
    return halted, gate if isinstance(gate, dict) else None


def _pulled_entries(holder: object) -> list:
    pulled = holder.get("pulled") if isinstance(holder, Mapping) else None
    return [e for e in pulled if isinstance(e, Mapping)] if isinstance(pulled, list) else []


def _record_rounds(root: Path, run_id: str) -> list:
    halted, gate = _records(root, run_id)
    blitz = halted.get("blitz")
    blitz = blitz if isinstance(blitz, Mapping) else {}
    at = _run_time(run_id)
    out = []
    for order, holder in enumerate((blitz, blitz.get("regate"))):
        round_ = _Round(run_id, at + order * 0.001, from_records=True)
        for entry in _pulled_entries(holder):
            reviews = [r for r in _reviews_of(entry) if _counts(r)]
            if reviews:
                round_.reviews.setdefault(_entry_baton(entry), []).extend(reviews)
        if round_.reviews:
            out.append(round_)
    if not out and gate:
        reviews = [r for r in _reviews_of(gate) if _counts(r)]
        if reviews:
            out.append(_Round(run_id, at, reviews={_entry_baton(gate): reviews}, from_records=True))
    return out


def _rounds(root: Path, run_ids: Iterable[str]) -> list:
    out: list = []
    for run_id in dict.fromkeys(run_ids):
        if not run_id or not halted_run.safe_id(run_id):
            continue
        trail = _trail_rounds(root, run_id)
        out.extend(_record_rounds(root, run_id) if trail is None else trail)
    return out


def _same_sizing(root: Path, run_id: str, sizing: str) -> bool:
    """False only when the run's records bind it to a different sizing."""
    try:
        bound = halted_run.bound_sizing_rel(root, run_id)
    except Exception:  # a malformed record leaves the run unbound
        return True
    return bound is None or bound.lstrip("./") == sizing


def _last_reason(root: Path, last: _Round, plan_rel: str) -> Optional[str]:
    """The re-plan reason of the last round's review, None when there is none or it is spent."""
    halted, gate = _records(root, last.run_id)
    found: set = set()
    unread = False
    for baton, reviews in last.reviews.items():
        if baton in last.applied:
            continue
        found.update(_review_reason(r) for r in reviews)
        unread = unread or any(not r.get("verdict") for r in reviews)
    if last.from_records:
        if halted.get("pivot") is True:
            found.add(_PIVOT)
        unread = True
    if unread and not (last.applied and set(last.reviews) <= last.applied):
        if not last.from_records and halt_carries_pivot(halted):
            found.add(_PIVOT)
        found.update(_review_reason(r) for r in _reviews_of(gate))
    if last.from_records and gate and isinstance(gate.get("plan_sha256"), str):
        try:
            if hashlib.sha256((root / plan_rel).read_bytes()).hexdigest() != gate["plan_sha256"]:
                return None
        except OSError:
            pass
    return next((reason for reason in _REASON_ORDER if reason in found), None)


def budget(repo_root: Path, sizing_rel: str, run_ids: Iterable[str]) -> dict:
    """``{used, plan, replan_reason, findings}`` for the ask of ``sizing_rel`` over ``run_ids``.

    ``used`` is the rounds recorded by the runs not bound to another sizing, 0 when the sizing's plan
    file is absent (``plan`` is then None). ``replan_reason`` is pivot, abort, premise_failure,
    unplanned_rows or None. ``findings`` lists the last round's repo-relative pointer paths. Never
    raises on a missing or malformed record.
    """
    root = Path(repo_root)
    out: dict = {"used": 0, "plan": None, "replan_reason": None, "findings": []}
    sizing = str(sizing_rel or "").replace("\\", "/").lstrip("./")
    if not sizing:
        return out
    try:
        plan_rel = requirements_ledger._sizing_plan(root, sizing)[0]
    except Exception:  # a malformed sizing has no plan to keep
        plan_rel = None
    if not plan_rel:
        return out
    out["plan"] = plan_rel
    rounds = _rounds(root, [r for r in run_ids if r and _same_sizing(root, r, sizing)])
    if rounds:
        last = max(rounds, key=lambda r: r.at)
        out["used"] = len(rounds)
        out["findings"] = sorted(p for paths in last.pointers.values() for p in paths)
        out["replan_reason"] = _last_reason(root, last, plan_rel)
    if out["replan_reason"] is None:
        try:
            if requirements_ledger._unclaimed_rows(root, sizing)[1]:
                out["replan_reason"] = _UNPLANNED
        except Exception:  # an unreadable register claims nothing
            pass
    return out


def baton_budgets(repo_root: Path, run_ids: Iterable[str]) -> dict:
    """``{baton_slug: {used, findings}}`` over ``run_ids``; ``findings`` are the baton's last-round
    pointer paths. A baton with no recorded round is absent."""
    out: dict = {}
    for round_ in sorted(_rounds(Path(repo_root), run_ids), key=lambda r: r.at):
        for baton in round_.reviews:
            if not baton:
                continue
            entry = out.setdefault(baton, {"used": 0, "findings": []})
            entry["used"] += 1
            entry["findings"] = sorted(round_.pointers.get(baton, []))
    return out
