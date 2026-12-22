"""A workflow agent's own-run sizing-gate chain emit is admitted once; direct, unrelated and duplicate emits stay refused."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate, minted_run, staged_stall
from coordinator_core.ops.dispatch_emit import op as emit_op
from coordinator_core.ops.workflow_fire import authority
from coordinator_core.ops.workflow_fire.receipt import FIRE_TOKEN_ENV, fire_token_digest
from coordinator_core.session.caller_env import bind_caller_env

RUN_ID = "ask-20261213T000000-abc123"
TOKEN = "engine-fire-refused"
ENV = {
    FIRE_TOKEN_ENV: "assigned-token",
    "COORDINATOR_AGENT_ROLE": "workflow-agent",
    "COORDINATOR_PARENT_SESSION_ID": "parent-em",
}


@pytest.fixture
def assigned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    script = tmp_path / "run.mjs"
    script.write_text("export const meta={}; return {};")
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    registry = tmp_path / "registry"
    registry.mkdir()
    fire_id = "b" * 32
    script.with_name(script.name + ".emitted.json").write_text(
        json.dumps({"fire": {"fire_id": fire_id, "token_sha256": fire_token_digest("assigned-token")}}))
    record = {"caller_session_id": "parent-em", "backend": "codex", "fire_id": fire_id, "sha256": digest,
              "script_path": str(script.resolve()), "repo_root": str(tmp_path), "state": "running", "run_id": RUN_ID}
    path = registry / (fire_id + ".json")
    path.write_text(json.dumps(record))
    monkeypatch.setattr(authority.fire, "_resolve_target_repo", lambda *a: str(tmp_path))
    monkeypatch.setattr(authority.fire, "_registry_dir", lambda *a: registry)
    monkeypatch.setattr(staged_stall, "fire_records_for_run",
                        lambda root, run_id: [(path, json.loads(path.read_text()))] if run_id == RUN_ID else [])
    monkeypatch.setattr(minted_run, "chained_child", lambda root, run_id: None)
    return {"repo": tmp_path, "path": path, "record": record, "script": script}


def _verify(repo: Path, run_id: str = RUN_ID, env: dict | None = None) -> bool:
    return authority.own_run_chain_emit_delegation(run_id, repo, ENV if env is None else env)[0]


def test_own_active_assigned_run_is_verified(assigned) -> None:
    assert _verify(assigned["repo"])


@pytest.mark.parametrize("state", ["pending", "running"])
def test_pending_and_running_fires_are_active(assigned, state) -> None:
    assigned["record"]["state"] = state
    assigned["path"].write_text(json.dumps(assigned["record"]))
    assert _verify(assigned["repo"])


def test_a_run_that_is_not_the_callers_assigned_run_is_refused(assigned) -> None:
    assert not _verify(assigned["repo"], run_id="ask-20261213T000000-other0")


def test_a_second_child_of_the_same_parent_is_refused(assigned, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(minted_run, "chained_child", lambda root, run_id: "ask-20261213T000001-child0")
    assert not _verify(assigned["repo"])


def test_a_fire_that_is_no_longer_active_is_refused(assigned) -> None:
    assigned["record"]["state"] = "exited"
    assigned["path"].write_text(json.dumps(assigned["record"]))
    assert not _verify(assigned["repo"])


def test_a_different_owner_session_is_refused(assigned) -> None:
    assert not _verify(assigned["repo"], env={**ENV, "COORDINATOR_PARENT_SESSION_ID": "someone-else"})


def test_a_wrong_receipt_token_is_refused(assigned) -> None:
    assert not _verify(assigned["repo"], env={**ENV, FIRE_TOKEN_ENV: "guess"})


@pytest.mark.parametrize("role", ["worker", "reviewer", "em"])
def test_only_the_workflow_agent_role_is_verified(assigned, role) -> None:
    assert not _verify(assigned["repo"], env={**ENV, "COORDINATOR_AGENT_ROLE": role})


def _end_fire(assigned: dict) -> None:
    assigned["record"]["state"] = "exited"
    assigned["path"].write_text(json.dumps(assigned["record"]))


def _add_second_active_fire(assigned: dict) -> None:
    script = assigned["repo"] / "second.mjs"
    script.write_text("export const meta={}; return {};")
    fire_id = "c" * 32
    script.with_name(script.name + ".emitted.json").write_text(
        json.dumps({"fire": {"fire_id": fire_id, "token_sha256": fire_token_digest("assigned-token")}}))
    record = {**assigned["record"], "fire_id": fire_id, "script_path": str(script.resolve()),
              "sha256": hashlib.sha256(script.read_bytes()).hexdigest(), "run_id": "ask-20261213T000000-second"}
    (assigned["path"].parent / (fire_id + ".json")).write_text(json.dumps(record))


def test_a_missing_run_id_derives_the_callers_single_active_run(assigned) -> None:
    assert _verify(assigned["repo"], run_id=None)


def test_a_missing_run_id_is_refused_when_the_caller_holds_no_active_run(assigned) -> None:
    _end_fire(assigned)
    assert not _verify(assigned["repo"], run_id=None)


def test_a_missing_run_id_is_refused_when_the_caller_holds_several_active_runs(assigned) -> None:
    _add_second_active_fire(assigned)
    assert _verify(assigned["repo"])
    assert not _verify(assigned["repo"], run_id=None)


def _gate_params() -> dict:
    return {"sizing_path": "state/sizings/x.yaml", "run_id": RUN_ID, "chain_emit": True,
            "target_root": "REPO", "stop_after": None}


def _chain_emit(repo: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setattr(ask_gate, "load_sizing", lambda root, rel: {"estimate": {"tshirt": "M"}})
    monkeypatch.setattr(ask_gate, "main_worktree_root", lambda root: root)
    monkeypatch.setattr(emit_op, "_dispatch_emit_body", lambda params, *a, **k: {"path": "p.mjs", "run_id": "child"})
    with bind_caller_env(ENV):
        return ask_gate._close_gate_leg(_gate_params(), {"arm": ask_gate.ARM_M_PLUS, "halt": None}, repo)


def test_own_lineage_chain_emit_mints_the_child(assigned, monkeypatch: pytest.MonkeyPatch) -> None:
    out = _chain_emit(assigned["repo"], monkeypatch)
    assert out["chain_emit"] == {"path": "p.mjs", "run_id": "child"}


def test_chain_emit_without_own_assigned_fire_is_refused(assigned, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(minted_run, "chained_child", lambda root, run_id: "ask-20261213T000001-child0")
    out = _chain_emit(assigned["repo"], monkeypatch)
    assert TOKEN in out["chain_emit"]["error"]


def test_direct_dispatch_emit_for_the_workflow_agents_own_run_is_not_refused(assigned, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(emit_op, "_dispatch_emit_body", lambda params, *a, **k: {"path": "p.mjs", "run_id": "child"})
    params = {"ask": True, "chain_parent": RUN_ID, "launcher_child": True}
    with bind_caller_env(ENV):
        assert TOKEN not in json.dumps(emit_op._dispatch_emit(params, assigned["repo"]))


def test_direct_dispatch_emit_naming_no_run_is_chained_to_the_callers_own(assigned, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict] = []
    monkeypatch.setattr(emit_op, "_dispatch_emit_body",
                        lambda params, *a, **k: seen.append(params) or {"path": "p.mjs", "run_id": "child"})
    with bind_caller_env(ENV):
        emit_op._dispatch_emit({"ask": True, "launcher_child": True}, assigned["repo"])
    assert [p["chain_parent"] for p in seen] == [RUN_ID]


@pytest.mark.parametrize("chain_parent", ["ask-20261213T000000-other0", None])
def test_direct_dispatch_emit_outside_the_workflow_agents_own_run_stays_refused(assigned, chain_parent) -> None:
    params = {"ask": True, "launcher_child": True}
    if chain_parent:
        params["chain_parent"] = chain_parent
    else:
        _end_fire(assigned)
    with bind_caller_env(ENV):
        error = emit_op._dispatch_emit(params, assigned["repo"])["error"]
    assert TOKEN in error and "[own-run delegation:" in error
