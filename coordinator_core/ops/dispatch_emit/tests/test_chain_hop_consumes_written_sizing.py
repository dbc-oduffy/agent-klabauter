"""A chain hop handed the launcher-written settled sizing consumes it and emits no size phase."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops import sizing_intake_contract as contract
from coordinator_core.ops.dispatch_emit import ask_compose, op
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.ask_plan_blitz import STAGE_FN
from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_engine_assemble import _drive as _drive_scout
from coordinator_core.ops.dispatch_emit.tests.test_launcher_child_m_plus_chains_incident import _drive, _good_chain, _script

AFRESH = "Size this ask afresh"
WRITTEN_REL = "state/sizings/2026-12-03-written-by-launcher.yaml"
PARENT = "ask-20261203T215948-4099a8"
_BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
_RB_TEXT = "export const meta = { name: 'rb', description: 'd', phases: [{ title: 'RB' }] };\nreturn {};\n"


def _write_settled(repo: Path, rel: str) -> None:
    doc = contract.intake_record(name="slice", turn={"text": "ship it", "turn": 4}, today="2026-12-03")
    doc["status"] = "routed"
    doc["estimate"]["tshirt"] = "M"
    doc["estimate"]["provisional"] = True
    doc["route"] = "plan"
    doc["em_analysis"].pop(contract.INTAKE_MARK_KEY, None)
    (repo / rel).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    return tmp_path


def test_a_chain_hop_compose_over_a_routed_sizing_emits_no_size_phase(repo: Path) -> None:
    _write_settled(repo, WRITTEN_REL)
    script = compose_ask_script(
        repo_root=str(repo), prompt=None, sizing_rel=WRITTEN_REL, run_id="run-1", session_id=None,
        wrap_stage=lambda text: (f"async function {STAGE_FN}() {{ return null; }}", []),
        plan_blitz_text="stub", roadmap_blitz_text=_RB_TEXT, launcher_child=True, chain_hop=True, **REVIEW_KW,
    )
    assert AFRESH not in script


def test_dispatch_emit_of_a_chain_hop_on_the_launcher_written_sizing_emits_no_size_phase(repo: Path) -> None:
    _write_settled(repo, WRITTEN_REL)
    record_dir(repo, PARENT).mkdir(parents=True, exist_ok=True)
    out = op._dispatch_emit(
        {"ask": True, "sizing_path": WRITTEN_REL, "chain_parent": PARENT, "launcher_child": True}, repo_root=repo,
    )
    assert AFRESH not in Path(out["path"]).read_text(encoding="utf-8")


@pytest.mark.spawns_process
def test_a_first_scout_naming_its_written_sizing_never_gets_a_size_retry_leg(tmp_path: Path) -> None:
    named = {"sizing_path": WRITTEN_REL, "sizing_present": True, "tshirt": "M", "route": "plan"}
    out = _drive_scout(named, None, [{"exec_status": "not_run"}], tmp_path)
    assert [c["label"] for c in out["calls"]] == ["size"]
    assert out["halted"] is None


@pytest.mark.spawns_process
def test_the_hop_emits_over_the_handoffs_written_sizing_never_the_childs_intake_slice(tmp_path: Path) -> None:
    handoff = {"ask": True, "sizing_path": WRITTEN_REL, "session_id": "sess-1", "target_root": "/r"}
    child_result = {CHAIN_HANDOFF_KEY: handoff, "sizing": WRITTEN_REL, "run_id": "ask-r1"}
    out = _drive(_script(tmp_path), [child_result, {"done": True}], _good_chain(tmp_path))
    chain_prompt = out["emits"][0]["prompt"]
    assert f'"sizing_path":"{WRITTEN_REL}"' in chain_prompt
    assert '"sizing_path":"state/sizings/s.yaml"' not in chain_prompt


@pytest.mark.spawns_process
def test_a_first_scout_reply_naming_no_written_sizing_still_gets_its_size_retry_leg(tmp_path: Path) -> None:
    unnamed = {"sizing_path": WRITTEN_REL, "sizing_present": False, "tshirt": "M", "route": "plan"}
    out = _drive_scout(unnamed, None, [{"exec_status": "not_run"}], tmp_path)
    assert [c["label"] for c in out["calls"]] == ["size", "size-retry"]
