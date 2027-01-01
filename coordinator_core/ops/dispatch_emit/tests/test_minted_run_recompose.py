"""dispatch.minted_run recompose: the existing token re-composes with the recorded EM context, run id kept."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import em_context_record as rec
from coordinator_core.ops.dispatch_emit import minted_run, run_token
from coordinator_core.ops.dispatch_emit import halt_refire, requirements_ledger as ledger
from coordinator_core.ops.dispatch_emit.op import SUBMITTED_EM_ROUTE, _dispatch_emit
from coordinator_core.ops import sizing_intake_contract as contract
from coordinator_core.hooks.submit_engine_ask import _default_emit
from coordinator_core.ops.dispatch_emit.tests.test_deferred_em_context_arrival import (  # noqa: F401 -- fixtures
    SENTINEL,
    SID,
    _deferred_params,
    repo,
    with_staged_prompts,
)

pytestmark = pytest.mark.complete

ARGS = {"ask": "build it", "source": "relayed", "em_context": SENTINEL}
DIGEST = contract.em_context_digest(SENTINEL)


def test_successor_keeps_verified_route_and_refuses_a_conflicting_predecessor(repo):
    original, child, foreign = ("ask-20261217T181536-f7b44c", "ask-20261217T181537-f7b44c",
                                "ask-20261217T181538-f7b44c")
    route = {"version": 1, "session_id": SID, "provider": "codex"}
    ledger.start(repo, original, verified_em_route=route)
    ledger.start(repo, foreign, verified_em_route={**route, "session_id": "foreign"})
    ledger.start(repo, child)
    assert halt_refire.inherit_predecessor_state(repo, child, original)["ok"]
    path = ledger.run_dir(repo, child) / ledger.RUN_FILE
    before = path.read_bytes()
    assert ledger.verified_route(ledger.read_run(path.parent)) == route
    assert halt_refire.inherit_predecessor_state(repo, child, foreign)["refused"] == "routing-unresolved"
    assert path.read_bytes() == before


def test_concurrent_route_binding_has_one_winner(repo):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    run_id = "ask-20261217T181536-f7b44c"
    ledger.start(repo, run_id)
    ready = Barrier(2)

    def bind(provider):
        ready.wait(timeout=2)
        try:
            ledger.bind_verified_route(repo, run_id, {"version": 1, "session_id": SID, "provider": provider})
        except ledger.RoutingUnresolved:
            return None
        return provider

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(bind, ("claude", "codex")))
    recorded = ledger.verified_route(ledger.read_run(ledger.run_dir(repo, run_id)))
    assert results.count(None) == 1 and recorded["provider"] in results


def test_sessionless_fire_refuses_until_the_route_is_published(repo, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from coordinator_core.ops.workflow_fire import authority, headless, op

    run_id = "ask-20261217T181536-f7b44c"
    ledger.start(repo, run_id)
    entered, release = Event(), Event()
    replace = ledger._replace_run

    def pause(*args, **kwargs):
        entered.set()
        assert release.wait(2)
        replace(*args, **kwargs)

    monkeypatch.setattr(ledger, "_replace_run", pause)
    started = []
    monkeypatch.setattr(headless, "start", lambda script, **kw: started.append(kw["backend"]) or {})
    params = {"script_path": str(repo / "scratch" / "warp" / f"{run_id}.workflow.mjs")}
    principal = authority.Principal(SID, "em", {})
    route = {"version": 1, "session_id": SID, "provider": "codex"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        publication = pool.submit(ledger.bind_verified_route, repo, run_id, route)
        try:
            assert entered.wait(2)
            response = op._fire_authorized(params, repo, principal)
            assert response["refused"] == "routing-unresolved"
            assert started == []
        finally:
            release.set()
        publication.result(timeout=2)
    assert op._fire_authorized(params, repo, principal) == {}
    assert started == ["codex"]


def _inline_params(root, args, monkeypatch) -> dict:
    """The deferred mint's params with the spilled brief read back inline."""
    params = _deferred_params(root, args, monkeypatch)
    spill = params.pop("ask_brief_file")
    return {**params, "ask_brief": (root / spill).read_text(encoding="utf-8")}


