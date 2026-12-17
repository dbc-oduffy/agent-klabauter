"""workflow.revise park_rows: recorded to the run's parked_rows.jsonl, then held out of every later emit of the run chain."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_park_rows
from coordinator_core.ops.dispatch_emit.emit import emit_script
from coordinator_core.ops.dispatch_emit.op import _dispatch_emit
from coordinator_core.ops.dispatch_emit.tests.test_hold_rows import _plan, _registered
from coordinator_core.ops.dispatch_emit.tests.test_revise_reused_sizing import _bound, _rows, repo  # noqa: F401

from .conftest import REVIEW_KW

ENTRY = {"row": "C9", "reason": "provider refusal: PM review"}
RUN_A = "run-a"
RUN_B = "run-b"


@pytest.fixture
def plan(tmp_path: Path) -> Path:
    path = tmp_path / "p.md"
    path.write_text(
        _plan([("C1", None), ("C8", None), ("C9", "C8"), ("C10", "C9"), ("C11", None)]),
        encoding="utf-8",
    )
    return path


def _lines(dir_):
    return [json.loads(x) for x in (dir_ / run_park_rows.PARKED_ROWS_FILE).read_text(encoding="utf-8").splitlines()]


def test_park_rows_alone_succeeds_and_writes_the_file(repo):
    _bound(repo, RUN_A, ask="first ask")
    reply = rl._handler({"run_id": RUN_A, "park_rows": [ENTRY]}, repo_root=repo)
    assert reply["ok"] is True and reply["item"] is None
    assert reply["park_rows"] == [ENTRY]
    assert [(x["row"], x["reason"]) for x in _lines(rl.run_dir(repo, RUN_A))] == [("C9", ENTRY["reason"])]


def test_park_rows_adds_no_register_row(repo):
    _bound(repo, RUN_A, ask="first ask")
    before = _rows(repo)
    rl.revise(repo, RUN_A, park_rows=[ENTRY])
    assert _rows(repo) == before


@pytest.mark.parametrize("bad", [
    [{"row": "C9", "reason": "  "}],
    [{"row": "C9"}],
    [{"row": "", "reason": "r"}],
    [{"row": "../x", "reason": "r"}],
    ["C9"],
])
def test_a_bad_entry_is_refused_and_writes_nothing(repo, bad):
    _bound(repo, RUN_A, ask="first ask")
    reply = rl._handler({"run_id": RUN_A, "park_rows": bad}, repo_root=repo)
    assert "error" in reply
    assert not (rl.run_dir(repo, RUN_A) / run_park_rows.PARKED_ROWS_FILE).exists()


def test_park_rows_needs_an_emitted_run(repo):
    with pytest.raises(rl.LedgerRefused):
        rl.revise(repo, "run-never-emitted", park_rows=[ENTRY])
    assert not (rl.run_dir(repo, "run-never-emitted") / run_park_rows.PARKED_ROWS_FILE).exists()


def test_emit_holds_the_parked_row_and_its_dependents(repo, plan):
    _bound(repo, RUN_A, ask="first ask")
    rl.revise(repo, RUN_A, park_rows=[ENTRY])
    out: dict = {}

    script = emit_script(plan, repo_root=repo, absorb_run_id=RUN_A, prelaunch_out=out, **REVIEW_KW)

    assert _registered(script) == {"C1", "C8", "C11"}
    assert sorted(out["run"]) == ["C1", "C11", "C8"]
    assert out["parked"][0] == {"row": "C9", "reason": ENTRY["reason"]}
    assert {p["row"] for p in out["parked"]} == {"C9", "C10"}


def test_refire_as_run_b_still_holds_the_row_parked_on_run_a(repo, plan):
    _bound(repo, RUN_A, ask="first ask")
    rl.revise(repo, RUN_A, park_rows=[ENTRY])
    rl.start(repo, RUN_B, resumed_from=RUN_A)
    out: dict = {}

    script = emit_script(plan, repo_root=repo, absorb_run_id=RUN_B, prelaunch_out=out, **REVIEW_KW)

    assert "C9" not in _registered(script) and "C10" not in _registered(script)
    assert out["parked"][0]["row"] == "C9"


def test_an_unparked_run_holds_nothing(repo, plan):
    _bound(repo, RUN_A, ask="first ask")
    out: dict = {}

    emit_script(plan, repo_root=repo, absorb_run_id=RUN_A, prelaunch_out=out, **REVIEW_KW)

    assert out["parked"] == [] and sorted(out["run"]) == ["C1", "C10", "C11", "C8", "C9"]


def test_a_parked_id_off_the_spine_is_ignored(repo, plan):
    _bound(repo, RUN_A, ask="first ask")
    rl.revise(repo, RUN_A, park_rows=[{"row": "C99", "reason": "gone"}])

    out: dict = {}

    emit_script(plan, repo_root=repo, absorb_run_id=RUN_A, prelaunch_out=out, **REVIEW_KW)

    assert out["parked"] == [] and len(out["run"]) == 5


def test_parking_every_row_is_refused(repo, tmp_path):
    path = tmp_path / "one.md"
    path.write_text(_plan([("C1", None)]), encoding="utf-8")
    _bound(repo, RUN_A, ask="first ask")
    rl.revise(repo, RUN_A, park_rows=[{"row": "C1", "reason": "r"}])
    with pytest.raises(ValueError, match="held or parked"):
        emit_script(path, repo_root=repo, absorb_run_id=RUN_A, **REVIEW_KW)


def test_dispatch_emit_reply_carries_the_prelaunch_receipt(repo, plan, monkeypatch):
    _bound(repo, RUN_A, ask="first ask")
    rl.revise(repo, RUN_A, park_rows=[ENTRY])
    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.emit._halted_run_of_plan", lambda *_a, **_k: RUN_A)
    out = repo / "parked.mjs"

    reply = _dispatch_emit({"plan_path": str(plan), "output_path": str(out), "repo_root": str(repo)})

    assert reply["prelaunch"]["parked"][0] == {"row": "C9", "reason": ENTRY["reason"]}
    assert "C9" not in reply["prelaunch"]["run"]
    receipt = json.loads((repo / "parked.mjs.emitted.json").read_text(encoding="utf-8"))
    assert receipt["prelaunch"] == reply["prelaunch"]
    assert not re.search(r"_rows\['C9'\] = _runRow\(", out.read_text(encoding="utf-8"))
