"""An own-run chain emit that omits its run id derives it from the caller's own single active assigned fire."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core import session_hub_path
from coordinator_core.ops.dispatch_emit import minted_run
from coordinator_core.ops.workflow_fire import authority
from coordinator_core.ops.workflow_fire.receipt import FIRE_TOKEN_ENV, fire_token_digest

OWNER = "afeafcd3-8600-4000-8000-000000000001"
TOKEN = "derive-fire-token"
RUN_A = "ask-20261215T000000-aaaaaa"
RUN_B = "ask-20261215T000000-bbbbbb"
ENV = {FIRE_TOKEN_ENV: TOKEN, "COORDINATOR_AGENT_ROLE": "workflow-agent", "COORDINATOR_PARENT_SESSION_ID": OWNER}


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    registry = tmp_path / "hub" / "workflow-fires"
    registry.mkdir(parents=True)
    monkeypatch.setattr(session_hub_path, "hub_for_common", lambda common: tmp_path / "hub")
    monkeypatch.setattr(authority.fire, "_resolve_target_repo", lambda *a: str(tmp_path))
    monkeypatch.setattr(authority.fire, "_registry_dir", lambda *a: registry)
    monkeypatch.setattr(minted_run, "chained_child", lambda root, run_id: None)

    def add(run_id: str, *, owner: str = OWNER, state: str = "running", token: str = TOKEN, n: int = 0) -> None:
        script = tmp_path / f"{run_id}.workflow.mjs"
        script.write_text("export const meta={}; return {};")
        fire_id = f"{n:x}".rjust(32, "c")
        script.with_name(script.name + ".emitted.json").write_text(
            json.dumps({"fire": {"fire_id": fire_id, "token_sha256": fire_token_digest(token)}}))
        record = {"caller_session_id": owner, "fire_id": fire_id, "state": state, "run_id": run_id,
                  "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
                  "script_path": str(script.resolve()), "repo_root": str(tmp_path)}
        (registry / (fire_id + ".json")).write_text(json.dumps(record))

    return {"repo": tmp_path, "add": add}


def test_omitted_run_id_is_derived_from_the_callers_single_active_fire(world) -> None:
    world["add"](RUN_A)
    ok, reason, run_id, root = authority.resolve_own_run_chain_emit(None, world["repo"], ENV)
    assert ok, reason
    assert run_id == RUN_A and root == world["repo"]
    assert authority.own_run_chain_emit_delegation("", world["repo"], ENV)[0] is True


def test_a_named_run_that_is_not_the_callers_is_still_refused(world) -> None:
    world["add"](RUN_A)
    ok, _, _, _ = authority.resolve_own_run_chain_emit(RUN_B, world["repo"], ENV)
    assert ok is False


def test_omitted_run_id_with_the_token_stripped_is_refused(world) -> None:
    world["add"](RUN_A)
    stripped = {k: v for k, v in ENV.items() if k != FIRE_TOKEN_ENV}
    ok, reason, run_id, _ = authority.resolve_own_run_chain_emit(None, world["repo"], stripped)
    assert ok is False and run_id is None
    assert "no active assigned fire" in reason


def test_omitted_run_id_from_a_foreign_parent_session_or_role_is_refused(world) -> None:
    world["add"](RUN_A)
    foreign = {**ENV, "COORDINATOR_PARENT_SESSION_ID": "00000000-0000-4000-8000-000000000002"}
    assert authority.resolve_own_run_chain_emit(None, world["repo"], foreign)[0] is False
    wrong_role = {**ENV, "COORDINATOR_AGENT_ROLE": "executor"}
    assert authority.resolve_own_run_chain_emit(None, world["repo"], wrong_role)[0] is False


def test_an_inactive_fire_is_not_derived(world) -> None:
    world["add"](RUN_A, state="completed")
    assert authority.resolve_own_run_chain_emit(None, world["repo"], ENV)[0] is False


def test_two_owned_runs_without_a_run_id_are_refused_as_ambiguous(world) -> None:
    world["add"](RUN_A, n=1)
    world["add"](RUN_B, n=2)
    ok, reason, run_id, _ = authority.resolve_own_run_chain_emit(None, world["repo"], ENV)
    assert ok is False and run_id is None
    assert "name run_id" in reason
    assert authority.resolve_own_run_chain_emit(RUN_B, world["repo"], ENV)[0] is True


def test_a_derived_run_with_an_existing_chained_child_is_refused(world, monkeypatch) -> None:
    world["add"](RUN_A)
    monkeypatch.setattr(minted_run, "chained_child", lambda root, run_id: "child")
    ok, reason, run_id, _ = authority.resolve_own_run_chain_emit(None, world["repo"], ENV)
    assert ok is False and run_id == RUN_A
    assert "chained child" in reason


def test_a_missing_repository_is_refused_with_one_reason(world) -> None:
    ok, reason, _, _ = authority.resolve_own_run_chain_emit(RUN_A, None, ENV)
    assert ok is False and reason == "chain emit has no repository"


def test_a_no_match_refusal_still_returns_the_root(world) -> None:
    ok, reason, run_id, root = authority.resolve_own_run_chain_emit(RUN_A, world["repo"], ENV)
    assert ok is False and run_id == RUN_A and root == world["repo"]
    ok, reason, run_id, root = authority.resolve_own_run_chain_emit(None, world["repo"], ENV)
    assert ok is False and root == world["repo"] and "fire records checked" in reason
