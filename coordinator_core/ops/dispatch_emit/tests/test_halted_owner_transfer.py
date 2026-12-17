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


def test_predecessor_live_when_a_live_record_of_another_session_exists(env) -> None:
    run_token.mint(env["repo"], RUN, SCRIPT, session_id="other-session", sizing_rel=SIZING, ask_sha256=ASK)
    _refused(env, "predecessor-live")


def test_own_live_mint_bound_to_the_dead_predecessor_transfers_with_token_home_unchanged(env) -> None:
    token = run_token.mint(env["repo"], RUN, SCRIPT, session_id=PRED, sizing_rel=SIZING, ask_sha256=ASK)
    run_token._record_path(env["repo"], RUN, retired=True).unlink(missing_ok=True)
    home = run_token._record_home(env["repo"])
    tokens_before = {str(p): p.read_bytes() for p in sorted(home.rglob("*")) if p.is_file()}
    reply = _call(env, predecessor_token=token)
    assert reply["ok"] is True and reply["applied"] is True and reply["to"] == SUCC
    assert {str(p): p.read_bytes() for p in sorted(home.rglob("*")) if p.is_file()} == tokens_before
    assert _stage(env)["session_id"] == SUCC


def test_own_live_mint_with_a_live_fire_is_predecessor_live(env, monkeypatch) -> None:
    token = run_token.mint(env["repo"], RUN, SCRIPT, session_id=PRED, sizing_rel=SIZING, ask_sha256=ASK)
    monkeypatch.setattr(halted_run, "fire_live", lambda *a, **k: True)
    _refused(env, "predecessor-live", predecessor_token=token)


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


LATER = "ask-20261202T000000-cccccc"


def _later_run(env) -> Path:
    later = env["repo"] / ask_contract.RECORD_DIR_ROOT / LATER
    later.mkdir(parents=True)
    (later / "run.json").write_text(json.dumps({"sizing_rel": SIZING}), encoding="utf-8")
    return later


def test_successor_live_later_run_on_same_sizing_with_a_live_fire(env, monkeypatch) -> None:
    _later_run(env)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, *a, **k: run_id == LATER)
    _refused(env, "successor-live")


def test_successor_live_later_run_on_same_sizing_with_a_live_token(env) -> None:
    _later_run(env)
    run_token.mint(env["repo"], LATER, f"scratch/warp/{LATER}.workflow.mjs", session_id="other", sizing_rel="state/sizings/z.yaml", ask_sha256="c" * 64)
    _refused(env, "successor-live")


def test_fireless_tokenless_later_run_is_not_a_live_successor(env) -> None:
    _later_run(env)
    assert _call(env)["applied"] is True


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


def _edit_stage(env, **fields) -> None:
    path = env["run_dir"] / "run-stage.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(fields)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_never_started_staged_but_unfired_run_is_accepted(fresh) -> None:
    ask_contract.write_run_stage_at(fresh["run_dir"], "staged", session_id=PRED)
    assert "staged_at" in _stage(fresh)
    assert _call(fresh)["applied"] is True


@pytest.mark.parametrize("field", [{"fire_id": "f" * 32}, {"warp_run": "run-x"}, {"stage": "halted"}])
def test_never_started_run_started_by_a_fire_stamp_in_the_stage(fresh, field) -> None:
    _edit_stage(fresh, **field)
    _refused(fresh, "run-started")


def test_never_started_run_started_by_a_fire_record(fresh) -> None:
    _fire_record(fresh, "exited")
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


def _fire_record(env, state: str, name: str = "fire-1") -> None:
    from coordinator_core.session_hub_path import hub_for_common

    registry = hub_for_common(env["repo"] / ".git") / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    (registry / f"{name}.json").write_text(json.dumps({"run_id": RUN, "fire_id": name, "state": state}), encoding="utf-8")


# N3: both actor fields of the run stage move to the caller.

