"""workflow.revise minting a row on a run that already ended pauses the run; it never leaves an unmarked stop."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import halt_pauses, halted_run, run_token
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "ask-20261201T133215-aac651"
REL = "state/sizings/2026-12-01-revised.yaml"

REFIRE = f'Workflow({{name: "coordinator:engine-ask", args: {{"sizing": "{REL}", "resume_run_id": "{RUN}"}}}})'


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    sizing = {
        "schema": "sizing-object", "intent": "pause the run", "estimate": {"tshirt": "M", "provisional": True},
        "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "pause the run"}],
    }
    (tmp_path / REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda r, run_id: None)
    monkeypatch.setattr(run_token, "is_live", lambda *_a, **_k: False)
    rl.start(tmp_path, RUN)
    rl.bind(tmp_path, RUN, REL, ask_text="a raw ask")
    (record_dir(tmp_path, RUN) / "manifest.json").write_text(json.dumps({"ledger_item_ids": []}), encoding="utf-8")
    return tmp_path


def _revise(root: Path) -> dict:
    return rl._handler({"run_id": RUN, "verbatim": "the run itself crashed unnecessarily"}, repo_root=root)


def test_revision_minted_row_on_an_ended_run_pauses_it_with_a_resume_command(root: Path) -> None:
    reply = _revise(root)
    row = reply["item"]
    assert row and reply["run_live"] is False
    marker = halted_run.read_strict(record_dir(root, RUN))
    assert marker["status"] == halted_run.STATUS_HALTED
    assert marker["halted"] == rl.HALT_LEDGER_ROWS_UNSTARTED
    assert row in marker["reason"]
    assert marker["resume_command"] == REFIRE
    assert RUN in {p.run_id for p in halt_pauses.open_pauses(root)}
    assert "run halted" in reply["note"]


def test_a_live_run_is_not_paused_by_a_revision(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_token, "is_live", lambda *_a, **_k: True)
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda *_a, **_k: True)
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_plan_phase

    stamp_plan_phase(root, RUN)
    reply = _revise(root)
    assert reply["item"] and reply["run_live"] is True
    assert halted_run.read_strict(record_dir(root, RUN)) is None


def test_an_already_halted_run_keeps_its_marker(root: Path) -> None:
    halted_run.write_halt_marker(record_dir(root, RUN), halted="ledger-check", sizing_rel=REL, reason="row X open")
    _revise(root)
    marker = halted_run.read_strict(record_dir(root, RUN))
    assert marker["halted"] == "ledger-check"
    assert marker["resume_command"] == REFIRE


def test_a_revision_that_mints_no_row_writes_no_pause(root: Path) -> None:
    reply = rl._handler({"run_id": RUN, "note": "context only"}, repo_root=root)
    assert not reply.get("item")
    assert halted_run.read_strict(record_dir(root, RUN)) is None
