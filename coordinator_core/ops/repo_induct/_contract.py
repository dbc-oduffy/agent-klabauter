"""repo.induct contract: params schema and the step record every induction step returns."""
from __future__ import annotations

import re
from typing import Literal, TypedDict

PROJECT_TYPE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]*$"
_PROJECT_TYPE_RE = re.compile(PROJECT_TYPE_PATTERN)


def is_plain_project_type(project_type: str) -> bool:
    """True when `project_type` fully matches PROJECT_TYPE_PATTERN and contains no '..'."""
    return _PROJECT_TYPE_RE.fullmatch(project_type) is not None and ".." not in project_type


CANONICAL_PROJECT_TYPES = ("general", "game-dev", "web-dev", "data-science")


def is_canonical_project_type(project_type: str) -> bool:
    """True when `project_type` is one of DoE's declared project types."""
    return project_type in CANONICAL_PROJECT_TYPES


PARAMS_SCHEMA = {
    "type": "object",
    "properties": {
        "root": {"type": "string"},
        "repo_key": {"type": "string", "pattern": r"^repos\.[a-z0-9_]+$"},
        "project_type": {"type": "string", "pattern": PROJECT_TYPE_PATTERN},
    },
    "required": ["root", "repo_key", "project_type"],
    "additionalProperties": False,
}

StepStatus = Literal["done", "skipped", "failed"]


class StepRecord(TypedDict):
    step: str
    status: StepStatus
    detail: str
    changed: list[str]


def make_step(
    step: str,
    status: StepStatus,
    detail: str = "",
    changed: list[str] | None = None,
) -> StepRecord:
    """Build a StepRecord; `changed` lists the paths the step wrote."""
    return {"step": step, "status": status, "detail": detail, "changed": list(changed or [])}
