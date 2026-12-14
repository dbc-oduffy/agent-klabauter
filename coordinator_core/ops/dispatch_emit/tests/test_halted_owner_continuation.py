"""Sibling halted runs on one sizing: one lineage owner, all-or-nothing refusal, and the bound continuation request."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import (
    ask_contract, dead_owner_rehome, halted_owner_continuation, halted_owner_transfer, halted_run, release_run_token,
    run_token,
)

SIZING = "state/sizings/mmm-local-authorization-history-2fcee8.yaml"
RUN_A = "ask-20261201T000000-aaaaaa"
RUN_B = "ask-20261202T000000-bbbbbb"
SESS = {RUN_A: "sess-dead-a", RUN_B: "sess-dead-b"}
SUBMITTER = "submitter-dead"
SUCC = "succ-session"
MANIFEST = json.dumps({"rows": [{"id": f"C{i}"} for i in range(6)]}).encode("utf-8")
LANDED = ["C0", "C1", "C2", "C3"]


def _script(run_id: str) -> str:
    return f"scratch/warp/{run_id}.workflow.mjs"


@pytest.fixture
def env(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SUCC)
    monkeypatch.setattr(dead_owner_rehome, "death_witnessed", lambda sid: True)
    monkeypatch.setattr(halted_run, "fire_live", lambda *a, **k: False)
    members = []
    for run_id, session in SESS.items():
        ask = (run_id[-1] * 64)
        token = run_token.mint(repo, run_id, _script(run_id), session_id=session, sizing_rel=SIZING, ask_sha256=ask)
        assert release_run_token._handler({"run_id": run_id}, repo_root=repo)["released"] is True
        run_dir = repo / ask_contract.RECORD_DIR_ROOT / run_id
        run_dir.mkdir(parents=True)
        (run_dir / "run-stage.json").write_text(json.dumps(
            {"session_id": session, "submitter_session_id": SUBMITTER, "stage": "halted"}), encoding="utf-8")
        (run_dir / "halted.json").write_text(json.dumps(
            {"status": "halted", "sizing_rel": SIZING, "rows_landed": LANDED}), encoding="utf-8")
        (run_dir / "manifest.json").write_bytes(MANIFEST)
        (run_dir / "continuation-brief.json").write_text(json.dumps({"attempt": -130}), encoding="utf-8")
        members.append({
            "run_id": run_id, "predecessor_session_id": session, "predecessor_token": token,
            "script_path": _script(run_id), "writes_sha256": hashlib.sha256(MANIFEST).hexdigest(),
        })
    spool = repo / ".coordinator-local" / "ask-spool"
    spool.mkdir(parents=True)
    (spool / "x.pending").write_bytes(b"x")
    params = {**members[0], "siblings": [members[1]], "continuation": {"port": 8123, "envelope": "env-7"}}
    return {"repo": repo, "params": params}


def _snapshot(repo: Path) -> dict:
    roots = [repo / ask_contract.RECORD_DIR_ROOT, run_token._record_home(repo), repo / ".coordinator-local" / "ask-spool"]
    seen = {}
    for root in roots:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                seen[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    return seen


def _call(env, **over) -> dict:
    return halted_owner_transfer._handler({**env["params"], **over}, repo_root=env["repo"])


def _refused(env, reason: str, **over) -> dict:
    before = _snapshot(env["repo"])
    reply = _call(env, **over)
    assert reply["ok"] is False and reply["transferred"] is False and reply["reason"] == reason
    assert _snapshot(env["repo"]) == before
    return reply


def _stage(env, run_id: str) -> dict:
    path = env["repo"] / ask_contract.RECORD_DIR_ROOT / run_id / "run-stage.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_one_owner_for_both_runs_and_a_bound_continuation(env) -> None:
    reply = _call(env)
    assert reply["ok"] is True and reply["lineage_owner"] == SUCC
    assert [reply["run_id"], reply["siblings"][0]["run_id"]] == [RUN_A, RUN_B]
    for run_id in (RUN_A, RUN_B):
        stage = _stage(env, run_id)
        assert stage["session_id"] == SUCC and stage["adopted_from"] == [SESS[run_id]]
    requests = {c["run_id"]: c for c in reply["continuation"]}
    assert set(requests) == {RUN_A, RUN_B}
    for run_id, req in requests.items():
        assert req["actor"] == SUCC and req["session_id"] == SUCC
        assert req["attempt"] == 2 and req["port"] == 8123 and req["envelope"] == "env-7"
        assert req["sequence"] == ["READY", "REQUEST", "GO", "ADMIT", "START"]
        assert req["preserved_rows"] == LANDED and req["scheduled_rows"] == ["C4", "C5"]
        assert "browser" not in json.dumps(req).lower()
        assert not set(req["scheduled_rows"]) & set(req["preserved_rows"])


def test_stale_attempt_in_an_old_brief_is_not_reused(env) -> None:
    reply = _call(env)
    assert all(c["attempt"] == 2 for c in reply["continuation"])
    assert all(c["attempt"] > 0 for c in reply["continuation"])


def test_repeat_call_is_idempotent_and_keeps_the_same_continuation(env) -> None:
    first = _call(env)
    before = _snapshot(env["repo"])
    again = _call(env)
    assert again["ok"] is True and again["continuation"] == first["continuation"]
    assert _snapshot(env["repo"]) == before


def test_no_continuation_key_without_a_binding(env) -> None:
    params = {k: v for k, v in env["params"].items() if k != "continuation"}
    reply = halted_owner_transfer._handler(params, repo_root=env["repo"])
    assert reply["ok"] is True and "continuation" not in reply and reply["lineage_owner"] == SUCC


@pytest.mark.parametrize("bound", [{"port": 0, "envelope": "e"}, {"port": True, "envelope": "e"},
                                   {"port": 70000, "envelope": "e"}, {"port": 80, "envelope": ""}, {"port": 80}, "x"])
def test_unbound_continuation_refuses_with_nothing_written(env, bound) -> None:
    _refused(env, "continuation-unbound", continuation=bound)


@pytest.mark.parametrize("who", [SESS[RUN_A], SESS[RUN_B], SUBMITTER])
def test_a_live_predecessor_on_either_run_refuses_both(env, monkeypatch, who) -> None:
    monkeypatch.setattr(dead_owner_rehome, "death_witnessed", lambda sid: sid != who)
    _refused(env, "predecessor-live")
    assert _stage(env, RUN_A)["session_id"] == SESS[RUN_A] and _stage(env, RUN_B)["session_id"] == SESS[RUN_B]


def test_live_fire_on_a_sibling_refuses_both(env, monkeypatch) -> None:
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, *a, **k: run_id == RUN_B)
    _refused(env, "successor-live")


def test_live_token_on_the_sizing_outside_the_lineage_refuses_both(env) -> None:
    run_token.mint(env["repo"], "ask-20261105T000000-cccccc", _script("ask-20261105T000000-cccccc"),
                   session_id="other", sizing_rel=SIZING, ask_sha256="c" * 64)
    _refused(env, "successor-live")


def test_a_later_run_outside_the_lineage_refuses_both(env) -> None:
    later = env["repo"] / ask_contract.RECORD_DIR_ROOT / "ask-20261203T000000-dddddd"
    later.mkdir(parents=True)
    (later / "run.json").write_text(json.dumps({"sizing_rel": SIZING}), encoding="utf-8")
    _refused(env, "successor-live")


def test_mismatched_sizing_refuses_both(env) -> None:
    path = env["repo"] / ask_contract.RECORD_DIR_ROOT / RUN_B / "halted.json"
    path.write_text(json.dumps({"status": "halted", "sizing_rel": "state/sizings/other.yaml"}), encoding="utf-8")
    _refused(env, "sizing-mismatch")


def test_a_different_existing_owner_refuses_both(env) -> None:
    receipt = env["repo"] / ask_contract.RECORD_DIR_ROOT / RUN_B / "owner-transfer.json"
    receipt.write_text(json.dumps({"to": "rival", "from": SESS[RUN_B]}), encoding="utf-8")
    _refused(env, "successor-mismatch")


def test_caller_that_is_the_submitter_is_a_predecessor(env, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SUBMITTER)
    _refused(env, "caller-is-predecessor")


def test_unidentified_caller_refuses(env, monkeypatch) -> None:
    from coordinator_core.group_em import read_pass

    monkeypatch.setattr(read_pass, "caller_session_id", lambda *a, **k: None)
    _refused(env, "caller-unidentified")


def test_a_sibling_with_an_unverifiable_token_leaves_the_first_run_untouched(env) -> None:
    sibling = {**env["params"]["siblings"][0], "predecessor_token": "0" * 32}
    _refused(env, "token-unverified", siblings=[sibling])
    assert _stage(env, RUN_A)["session_id"] == SESS[RUN_A]


def test_a_sibling_write_set_mismatch_refuses_both(env) -> None:
    sibling = {**env["params"]["siblings"][0], "writes_sha256": "f" * 64}
    _refused(env, "write-set-mismatch", siblings=[sibling])


@pytest.mark.parametrize("siblings", ["x", [None], [{"run_id": RUN_B}], [{}]])
def test_malformed_siblings_refuse_with_nothing_written(env, siblings) -> None:
    _refused(env, "lineage-unbound", siblings=siblings)


def test_a_repeated_run_id_refuses(env) -> None:
    _refused(env, "lineage-unbound", siblings=[env["params"]["siblings"][0], env["params"]["siblings"][0]])


def test_a_run_that_is_not_halted_refuses_both(env) -> None:
    path = env["repo"] / ask_contract.RECORD_DIR_ROOT / RUN_B / "halted.json"
    path.write_text(json.dumps({"status": "landed", "sizing_rel": SIZING}), encoding="utf-8")
    _refused(env, "not-halted")


def test_lineage_owner_is_read_only_and_names_every_predecessor(env) -> None:
    before = _snapshot(env["repo"])
    owner = halted_owner_continuation.lineage_owner(env["repo"], [RUN_A, RUN_B], SUCC)
    assert owner["ok"] is True and owner["owner"] == SUCC and owner["run_ids"] == [RUN_A, RUN_B]
    assert owner["predecessors"] == sorted([SESS[RUN_A], SESS[RUN_B], SUBMITTER])
    assert _snapshot(env["repo"]) == before


def test_continuation_request_rejects_an_unbound_port(env) -> None:
    with pytest.raises(ValueError):
        halted_owner_continuation.continuation_request(env["repo"], RUN_A, SUCC, port=0, envelope="e")
    with pytest.raises(ValueError):
        halted_owner_continuation.continuation_request(env["repo"], RUN_A, "", port=80, envelope="e")


def test_continuation_request_attempt_counts_prior_owners(env) -> None:
    run_dir = env["repo"] / ask_contract.RECORD_DIR_ROOT / RUN_A
    ask_contract.adopt_run_stage_at(run_dir, "middle-session")
    req = halted_owner_continuation.continuation_request(env["repo"], RUN_A, SUCC, port=80, envelope="e")
    assert req["attempt"] == 3
    again = halted_owner_continuation.continuation_request(
        env["repo"], RUN_A, SUCC, port=80, envelope="e", landed_rows=["C4"])
    assert again["preserved_rows"] == LANDED + ["C4"] and again["scheduled_rows"] == ["C5"]
