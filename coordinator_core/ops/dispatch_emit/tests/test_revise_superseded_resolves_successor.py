"""workflow.revise on a superseded run id resolves to its single active successor, or refuses naming candidates."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core import warp_live
from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

OLD = "ask-20261208T224944-c83046"
NEW = "warp-2026-12-08-census-c83046-20261208T225224-9d1caa"
NEW2 = "warp-2026-12-08-census-c83046-20261208T225300-aaaaaa"
REL = "state/sizings/2026-12-08-census-c83046.yaml"
VERBATIM = "also cover R2 \\r\\n with  two  spaces\tand a tab"


def _repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    sizing = {
        "schema": "sizing-object", "intent": "census", "estimate": {"tshirt": "M", "provisional": True},
        "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "census"}],
    }
    (tmp_path / REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    for run in (OLD, NEW, NEW2):
        rl.start(tmp_path, run)
        rl.bind(tmp_path, run, REL, ask_text="a raw ask")
    return tmp_path


def _halt(root: Path, run: str) -> None:
    halted_run.write_halt_marker(record_dir(root, run), halted="ledger_rows_unstarted", sizing_rel=REL)


def _supersede(root: Path, successors: tuple[str, ...]) -> None:
    rd = record_dir(root, OLD)
    _halt(root, OLD)
    assert halted_run.mark_superseded_by_refire(rd, prior_engine=None, engine=None, at="2026-12-08T22:52:24+00:00")
    if successors:
        assert halted_run.stamp_refire_successor(rd, successors[0])
    for run in successors:
        run_json = rl.read_run(record_dir(root, run)) or {}
        rl._write_run(record_dir(root, run), {**run_json, rl.RESUMED_FROM_FIELD: OLD})


def _rows(root: Path, run: str) -> list[dict]:
    path = record_dir(root, run) / "run.json"
    return [json.loads(path.read_text(encoding="utf-8"))]


def _revise(root: Path, **extra: object) -> dict:
    return rl._handler({"run_id": OLD, "verbatim": VERBATIM, **extra}, repo_root=root)


@pytest.fixture(autouse=True)
def _runner_not_disproven(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(warp_live, "runner_unproven", lambda _r, _id: False)
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda _r, _id: True)


def test_revise_on_superseded_id_lands_on_successor_ledger_and_names_it(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _halt(root, NEW)
    _supersede(root, (NEW,))
    reply = _revise(root)
    assert "error" not in reply, reply
    assert reply["successor"] == NEW and reply["run_id"] == NEW
    assert reply["requested_run_id"] == OLD
    on_successor = rl.read_ledger(root, record_dir(root, NEW))
    assert any(VERBATIM in (i.text or "") for i in on_successor.items)
    assert reply["item"] in {i.id for i in on_successor.items}
    assert halted_run.revised_halt(record_dir(root, NEW))
    assert not halted_run.revised_halt(record_dir(root, OLD))


def test_two_active_successors_refuse_naming_both(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _halt(root, NEW)
    _halt(root, NEW2)
    _supersede(root, (NEW, NEW2))
    reply = _revise(root)
    assert "error" in reply and "applied" not in json.dumps(reply)
    assert NEW in reply["error"] and NEW2 in reply["error"]


def test_successorless_superseded_run_never_applies(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _supersede(root, ())
    reply = _revise(root)
    assert "error" in reply
    assert reply.get("delivered") is not True and "item" not in reply


def test_non_superseded_run_is_revised_in_place(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _halt(root, OLD)
    reply = _revise(root)
    assert "error" not in reply, reply
    assert reply["run_id"] == OLD and "successor" not in reply
