"""A halted run's refusal and route suffix name dispatch.land_halted_run; a run that is not halted names nothing."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import halted_run_route as route

RUN = "r-halted"


def _marker(root: Path, run_id: str, status: str) -> None:
    d = root / "state" / "warp" / run_id
    d.mkdir(parents=True)
    (d / "halted.json").write_text(
        json.dumps({"status": status, "sizing_rel": "state/sizings/2026-10-23-x.yaml", "halted": "test_infra_failure"}),
        encoding="utf-8",
    )


def test_halted_refusal_and_suffix_name_the_land_op(tmp_path):
    _marker(tmp_path, RUN, "halted")
    refusal = route.halted_refusal(tmp_path, RUN, "terminal commit")
    assert refusal is not None
    assert "coordinator-invoke dispatch.land_halted_run {run_id: r-halted}" in refusal
    assert route.ROUTE_OP in refusal
    suffix = route.route_suffix(tmp_path, RUN)
    assert "coordinator-invoke dispatch.land_halted_run {run_id: r-halted}" in suffix
    assert route.ROUTE_OP in suffix


def test_a_run_that_is_not_halted_names_no_land_op(tmp_path):
    _marker(tmp_path, "r-landed", "landed")
    assert route.halted_refusal(tmp_path, "r-landed", "terminal commit") is None
    assert route.route_suffix(tmp_path, "r-landed") == ""
    assert route.route_suffix(tmp_path, "r-absent") == ""
