"""requirements_ledger.halt_unstarted_rows: a run ending with ledger rows never dispatched halts as a listed pause."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import halt_pauses, halted_run, run_token
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "ask-20261015T000000-abc123"
REL = "state/sizings/2026-10-15-late.yaml"

REFIRE = f'Workflow({{name: "coordinator:engine-ask", args: {{"sizing": "{REL}", "resume_run_id": "{RUN}"}}}})'


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    sizing = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "M", "provisional": True},
        "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
    }
    (tmp_path / REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda r, run_id: None)
    monkeypatch.setattr(run_token, "is_live", lambda *_a, **_k: True)
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda *_a, **_k: True)
    rl.start(tmp_path, RUN)
    rl.bind(tmp_path, RUN, REL, ask_text="a raw ask")
    return tmp_path


def _stage(root: Path, ids) -> None:
    (record_dir(root, RUN) / "manifest.json").write_text(json.dumps({"ledger_item_ids": list(ids)}), encoding="utf-8")


def test_undispatched_rows_halt_the_run_as_a_pause_naming_them(root: Path) -> None:
    first = rl._handler({"run_id": RUN, "verbatim": "first"}, repo_root=root)["item"]
    _stage(root, [])
    ids = rl.halt_unstarted_rows(root, RUN)
    assert first in ids
    marker = halted_run.read_strict(record_dir(root, RUN))
    assert marker["halted"] == rl.HALT_LEDGER_ROWS_UNSTARTED == "ledger_rows_unstarted"
    assert all(i in marker["reason"] for i in ids)
    assert marker["resume_command"] == REFIRE
    pauses = {p.run_id: p for p in halt_pauses.open_pauses(root)}
    assert pauses[RUN].halt_kind == "ledger_rows_unstarted"
    assert pauses[RUN].resume_command == marker["resume_command"]


def test_every_row_dispatched_writes_no_halt(root: Path) -> None:
    rl._handler({"run_id": RUN, "verbatim": "first"}, repo_root=root)
    ids = [i.id for i in rl.read_ledger(root, record_dir(root, RUN)).items]
    _stage(root, ids)
    assert rl.halt_unstarted_rows(root, RUN) == []
    assert halted_run.read_strict(record_dir(root, RUN)) is None


def _late_op(root: Path, **extra) -> dict:
    return rl._late_rows_handler({"run_id": RUN, **extra}, repo_root=root)


def test_verify_read_with_an_unserved_row_writes_the_pause(root: Path) -> None:
    first = rl._handler({"run_id": RUN, "verbatim": "first"}, repo_root=root)["item"]
    _stage(root, [])
    reply = _late_op(root, verify_read=True)
    assert first in reply[rl.LATE_ROWS_FIELD]
    marker = halted_run.read_strict(record_dir(root, RUN))
    assert marker["halted"] == rl.HALT_LEDGER_ROWS_UNSTARTED
    assert marker["resume_command"] == REFIRE
    assert RUN in {p.run_id for p in halt_pauses.open_pauses(root)}


def test_read_without_verify_read_writes_no_pause(root: Path) -> None:
    first = rl._handler({"run_id": RUN, "verbatim": "first"}, repo_root=root)["item"]
    _stage(root, [])
    reply = _late_op(root)
    assert first in reply[rl.LATE_ROWS_FIELD]
    assert halted_run.read_strict(record_dir(root, RUN)) is None


def test_verify_read_with_a_late_leg_in_the_script_writes_no_pause(root: Path) -> None:
    rl._handler({"run_id": RUN, "verbatim": "first"}, repo_root=root)
    _stage(root, [])
    rl.write_late_leg_witness(record_dir(root, RUN), True)
    assert _late_op(root, verify_read=True)[rl.LATE_ROWS_FIELD]
    assert halted_run.read_strict(record_dir(root, RUN)) is None


def test_verify_read_with_a_false_witness_writes_the_pause(root: Path) -> None:
    first = rl._handler({"run_id": RUN, "verbatim": "first"}, repo_root=root)["item"]
    _stage(root, [])
    rl.write_late_leg_witness(record_dir(root, RUN), False)
    assert first in _late_op(root, verify_read=True)[rl.LATE_ROWS_FIELD]
    assert halted_run.read_strict(record_dir(root, RUN))["halted"] == rl.HALT_LEDGER_ROWS_UNSTARTED


def test_the_witness_outranks_a_script_that_carries_the_late_leg_text(root: Path) -> None:
    from coordinator_core.ops.dispatch_emit.halt_resume_build import COMPOSED_SCRIPT_FILE

    rd = record_dir(root, RUN)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / COMPOSED_SCRIPT_FILE).write_text(rl._LATE_LEG_MARKER, encoding="utf-8")
    assert rl._script_has_late_leg(rd) is True
    rl.write_late_leg_witness(rd, False)
    assert rl._script_has_late_leg(rd) is False


def test_verify_read_with_every_row_served_writes_no_pause(root: Path) -> None:
    rl._handler({"run_id": RUN, "verbatim": "first"}, repo_root=root)
    ids = [i.id for i in rl.read_ledger(root, record_dir(root, RUN)).items]
    assert _late_op(root, verify_read=True, served=ids)[rl.LATE_ROWS_FIELD] == []
    assert halted_run.read_strict(record_dir(root, RUN)) is None


def test_an_already_halted_run_keeps_its_marker(root: Path) -> None:
    rl._handler({"run_id": RUN, "verbatim": "first"}, repo_root=root)
    _stage(root, [])
    rd = record_dir(root, RUN)
    halted_run.write_halt_marker(rd, halted="review_blocked", sizing_rel=REL)
    assert rl.halt_unstarted_rows(root, RUN)
    assert halted_run.read_strict(rd)["halted"] == "review_blocked"
