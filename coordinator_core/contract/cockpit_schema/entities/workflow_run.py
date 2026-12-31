"""
WorkflowRun — one dispatch-emit run's progress, projected from its
`run-stage.json` (CONTRACT_VERSION 4.18.0).

`status` is derived from `stage`: landed -> closed, halted -> halted, else live.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

from coordinator_core.contract.cockpit_schema.common import IsoDateTime

WorkflowRunStage = Literal["minted", "staged", "halted", "landed"]
WorkflowRunStatus = Literal["live", "halted", "closed"]
WorkflowRunScope = Literal["repo", "machine"]


class WorkflowRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    stage: WorkflowRunStage
    status: WorkflowRunStatus
    sizing_rel: str | None
    session_id: str | None
    fire_id: str | None = None
    """Optional; the fire that started this run. Absent on rows written before 4.17.0."""
    parent_run_id: str | None = None
    """Optional; the run that dispatched this one. Absent on rows written before 4.17.0."""
    worker_session_id: str | None = None
    """Optional; the worker session executing this run, distinct from `session_id`."""
    started_at: IsoDateTime
    last_activity_at: IsoDateTime
    steps_planned: int | None
    """StageManifest row count, set at `staged`."""
    outcome: str | None
    scope: WorkflowRunScope | None = None
    """Optional; `machine` for a ceremony run, which belongs to no repo and is listed under every one. Absent on rows written before 4.18.0."""