def _mint(root, params, spill: bool = True) -> str:
    """Mint through the hook's inline emit, which records the params in a `defer-params-*.json` naming the run; `spill=False` drops that file."""
    result = _default_emit({**params, "target_root": root.as_posix(), "session_id": SID, "launcher_child": True}, root)
    assert result.get("ok", True) is not False, result
    run_id = result["run_id"]
    if not spill:
        for path in (root / "scratch" / "warp").glob("defer-params-*.json"):
            path.unlink()
    return run_id


def _run_dirs(root) -> set:
    return {p.name for p in (root / "state" / "warp").iterdir()}


def _lost(repo, run_id: str) -> str:
    """Overwrite the run script with one that lost the brief; the relative path."""
    rel = f"scratch/warp/{run_id}.workflow.mjs"
    (repo / rel).write_text("// brief lost\n", encoding="utf-8")
    return rel


def _call(repo, run_id: str, **extra):
    return minted_run._handler({"run_id": run_id, "action": rec.RECOMPOSE_ACTION, **extra}, repo)


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_initial_mint_and_sessionless_recompose_keep_the_same_route(repo, monkeypatch, provider):
    params = _inline_params(repo, ARGS, monkeypatch)
    route = {"version": 1, "session_id": SID, "provider": provider}
    submitted = SUBMITTED_EM_ROUTE.set(route)
    try:
        run_id = _mint(repo, params)
    finally:
        SUBMITTED_EM_ROUTE.reset(submitted)
    assert ledger.route_from_lineage(repo, run_id) == route

    rec.record(repo, SENTINEL)
    _lost(repo, run_id)
    out = _call(repo, run_id)
    assert out["ok"] and out["run_id"] == run_id, out
    assert ledger.route_from_lineage(repo, run_id) == route


def test_recompose_is_a_listed_action_named_by_the_record_module():
    assert minted_run.ACTION_RECOMPOSE == rec.RECOMPOSE_ACTION == "recompose"
    assert rec.RECOMPOSE_ACTION in minted_run.ACTIONS


def test_emit_refuses_conflicting_authority_before_replacing_a_bound_script(repo, monkeypatch):
    params = _inline_params(repo, ARGS, monkeypatch)
    run_id = _mint(repo, params)
    route = {"version": 1, "session_id": SID, "provider": "codex"}
    ledger.bind_verified_route(repo, run_id, route)
    script = repo / "scratch" / "warp" / f"{run_id}.workflow.mjs"
    before = script.read_bytes()
    submitted = SUBMITTED_EM_ROUTE.set({**route, "provider": "claude"})
    try:
        response = _dispatch_emit({**params, "preminted_run_id": run_id, "target_root": str(repo)}, repo)
    finally:
        SUBMITTED_EM_ROUTE.reset(submitted)
    assert response.get("refused") == "routing-unresolved", response
    assert script.read_bytes() == before
    assert ledger.route_from_lineage(repo, run_id) == route


def test_public_start_on_stale_refused_workflow_recomposes_the_retired_run(repo, monkeypatch):
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import halt_resume_record

    run_id = _mint(repo, _inline_params(repo, ARGS, monkeypatch))
    rec.record(repo, SENTINEL)
    script = f"scratch/warp/{run_id}.workflow.mjs"
    path = repo / script
    transcript = repo / "transcript.jsonl"
    transcript.write_text(json.dumps({"message": {"content": [
        {"type": "tool_result", "tool_use_id": "toolu_a", "is_error": True, "content": "refused"},
    ]}}) + "\n", encoding="utf-8")
    warp_live.record_submission(repo, run_id, session_id=SID, transcript_path=str(transcript),
                                script_path=script, sizing_rel=None, tool_use_id="toolu_a")
    assert warp_live.live_run_for_session(repo, SID) is None
    assert not run_token.is_live(repo, run_id)
    assert run_token._read_rec(repo, run_id, retired=True)
    path.with_name(path.name + ".emitted.json").write_text(json.dumps({"engine_sha": "a" * 40}), encoding="utf-8")
    monkeypatch.setattr(halt_resume_record, "engine_sha", lambda: "b" * 40)
    assert minted_run.script_emitted_under_other_engine(repo, script)
    before = _run_dirs(repo)
    answer = _call(repo, run_id, action="start")
    assert answer.get("ok") and answer["run_id"] == run_id and answer["action"] == "recompose", answer.get("refusal")
    assert _run_dirs(repo) == before
    assert run_token.admits(repo, run_id, run_token.escrowed(repo, run_id), script)


