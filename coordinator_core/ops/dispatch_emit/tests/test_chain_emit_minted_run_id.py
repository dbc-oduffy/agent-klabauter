"""A chain emit never rebinds onto its halted chain parent; a plain emit still resumes the halted run for its sizing.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_chain_emit_minted_run_id.py -q
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

_SIZING = "state/sizings/2026-11-14-slice.yaml"
_PARENT = "ask-20261114T211100-aaaaaa"


@pytest.fixture
def _halted_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repo whose sizing already has a halted ask run: the launcher-minted entry run the chain hop emits from."""
    import yaml

    from coordinator_core.ops import sizing_intake_contract as contract
    from coordinator_core.ops.dispatch_emit import ask_compose, halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n")
    doc = contract.intake_record(name="slice", turn={"text": "plan it", "turn": 4}, today="2026-11-14")
    (tmp_path / _SIZING).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    halted_run.write_halt_marker(record_dir(tmp_path, _PARENT), halted="x", sizing_rel=_SIZING)
    return tmp_path


def _emit(repo, **extra) -> dict:
    from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

    return _dispatch_emit({"ask": True, "sizing_path": _SIZING, "target_root": str(repo), **extra})


def _run_json(repo, run_id: str) -> dict:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    return json.loads((record_dir(repo, run_id) / "run.json").read_text(encoding="utf-8"))


def test_a_chain_emit_never_rebinds_onto_its_halted_chain_parent(_halted_parent) -> None:
    reply = _emit(_halted_parent, chain_parent=_PARENT)
    assert "error" not in reply
    assert reply["run_id"] != _PARENT
    assert not reply["path"].endswith(f"{_PARENT}.workflow.mjs")
    assert _run_json(_halted_parent, reply["run_id"]).get("resumed_from") != _PARENT


def test_a_plain_emit_still_resumes_the_halted_run_for_its_sizing(_halted_parent) -> None:
    reply = _emit(_halted_parent)
    assert "error" not in reply
    assert _run_json(_halted_parent, reply["run_id"])["resumed_from"] == _PARENT
