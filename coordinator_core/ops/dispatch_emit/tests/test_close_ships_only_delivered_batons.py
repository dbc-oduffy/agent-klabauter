"""A run's close ships only the claimed batons the run delivered; every other claimed baton keeps its bytes.

Drives ``dispatch.land_run`` at default arguments and then its close job in-process, with a session that
claims a baton of the run's deliverable, a baton of another deliverable and a baton naming none, plus the
shared decision's own-baton and ``.workflow`` key cases.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from coordinator_core.benchmarks import terminal_commit_full_path as driver
from coordinator_core.ops.ceremony import close_background
from coordinator_core.ops.dispatch_emit import ask_contract, land_run
from coordinator_core.ops.dispatch_emit.run_close import close_job_path
from coordinator_core.ops.dispatch_emit.run_close_baton_ship import ship_delivered, split_delivered

pytestmark = pytest.mark.complete

MINE = "state/handoffs/b.md"
FOREIGN = "state/handoffs/foreign.md"
BARE = "state/handoffs/bare.md"
FOREIGN_DLV = "dlv-somebody-elses-work-aaaaaa"
SHA = "a" * 40


def _baton_with(deliverable: str | None) -> str:
    text = driver._BATON
    return text.replace(f"deliverable_id: {driver.PLAN_DLV}\n", f"deliverable_id: {deliverable}\n" if deliverable else "")


def _land_and_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from coordinator_core.session import claims

    repo, script = driver.build_fixture(tmp_path / "work")
    (repo / FOREIGN).write_text(_baton_with(FOREIGN_DLV), encoding="utf-8")
    (repo / BARE).write_text(_baton_with(None), encoding="utf-8")
    driver._git(repo, "add", FOREIGN, BARE)
    driver._git(repo, "commit", "-q", "-m", "claimed batons")
    outbox = tmp_path / "lessons-outbox"
    outbox.mkdir()
    monkeypatch.setenv("LESSON_PROMOTE_OUTBOX_ROOT", str(outbox))
    monkeypatch.setenv("COORDINATOR_SESSION_ID", driver.SESSION_ID)
    monkeypatch.setattr(land_run, "_launch_close_job", lambda *a, **k: True)
    monkeypatch.setattr(close_background, "_launch_close_review", lambda ctx: True)
    names = [Path(rel).name for rel in (FOREIGN, MINE, BARE)]
    monkeypatch.setattr(
        claims, "list_claims_by_session_checked",
        lambda sid, cwd=None, classes=None: ([("handoff-claims", n) for n in names], []),
    )
    before = {rel: (repo / rel).read_bytes() for rel in (FOREIGN, BARE)}
    out = land_run._handler(
        {"script_path": script, "incomplete_chunks": [], "session_id": driver.SESSION_ID,
         "inline_review": copy.deepcopy(driver.INLINE_REVIEW)},
        repo_root=repo / ".git",
    )
    assert out.get("committed") is True, out
    run_id = out["close"]["run_id"]
    record = json.loads((repo / close_job_path(run_id)).read_text(encoding="utf-8"))
    close_background._handler(
        {"run_id": run_id, "claimed_batons": record["claimed_batons"], "source_memo": record.get("source_memo")},
        repo_root=repo / ".git",
    )
    settled = json.loads((repo / close_job_path(run_id)).read_text(encoding="utf-8"))
    return repo, record, settled, before


def test_the_close_ships_the_runs_deliverable_baton_and_leaves_the_others_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, record, settled, before = _land_and_close(tmp_path, monkeypatch)

    assert {FOREIGN, MINE, BARE} <= set(record["claimed_batons"])
    ship = settled["legs"]["baton-ship"]
    assert ship["status"] == "ran" and "left unshipped" in ship["detail"], ship
    shipped_copies = [p for p in repo.rglob("b.md") if ".git" not in p.parts]
    assert len(shipped_copies) == 1
    mine = shipped_copies[0].read_text(encoding="utf-8")
    assert "deployment_state: shipped" in mine and mine.count("shipped in") == 1
    assert {rel: (repo / rel).read_bytes() for rel in (FOREIGN, BARE)} == before
    assert (repo / FOREIGN).is_file() and (repo / BARE).is_file()


def test_the_same_close_with_only_foreign_claims_ships_nothing(tmp_path: Path) -> None:
    repo, _ = driver.build_fixture(tmp_path / "work")
    (repo / FOREIGN).write_text(_baton_with(FOREIGN_DLV), encoding="utf-8")
    before = (repo / FOREIGN).read_bytes()

    result, shipped = ship_delivered(repo, "run-x", [FOREIGN], SHA, driver.PLAN_REL)

    assert result.status == "not-applicable" and FOREIGN in result.detail and shipped == []
    assert (repo / FOREIGN).read_bytes() == before


def test_the_runs_own_baton_ships_under_the_bare_run_id_though_the_close_key_ends_workflow(tmp_path: Path) -> None:
    repo, _ = driver.build_fixture(tmp_path / "work")
    (repo / FOREIGN).write_text(_baton_with(FOREIGN_DLV), encoding="utf-8")
    ask_contract.write_run_baton(repo, "run-x", FOREIGN)

    assert split_delivered(repo, "run-x.workflow", None, [FOREIGN]) == ([FOREIGN], [])
    assert split_delivered(repo, "run-y.workflow", None, [FOREIGN]) == ([], [FOREIGN])


def test_a_baton_naming_the_plans_trailer_deliverable_or_the_sizings_deliverable_is_delivered(tmp_path: Path) -> None:
    repo, _ = driver.build_fixture(tmp_path / "work")
    (repo / "state" / "sizings").mkdir(parents=True)
    (repo / "state/sizings/s.yaml").write_text(f'schema: sizing-object\ndeliverable_id: "{FOREIGN_DLV}"\n', encoding="utf-8")
    plan = repo / driver.PLAN_REL
    plan.write_text(plan.read_text(encoding="utf-8").replace("---\n\n# Plan", "sizing_object: state/sizings/s.yaml\n---\n\n# Plan", 1), encoding="utf-8")
    (repo / FOREIGN).write_text(_baton_with(FOREIGN_DLV), encoding="utf-8")
    (repo / BARE).write_text(_baton_with(None), encoding="utf-8")

    delivered, left = split_delivered(repo, "run-x", driver.PLAN_REL, [FOREIGN, MINE, BARE])

    assert delivered == [FOREIGN, MINE] and left == [BARE]


def test_an_unreadable_baton_is_never_delivered_and_an_unreadable_own_baton_fails_the_leg(tmp_path: Path) -> None:
    repo, _ = driver.build_fixture(tmp_path / "work")
    gone = "state/handoffs/gone.md"

    assert split_delivered(repo, "run-x", driver.PLAN_REL, [gone]) == ([], [gone])
    ask_contract.write_run_baton(repo, "run-x", gone)
    result, shipped = ship_delivered(repo, "run-x", [gone], SHA, driver.PLAN_REL)
    assert result.status == "failed" and "not readable" in result.detail and shipped == []
