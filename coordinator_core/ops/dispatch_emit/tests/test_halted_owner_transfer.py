"""dispatch.transfer_halted_run_owner: one test per refusal code, success, idempotence and the receipt race."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.ipc import get_op_handler
from coordinator_core.ops.dispatch_emit import (
    ask_contract, ask_stage_receipt, dead_owner_rehome, halted_owner_transfer, halted_run, release_run_token,
    run_token,
)

SIZING = "state/sizings/s.yaml"
ASK = "a" * 64
RUN = "ask-20261201T000000-aaaaaa"
PRED = "pred-session"
SUCC = "succ-session"
SCRIPT = f"scratch/warp/{RUN}.workflow.mjs"
MANIFEST = b'{"writes": ["a.py"]}\n'


@pytest.fixture
def env(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SUCC)
    monkeypatch.setattr(dead_owner_rehome, "death_witnessed", lambda sid: True)
    monkeypatch.setattr(halted_run, "fire_live", lambda *a, **k: False)
    token = run_token.mint(repo, RUN, SCRIPT, session_id=PRED, sizing_rel=SIZING, ask_sha256=ASK)
    assert release_run_token._handler({"run_id": RUN}, repo_root=repo)["released"] is True
    run_dir = repo / ask_contract.RECORD_DIR_ROOT / RUN
    run_dir.mkdir(parents=True)
    (run_dir / "run-stage.json").write_text(json.dumps({"session_id": PRED, "stage": "halted"}), encoding="utf-8")
    (run_dir / "halted.json").write_text(json.dumps({"status": "halted", "sizing_rel": SIZING}), encoding="utf-8")
    (run_dir / "manifest.json").write_bytes(MANIFEST)
    (run_dir / "run.json").write_text(json.dumps({"sizing_rel": SIZING}), encoding="utf-8")
    spool = repo / ".coordinator-local" / "ask-spool"
    spool.mkdir(parents=True)
    (spool / "x.pending").write_bytes(b"x")
    params = {
        "run_id": RUN, "predecessor_session_id": PRED, "predecessor_token": token,
        "script_path": SCRIPT, "writes_sha256": hashlib.sha256(MANIFEST).hexdigest(),
    }
    return {"repo": repo, "run_dir": run_dir, "params": params}


def _snapshot(repo: Path) -> dict:
    roots = [repo / ask_contract.RECORD_DIR_ROOT / RUN, run_token._record_home(repo), repo / ".coordinator-local" / "ask-spool"]
    seen = {}
    for root in roots:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                seen[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    return seen


def _call(env, **over) -> dict:
    return halted_owner_transfer._handler({**env["params"], **over}, repo_root=env["repo"])


def _refused(env, reason: str, **over) -> None:
    before = _snapshot(env["repo"])
    reply = _call(env, **over)
    assert reply == {"ok": False, "run_id": RUN, "transferred": False, "reason": reason}
    assert _snapshot(env["repo"]) == before


def _stage(env) -> dict:
    return json.loads((env["run_dir"] / "run-stage.json").read_text(encoding="utf-8"))


def test_registered_op() -> None:
    assert get_op_handler("dispatch.transfer_halted_run_owner") is halted_owner_transfer._handler


def test_success_transfers_owner_and_preserves_everything_else(env) -> None:
    before = _snapshot(env["repo"])
    reply = _call(env)
    assert reply["ok"] is True and reply["applied"] is True and reply["from"] == PRED and reply["to"] == SUCC
    assert reply["manifest_sha256"] == env["params"]["writes_sha256"]
    stage = _stage(env)
    assert stage["session_id"] == SUCC and stage["adopted_from"] == [PRED]
    after = _snapshot(env["repo"])
    changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    assert {Path(k).name for k in changed} == {"run-stage.json", "owner-transfer.json"}
    receipt = json.loads((env["run_dir"] / "owner-transfer.json").read_text(encoding="utf-8"))
    assert receipt["to"] == SUCC and receipt["from"] == PRED


def test_same_successor_again_is_applied_false_and_writes_nothing(env) -> None:
    assert _call(env)["applied"] is True
    before = _snapshot(env["repo"])
    again = _call(env)
    assert again["ok"] is True and again["applied"] is False and again["to"] == SUCC
    assert _snapshot(env["repo"]) == before


def test_other_caller_after_success_is_successor_mismatch(env, monkeypatch) -> None:
    assert _call(env)["applied"] is True
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "third-session")
    _refused(env, "successor-mismatch")


def test_crash_between_receipt_and_stage_is_completed_by_same_caller(env) -> None:
    (env["run_dir"] / "owner-transfer.json").write_text(json.dumps({"to": SUCC, "from": PRED}), encoding="utf-8")
    reply = _call(env)
    assert reply["ok"] is True and reply["applied"] is True
    assert _stage(env)["session_id"] == SUCC


def test_caller_unidentified(env, monkeypatch) -> None:
    from coordinator_core.group_em import read_pass

    monkeypatch.setattr(read_pass, "caller_session_id", lambda *a, **k: None)
    _refused(env, "caller-unidentified")


def test_caller_is_predecessor(env, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", PRED)
    _refused(env, "caller-is-predecessor")


def test_predecessor_mismatch(env) -> None:
    (env["run_dir"] / "run-stage.json").write_text(json.dumps({"session_id": "someone-else"}), encoding="utf-8")
    _refused(env, "predecessor-mismatch")


def test_predecessor_live_when_a_live_record_exists(env) -> None:
    run_token.mint(env["repo"], RUN, SCRIPT, session_id=PRED, sizing_rel=SIZING, ask_sha256=ASK)
    _refused(env, "predecessor-live")


def test_predecessor_live_when_death_not_witnessed(env, monkeypatch) -> None:
    monkeypatch.setattr(dead_owner_rehome, "death_witnessed", lambda sid: False)
    _refused(env, "predecessor-live")


def test_predecessor_live_when_no_terminal_record(env) -> None:
    for kind in ({"retired": True},):
        run_token._record_path(env["repo"], RUN, **kind).unlink()
    _refused(env, "predecessor-live")


def test_token_unverified_wrong_token(env) -> None:
    _refused(env, "token-unverified", predecessor_token="0" * 32)


def test_token_unverified_wrong_script(env) -> None:
    _refused(env, "token-unverified", script_path="scratch/warp/other.workflow.mjs")


def test_token_unverified_record_of_another_session(env) -> None:
    path = run_token._record_path(env["repo"], RUN, retired=True)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["session_id"] = "not-the-predecessor"
    path.write_text(json.dumps(record), encoding="utf-8")
    _refused(env, "token-unverified")


@pytest.mark.parametrize("status", ["resumed", "landed", "superseded", "closed"])
def test_not_halted_status(env, status) -> None:
    (env["run_dir"] / "halted.json").write_text(json.dumps({"status": status, "sizing_rel": SIZING}), encoding="utf-8")
    _refused(env, "not-halted")


def test_not_halted_without_marker(env) -> None:
    (env["run_dir"] / "halted.json").unlink()
    _refused(env, "not-halted")


def test_write_set_mismatch_digest(env) -> None:
    _refused(env, "write-set-mismatch", writes_sha256="f" * 64)


def test_write_set_mismatch_manifest_absent(env) -> None:
    (env["run_dir"] / "manifest.json").unlink()
    _refused(env, "write-set-mismatch")


def test_successor_live_fire(env, monkeypatch) -> None:
    monkeypatch.setattr(halted_run, "fire_live", lambda *a, **k: True)
    _refused(env, "successor-live")


def test_successor_live_other_token_on_same_sizing(env) -> None:
    run_token.mint(
        env["repo"], "ask-20261105T000000-bbbbbb", "scratch/warp/ask-20261105T000000-bbbbbb.workflow.mjs",
        session_id="other", sizing_rel=SIZING, ask_sha256="b" * 64,
    )
    _refused(env, "successor-live")


def test_successor_live_later_run_on_same_sizing(env) -> None:
    later = env["repo"] / ask_contract.RECORD_DIR_ROOT / "ask-20261202T000000-cccccc"
    later.mkdir(parents=True)
    (later / "run.json").write_text(json.dumps({"sizing_rel": SIZING}), encoding="utf-8")
    _refused(env, "successor-live")


def test_successor_mismatch_existing_receipt_names_another(env) -> None:
    (env["run_dir"] / "owner-transfer.json").write_text(json.dumps({"to": "rival", "from": PRED}), encoding="utf-8")
    _refused(env, "successor-mismatch")


def test_changed_during_transfer(env, monkeypatch) -> None:
    real = halted_owner_transfer._eligibility
    calls = []

    def flaky(root, p, caller):
        facts, run_dir = real(root, p, caller)
        calls.append(1)
        if len(calls) == 2 and run_dir is not None:
            facts = {**facts, "token_sha256": "changed"}
        return facts, run_dir

    monkeypatch.setattr(halted_owner_transfer, "_eligibility", flaky)
    _refused(env, "changed-during-transfer")


def test_receipt_linked_by_rival_between_check_and_write(env, monkeypatch) -> None:
    real = halted_owner_transfer._eligibility
    calls = []

    def racing(root, p, caller):
        result = real(root, p, caller)
        calls.append(1)
        if len(calls) == 2:
            (env["run_dir"] / "owner-transfer.json").write_text(json.dumps({"to": "rival", "from": PRED}), encoding="utf-8")
        return result

    monkeypatch.setattr(halted_owner_transfer, "_eligibility", racing)
    reply = _call(env)
    assert reply["ok"] is False and reply["reason"] == "successor-mismatch"
    assert _stage(env)["session_id"] == PRED
    assert not list(env["run_dir"].glob(".owner-transfer.json.*"))


def test_bad_params(env) -> None:
    assert halted_owner_transfer._handler({}, repo_root=env["repo"])["ok"] is False
    assert halted_owner_transfer._handler(env["params"], repo_root=None)["ok"] is False


def test_both_or_neither_binding_is_write_set_mismatch(env) -> None:
    _refused(env, "write-set-mismatch", receipt_digest="d" * 64)
    neither = {k: v for k, v in env["params"].items() if k != "writes_sha256"}
    before = _snapshot(env["repo"])
    assert halted_owner_transfer._handler(neither, repo_root=env["repo"]) == {
        "ok": False, "run_id": RUN, "transferred": False, "reason": "write-set-mismatch"}
    assert _snapshot(env["repo"]) == before


# R5: a minted, never-started run whose submitter is dead.

DIGEST = "1e45aa3a" + "0" * 56


@pytest.fixture
def fresh(env):
    """The minted stage the real stage path leaves: live token, minted run-stage, manifest and receipt, no halted.json."""
    repo, run_dir = env["repo"], env["run_dir"]
    (run_dir / "halted.json").unlink()
    (run_dir / "run.json").unlink()
    run_token._record_path(repo, RUN, retired=True).unlink(missing_ok=True)
    token = run_token.mint(repo, RUN, SCRIPT, session_id=PRED, sizing_rel=SIZING, ask_sha256=ASK)
    (run_dir / "run-stage.json").unlink()
    ask_contract.write_run_stage_at(run_dir, "minted", session_id=PRED)
    handle = {"path": f"{ask_contract.RECORD_DIR_ROOT}/{RUN}/manifest.json", "sha256": hashlib.sha256(MANIFEST).hexdigest(),
              "bytes": len(MANIFEST)}
    ask_stage_receipt.write(run_dir, DIGEST, handle)
    params = {k: v for k, v in env["params"].items() if k != "writes_sha256"}
    return {**env, "params": {**params, "receipt_digest": DIGEST, "predecessor_token": token}}


def _dirs(repo: Path) -> list:
    return sorted(p.name for p in (repo / ask_contract.RECORD_DIR_ROOT).iterdir())


def test_never_started_success_binds_receipt_with_no_new_run_or_mint(fresh) -> None:
    repo, run_dir = fresh["repo"], fresh["run_dir"]
    before, dirs = _snapshot(repo), _dirs(repo)
    receipt_bytes = (run_dir / "stage-receipt.json").read_bytes()
    reply = _call(fresh)
    assert reply["ok"] is True and reply["applied"] is True and reply["from"] == PRED and reply["to"] == SUCC
    assert reply["receipt_digest"] == DIGEST
    assert (run_dir / "stage-receipt.json").read_bytes() == receipt_bytes
    assert json.loads(receipt_bytes)["digest"] == DIGEST
    assert _dirs(repo) == dirs
    assert _stage(fresh)["session_id"] == SUCC and _stage(fresh)["adopted_from"] == [PRED]
    after = _snapshot(repo)
    changed = {Path(k).name for k in set(before) | set(after) if before.get(k) != after.get(k)}
    assert changed == {"run-stage.json", "owner-transfer.json"}
    assert _call(fresh)["applied"] is False


def test_never_started_digest_mismatch_refuses_with_nothing_written(fresh) -> None:
    _refused(fresh, "receipt-digest-mismatch", receipt_digest="9" * 64)


def test_never_started_manifest_changed_since_receipt(fresh) -> None:
    (fresh["run_dir"] / "manifest.json").write_bytes(MANIFEST + b" ")
    _refused(fresh, "receipt-digest-mismatch")


def test_never_started_no_receipt(fresh) -> None:
    (fresh["run_dir"] / "stage-receipt.json").unlink()
    _refused(fresh, "receipt-digest-mismatch")


def test_never_started_run_started_by_start_stamp(fresh) -> None:
    ask_contract.write_run_stage_at(fresh["run_dir"], "staged", session_id=PRED)
    _refused(fresh, "run-started")


def test_never_started_run_started_by_emit_evidence(fresh) -> None:
    (fresh["run_dir"] / "x.emit-receipt.json").write_text("{}", encoding="utf-8")
    _refused(fresh, "run-started")


def test_never_started_halted_marker_is_start_evidence(fresh) -> None:
    (fresh["run_dir"] / "halted.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    _refused(fresh, "run-started")


def test_never_started_predecessor_live_when_death_not_witnessed(fresh, monkeypatch) -> None:
    monkeypatch.setattr(dead_owner_rehome, "death_witnessed", lambda sid: False)
    _refused(fresh, "predecessor-live")


def test_never_started_token_unverified(fresh) -> None:
    _refused(fresh, "token-unverified", predecessor_token="0" * 32)


def test_never_started_successor_live_other_token_on_same_sizing(fresh) -> None:
    run_token.mint(
        fresh["repo"], "ask-20261105T000000-bbbbbb", "scratch/warp/ask-20261105T000000-bbbbbb.workflow.mjs",
        session_id="other", sizing_rel=SIZING, ask_sha256="b" * 64,
    )
    _refused(fresh, "successor-live")


def test_never_started_caller_is_predecessor(fresh, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", PRED)
    _refused(fresh, "caller-is-predecessor")


def test_halted_record_without_token_or_spill_is_revisable(tmp_path) -> None:
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    run_id = "warp-2026-12-13-overcap-aaaaaa-20261213T000000-bbbbbb"
    assert rl._run_is_minted(repo, run_id) is False
    run_dir = repo / ask_contract.RECORD_DIR_ROOT / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "halted.json").write_text(json.dumps({"status": "halted", "sizing_rel": SIZING}), encoding="utf-8")
    assert rl._run_is_minted(repo, run_id) is True
    (run_dir / "halted.json").write_text(json.dumps({"status": "resumed", "sizing_rel": SIZING}), encoding="utf-8")
    assert rl._run_is_minted(repo, run_id) is False


def test_only_incomplete_emit_receipt_is_a_witness_for_its_emitting_owner_only(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    run_id = "goalnet-663023-c2-recovery-review261"
    run_dir = repo / ask_contract.RECORD_DIR_ROOT / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "run.workflow.mjs.emitted.json").write_text(
        json.dumps({"session_id": SUCC, "sha256": "f" * 64, "plan": "p.md"}), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SUCC)
    assert rl._run_is_minted(repo, run_id) is True
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "stranger")
    assert rl._run_is_minted(repo, run_id) is False


def test_two_identity_ambiguity_refuses_naming_transfer_op_and_receipt(env) -> None:
    before = _snapshot(env["repo"])
    out = halted_owner_transfer.bound_actor(env["repo"], RUN, [PRED, SUCC])
    assert out["ok"] is False and out["reason"] == "actor-ambiguous" and out["candidates"] == sorted([PRED, SUCC])
    assert "dispatch.transfer_halted_run_owner" in out["remedy"] and "owner-transfer.json" in out["remedy"]
    assert _snapshot(env["repo"]) == before


def test_two_identity_ambiguity_resolves_to_the_receipt_owner_after_transfer(env) -> None:
    assert _call(env)["applied"] is True
    out = halted_owner_transfer.bound_actor(env["repo"], RUN, [PRED, SUCC])
    assert out == {"ok": True, "run_id": RUN, "actor": SUCC, "via": "owner-transfer.json"}
    assert halted_owner_transfer.bound_actor(env["repo"], RUN, [PRED, "third"])["reason"] == "actor-ambiguous"
    assert halted_owner_transfer.bound_actor(env["repo"], RUN, [SUCC, SUCC])["actor"] == SUCC
