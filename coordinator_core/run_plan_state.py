"""The plan behind a warp run: run id -> ``run.json`` -> sizing -> plan, and whether that plan is still open.

Shared by ``fleet.scratch_hygiene`` and ``dispatch.clearable_runs``, which hold different states: the caller
decides what each state means. Read-only, no spawn; imports nothing from the ops tree.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, NamedTuple, Optional

from coordinator_core.session.output_tree_layout import flat_rel, locate
from coordinator_core.session.record_homes import home_rel

OPEN = "open"
CLOSED = "closed"
#: The run itself landed (only with ``stop_at_landed``).
LANDED = "landed"
#: No ``run.json`` sizing, no sizing file, no plan line or no plan file.
UNRESOLVABLE = "unresolvable"
#: A record on the way exists and cannot be read.
UNREADABLE = "unreadable"

PLAN_TERMINAL_STATUSES = frozenset({"implemented", "landed", "complete", "completed", "superseded", "abandoned"})
PLAN_STATUS_RE = re.compile(r"^status:[ \t]*[\"']?([A-Za-z_-]+)", re.MULTILINE)
_SIZING_PLAN_RE = re.compile(r"^plan:[ \t]*[\"']?([^\"'\s#]+)", re.MULTILINE)


class PlanState(NamedTuple):
    state: str
    plan: Optional[str] = None  # repo-relative plan path, when the sizing names one


def _read_present(path: Path) -> Optional[str]:
    """The file's text, None when it does not exist. Any other failure raises."""
    try:
        return path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return None


def _read_record(path: Path) -> dict[str, Any]:
    text = _read_present(path)
    record = {} if text is None else json.loads(text)
    if not isinstance(record, dict):
        raise ValueError(f"{path.name} is not an object")
    return record


def _read_located(repo_root: Path, rel: str) -> Optional[str]:
    """The text of a cited record wherever its tree keeps it now, None when it is gone."""
    text = _read_present(repo_root / locate(str(repo_root), rel))
    return text if text is not None else _read_present(repo_root / locate(str(repo_root), flat_rel(rel)))


def run_plan_state(repo_root: Path, run_id: str, *, stop_at_landed: bool = True) -> PlanState:
    """The state of ``run_id``'s plan. With ``stop_at_landed`` a landed run answers ``LANDED`` without
    looking for a plan."""
    record = repo_root / home_rel("warp") / run_id
    plan_rel: Optional[str] = None
    try:
        if not record.is_dir():
            record = repo_root / "scratch" / "warp" / run_id
        if stop_at_landed:
            if _read_record(record / "halted.json").get("status") == "landed":
                return PlanState(LANDED)
            if _read_record(record / "run-stage.json").get("stage") == "landed":
                return PlanState(LANDED)
        sizing_rel = _read_record(record / "run.json").get("sizing_rel")
        if not isinstance(sizing_rel, str) or not sizing_rel:
            return PlanState(UNRESOLVABLE)
        found = _SIZING_PLAN_RE.search(_read_located(repo_root, sizing_rel) or "")
        if found is None or not found.group(1).endswith(".md"):
            return PlanState(UNRESOLVABLE)
        plan_rel = found.group(1)
        text = _read_located(repo_root, plan_rel)
    except (OSError, ValueError):
        return PlanState(UNREADABLE, plan_rel)
    if text is None:
        return PlanState(UNRESOLVABLE, plan_rel)
    status = PLAN_STATUS_RE.search(text[:2000])
    closed = status is not None and status.group(1).lower() in PLAN_TERMINAL_STATUSES | {"closed"}
    return PlanState(CLOSED if closed else OPEN, plan_rel)
