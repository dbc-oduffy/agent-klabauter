"""What a landed run owes its plan: the group the run is in, the rows it finished, when the plan is landed.

Shared by both landing paths and the catch-up op, so they cannot disagree. Reads only; spawns nothing.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Optional, Sequence, Union

from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import ask_contract, closure_recovery, halted_run

_MET = "met"
_PASS = "pass"
_UNREADABLE = "unreadable"


def _marker(root: Path, run_id: str) -> Optional[dict]:
    """The halt marker, None when absent; a corrupt one reads as status ``unreadable``."""
    try:
        return halted_run.read_strict_run(ask_contract.record_dir(root, run_id))
    except halted_run.UnreadableHaltRecord:
        return {"status": _UNREADABLE}
    except ValueError:
        return None


def _verdict(outcome: dict) -> tuple:
    """``(criterion status, tests status)`` as recorded; None for whichever is absent."""
    review = outcome["inline_review"]
    criterion, tests = review.get("criterion"), review.get("tests")
    return (
        criterion.get("status") if isinstance(criterion, dict) else None,
        tests.get("status") if isinstance(tests, dict) else None,
    )


def classify_run(root: Path, run_id: str, plan: Optional[str] = None) -> dict:
    """``{group, criterion, tests, marker_status, was_halted, landed_sha, plan}`` for one run.

    ``group`` is the first that applies of ``no_outcome``, ``not_met``, ``tests_failed``, then for a met and
    passing run ``mark`` (it has a landed sha), ``halted_met`` (marker halted or resumed) or
    ``no_landed_commit``. ``criterion`` and ``tests`` are the raw recorded statuses. A *plan* the caller
    already knows is returned as given, without reading the marker or the sizing for one.
    """
    root = Path(root)
    outcome = ask_contract.read_run_outcome(root, run_id) if safe_id(run_id) else None
    marker = _marker(root, run_id) if safe_id(run_id) else None
    status = marker.get("status") if marker is not None else None
    landed_sha = closure_recovery.run_landed_sha(root, run_id)
    criterion, tests = _verdict(outcome) if outcome is not None else (None, None)

    if outcome is None:
        group = "no_outcome"
    elif criterion != _MET:
        group = "not_met"
    elif tests != _PASS:
        group = "tests_failed"
    elif landed_sha:
        group = "mark"
    elif status in (halted_run.STATUS_HALTED, halted_run.STATUS_RESUMED):
        group = "halted_met"
    else:
        group = "no_landed_commit"

    plan = plan or (marker or {}).get(ask_contract.HALT_PLAN_FIELD)
    if (not isinstance(plan, str) or not plan) and safe_id(run_id):
        from coordinator_core.ops.dispatch_emit.halted_run_landed import _sizing_plan

        plan = _sizing_plan(root, run_id, marker or {})
    return {
        "group": group,
        "criterion": criterion,
        "tests": tests,
        "marker_status": status,
        "was_halted": marker is not None,
        "landed_sha": landed_sha,
        "plan": plan or None,
    }


def _norm(path: str) -> str:
    return path.replace("\\", "/").rstrip("/").casefold()


def _paths(value: Any) -> list:
    """A row's ``writes``/``writes_under`` as forward-slash paths, case kept."""
    items = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    return [p.replace("\\", "/").rstrip("/") for p in items if isinstance(p, str) and p]


def _ids(items: Any) -> set:
    """Ids out of a list of id strings or ``{id: ...}`` objects."""
    found = set()
    for item in items if isinstance(items, list) else ():
        rid = item.get("id") if isinstance(item, dict) else item
        if isinstance(rid, str):
            found.add(rid)
    return found


def _held_paths(marker: Optional[dict], shas: Sequence[str], common_dir: Path) -> set:
    """Normalised paths the marker records withheld or released, or a landed commit's trailer withholds."""
    from coordinator_core.git.commit_walk import commit_meta
    from coordinator_core.ops.dispatch_emit.checkpoint_stamp import checkpoint_withheld
    from coordinator_core.ops.dispatch_emit.halted_hold_release import RELEASED_PATHS_FIELD
    from coordinator_core.ops.dispatch_emit.halted_run_landed import _tree_path

    marker = marker or {}
    artifacts = marker.get(halted_run.HALT_RUN_ARTIFACTS_FIELD)
    named: list = []
    for held in (artifacts.get("withheld") if isinstance(artifacts, dict) else None, marker.get(RELEASED_PATHS_FIELD)):
        named.extend(held or ())
    for sha in shas:
        named.extend(checkpoint_withheld((commit_meta(common_dir, sha) or {}).get("message") or ""))
    return {_norm(_tree_path(p)) for p in named if isinstance(p, str)}