def test_recompose_carries_the_recorded_block_keeps_the_run_id_and_rebinds_the_token(repo, monkeypatch):
    params = _inline_params(repo, ARGS, monkeypatch)
    run_id = _mint(repo, params)
    rec.record(repo, SENTINEL)
    script_rel = _lost(repo, run_id)
    stale = run_token.escrowed(repo, run_id)
    before = _run_dirs(repo)
    out = _call(repo, run_id)
    assert out["ok"] is True and out["run_id"] == run_id and out["action"] == "recompose", out.get("refusal")
    assert _run_dirs(repo) == before
    assert SENTINEL in with_staged_prompts(repo, (repo / script_rel).read_text(encoding="utf-8"))
    fresh = run_token.escrowed(repo, run_id)
    assert fresh and fresh != stale
    assert run_token.admits(repo, run_id, fresh, script_rel)


def test_recompose_recomposes_from_the_deferred_params_file_naming_the_run(repo, monkeypatch):
    params = _inline_params(repo, ARGS, monkeypatch)
    run_id = _mint(repo, params)
    rec.record(repo, SENTINEL)
    for carry in (repo / "state" / "warp" / run_id).glob("*.carry.json"):
        carry.unlink()
    spill = {**{k: v for k, v in params.items() if k not in ("ask_brief", "_bind_chain_carry")}, "session_id": SID}
    (repo / "scratch" / "warp" / "defer-params-aaaaaaaaaaaa.json").write_text(
        json.dumps({**spill, "preminted_run_id": run_id}), encoding="utf-8")
    script_rel = _lost(repo, run_id)
    out = _call(repo, run_id)
    assert out["ok"] is True and out["run_id"] == run_id, out.get("refusal")
    assert SENTINEL in with_staged_prompts(repo, (repo / script_rel).read_text(encoding="utf-8"))


def test_recompose_refuses_a_claimed_token_naming_started_and_abandon(repo, monkeypatch):
    run_id = _mint(repo, _inline_params(repo, ARGS, monkeypatch))
    rec.record(repo, SENTINEL)
    script_rel = _lost(repo, run_id)
    token = run_token.escrowed(repo, run_id)
    assert run_token.redeem(repo, run_id, token, script_rel)
    out = _call(repo, run_id)
    assert out["ok"] is False and out["refusal"].startswith("run-started")
    assert '"action":"abandon"' in out["refusal"]
    assert (repo / script_rel).read_text(encoding="utf-8") == "// brief lost\n"


def test_recompose_refuses_a_spent_token(repo, monkeypatch):
    run_id = _mint(repo, _inline_params(repo, ARGS, monkeypatch))
    rec.record(repo, SENTINEL)
    script_rel = _lost(repo, run_id)
    token = run_token.escrowed(repo, run_id)
    assert run_token.redeem(repo, run_id, token, script_rel)
    run_token.consume(repo, run_id, landed={"sha": "abc123", "rows": [], "paths": []})
    out = _call(repo, run_id)
    assert out["ok"] is False and out["refusal"].startswith("run-started")


def test_recompose_with_no_recorded_body_refuses_naming_the_digest_and_record_missing(repo, monkeypatch):
    run_id = _mint(repo, _inline_params(repo, ARGS, monkeypatch))
    rec._record_path(repo, DIGEST).unlink(missing_ok=True)
    script_rel = _lost(repo, run_id)
    out = _call(repo, run_id)
    assert out["ok"] is False
    assert out["refusal"].startswith("record-missing") and DIGEST[:12] in out["refusal"]
    assert (repo / script_rel).read_text(encoding="utf-8") == "// brief lost\n"


def _no_digest_params(root, monkeypatch) -> dict:
    """Submission params for an ask carrying no EM context, so no `em_context_digest`."""
    from coordinator_core.ops.dispatch_emit.tests.test_deferred_em_context_arrival import _inline_params as _raw
    return dict(_raw(root, {"ask": "build it", "source": "relayed"}))