def test_never_started_rebinds_session_and_submitter_and_records_both_prior_values(fresh) -> None:
    run_dir = fresh["run_dir"]
    _edit_stage(fresh, submitter_session_id=PRED)
    assert _call(fresh)["applied"] is True
    stage = _stage(fresh)
    assert stage["session_id"] == SUCC and stage["submitter_session_id"] == SUCC
    receipt = json.loads((run_dir / "owner-transfer.json").read_text(encoding="utf-8"))
    assert receipt["from"] == PRED and receipt["from_submitter"] == PRED and receipt["to"] == SUCC
    assert _call(fresh)["applied"] is False


def test_session_already_caller_with_dead_submitter_is_a_match_not_a_mismatch(fresh) -> None:
    _edit_stage(fresh, session_id=SUCC, submitter_session_id=PRED)
    assert _call(fresh)["applied"] is True
    assert _stage(fresh)["submitter_session_id"] == SUCC


def test_session_naming_a_third_session_is_predecessor_mismatch(fresh) -> None:
    _edit_stage(fresh, session_id="third-live", submitter_session_id=PRED)
    _refused(fresh, "predecessor-mismatch")


def test_neither_actor_field_naming_the_predecessor_is_predecessor_mismatch(fresh) -> None:
    _edit_stage(fresh, session_id=SUCC, submitter_session_id=SUCC)
    _refused(fresh, "predecessor-mismatch")


def test_crash_between_the_two_stage_writes_is_completed_not_reported_done(fresh) -> None:
    _edit_stage(fresh, submitter_session_id=PRED)
    (fresh["run_dir"] / "owner-transfer.json").write_text(json.dumps({"to": SUCC, "from": PRED}), encoding="utf-8")
    _edit_stage(fresh, session_id=SUCC)
    reply = _call(fresh)
    assert reply["ok"] is True and reply["applied"] is True
    assert _stage(fresh)["submitter_session_id"] == SUCC
    assert _call(fresh)["applied"] is False


# N7: a staged-fireless run whose halt is resumed or superseded.

@pytest.mark.parametrize("status", ["resumed", "superseded"])
def test_staged_fireless_run_with_a_cleared_halt_transfers(fresh, status) -> None:
    (fresh["run_dir"] / "halted.json").write_text(json.dumps({"status": status, "sizing_rel": SIZING}), encoding="utf-8")
    ask_contract.write_run_stage_at(fresh["run_dir"], "staged", session_id=PRED)
    _fire_record(fresh, "exited")
    before, dirs = _snapshot(fresh["repo"]), _dirs(fresh["repo"])
    reply = _call(fresh)
    assert reply["ok"] is True and reply["applied"] is True and reply["to"] == SUCC
    assert _dirs(fresh["repo"]) == dirs
    after = _snapshot(fresh["repo"])
    assert {Path(k).name for k in set(before) | set(after) if before.get(k) != after.get(k)} == {"run-stage.json", "owner-transfer.json"}


def test_cleared_halt_pair_with_a_fireless_successor_naming_the_run_transfers(fresh) -> None:
    (fresh["run_dir"] / "halted.json").write_text(json.dumps({"status": "superseded", "sizing_rel": SIZING}), encoding="utf-8")
    _later_run(fresh)
    assert _call(fresh)["applied"] is True


def test_cleared_halt_with_a_non_terminal_fire_record_refuses(fresh) -> None:
    (fresh["run_dir"] / "halted.json").write_text(json.dumps({"status": "resumed", "sizing_rel": SIZING}), encoding="utf-8")
    _fire_record(fresh, "running")
    _refused(fresh, "run-started")


def test_cleared_halt_with_a_live_fire_refuses(fresh, monkeypatch) -> None:
    (fresh["run_dir"] / "halted.json").write_text(json.dumps({"status": "resumed", "sizing_rel": SIZING}), encoding="utf-8")
    monkeypatch.setattr(halted_run, "fire_live", lambda *a, **k: True)
    _refused(fresh, "run-started")