def _existing(common_dir: Path, sha: Optional[str], paths: Sequence[str]) -> set:
    """Those of *paths* present at *sha*; one that cannot be read counts as absent."""
    from coordinator_core.git.rollback_check import ABSENT, _values_along

    if not sha or not paths:
        return set()
    values = _values_along(common_dir, [(0, sha)], list(paths))
    return {p for p in paths if values[p][0][1] not in (None, ABSENT)}


def finished_rows(
    root: Path,
    run_id: str,
    plan_text: str,
    changed_paths: Iterable[str],
    landed_sha: Union[str, Sequence[str], None],
) -> dict:
    """``{row id: "changed" | "noop"}`` for each open row of *plan_text* the run's landing finished.

    Credits nothing unless the run's outcome is met with tests passing, its marker does not still read
    halted, and its manifest names the row outside ``withheld_ids``, ``gated``, ``dropped_writes`` and the
    outcome's ``incomplete_chunks``. A row needs a changed declared write (and a changed path under each
    ``writes_under`` directory); every other declared write must exist at *landed_sha* (the last, when
    several are given) and be neither withheld nor released. *changed_paths* must already omit paths a
    commit's ``Checkpoint-Withheld:`` trailer names.
    """
    from coordinator_core.execute_plan_assemble.row_spans import _row_disposition
    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.plan_tasks_render import load_rows

    root = Path(root)
    if not safe_id(run_id):
        return {}
    outcome = ask_contract.read_run_outcome(root, run_id)
    if outcome is None or _verdict(outcome) != (_MET, _PASS):
        return {}
    marker = _marker(root, run_id)
    if marker is not None and marker.get("status") in (halted_run.STATUS_HALTED, _UNREADABLE):
        return {}
    manifest = ask_contract._read_json_object(ask_contract.record_dir(root, run_id) / "manifest.json") or {}
    ran = _ids(manifest.get("rows")) - _ids(manifest.get("withheld_ids")) - _ids(manifest.get("gated"))
    ran -= _ids(manifest.get("dropped_writes")) | _ids(outcome.get("incomplete_chunks"))
    if not ran:
        return {}
    loaded = load_rows(plan_text.replace("\r\n", "\n"))
    if loaded.status is not LocateStatus.LOCATED:
        return {}

    shas = [landed_sha] if isinstance(landed_sha, str) else [s for s in landed_sha or () if s]
    changed = {_norm(p) for p in changed_paths}
    dropped = {
        _norm(d["path"]) for d in manifest.get("dropped_writes") or ()
        if isinstance(d, dict) and isinstance(d.get("path"), str)
    }
    common_dir = resolve_git_common_dir(root)
    held: Optional[set] = None
    finished: dict = {}
    for row in loaded.rows:
        if not isinstance(row, dict) or str(row.get("id")) not in ran or _row_disposition(row) != "open":
            continue
        rid = str(row["id"])
        files, dirs = _paths(row.get("writes")), _paths(row.get("writes_under"))
        if not files and not dirs:
            if row.get("writes") == []:
                finished[rid] = "noop"
            continue
        if any(_norm(f) in dropped for f in files):
            continue
        if files and not any(_norm(f) in changed for f in files):
            continue
        if not all(any(c.startswith(_norm(d) + "/") for c in changed) for d in dirs):
            continue
        others = [f for f in files if _norm(f) not in changed]
        if others:
            if held is None:
                held = _held_paths(marker, shas, common_dir)
            if any(_norm(f) in held for f in others):
                continue
            if len(_existing(common_dir, shas[-1] if shas else None, others)) != len(set(others)):
                continue
        finished[rid] = "changed"
    return finished


def land_if_rows_closed(text: str, root: Optional[Path] = None) -> str:
    """``text`` with the plan's status advanced to ``landed`` when no open row is left to code (every one is
    closed, or withheld behind an uncleared gate or ``needs_slot``); else unchanged."""
    from coordinator_core.ops.dispatch_emit.spine_read import coded_or_withheld
    from coordinator_core.roadmap.blitz_land import LandingRefused, _read_field, _set_field

    if (_read_field(text, "status") or "").lower() not in ("draft", "reviewed", "approved", "executing"):
        return text
    lf = text.replace("\r\n", "\n")
    # The spine locator reads LF only: a CRLF text would read as having no rows.
    if not coded_or_withheld(lf, root):
        return text
    crlf = "\r\n" in text
    try:
        new = _set_field(lf, "status", "landed")
    except LandingRefused:
        return text
    return new.replace("\n", "\r\n") if crlf else new