def test_recompose_with_no_em_context_digest_re_runs_the_emit_on_the_recorded_params(repo, monkeypatch):
    params = _no_digest_params(repo, monkeypatch)
    assert not params.get("em_context_digest")
    run_id = _mint(repo, params)
    stale = run_token.escrowed(repo, run_id)
    script_rel = _lost(repo, run_id)
    before = _run_dirs(repo)
    out = _call(repo, run_id)
    assert out["ok"] is True and out["run_id"] == run_id, out.get("refusal")
    assert _run_dirs(repo) == before
    assert (repo / script_rel).read_text(encoding="utf-8") != "// brief lost\n"
    fresh = run_token.escrowed(repo, run_id)
    assert fresh and fresh != stale
    assert run_token.admits(repo, run_id, fresh, script_rel)


def test_recompose_with_no_digest_still_refuses_a_claimed_token(repo, monkeypatch):
    run_id = _mint(repo, _no_digest_params(repo, monkeypatch))
    script_rel = _lost(repo, run_id)
    assert run_token.redeem(repo, run_id, run_token.escrowed(repo, run_id), script_rel)
    out = _call(repo, run_id)
    assert out["ok"] is False and out["refusal"].startswith("run-started")


def test_recompose_with_no_recorded_params_refuses(repo, monkeypatch):
    run_id = _mint(repo, _inline_params(repo, ARGS, monkeypatch), spill=False)
    rec.record(repo, SENTINEL)
    for carry in (repo / "state" / "warp" / run_id).glob("*.carry.json"):
        carry.unlink()
    out = _call(repo, run_id)
    assert out["ok"] is False and out["refusal"].startswith("params-unrecorded")


def test_recompose_dry_run_re_emits_nothing(repo, monkeypatch):
    run_id = _mint(repo, _inline_params(repo, ARGS, monkeypatch))
    rec.record(repo, SENTINEL)
    script_rel = _lost(repo, run_id)
    out = _call(repo, run_id, dry_run=True)
    assert out["ok"] is True and out["run_id"] == run_id and "dry-run" in out["note"]
    assert (repo / script_rel).read_text(encoding="utf-8") == "// brief lost\n"


def test_recompose_reads_a_crlf_ask_brief_file_by_its_raw_bytes(repo):
    run_id = "warp-2026-12-04-crlf-recompose-aaaaaa-20261204T000000-bbbbbb"
    rec.record(repo, SENTINEL)
    brief = b"line one\r\nline two\r\n"
    (repo / "scratch" / "warp").mkdir(parents=True, exist_ok=True)
    (repo / "scratch" / "warp" / "brief.md").write_bytes(brief)
    (repo / "scratch" / "warp" / "defer-params-cccccccccccc.json").write_text(
        json.dumps({"preminted_run_id": run_id, "em_context_digest": DIGEST,
                    "ask_brief_file": "scratch/warp/brief.md"}), encoding="utf-8")
    params, refusal = minted_run._recomposed_params(repo, run_id)
    assert refusal is None, refusal
    assert params["ask_brief"].startswith("line one\r\nline two")


def test_recompose_emit_exception_restores_the_prior_token_and_mints_none_over_the_stale_script(repo, monkeypatch):
    run_id = _mint(repo, _inline_params(repo, ARGS, monkeypatch))
    rec.record(repo, SENTINEL)
    script_rel = _lost(repo, run_id)
    prior = run_token.escrowed(repo, run_id)
    assert prior and run_token._present(repo, run_id)

    def _boom(*_a, **_k):
        raise RuntimeError("emit exploded")

    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.op._dispatch_emit", _boom)
    out = _call(repo, run_id)
    assert out["ok"] is False and out["refusal"].startswith("recompose-failed")
    assert "prior token is restored" in out["refusal"] and '"action":"recompose"' in out["refusal"]
    assert run_token._present(repo, run_id)
    assert run_token.escrowed(repo, run_id) == prior
    assert run_token.admits(repo, run_id, prior, script_rel)
    assert (repo / script_rel).read_text(encoding="utf-8") == "// brief lost\n"


def test_recompose_emit_error_reply_restores_the_prior_token(repo, monkeypatch):
    run_id = _mint(repo, _inline_params(repo, ARGS, monkeypatch))
    rec.record(repo, SENTINEL)
    script_rel = _lost(repo, run_id)
    prior = run_token.escrowed(repo, run_id)
    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.op._dispatch_emit",
                        lambda *_a, **_k: {"error": "emit-refused"})
    out = _call(repo, run_id)
    assert out["ok"] is False and out["refusal"].startswith("recompose-failed")
    assert run_token.escrowed(repo, run_id) == prior
    assert run_token.admits(repo, run_id, prior, script_rel)
