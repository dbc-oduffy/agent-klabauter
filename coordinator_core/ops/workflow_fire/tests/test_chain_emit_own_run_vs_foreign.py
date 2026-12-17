"""A workflow agent's chain emit of its own run is admitted with or without a named run id (and `dispatch.emit`
resolves the repository from `target_root`); an emit for another run, or from another session, stays refused."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core import session_hub_path
from coordinator_core.ops.dispatch_emit import ask_gate, minted_run, staged_stall
from coordinator_core.ops.dispatch_emit import op as emit_op
from coordinator_core.ops.workflow_fire import authority
from coordinator_core.ops.workflow_fire.receipt import FIRE_TOKEN_ENV, fire_token_digest
from coordinator_core.session.caller_env import bind_caller_env

OWN_RUN = "ask-20261216T000000-own000"
FOREIGN_RUN = "ask-20261216T000000-fore00"
OWNER = "afeafcd3-8600-4000-8000-000000000001"
FOREIGN_OWNER = "00000000-0000-4000-8000-000000000002"
TOKEN = "own-run-fire-token"
REFUSAL = "engine-fire-refused: dispatch.emit fires an engine run and is refused from a subagent or engine child"
OWN_ENV = {FIRE_TOKEN_ENV: TOKEN, "COORDINATOR_AGENT_ROLE": "workflow-agent", "COORDINATOR_PARENT_SESSION_ID": OWNER}
FOREIGN_ENV = {**OWN_ENV, "COORDINATOR_PARENT_SESSION_ID": FOREIGN_OWNER}


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    script = tmp_path / "run.workflow.mjs"
    script.write_text("export const meta={}; return {};")
    registry = tmp_path / "hub" / "workflow-fires"
    registry.mkdir(parents=True)
    monkeypatch.setattr(session_hub_path, "hub_for_common", lambda common: tmp_path / "hub")
    fire_id = "d" * 32
    script.with_name(script.name + ".emitted.json").write_text(
        json.dumps({"fire": {"fire_id": fire_id, "token_sha256": fire_token_digest(TOKEN)}}))
    record = {"caller_session_id": OWNER, "fire_id": fire_id, "state": "running", "run_id": OWN_RUN,
              "sha256": hashlib.sha256(script.read_bytes()).hexdigest(), "script_path": str(script.resolve()),
              "repo_root": str(tmp_path)}
    path = registry / (fire_id + ".json")
    path.write_text(json.dumps(record))
    monkeypatch.setattr(authority.fire, "_resolve_target_repo", lambda *a: str(tmp_path))
    monkeypatch.setattr(authority.fire, "_registry_dir", lambda *a: registry)
    monkeypatch.setattr(staged_stall, "fire_records_for_run",
                        lambda root, run_id: [(path, json.loads(path.read_text()))] if run_id == OWN_RUN else [])
    monkeypatch.setattr(minted_run, "chained_child", lambda root, run_id: None)
    monkeypatch.setattr(ask_gate, "load_sizing", lambda root, rel: {"estimate": {"tshirt": "M"}})
    monkeypatch.setattr(ask_gate, "main_worktree_root", lambda root: root)
    return tmp_path


def _chain_emit(repo: Path, env: dict, monkeypatch: pytest.MonkeyPatch, **extra) -> tuple[dict, list[dict]]:
    seen: list[dict] = []
    monkeypatch.setattr(emit_op, "_dispatch_emit_body",
                        lambda params, *a, **k: seen.append(params) or {"path": "p.mjs", "run_id": "child"})
    params = {"sizing_path": "state/sizings/x.yaml", "chain_emit": True, "target_root": str(repo), **extra}
    with bind_caller_env(env):
        out = ask_gate._close_gate_leg(params, {"arm": ask_gate.ARM_M_PLUS, "halt": None}, repo)
    return out, seen


@pytest.mark.parametrize("named", [True, False])
def test_own_run_chain_emit_is_admitted_named_or_derived(world, monkeypatch, named) -> None:
    extra = {"run_id": OWN_RUN} if named else {}
    out, seen = _chain_emit(world, OWN_ENV, monkeypatch, **extra)
    assert out["chain_emit"] == {"path": "p.mjs", "run_id": "child"}
    assert REFUSAL not in json.dumps(out)
    assert seen[0]["chain_parent"] == OWN_RUN


def test_chain_emit_naming_a_foreign_run_is_still_refused(world, monkeypatch) -> None:
    out, seen = _chain_emit(world, OWN_ENV, monkeypatch, run_id=FOREIGN_RUN)
    assert REFUSAL in out["chain_emit"]["error"]
    assert "[own-run delegation: " in out["chain_emit"]["error"]
    assert seen == []


def test_chain_emit_from_a_foreign_session_is_still_refused(world, monkeypatch) -> None:
    out, seen = _chain_emit(world, FOREIGN_ENV, monkeypatch, run_id=OWN_RUN)
    assert REFUSAL in out["chain_emit"]["error"]
    assert "[own-run delegation: " in out["chain_emit"]["error"]
    assert seen == []


def test_dispatch_emit_as_the_own_run_agent_is_admitted_and_as_a_foreign_run_is_refused(world, monkeypatch) -> None:
    seen: list[dict] = []
    monkeypatch.setattr(emit_op, "_dispatch_emit_body",
                        lambda params, *a, **k: seen.append(params) or {"path": "p.mjs", "run_id": "child"})
    params = {"ask": True, "launcher_child": True, "target_root": str(world)}
    with bind_caller_env(OWN_ENV):
        admitted = emit_op._dispatch_emit(dict(params), None)
    assert REFUSAL not in json.dumps(admitted)
    assert seen[0]["chain_parent"] == OWN_RUN
    with bind_caller_env(OWN_ENV):
        wrong_run = emit_op._dispatch_emit({**params, "chain_parent": FOREIGN_RUN}, None)
    with bind_caller_env(FOREIGN_ENV):
        wrong_session = emit_op._dispatch_emit(dict(params), None)
    for refused in (wrong_run, wrong_session):
        assert REFUSAL in refused["error"] and "[own-run delegation: " in refused["error"]
    assert len(seen) == 1


@pytest.mark.parametrize("admitted", [True, False])
def test_launcher_child_emit_naming_a_reserved_run_follows_the_launcher_verdict(world, monkeypatch, admitted) -> None:
    """An agent with no own-run fire of its own reaches the launcher-child branch: admitted without a derived
    `chain_parent` when the launcher resolver admits, refused (with both reasons) when it does not."""
    seen: list[dict] = []
    asked: list[object] = []
    monkeypatch.setattr(emit_op, "_dispatch_emit_body",
                        lambda params, *a, **k: seen.append(params) or {"path": "p.mjs", "run_id": "child"})

    def _launcher(run_id, root, env):
        asked.append(run_id)
        return admitted, "launcher verdict"

    monkeypatch.setattr(authority, "resolve_own_launcher_child_emit", _launcher)
    params = {"ask": True, "launcher_child": True, "target_root": str(world), "reserved_run_id": FOREIGN_RUN}
    with bind_caller_env(FOREIGN_ENV):
        out = emit_op._dispatch_emit(dict(params), None)
    assert asked == [FOREIGN_RUN]
    if admitted:
        assert REFUSAL not in json.dumps(out)
        assert len(seen) == 1 and "chain_parent" not in seen[0]
        assert seen[0]["session_id"] == FOREIGN_OWNER
    else:
        assert REFUSAL in out["error"] and "launcher verdict" in out["error"]
        assert seen == []
