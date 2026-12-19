"""A criterion_not_met halt whose every open row is em_run records a terminal hand-off, not a refire."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import em_owed_halt, halt_refire, halted_run

RUN = "warp-2026-12-17-x-aaaaaa-20261217T160504-2c73bf"
SIZING = "state/sizings/x.yaml"


def _plan(c1_disposition: str) -> str:
    return (
        "---\ntitle: p\n---\n\n## Tasks\n\n```yaml plan-tasks\n"
        f"- id: C1\n  title: code\n  writes: [a.py]\n  disposition: {c1_disposition}\n  body: |\n    b\n"
        "- id: C2\n  title: structural\n  writes: []\n  em_run: true\n  disposition: open\n"
        "  acceptance: |\n    preserving integration verified in the original checkout\n  body: |\n    do it\n```\n"
    )


def _halt(tmp_path: Path, c1_disposition: str) -> dict:
    (tmp_path / "p.md").write_text(_plan(c1_disposition), encoding="utf-8")
    run_dir = tmp_path / "state" / "warp" / RUN
    run_dir.mkdir(parents=True)
    refire = halt_refire.refire_next_action(
        call=f"coordinator-invoke engine_ask.submit '{{\"sizing\":\"{SIZING}\"}}'", run_id=RUN, sizing=SIZING,
        halted="criterion_not_met", host=None,
    )
    target = halted_run.write_halt_marker(
        run_dir, halted="criterion_not_met", sizing_rel=SIZING, plan_rel="p.md", next_action=refire, marker_only=True,
    )
    return json.loads(target.read_text(encoding="utf-8"))


def test_all_open_rows_em_run_ends_in_a_landed_exit_naming_the_rows(tmp_path) -> None:
    action = _halt(tmp_path, "done")["next_action"]
    assert halt_refire.is_exit_next_action(action) and action["route"] == halt_refire.ROUTE_LANDED
    assert "C2: preserving integration" in action["reason"]
    assert action["call"].startswith("dispatch.record_halted_run_landed") and RUN in action["call"]


def test_merge_em_row_hand_off_renders_the_exact_call_with_the_run_id(tmp_path) -> None:
    plan = _plan("done").replace("title: structural", "title: EM starts the merge")
    (tmp_path / "p.md").write_text(plan, encoding="utf-8")
    run_dir = tmp_path / "state" / "warp" / RUN
    run_dir.mkdir(parents=True)
    action = em_owed_halt.hand_off(tmp_path, run_dir, "criterion_not_met", "p.md", SIZING)
    assert action is not None
    assert f'branch.merge_into_workstream {{"stage":true,"run_id":"{RUN}"}}' in action["reason"]
    assert "<" not in action["reason"].split("branch.merge_into_workstream", 1)[1].split("`")[0]


def test_non_merge_em_row_hand_off_has_no_merge_call(tmp_path) -> None:
    (tmp_path / "p.md").write_text(_plan("done"), encoding="utf-8")
    run_dir = tmp_path / "state" / "warp" / RUN
    run_dir.mkdir(parents=True)
    action = em_owed_halt.hand_off(tmp_path, run_dir, "criterion_not_met", "p.md", SIZING)
    assert action is not None and "merge_into_workstream" not in action["reason"]


def test_an_open_code_row_keeps_the_refire(tmp_path) -> None:
    action = _halt(tmp_path, "open")["next_action"]
    assert halt_refire.is_refire_next_action(action)