def test_cleared_halt_with_a_fire_id_in_the_stage_refuses(fresh) -> None:
    (fresh["run_dir"] / "halted.json").write_text(json.dumps({"status": "resumed", "sizing_rel": SIZING}), encoding="utf-8")
    _edit_stage(fresh, fire_id="f" * 32)
    _refused(fresh, "run-started")


@pytest.mark.parametrize("status", ["landed", "closed"])
def test_never_started_with_a_landed_or_closed_halt_is_not_halted(fresh, status) -> None:
    (fresh["run_dir"] / "halted.json").write_text(json.dumps({"status": status}), encoding="utf-8")
    _refused(fresh, "not-halted")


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


# A halted, fireless run (minted_without_dispatch, staged, fire_id null) whose owner departed.

def _fireless_halt(fresh, cause: str = "minted_without_dispatch") -> None:
    (fresh["run_dir"] / "halted.json").write_text(
        json.dumps({"status": "halted", "halted": cause, "sizing_rel": SIZING}), encoding="utf-8")
    ask_contract.write_run_stage_at(fresh["run_dir"], "staged", session_id=PRED)


def test_fireless_halted_run_with_a_departed_owner_transfers_and_the_resume_gate_accepts(fresh) -> None:
    from coordinator_core.ops.dispatch_emit import halt_pauses

    _fireless_halt(fresh)
    (fresh["repo"] / SCRIPT).parent.mkdir(parents=True, exist_ok=True)
    (fresh["repo"] / SCRIPT).write_text("// composed, never fired\n", encoding="utf-8")
    assert _stage(fresh).get("fire_id") is None
    reply = _call(fresh)
    assert reply["ok"] is True and reply["applied"] is True and reply["to"] == SUCC
    assert _stage(fresh)["session_id"] == SUCC
    assert halt_pauses.resume_gate_refusal(fresh["repo"], RUN) is None


def test_fireless_halted_run_rebinds_the_submitter_to_the_caller(fresh) -> None:
    _fireless_halt(fresh)
    _edit_stage(fresh, submitter_session_id=PRED)
    assert _call(fresh)["applied"] is True
    assert _stage(fresh)["submitter_session_id"] == SUCC


def test_halted_run_with_another_cause_is_still_run_started(fresh) -> None:
    _fireless_halt(fresh, cause="criterion_not_met")
    _refused(fresh, "run-started")


def test_fireless_halted_run_with_a_fire_id_in_the_stage_still_refuses(fresh) -> None:
    _fireless_halt(fresh)
    _edit_stage(fresh, fire_id="f" * 32)
    _refused(fresh, "run-started")


def test_fireless_halted_run_with_a_live_fire_still_refuses(fresh, monkeypatch) -> None:
    from coordinator_core import warp_live

    _fireless_halt(fresh)
    monkeypatch.setattr(warp_live, "_fire_hosts_run", lambda root, run_id: True)
    _refused(fresh, "run-started")


def test_fireless_halted_run_with_a_living_owner_is_predecessor_live(fresh, monkeypatch) -> None:
    _fireless_halt(fresh)
    monkeypatch.setattr(dead_owner_rehome, "death_witnessed", lambda sid: False)
    _refused(fresh, "predecessor-live")


# A superseded/run_failed marker over a fireless halted run stage: restore the halt, then transfer, in one call.
# Refused with the marker left superseded: live owner, live fire, live or launched successor.

EVIDENCE = {"kind": "superseded-by-fire", "fire_id": "f" * 32, "at": "2026-12-15T00:00:00+00:00", "kept_credit": False}


def _superseded_run_failed(env, halted: str = "run_failed", **extra) -> None:
    (env["run_dir"] / "halted.json").write_text(json.dumps({
        "status": "superseded", "halted": halted, "sizing_rel": SIZING, "superseded_evidence": EVIDENCE, **extra,
    }), encoding="utf-8")


def _marker(env) -> dict:
    return json.loads((env["run_dir"] / "halted.json").read_text(encoding="utf-8"))


