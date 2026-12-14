"""halted_owner_actor.resolve_bound_actor: one bound actor for a run whose engine identity and live sessions disagree."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import (
    ask_contract, dead_owner_rehome, halted_owner_actor, halted_owner_transfer, halted_run, release_run_token,
    run_token,
)

SIZING = "state/sizings/s.yaml"
ASK = "a" * 64
RUN = "ask-20261201T000000-aaaaaa"
SESS_A = "session-a"
SESS_B = "session-b"
SCRIPT = f"scratch/warp/{RUN}.workflow.mjs"
MANIFEST = b'{"writes": ["a.py"]}\n'


@pytest.fixture
def env(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SESS_B)
    monkeypatch.setattr(dead_owner_rehome, "death_witnessed", lambda sid: True)
    monkeypatch.setattr(halted_run, "fire_live", lambda *a, **k: False)
    monkeypatch.setattr(halted_owner_actor, "live_sessions", lambda root, related: {SESS_A, SESS_B})
    token = run_token.mint(repo, RUN, SCRIPT, session_id=SESS_A, sizing_rel=SIZING, ask_sha256=ASK)
    assert release_run_token._handler({"run_id": RUN}, repo_root=repo)["released"] is True
    run_dir = repo / ask_contract.RECORD_DIR_ROOT / RUN
    run_dir.mkdir(parents=True)
    (run_dir / "run-stage.json").write_text(json.dumps({"session_id": SESS_A, "stage": "halted"}), encoding="utf-8")
    (run_dir / "halted.json").write_text(json.dumps({"status": "halted", "sizing_rel": SIZING}), encoding="utf-8")
    (run_dir / "manifest.json").write_bytes(MANIFEST)
    (run_dir / "run.json").write_text(json.dumps({"sizing_rel": SIZING}), encoding="utf-8")
    (run_dir / "engine-identity.jsonl").write_text(
        json.dumps({"run_id": RUN, "stage_id": "C1", "session_id": SESS_A}) + "\n", encoding="utf-8")
    params = {
        "run_id": RUN, "predecessor_session_id": SESS_A, "predecessor_token": token,
        "script_path": SCRIPT, "writes_sha256": hashlib.sha256(MANIFEST).hexdigest(),
    }
    return {"repo": repo, "run_dir": run_dir, "params": params}


def _snapshot(repo: Path) -> dict:
    seen = {}
    for root in (repo / ask_contract.RECORD_DIR_ROOT, run_token._record_home(repo)):
        for path in sorted(root.rglob("*")):
            seen[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
    return seen


def _bind(env, owner: str) -> None:
    (env["run_dir"] / "run-stage.json").write_text(json.dumps({"session_id": owner, "stage": "halted"}), encoding="utf-8")
    (env["run_dir"] / "owner-transfer.json").write_text(
        json.dumps({"run_id": RUN, "from": SESS_A, "to": owner}), encoding="utf-8")


def test_two_identity_ambiguity_with_a_receipt_binding_one_resolves_that_one(env) -> None:
    _bind(env, SESS_B)
    before = _snapshot(env["repo"])
    out = halted_owner_actor.resolve_bound_actor(env["repo"], RUN, SESS_B)
    assert out == {"ok": True, "run_id": RUN, "actor": SESS_B, "via": "owner-transfer.json"}
    assert _snapshot(env["repo"]) == before


def test_two_identity_ambiguity_without_a_receipt_refuses_naming_the_transfer_op_and_receipt(env, monkeypatch) -> None:
    monkeypatch.setattr(dead_owner_rehome, "death_witnessed", lambda sid: False)
    before = _snapshot(env["repo"])
    out = halted_owner_actor.resolve_bound_actor(env["repo"], RUN, SESS_B)
    assert out["ok"] is False and out["reason"] == "LIVE_ENGINE_ACTOR_UNBOUND"
    assert out["candidates"] == [SESS_A, SESS_B]
    assert "dispatch.transfer_halted_run_owner" in out["remedy"]
    assert out["receipt_path"].endswith(f"{RUN}/owner-transfer.json") and out["receipt_path"] in out["remedy"]
    assert _snapshot(env["repo"]) == before


def test_a_receipt_naming_a_session_that_is_not_live_does_not_bind(env, monkeypatch) -> None:
    _bind(env, "session-gone")
    out = halted_owner_actor.resolve_bound_actor(env["repo"], RUN, SESS_B, live={SESS_A, SESS_B})
    assert out["ok"] is False and out["reason"] == "LIVE_ENGINE_ACTOR_UNBOUND"


def test_a_receipt_that_does_not_own_the_stage_does_not_bind(env) -> None:
    _bind(env, SESS_B)
    (env["run_dir"] / "run-stage.json").write_text(json.dumps({"session_id": SESS_A}), encoding="utf-8")
    out = halted_owner_actor.resolve_bound_actor(env["repo"], RUN, "stranger", live={SESS_A, SESS_B})
    assert out["ok"] is False and out["candidates"] == [SESS_A, SESS_B, "stranger"]


def test_without_a_receipt_the_dead_predecessors_lineage_owner_resolves(env) -> None:
    before = _snapshot(env["repo"])
    out = halted_owner_actor.resolve_bound_actor(env["repo"], RUN, SESS_B)
    assert out == {"ok": True, "run_id": RUN, "actor": SESS_B, "via": "lineage-owner"}
    assert _snapshot(env["repo"]) == before


def test_one_distinct_candidate_is_the_actor(env) -> None:
    out = halted_owner_actor.resolve_bound_actor(env["repo"], RUN, SESS_A, engine=[SESS_A], live=[])
    assert out["actor"] == SESS_A and out["via"] == "unique-candidate"


def test_unknown_run_refuses_with_the_remedy_and_creates_nothing(env) -> None:
    before = _snapshot(env["repo"])
    out = halted_owner_actor.resolve_bound_actor(env["repo"], "ask-20261201T000000-bbbbbb", SESS_B, engine=[SESS_A], live=[SESS_B])
    assert out["ok"] is False and out["reason"] == "LIVE_ENGINE_ACTOR_UNBOUND"
    assert "dispatch.transfer_halted_run_owner" in out["remedy"]
    assert _snapshot(env["repo"]) == before


def test_a_successful_transfer_replies_with_the_bound_actor_and_mints_no_run(env) -> None:
    dirs_before = sorted(p.name for p in (env["repo"] / ask_contract.RECORD_DIR_ROOT).iterdir())
    reply = halted_owner_transfer._handler(env["params"], repo_root=env["repo"])
    assert reply["ok"] is True and reply["applied"] is True
    assert reply["bound_actor"] == {"ok": True, "run_id": RUN, "actor": SESS_B, "via": "owner-transfer.json"}
    assert sorted(p.name for p in (env["repo"] / ask_contract.RECORD_DIR_ROOT).iterdir()) == dirs_before


def test_a_refused_transfer_carries_no_bound_actor(env) -> None:
    reply = halted_owner_transfer._handler({**env["params"], "predecessor_token": "x" * 64}, repo_root=env["repo"])
    assert reply["ok"] is False and "bound_actor" not in reply
