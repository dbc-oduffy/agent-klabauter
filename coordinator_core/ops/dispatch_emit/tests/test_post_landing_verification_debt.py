"""A plan's em-performed check that needs the landed build is owed post-landing debt naming the landed sha and the command; it never fails the ledger gate, and a row that is not such a check owes nothing."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit import land_run, owed_leg_queue, land_run_contract

SHA = "abc1234def5678abc1234def5678abc1234def56"
COMMAND = "coordinator-invoke daemon.status '{\"expect_sha\": \"HEAD\"}'"
PLAN_REL = "docs/plans/p.md"


def _plan(rows: str) -> str:
    return f"---\ntitle: p\n---\n\n## Tasks\n\n```yaml plan-tasks\n{rows}```\n"


CODE = "- id: C1\n  title: code\n  writes: [pkg/a.py]\n  register_rows: [R1]\n  disposition: open\n  body: |\n    b\n"
SERVING = (
    "- id: C2\n  title: serving check\n  surface: bin/x.py\n  writes: []\n  em_run: true\n  register_rows: [R2]\n"
    f"  disposition: open\n  acceptance: |\n    the serving daemon reports the landed commit:\n    {COMMAND}\n  body: |\n    run it\n"
)


def test_serving_check_is_owed_with_sha_and_command() -> None:
    items = land_run.owed_post_landing(_plan(CODE + SERVING), SHA)
    assert items == [{"sha": SHA, "command": COMMAND, "row": "C2"}]


def test_receipt_items_are_recorded_in_the_owed_queue_with_the_sha(tmp_path: Path) -> None:
    items = land_run.record_owed_post_landing(tmp_path, "run-1", PLAN_REL, _plan(CODE + SERVING), SHA)
    assert items == [{"sha": SHA, "command": COMMAND, "row": "C2"}]
    (row,) = owed_leg_queue.open_owed_legs(tmp_path)
    assert row["id"] == "C2-post-land-proof"
    assert row["recheck"] == COMMAND
    assert SHA in row["detail"]


def test_serving_check_does_not_block_the_ledger_gate() -> None:
    plan = _plan(CODE + SERVING)
    result = {"pass": False, "failures": [{"id": "R2", "reason": "not met"}], "open": []}
    verdict = {"items": [{"id": "R2", "status": "not_met"}]}
    out, owed = land_run._owe_installed_build_proofs(result, verdict, plan)
    assert out["pass"] is True and not out["failures"]
    assert owed == [{"id": "C2", "recheck": COMMAND}]


def test_serving_check_served_by_a_code_row_still_blocks() -> None:
    code_also_serves_r2 = CODE.replace("[R1]", "[R2]")
    result = {"pass": False, "failures": [{"id": "R2", "reason": "not met"}], "open": []}
    out, owed = land_run._owe_installed_build_proofs(
        result, {"items": [{"id": "R2", "status": "not_met"}]}, _plan(code_also_serves_r2 + SERVING)
    )
    assert out["pass"] is False and owed == []


def test_rows_that_are_not_post_landing_checks_owe_nothing() -> None:
    plain_em = SERVING.replace("serving daemon reports the landed commit", "output matches the golden")
    not_em = SERVING.replace("em_run: true", "em_run: false")
    discharged = SERVING.replace("disposition: open", "disposition: done")
    for rows in (plain_em, not_em, discharged):
        assert land_run.owed_post_landing(_plan(CODE + rows), SHA) == []
    assert land_run.owed_post_landing(None, SHA) == []


def test_reply_contract_lists_the_owed_key() -> None:
    assert "owed_post_landing" in land_run_contract.REPLY_KEYS