def test_superseded_run_failed_over_halted_stage_restores_then_transfers_and_resumes(env) -> None:
    from coordinator_core.ops.dispatch_emit import halt_pauses

    _superseded_run_failed(env)
    assert halt_pauses.resume_gate_refusal(env["repo"], RUN) is not None
    reply = get_op_handler("dispatch.transfer_halted_run_owner")(env["params"], repo_root=env["repo"])
    assert reply["ok"] is True and reply["applied"] is True and reply["to"] == SUCC and reply["restored_halt"] is True
    marker = _marker(env)
    assert marker["status"] == "halted" and marker["halted"] == "run_failed"
    assert marker["voided_supersede"] == EVIDENCE and "superseded_evidence" not in marker
    assert _stage(env)["session_id"] == SUCC and _stage(env).get("fire_id") is None
    assert halt_pauses.resume_gate_refusal(env["repo"], RUN) is None
    again = _call(env)
    assert again["ok"] is True and again["applied"] is False


def test_superseded_run_failed_with_a_living_owner_is_refused_and_stays_superseded(env, monkeypatch) -> None:
    _superseded_run_failed(env)
    monkeypatch.setattr(dead_owner_rehome, "death_witnessed", lambda sid: False)
    _refused(env, "predecessor-live")
    assert _marker(env)["status"] == "superseded"


def test_superseded_run_failed_with_a_live_fire_is_refused_and_stays_superseded(env, monkeypatch) -> None:
    _superseded_run_failed(env)
    monkeypatch.setattr(halted_run, "fire_live", lambda *a, **k: True)
    _refused(env, "successor-live")
    assert _marker(env)["status"] == "superseded"


def test_superseded_run_failed_with_a_live_successor_run_is_refused(env, monkeypatch) -> None:
    _superseded_run_failed(env)
    later = _later_run(env)
    (later / "run.json").write_text(json.dumps({"sizing_rel": SIZING, "resumed_from": RUN}), encoding="utf-8")
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, *a, **k: run_id == LATER)
    _refused(env, "successor-live")
    assert _marker(env)["status"] == "superseded"


def test_superseded_run_failed_with_a_launched_successor_is_refused(env) -> None:
    _superseded_run_failed(env)
    later = _later_run(env)
    (later / "run.json").write_text(json.dumps({"sizing_rel": SIZING, "resumed_from": RUN}), encoding="utf-8")
    ask_contract.write_run_stage_at(later, "staged", session_id="other")
    _refused(env, "successor-live")


def test_superseded_run_failed_naming_a_live_successor_token_is_refused(env) -> None:
    _superseded_run_failed(env, superseded_evidence={**EVIDENCE, "successor": LATER})
    run_token.mint(env["repo"], LATER, f"scratch/warp/{LATER}.workflow.mjs", session_id="other", sizing_rel="state/sizings/z.yaml", ask_sha256="c" * 64)
    _refused(env, "successor-live")


def test_superseded_marker_of_another_halt_kind_is_not_restored(env) -> None:
    _superseded_run_failed(env, halted="criterion_not_met")
    _refused(env, "not-halted")


def test_superseded_run_failed_with_a_fire_id_in_the_stage_is_not_restored(env) -> None:
    _superseded_run_failed(env)
    stage = _stage(env)
    (env["run_dir"] / "run-stage.json").write_text(json.dumps({**stage, "fire_id": "f" * 32}), encoding="utf-8")
    _refused(env, "not-halted")


def test_superseded_run_failed_over_a_non_halted_stage_is_not_restored(env) -> None:
    _superseded_run_failed(env)
    (env["run_dir"] / "run-stage.json").write_text(json.dumps({"session_id": PRED, "stage": "executing"}), encoding="utf-8")
    _refused(env, "not-halted")


@pytest.mark.parametrize("status", ["resumed", "landed", "closed"])
def test_other_cleared_markers_stay_not_halted_on_the_write_set_route(env, status) -> None:
    (env["run_dir"] / "halted.json").write_text(json.dumps({"status": status, "halted": "run_failed", "sizing_rel": SIZING}), encoding="utf-8")
    _refused(env, "not-halted")
