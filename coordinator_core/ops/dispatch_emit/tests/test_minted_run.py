"""dispatch.minted_run: start hands back fire_args, abandon halts and reaps; start refuses a run past minted, abandon refuses only a landed, closed, live or ambiguous run."""

from __future__ import annotations

import json
import os
import time

import pytest

from coordinator_core.ops.dispatch_emit import abandoned_runs, halted_run, minted_run, run_token

RUN = "ask-20261102T120000-abcdef"
DRIVER_B = "22222222-2222-4222-8222-222222222222"
DRIVER_C = "33333333-3333-4333-8333-333333333333"


def _repo(tmp_path, stage="minted", script=True):
    (tmp_path / ".git").mkdir(exist_ok=True)
    rdir = tmp_path / "state" / "warp" / RUN
    rdir.mkdir(parents=True)
    if stage is not None:
        (rdir / "run-stage.json").write_text(json.dumps({"stage": stage}), encoding="utf-8")
    if script:
        scr = tmp_path / "scratch" / "warp" / f"{RUN}.workflow.mjs"
        scr.parent.mkdir(parents=True)
        scr.write_text("// script\n", encoding="utf-8")
    return rdir


def _call(tmp_path, action, **extra):
    return minted_run._handler({"run_id": RUN, "action": action, **extra}, tmp_path)


def test_start_returns_fire_args_and_escrowed_token(tmp_path):
    _repo(tmp_path)
    token = run_token.mint(tmp_path, RUN, f"scratch/warp/{RUN}.workflow.mjs")
    assert run_token.escrow(tmp_path, RUN, token)
    out = _call(tmp_path, "start")
    assert out["ok"] is True and out["refusal"] is None
    run_rel = f"scratch/warp/{RUN}.workflow.mjs"
    assert out["fire_args"] is None
    assert out["run_script"] == run_rel
    assert out["script_path"] != run_rel and os.path.isabs(out["script_path"]) and "/scratch/warp/" in out["script_path"].replace("\\", "/")
    text = (tmp_path / out["script_path"]).read_text(encoding="utf-8")
    assert "Starts a minted run through the stage loop" in text and run_rel in text and token in text


def test_start_without_escrow_mints_a_token_bound_to_the_run_script(tmp_path):
    _repo(tmp_path)
    out = _call(tmp_path, "start")
    assert out["ok"] is True
    run_rel = f"scratch/warp/{RUN}.workflow.mjs"
    assert out["run_script"] == run_rel
    token = run_token.escrowed(tmp_path, RUN)
    assert token
    text = (tmp_path / out["script_path"]).read_text(encoding="utf-8")
    assert tmp_path.as_posix() in text and token in text
    assert run_token.admits(tmp_path, RUN, token, run_rel)
    assert not run_token.admits(tmp_path, RUN, token, "scratch/warp/other.workflow.mjs")


def test_a_second_start_reuses_the_minted_token(tmp_path):
    _repo(tmp_path)
    first = minted_run.start_args(tmp_path, RUN)["fire_args"]["runToken"]
    assert minted_run.start_args(tmp_path, RUN)["fire_args"]["runToken"] == first


def test_start_args_is_the_raw_run_script_reply(tmp_path):
    _repo(tmp_path)
    out = minted_run.start_args(tmp_path, RUN)
    assert out["fire_args"]["repoRoot"] == tmp_path.as_posix()
    assert run_token.TOKEN_RE.match(out["fire_args"]["runToken"])
    assert out["script_path"] == f"scratch/warp/{RUN}.workflow.mjs"


def test_a_predicate_start_args_neither_waits_nor_mints(tmp_path, monkeypatch):
    _repo(tmp_path)
    monkeypatch.setattr(minted_run.time, "sleep", lambda _s: (_ for _ in ()).throw(AssertionError("slept")))
    out = minted_run.start_args(tmp_path, RUN, wait=False, mint=False)
    assert out["fire_args"] == {"repoRoot": tmp_path.as_posix()}
    assert run_token.escrowed(tmp_path, RUN) is None
    (tmp_path / "scratch" / "warp" / f"{RUN}.workflow.mjs").unlink()
    assert minted_run.start_args(tmp_path, RUN, wait=False)["ok"] is False


def test_start_waits_for_an_emit_still_writing_the_script(tmp_path, monkeypatch):
    _repo(tmp_path, script=False)
    scr = tmp_path / "scratch" / "warp" / f"{RUN}.workflow.mjs"
    scr.parent.mkdir(parents=True)
    calls = []

    def land_on_second_poll(_secs):
        calls.append(1)
        if len(calls) == 2:
            scr.write_text("// script\n", encoding="utf-8")

    monkeypatch.setattr(minted_run.time, "sleep", land_on_second_poll)
    out = _call(tmp_path, "start")
    assert out["ok"] is True and len(calls) == 2


def test_a_script_that_never_lands_refuses_naming_retry_not_abandon_first(tmp_path, monkeypatch):
    _repo(tmp_path, script=False)
    monkeypatch.setattr(minted_run, "SCRIPT_WAIT_SECS", 0.0)
    out = _call(tmp_path, "start")
    assert out["ok"] is False
    assert out["refusal"].startswith(minted_run.REFUSAL_NO_SCRIPT)
    assert "retry the start" in out["refusal"]
    assert not out["refusal"].endswith("abandon the run instead")


def test_start_with_no_stage_file_is_allowed(tmp_path):
    _repo(tmp_path, stage=None)
    assert _call(tmp_path, "start")["ok"] is True


def test_start_refuses_when_the_script_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(minted_run, "SCRIPT_WAIT_SECS", 0.0)
    _repo(tmp_path, script=False)
    out = _call(tmp_path, "start")
    assert out["ok"] is False and out["fire_args"] is None
    assert out["refusal"].startswith(minted_run.REFUSAL_NO_SCRIPT)


def test_start_writes_nothing_into_the_run_dir(tmp_path):
    rdir = _repo(tmp_path)
    before = sorted(p.name for p in rdir.iterdir())
    _call(tmp_path, "start")
    assert sorted(p.name for p in rdir.iterdir()) == before


def test_start_fires_a_reader_holding_staged_twin_behind_a_reader_free_run_script(tmp_path):
    _repo(tmp_path)
    twin_rel = f"scratch/warp/{RUN}.staged-{'a' * 64}.workflow.mjs"
    (tmp_path / twin_rel).write_text("await workflow(args)\n", encoding="utf-8")
    out = _call(tmp_path, "start")
    assert out["ok"] is True
    assert os.path.isabs(out["script_path"]) and out["script_path"].replace("\\", "/").endswith(twin_rel)
    assert out["run_script"] == f"scratch/warp/{RUN}.workflow.mjs"


def _drivers(rdir):
    return json.loads((rdir / "run-stage.json").read_text(encoding="utf-8")).get("driver_session_ids")


def test_start_records_the_caller_as_a_driver_once(tmp_path):
    from coordinator_core.session.core import session_identity_override, warm_served_request

    rdir = _repo(tmp_path)
    with warm_served_request():
        with session_identity_override(DRIVER_B):
            assert _call(tmp_path, "start")["ok"] is True
            assert _call(tmp_path, "start")["ok"] is True
        assert _drivers(rdir) == [DRIVER_B]
        with session_identity_override(DRIVER_C):
            _call(tmp_path, "start")
    assert _drivers(rdir) == [DRIVER_B, DRIVER_C]
    assert json.loads((rdir / "run-stage.json").read_text(encoding="utf-8"))["stage"] == "minted"


def test_start_with_no_resolved_session_records_no_driver(tmp_path, monkeypatch):
    from coordinator_core.session.core import warm_served_request

    for var in ("CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "COORDINATOR_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "spawner-env")
    rdir = _repo(tmp_path)
    with warm_served_request():
        assert _call(tmp_path, "start")["ok"] is True
    assert _drivers(rdir) is None


def test_a_refused_start_records_no_driver(tmp_path):
    from coordinator_core.session.core import session_identity_override, warm_served_request

    rdir = _repo(tmp_path, script=False)
    with warm_served_request():
        with session_identity_override(DRIVER_B):
            assert _call(tmp_path, "start")["ok"] is False
    assert _drivers(rdir) is None


def _owned_stage(rdir, stage="staged"):
    (rdir / "run-stage.json").write_text(json.dumps({"stage": stage, "session_id": "owner-sess"}), encoding="utf-8")


def _owner_gone_witness(monkeypatch):
    """Positive death witness: the stage names an owning session and the liveness probe reads it dead."""
    from coordinator_core.warm import live_runs

    monkeypatch.setattr(live_runs, "_owner_live", lambda session_id, memo=None: False)


def test_start_refuses_a_staged_or_past_minted_run(tmp_path):
    rdir = _repo(tmp_path, stage="staged")
    out = _call(tmp_path, "start")
    assert out["ok"] is False and out["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)
    assert not (rdir / halted_run.HALTED_FILE).exists()


def test_abandon_accepts_a_quiescent_staged_run_whose_owner_is_admitted_and_gone(tmp_path, monkeypatch):
    rdir = _repo(tmp_path, stage="staged")
    _owned_stage(rdir)
    _owner_gone_witness(monkeypatch)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: False)
    monkeypatch.setattr(abandoned_runs, "_handler", lambda params, repo_root=None: {"ok": True, "skipped": []})
    out = _call(tmp_path, "abandon")
    assert out["ok"] is True and out["refusal"] is None
    assert halted_run._read(rdir)["halted"] == "abandoned"


def _a8a776_stage(rdir):
    (rdir / "run-stage.json").write_text(json.dumps({"stage": "staged", "started_at": "2026-12-15T15:19:00Z"}), encoding="utf-8")


def test_abandon_dry_run_admits_a_markerless_staged_fireless_run_without_stubbed_liveness(tmp_path):
    rdir = _repo(tmp_path, stage="staged")
    _a8a776_stage(rdir)
    out = _call(tmp_path, "abandon", dry_run=True)
    assert out["ok"] is True and out["refusal"] is None
    assert not (rdir / halted_run.HALTED_FILE).exists()


def test_abandon_writes_the_marker_for_a_markerless_staged_fireless_run(tmp_path, monkeypatch):
    rdir = _repo(tmp_path, stage="staged")
    _a8a776_stage(rdir)
    monkeypatch.setattr(abandoned_runs, "_handler", lambda params, repo_root=None: {"ok": True, "skipped": []})
    out = _call(tmp_path, "abandon")
    assert out["ok"] is True and out["refusal"] is None
    assert halted_run._read(rdir)["halted"] == "abandoned"


def test_abandon_dry_run_still_refuses_that_shape_while_a_fire_is_live(tmp_path, monkeypatch):
    rdir = _repo(tmp_path, stage="staged")
    _a8a776_stage(rdir)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: True)
    out = _call(tmp_path, "abandon", dry_run=True)
    assert out["ok"] is False and out["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)


def test_abandon_admits_a_staged_markerless_run_whose_launching_session_is_alive(tmp_path, monkeypatch):
    from coordinator_core.warm import live_runs

    rdir = _repo(tmp_path, stage="staged")
    _owned_stage(rdir)
    monkeypatch.setattr(live_runs, "_owner_live", lambda session_id, memo=None: True)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: False)
    monkeypatch.setattr(abandoned_runs, "_handler", lambda params, repo_root=None: {"ok": True, "skipped": []})
    out = _call(tmp_path, "abandon")
    assert out["ok"] is True and out["refusal"] is None
    assert halted_run._read(rdir)["halted"] == "abandoned"


def test_abandon_refuses_a_staged_run_whose_token_is_claimed(tmp_path, monkeypatch):
    rdir = _repo(tmp_path, stage="staged")
    _owned_stage(rdir)
    token = run_token.mint(tmp_path, RUN, f"scratch/warp/{RUN}.workflow.mjs")
    assert run_token.redeem(tmp_path, RUN, token, f"scratch/warp/{RUN}.workflow.mjs")
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: False)
    out = _call(tmp_path, "abandon")
    assert out["ok"] is False and out["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)
    assert not (rdir / halted_run.HALTED_FILE).exists()


def test_abandon_refuses_a_staged_run_with_a_live_fire_though_its_owner_is_gone(tmp_path, monkeypatch):
    rdir = _repo(tmp_path, stage="staged")
    _owned_stage(rdir)
    _owner_gone_witness(monkeypatch)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: True)
    out = _call(tmp_path, "abandon")
    assert out["ok"] is False and out["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)
    assert not (rdir / halted_run.HALTED_FILE).exists()


def test_abandon_refuses_a_run_whose_stage_reads_landed(tmp_path):
    rdir = _repo(tmp_path, stage="landed")
    out = _call(tmp_path, "abandon")
    assert out["ok"] is False and out["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)
    assert not (rdir / halted_run.HALTED_FILE).exists()


def _minted_stage_refire(tmp_path, monkeypatch, halted=None, live_fire=False):
    """A re-minted refire: stage minted, no staged_at, the refiring EM's session live, optional halt marker."""
    from coordinator_core.warm import live_runs

    rdir = _repo(tmp_path)
    (rdir / "run-stage.json").write_text(json.dumps({"stage": "minted", "session_id": "em-sess"}), encoding="utf-8")
    if halted:
        (rdir / halted_run.HALTED_FILE).write_text(json.dumps({"status": "halted", "halted": halted}), encoding="utf-8")
    monkeypatch.setattr(live_runs, "_owner_live", lambda session_id, memo=None: True)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: live_fire)
    monkeypatch.setattr(abandoned_runs, "_handler", lambda params, repo_root=None: {"ok": True, "skipped": []})
    return rdir


def test_minted_stage_unmarked_run_with_live_owner_starts_and_abandons(tmp_path, monkeypatch):
    _minted_stage_refire(tmp_path, monkeypatch)
    assert _call(tmp_path, "start")["refusal"] is None
    assert _call(tmp_path, "abandon")["refusal"] is None


@pytest.mark.parametrize("halt", ["emit_refused", "run_failed", "minted, not started: x"])
def test_minted_stage_halt_marked_run_with_live_owner_abandons(tmp_path, monkeypatch, halt):
    rdir = _minted_stage_refire(tmp_path, monkeypatch, halted=halt)
    out = _call(tmp_path, "abandon")
    assert out["ok"] is True and out["refusal"] is None
    assert halted_run._read(rdir)["halted"] == "abandoned"


def test_minted_stage_live_fire_twin_still_refuses_abandon(tmp_path, monkeypatch):
    rdir = _minted_stage_refire(tmp_path, monkeypatch, halted="emit_refused", live_fire=True)
    out = _call(tmp_path, "abandon")
    assert out["ok"] is False and out["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)
    assert halted_run._read(rdir)["halted"] == "emit_refused"


def test_minted_stage_closed_marker_still_refuses_abandon(tmp_path, monkeypatch):
    rdir = _minted_stage_refire(tmp_path, monkeypatch)
    (rdir / halted_run.HALTED_FILE).write_text(json.dumps({"status": halted_run.STATUS_CLOSED}), encoding="utf-8")
    out = _call(tmp_path, "abandon")
    assert out["ok"] is False and out["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)


def test_start_refuses_a_halt_marked_run_and_abandon_admits_it(tmp_path, monkeypatch):
    rdir = _repo(tmp_path)
    (rdir / halted_run.HALTED_FILE).write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    monkeypatch.setattr(abandoned_runs, "_handler", lambda params, repo_root=None: {"ok": True, "skipped": []})
    assert _call(tmp_path, "start")["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)
    out = _call(tmp_path, "abandon")
    assert out["ok"] is True and out["refusal"] is None
    marker = json.loads((rdir / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    assert marker["reason"] == minted_run.ABANDON_REASON


def _halt(rdir, halted, stage_extra=None):
    (rdir / halted_run.HALTED_FILE).write_text(json.dumps({"status": "halted", "halted": halted}), encoding="utf-8")
    stage = {"stage": "halted", **(stage_extra or {})}
    (rdir / "run-stage.json").write_text(json.dumps(stage), encoding="utf-8")


def test_start_admits_a_run_halted_as_minted_not_started(tmp_path):
    rdir = _repo(tmp_path)
    _halt(rdir, "minted, not started: dispatch.minted_run start " + RUN + " (no receipt)")
    out = _call(tmp_path, "start")
    assert out["ok"] is True and "/scratch/warp/" in out["script_path"].replace("\\", "/")
    assert (rdir / halted_run.HALTED_FILE).exists()


def test_abandon_admits_a_run_halted_as_minted_not_started(tmp_path, monkeypatch):
    rdir = _repo(tmp_path)
    _halt(rdir, "minted, not started: x")
    monkeypatch.setattr(abandoned_runs, "_handler", lambda params, repo_root=None: {"ok": True, "skipped": []})
    assert _call(tmp_path, "abandon")["ok"] is True
    marker = json.loads((rdir / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    assert marker["halted"] == "abandoned"


def test_start_refuses_minted_not_started_that_was_staged(tmp_path):
    rdir = _repo(tmp_path)
    _halt(rdir, "minted, not started: x", {"staged_at": "2026-11-15T00:00:00Z"})
    assert _call(tmp_path, "start")["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)


def test_start_refuses_other_halts_at_minted(tmp_path):
    rdir = _repo(tmp_path)
    _halt(rdir, "emit_refused")
    assert _call(tmp_path, "start")["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)


def test_unknown_run_is_a_named_refusal(tmp_path):
    (tmp_path / ".git").mkdir()
    out = minted_run._handler({"run_id": "nope", "action": "start"}, tmp_path)
    assert out["ok"] is False and out["refusal"].startswith(minted_run.REFUSAL_NOT_FOUND)


def test_abandon_clears_a_token_with_no_run_dir(tmp_path):
    (tmp_path / ".git").mkdir()
    token = run_token.mint(tmp_path, RUN, f"scratch/warp/{RUN}.workflow.mjs")
    assert run_token.escrow(tmp_path, RUN, token)
    assert run_token.is_live(tmp_path, RUN)
    out = _call(tmp_path, "abandon")
    assert out["ok"] is True and out["refusal"] is None
    assert not run_token.is_live(tmp_path, RUN)
    assert run_token._read_rec(tmp_path, RUN, escrow=True) is None
    assert not (tmp_path / "state" / "warp" / RUN).exists()
    assert _call(tmp_path, "abandon")["refusal"].startswith(minted_run.REFUSAL_NOT_FOUND)


def test_start_on_a_token_with_no_run_dir_names_never_created_and_the_refire(tmp_path):
    (tmp_path / ".git").mkdir()
    run_token.mint(tmp_path, RUN, f"scratch/warp/{RUN}.workflow.mjs")
    out = _call(tmp_path, "start")
    assert out["ok"] is False and out["cause"] == minted_run.CAUSE_NEVER_CREATED
    assert out["refusal"].startswith(minted_run.REFUSAL_NEVER_CREATED)
    assert not out["refusal"].startswith(minted_run.REFUSAL_NOT_FOUND)
    assert f'"preminted_run_id": "{RUN}"' in out["refusal"] and '"action":"abandon"' in out["refusal"]
    assert run_token.is_live(tmp_path, RUN)


def test_start_on_an_escrowed_token_with_no_run_dir_is_never_created(tmp_path):
    (tmp_path / ".git").mkdir()
    token = run_token.mint(tmp_path, RUN, f"scratch/warp/{RUN}.workflow.mjs")
    assert run_token.escrow(tmp_path, RUN, token)
    assert _call(tmp_path, "start")["cause"] == minted_run.CAUSE_NEVER_CREATED


def test_start_on_an_id_with_no_token_and_no_dir_stays_run_not_found(tmp_path):
    (tmp_path / ".git").mkdir()
    out = _call(tmp_path, "start")
    assert out["refusal"].startswith(minted_run.REFUSAL_NOT_FOUND) and "cause" not in out


def test_start_once_the_emit_lands_the_dir_starts_the_run(tmp_path):
    (tmp_path / ".git").mkdir()
    token = run_token.mint(tmp_path, RUN, f"scratch/warp/{RUN}.workflow.mjs")
    assert run_token.escrow(tmp_path, RUN, token)
    assert _call(tmp_path, "start")["cause"] == minted_run.CAUSE_NEVER_CREATED
    _repo(tmp_path)
    out = _call(tmp_path, "start")
    assert out["ok"] is True and out["run_script"] == f"scratch/warp/{RUN}.workflow.mjs"


def test_abandon_dry_run_keeps_a_dirless_token(tmp_path):
    (tmp_path / ".git").mkdir()
    run_token.mint(tmp_path, RUN, f"scratch/warp/{RUN}.workflow.mjs")
    assert _call(tmp_path, "abandon", dry_run=True)["ok"] is True
    assert run_token.is_live(tmp_path, RUN)


def test_abandon_with_neither_token_nor_dir_refuses(tmp_path):
    (tmp_path / ".git").mkdir()
    assert _call(tmp_path, "abandon")["refusal"].startswith(minted_run.REFUSAL_NOT_FOUND)


def test_start_given_the_common_dir_key_finds_the_run_from_another_cwd(tmp_path, monkeypatch):
    """The engine hands a common_dir-scoped op `<repo>/.git`, not the worktree root; cwd is elsewhere."""
    from coordinator_core.ipc import resolve_op_repo_key

    _repo(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    key = resolve_op_repo_key(minted_run.OP_NAME, tmp_path)
    out = minted_run._handler({"run_id": RUN, "action": "start"}, key)
    assert out["ok"] is True, out
    assert out["run_script"] == f"scratch/warp/{RUN}.workflow.mjs"
    assert out["script_path"] != out["run_script"] and (tmp_path / out["script_path"]).is_file()


def test_unknown_run_is_still_refused_given_the_common_dir_key(tmp_path):
    from coordinator_core.ipc import resolve_op_repo_key

    (tmp_path / ".git").mkdir()
    key = resolve_op_repo_key(minted_run.OP_NAME, tmp_path)
    out = minted_run._handler({"run_id": "nope", "action": "start"}, key)
    assert out["ok"] is False and out["refusal"].startswith(minted_run.REFUSAL_NOT_FOUND)


def test_bad_params_are_named_refusals(tmp_path):
    assert minted_run._handler({"run_id": RUN, "action": "x"}, tmp_path)["refusal"].startswith(minted_run.REFUSAL_BAD_PARAMS)
    assert minted_run._handler({"run_id": "../x", "action": "start"}, tmp_path)["refusal"].startswith(minted_run.REFUSAL_BAD_PARAMS)
    assert minted_run._handler({"run_id": RUN, "action": "start"}, None)["refusal"].startswith(minted_run.REFUSAL_NO_REPO)


def test_abandon_halts_discards_token_and_reaps_only_this_run(tmp_path, monkeypatch):
    rdir = _repo(tmp_path)
    run_token.mint(tmp_path, RUN, f"scratch/warp/{RUN}.workflow.mjs")
    seen = []

    def fake_reap(params, repo_root=None):
        seen.append((params, repo_root))
        return {"ok": True, "reaped": [RUN], "skipped": [], "committed_sha": "a" * 40}

    monkeypatch.setattr(abandoned_runs, "_handler", fake_reap)
    out = _call(tmp_path, "abandon")
    assert out["ok"] is True and out["landed_sha"] == "a" * 40
    assert seen == [({"run_ids": [RUN]}, tmp_path)]
    marker = json.loads((rdir / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    assert marker["status"] == "halted" and marker["reason"] == minted_run.ABANDON_REASON
    assert not run_token.is_live(tmp_path, RUN)
    assert not minted_run.is_minted_only(rdir)
    assert _call(tmp_path, "start")["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)


def test_abandon_the_reap_marker_is_what_the_reaper_reads(tmp_path):
    rdir = _repo(tmp_path)
    old = time.time() - abandoned_runs.QUIET_SECONDS - 5
    _call(tmp_path, "abandon", dry_run=True)
    assert not (rdir / halted_run.HALTED_FILE).exists()
    halted_run.write_halt_marker(rdir, halted="abandoned", sizing_rel=None, reason=minted_run.ABANDON_REASON)
    assert abandoned_runs._halt_marked(tmp_path, RUN) is True
    got = abandoned_runs.abandoned_run_ids(
        {f"state/warp/{RUN}/{halted_run.HALTED_FILE}"}, set(), "state/warp", {RUN: old}, time.time(), halted={RUN},
    )
    assert got == [RUN]


def test_abandon_dry_run_writes_nothing(tmp_path, monkeypatch):
    rdir = _repo(tmp_path)
    monkeypatch.setattr(abandoned_runs, "_handler", lambda *a, **k: (_ for _ in ()).throw(AssertionError("reaped")))
    out = _call(tmp_path, "abandon", dry_run=True)
    assert out["ok"] is True and out["landed_sha"] is None
    assert not (rdir / halted_run.HALTED_FILE).exists()


def test_abandon_reports_a_skipped_reap_without_failing(tmp_path, monkeypatch):
    _repo(tmp_path)
    monkeypatch.setattr(
        abandoned_runs, "_handler",
        lambda p, r=None: {"ok": True, "reaped": [], "skipped": [{"run_id": RUN, "reason": "live-or-recent"}], "committed_sha": None},
    )
    out = _call(tmp_path, "abandon")
    assert out["ok"] is True and out["landed_sha"] is None
    assert "live-or-recent" in out["note"]


def test_abandon_surfaces_a_failed_reap(tmp_path, monkeypatch):
    _repo(tmp_path)
    monkeypatch.setattr(abandoned_runs, "_handler", lambda p, r=None: {"ok": False, "error": "git status failed"})
    out = _call(tmp_path, "abandon")
    assert out["ok"] is False and out["refusal"].startswith(minted_run.REFUSAL_REAP_FAILED)


def test_start_process_time_is_under_the_brightline(tmp_path):
    _repo(tmp_path)
    t0 = time.process_time()
    _call(tmp_path, "start")
    assert time.process_time() - t0 < 0.5


CHILD = "warp-2026-11-02-some-plan-abcdef-20261102T120500-123456"


def _child(tmp_path, chain_parent=RUN, stage="executing", session="sess-1"):
    cdir = tmp_path / "state" / "warp" / CHILD
    cdir.mkdir(parents=True)
    (cdir / "run.json").write_text(json.dumps({"chain_parent": chain_parent}), encoding="utf-8")
    (cdir / "run-stage.json").write_text(json.dumps({"stage": stage, "session_id": session}), encoding="utf-8")


def _owner(monkeypatch, live):
    from coordinator_core.warm import live_runs

    monkeypatch.setattr(live_runs, "_owner_live", lambda sid, memo=None: live)


def test_abandon_refuses_naming_a_live_chained_child_and_writes_nothing(tmp_path, monkeypatch):
    rdir = _repo(tmp_path)
    _child(tmp_path)
    _owner(monkeypatch, True)
    monkeypatch.setattr(abandoned_runs, "_handler", lambda *a, **k: (_ for _ in ()).throw(AssertionError("reaped")))
    run_token.mint(tmp_path, RUN, f"scratch/warp/{RUN}.workflow.mjs")
    for extra in ({}, {"dry_run": True}):
        out = _call(tmp_path, "abandon", **extra)
        assert out["ok"] is False and out["refusal"].startswith(minted_run.REFUSAL_CHILD_LIVE) and CHILD in out["refusal"]
    assert not (rdir / halted_run.HALTED_FILE).exists()
    assert run_token.is_live(tmp_path, RUN)


def test_abandon_proceeds_past_a_dead_terminal_or_foreign_child(tmp_path, monkeypatch):
    _repo(tmp_path)
    monkeypatch.setattr(abandoned_runs, "_handler", lambda p, r=None: {"ok": True, "skipped": [], "committed_sha": "b" * 40})
    _child(tmp_path)
    _owner(monkeypatch, False)
    assert _call(tmp_path, "abandon", dry_run=True)["ok"] is True
    _owner(monkeypatch, True)
    stage_file = tmp_path / "state" / "warp" / CHILD / "run-stage.json"
    stage_file.write_text(json.dumps({"stage": "halted", "session_id": "s"}), encoding="utf-8")
    assert _call(tmp_path, "abandon", dry_run=True)["ok"] is True
    stage_file.write_text(json.dumps({"stage": "executing", "session_id": "s"}), encoding="utf-8")
    (tmp_path / "state" / "warp" / CHILD / "run.json").write_text(json.dumps({"chain_parent": "ask-other-abcdef"}), encoding="utf-8")
    minted_run._CHAIN_PARENT_CACHE.clear()
    assert _call(tmp_path, "abandon")["ok"] is True


def test_abandon_with_no_child_is_unchanged(tmp_path, monkeypatch):
    _repo(tmp_path)
    monkeypatch.setattr(abandoned_runs, "_handler", lambda p, r=None: {"ok": True, "skipped": [], "committed_sha": "c" * 40})
    assert minted_run.live_chained_child(tmp_path, RUN) is None
    assert _call(tmp_path, "abandon")["landed_sha"] == "c" * 40


def test_live_chained_child_is_found_when_its_id_omits_the_ask_hash(tmp_path, monkeypatch):
    _repo(tmp_path)
    other = "warp-2026-11-03-no-hash-here-20261103T010101-111111"
    (tmp_path / "state" / "warp" / other).mkdir(parents=True)
    (tmp_path / "state" / "warp" / other / "run.json").write_text(json.dumps({"chain_parent": RUN}), encoding="utf-8")
    (tmp_path / "state" / "warp" / other / "run-stage.json").write_text(json.dumps({"stage": "executing", "session_id": "s"}), encoding="utf-8")
    _owner(monkeypatch, True)
    assert minted_run.live_chained_child(tmp_path, RUN) == other


def test_the_script_wait_fits_inside_the_op_invocation_budget():
    from coordinator_core import ipc

    assert minted_run.SCRIPT_WAIT_SECS < ipc._timeout_for(minted_run.OP_NAME)


SIZING = "state/sizings/2026-11/2026-11-28-halted-thing.yaml"
WARP_RUN = "warp-2026-11-28-halted-thing-20261128T120000-abcdef"


def _failed_run(tmp_path, monkeypatch):
    monkeypatch.setattr(halted_run, "_schedule_resume_build", lambda *_a, **_k: None)
    monkeypatch.setattr(halted_run, "find_split_trees", lambda *_a, **_k: [])
    (tmp_path / ".git").mkdir(exist_ok=True)
    rdir = tmp_path / "state" / "warp" / WARP_RUN
    rdir.mkdir(parents=True)
    scr = tmp_path / "scratch" / "warp" / f"{WARP_RUN}.workflow.mjs"
    scr.parent.mkdir(parents=True)
    scr.write_text("// script\n", encoding="utf-8")
    halted_run.write_halt_marker(rdir, halted="run_failed", sizing_rel=SIZING, reason="fire failed: script-missing")
    return rdir


def test_start_by_sizing_starts_the_halted_run_that_failed_before_staging(tmp_path, monkeypatch):
    rdir = _failed_run(tmp_path, monkeypatch)
    out = minted_run._handler({"sizing": SIZING, "action": "start"}, tmp_path)
    assert out["ok"] is True and out["run_id"] == WARP_RUN
    assert out["run_script"] == f"scratch/warp/{WARP_RUN}.workflow.mjs"
    assert (rdir / halted_run.HALTED_FILE).exists()


def test_start_by_sizing_refuses_a_run_that_failed_after_staging(tmp_path, monkeypatch):
    rdir = _failed_run(tmp_path, monkeypatch)
    (rdir / "run-stage.json").write_text(json.dumps({"stage": "halted", "staged_at": "2026-11-28T00:00:00Z"}), encoding="utf-8")
    out = minted_run._handler({"sizing": SIZING, "action": "start"}, tmp_path)
    assert out["ok"] is False and out["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)


def test_a_sizing_with_no_halted_run_refuses_run_not_found(tmp_path):
    (tmp_path / ".git").mkdir()
    out = minted_run._handler({"sizing": SIZING, "action": "start"}, tmp_path)
    assert out["ok"] is False and out["refusal"].startswith(minted_run.REFUSAL_NOT_FOUND)


def test_abandon_by_sizing_writes_the_sizing_into_the_marker(tmp_path, monkeypatch):
    rdir = _failed_run(tmp_path, monkeypatch)
    monkeypatch.setattr(abandoned_runs, "_handler", lambda params, repo_root=None: {"ok": True, "skipped": [], "committed_sha": None})
    out = minted_run._handler({"sizing": SIZING, "action": "abandon"}, tmp_path)
    assert out["ok"] is True and out["run_id"] == WARP_RUN
    marker = json.loads((rdir / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    assert marker["halted"] == "abandoned" and marker["sizing_rel"] == SIZING


def test_an_ambiguous_sizing_refuses_naming_the_candidate_runs(tmp_path, monkeypatch):
    rdir = _failed_run(tmp_path, monkeypatch)
    other = "warp-2026-11-28-halted-thing-20261128T130000-fedcba"

    def _ambiguous(*_a, **_k):
        raise halted_run.AmbiguousHaltedRuns(SIZING, (WARP_RUN, other))

    monkeypatch.setattr(halted_run, "halted_run_to_resume", _ambiguous)
    out = minted_run._handler({"sizing": SIZING, "action": "abandon"}, tmp_path)
    assert out["ok"] is False and out["refusal"].startswith(minted_run.REFUSAL_BAD_PARAMS)
    assert WARP_RUN in out["refusal"] and other in out["refusal"]
    assert json.loads((rdir / halted_run.HALTED_FILE).read_text(encoding="utf-8"))["halted"] == "run_failed"


def test_emit_live_refuses_a_live_pid_record_older_than_max_age_and_keeps_a_young_one(tmp_path):
    import os

    run_id = RUN
    (tmp_path / ".git").mkdir(exist_ok=True)
    with minted_run.emit_scope(tmp_path, run_id):
        assert minted_run.emit_live(tmp_path, run_id) is True
        record = minted_run._emit_record_path(tmp_path, run_id)
        old = time.time() - minted_run._EMIT_RECORD_MAX_AGE_SECS - 60
        os.utime(record, (old, old))
        assert minted_run.emit_live(tmp_path, run_id) is False
        assert not record.exists()


REFIRE_SIZING = "state/sizings/2026-11/2026-11-02-refire-thing.yaml"


def _refire_closed_run(tmp_path, staged=True, status=None):
    from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage_at

    rdir = _repo(tmp_path, stage=None)
    halted_run.write_halt_marker(rdir, halted="x", sizing_rel=REFIRE_SIZING)
    if status == "landed":
        marker = json.loads((rdir / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
        halted_run._write(rdir, {**marker, "status": halted_run.STATUS_LANDED})
    else:
        assert halted_run.mark_superseded_by_refire(rdir, prior_engine=None, engine="b" * 40, at="t", successor=None) is True
    if staged:
        write_run_stage_at(rdir, "staged")
    else:
        (rdir / "run-stage.json").write_text(json.dumps({"stage": "halted"}), encoding="utf-8")
    return rdir


def test_start_revives_a_staged_successorless_refire_close_and_names_the_refire(tmp_path, monkeypatch):
    monkeypatch.setattr(minted_run, "_native_caller", lambda: True)
    rdir = _refire_closed_run(tmp_path)
    out = _call(tmp_path, "start")
    assert out["ok"] is True and out["refusal"] is None
    assert out["fire_args"] is None and "script_path" not in out
    assert out["next_action"]["kind"] == "engine-ask-refire" and out["next_action"]["sizing"] == REFIRE_SIZING
    assert REFIRE_SIZING in out["next_action"]["command"] and "coordinator:engine-ask" in out["next_action"]["command"]
    assert halted_run._read(rdir)["status"] == halted_run.STATUS_HALTED
    assert not run_token.is_live(tmp_path, RUN)


def test_start_still_refuses_a_never_staged_successorless_close(tmp_path):
    rdir = _refire_closed_run(tmp_path, staged=False)
    assert _call(tmp_path, "start")["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)
    assert halted_run._read(rdir)["status"] == halted_run.STATUS_SUPERSEDED


def test_abandon_admits_a_staged_successorless_refire_close(tmp_path, monkeypatch):
    rdir = _refire_closed_run(tmp_path)
    monkeypatch.setattr(abandoned_runs, "_handler", lambda params, repo_root=None: {"ok": True, "skipped": []})
    out = _call(tmp_path, "abandon")
    assert out["ok"] is True and out["refusal"] is None
    marker = halted_run._read(rdir)
    assert marker["halted"] == "abandoned" and marker["sizing_rel"] == REFIRE_SIZING


def test_abandon_dry_run_of_a_refire_close_writes_nothing(tmp_path):
    rdir = _refire_closed_run(tmp_path)
    before = (rdir / halted_run.HALTED_FILE).read_text(encoding="utf-8")
    assert _call(tmp_path, "abandon", dry_run=True)["ok"] is True
    assert (rdir / halted_run.HALTED_FILE).read_text(encoding="utf-8") == before


def test_abandon_refuses_a_landed_run(tmp_path):
    rdir = _refire_closed_run(tmp_path, status="landed")
    assert _call(tmp_path, "abandon")["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)
    assert halted_run._read(rdir)["status"] == halted_run.STATUS_LANDED


def test_abandon_refuses_a_closed_run(tmp_path):
    rdir = _repo(tmp_path, stage="staged")
    halted_run.write_halt_marker(rdir, halted="x", sizing_rel=REFIRE_SIZING)
    halted_run._write(rdir, {**halted_run._read(rdir), "status": halted_run.STATUS_CLOSED})
    assert _call(tmp_path, "abandon")["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)
    assert halted_run._read(rdir)["status"] == halted_run.STATUS_CLOSED


@pytest.mark.parametrize("closed", [False, True])
def test_abandon_refuses_a_live_owned_run(tmp_path, monkeypatch, closed):
    rdir = _refire_closed_run(tmp_path) if closed else _repo(tmp_path, stage="staged")
    if not closed:
        halted_run.write_halt_marker(rdir, halted="x", sizing_rel=REFIRE_SIZING)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: True)
    out = _call(tmp_path, "abandon")
    assert out["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)
    assert halted_run._read(rdir).get("halted") != "abandoned"


def test_abandon_refuses_a_staged_run_whose_liveness_is_ambiguous(tmp_path, monkeypatch):
    """Staged, no owner holding, but a live fire reads on the run: abandon refuses; once the fire is gone it is accepted."""
    rdir = _repo(tmp_path, stage="staged")
    halted_run.write_halt_marker(rdir, halted="x", sizing_rel=REFIRE_SIZING)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: True)
    out = _call(tmp_path, "abandon")
    assert out["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)
    assert halted_run._read(rdir).get("halted") != "abandoned"
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: False)
    monkeypatch.setattr(abandoned_runs, "_handler", lambda params, repo_root=None: {"ok": True, "skipped": []})
    assert _call(tmp_path, "abandon")["refusal"] is None


def test_abandon_recovers_a_run_wedged_with_a_resumed_marker_and_a_halted_stage(tmp_path, monkeypatch):
    """Marker status `resumed`, stage `halted`, no live fire: start refuses, abandon is accepted and halts the run."""
    rdir = _repo(tmp_path, stage="halted")
    (rdir / halted_run.HALTED_FILE).write_text(
        json.dumps({"status": halted_run.STATUS_RESUMED, "halted": "run_failed: composed-script over-cap"}), encoding="utf-8")
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: False)
    monkeypatch.setattr(abandoned_runs, "_handler", lambda params, repo_root=None: {"ok": True, "skipped": []})
    assert _call(tmp_path, "start")["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)
    out = _call(tmp_path, "abandon")
    assert out["ok"] is True and out["refusal"] is None
    assert halted_run._read(rdir)["halted"] == "abandoned"


@pytest.mark.parametrize("name,source", [("ask.md", "pm"), ("relayed-ask.md", "relayed")])
def test_recorded_emit_params_without_a_spill_carry_the_source_the_run_dir_stamps(tmp_path, name, source):
    rdir = _repo(tmp_path)
    (rdir / "x.carry.json").write_text(json.dumps({"target_root": str(tmp_path)}), encoding="utf-8")
    (rdir / name).write_text("the ask words\n", encoding="utf-8")
    params = minted_run._recorded_emit_params(tmp_path, RUN)
    assert params["ask"] == "the ask words" and params["ask_source"] == source


def test_recorded_emit_params_without_a_spill_or_ask_file_record_nothing(tmp_path):
    rdir = _repo(tmp_path)
    (rdir / "x.carry.json").write_text(json.dumps({"target_root": str(tmp_path)}), encoding="utf-8")
    assert minted_run._recorded_emit_params(tmp_path, RUN) is None


def _stamp_receipt(tmp_path, **fields):
    scr = tmp_path / "scratch" / "warp" / f"{RUN}.workflow.mjs"
    (scr.parent / (scr.name + ".emitted.json")).write_text(json.dumps(fields), encoding="utf-8")


@pytest.fixture
def running_engine(monkeypatch):
    from coordinator_core.ops.dispatch_emit import halt_resume_record

    monkeypatch.setattr(halt_resume_record, "engine_sha", lambda: "b" * 40)


@pytest.mark.parametrize("fields", [{"engine_sha": "a" * 40}, {"script_sha256": "x"}])
def test_start_args_refuses_a_script_emitted_under_another_or_no_engine(tmp_path, running_engine, fields):
    _repo(tmp_path)
    _stamp_receipt(tmp_path, **fields)
    out = minted_run.start_args(tmp_path, RUN)
    assert out["ok"] is False
    assert out["refusal"].startswith(minted_run.REFUSAL_STALE_ENGINE) and '"action":"recompose"' in out["refusal"]
    assert run_token.escrowed(tmp_path, RUN) is None


def test_start_args_starts_a_script_emitted_under_the_running_engine_or_without_receipt(tmp_path, running_engine):
    _repo(tmp_path)
    assert minted_run.start_args(tmp_path, RUN)["ok"] is True
    _stamp_receipt(tmp_path, engine_sha="b" * 40)
    assert minted_run.start_args(tmp_path, RUN)["ok"] is True


def test_start_of_a_stale_script_recomposes_instead_of_starting_it(tmp_path, running_engine, monkeypatch):
    _repo(tmp_path)
    _stamp_receipt(tmp_path, engine_sha="a" * 40)
    seen = []
    monkeypatch.setattr(minted_run, "_recompose", lambda root, rid, dry: seen.append(rid) or minted_run.reply(rid, "recompose"))
    out = _call(tmp_path, "start")
    assert seen == [RUN] and out["action"] == "recompose"
    assert run_token.escrowed(tmp_path, RUN) is None


def test_direct_start_does_not_start_a_stale_script(tmp_path, running_engine):
    from coordinator_core.hooks import submit_engine_ask as hook

    _repo(tmp_path)
    _stamp_receipt(tmp_path, engine_sha="a" * 40)
    assert hook._direct_start(tmp_path, RUN, time.monotonic() + 5) is None


def _superseded_run(tmp_path, evidence):
    from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage_at

    rdir = _repo(tmp_path, stage=None)
    halted_run.write_halt_marker(rdir, halted="run_failed", sizing_rel=REFIRE_SIZING)
    extra = {halted_run.SUPERSEDED_EVIDENCE_FIELD: evidence} if evidence else {}
    halted_run._write(rdir, {**halted_run._read(rdir), "status": halted_run.STATUS_SUPERSEDED, **extra})
    write_run_stage_at(rdir, "halted")
    return rdir


def _quiet_abandon(monkeypatch):
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: False)
    monkeypatch.setattr(abandoned_runs, "_handler", lambda params, repo_root=None: {"ok": True, "skipped": []})


def test_abandon_admits_a_superseded_run_that_carries_no_refire_evidence(tmp_path, monkeypatch):
    rdir = _superseded_run(tmp_path, None)
    _quiet_abandon(monkeypatch)
    out = _call(tmp_path, "abandon")
    assert out["ok"] is True and out["refusal"] is None
    assert halted_run._read(rdir)["halted"] == "abandoned"


def test_abandon_admits_a_superseded_run_whose_successor_is_itself(tmp_path, monkeypatch):
    evidence = {"kind": halted_run.SUPERSEDED_BY_REFIRE, "at": "t", "kept_credit": False, "prior_status": "halted", "successor": RUN}
    rdir = _superseded_run(tmp_path, evidence)
    _quiet_abandon(monkeypatch)
    out = _call(tmp_path, "abandon")
    assert out["ok"] is True and out["refusal"] is None
    assert halted_run._read(rdir)["halted"] == "abandoned"


def test_abandoning_a_superseded_predecessor_leaves_its_successor_untouched(tmp_path, monkeypatch):
    successor = "ask-20261102T130000-fedcba"
    evidence = {"kind": halted_run.SUPERSEDED_BY_REFIRE, "at": "t", "kept_credit": False, "prior_status": "halted", "successor": successor}
    _superseded_run(tmp_path, evidence)
    sdir = tmp_path / "state" / "warp" / successor
    sdir.mkdir(parents=True)
    halted_run.write_halt_marker(sdir, halted="run_failed", sizing_rel=REFIRE_SIZING)
    token = run_token.mint(tmp_path, successor, f"scratch/warp/{successor}.workflow.mjs")
    before = {p.name: p.read_bytes() for p in sdir.iterdir()}
    _quiet_abandon(monkeypatch)
    out = _call(tmp_path, "abandon")
    assert out["ok"] is True and out["refusal"] is None
    assert {p.name: p.read_bytes() for p in sdir.iterdir()} == before
    assert token and run_token.is_live(tmp_path, successor)


def test_abandon_still_refuses_a_superseded_run_while_a_fire_is_live(tmp_path, monkeypatch):
    rdir = _superseded_run(tmp_path, None)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: True)
    assert _call(tmp_path, "abandon")["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)
    assert halted_run._read(rdir)["status"] == halted_run.STATUS_SUPERSEDED


def test_a_past_minted_refusal_names_the_working_call(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_exit

    _superseded_run(tmp_path, None)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: False)
    out = _call(tmp_path, "start")
    command = run_exit.working_exit(tmp_path, RUN)["command"]
    assert command and out["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED) and command in out["refusal"]


def _record_emit_host(tmp_path, host):
    """Write the run script's receipt recording ``host`` as its emitter, stamped with the running engine."""
    receipt = tmp_path / "scratch" / "warp" / f"{RUN}.workflow.mjs.emitted.json"
    from coordinator_core.ops.dispatch_emit import halt_resume_record

    receipt.write_text(json.dumps({"sha256": "x", "emit_host": host, "engine_sha": halt_resume_record.engine_sha()}), encoding="utf-8")


def test_a_claude_emitted_root_started_from_a_codex_host_refuses_naming_the_host_and_native_call(tmp_path, monkeypatch):
    _repo(tmp_path)
    _record_emit_host(tmp_path, "claude")
    monkeypatch.setattr(minted_run, "running_host", lambda: "codex")
    out = _call(tmp_path, "start")
    assert out["ok"] is False and out["refusal"].startswith(minted_run.REFUSAL_CROSS_HOST)
    assert "claude" in out["refusal"] and "Workflow({scriptPath:" in out["refusal"] and RUN in out["refusal"]
    assert not out.get("script_path") and not out.get("fire_args")


def test_a_codex_emitted_root_started_from_a_claude_host_names_the_invoke_call(tmp_path, monkeypatch):
    _repo(tmp_path)
    _record_emit_host(tmp_path, "codex")
    monkeypatch.setattr(minted_run, "running_host", lambda: "claude")
    out = _call(tmp_path, "start")
    assert out["ok"] is False and f"coordinator-invoke {minted_run.OP_NAME}" in out["refusal"] and "codex" in out["refusal"]


def test_a_same_host_start_still_returns_its_launcher(tmp_path, monkeypatch):
    _repo(tmp_path)
    _record_emit_host(tmp_path, "claude")
    monkeypatch.setattr(minted_run, "running_host", lambda: "claude")
    out = _call(tmp_path, "start")
    assert out["ok"] is True and out["script_path"]


@pytest.mark.parametrize("emitted,running", [(None, "codex"), ("claude", None)])
def test_a_root_or_caller_with_no_known_host_keeps_todays_start(tmp_path, monkeypatch, emitted, running):
    _repo(tmp_path)
    if emitted:
        _record_emit_host(tmp_path, emitted)
    monkeypatch.setattr(minted_run, "running_host", lambda: running)
    assert _call(tmp_path, "start")["ok"] is True


def _never_fired_run(tmp_path, age_s, stage="staged"):
    from coordinator_core.ops.dispatch_emit import halt_resume_record

    rdir = _repo(tmp_path, stage=stage)
    halted_run.write_halt_marker(rdir, halted="criterion_not_met", sizing_rel="state/sizings/x.yaml", run_base_sha="a" * 40)
    halted_run.mark_resumed(rdir)
    launcher = f"resume-{RUN}-abc123"
    (rdir / halt_resume_record.REFIRE_PENDING_FILE).write_text(
        json.dumps({"script_path": f"scratch/warp/{launcher}.workflow.mjs", "launched_at": time.time() - age_s, "kind": "launcher"}) + "\n",
        encoding="utf-8",
    )
    return rdir, launcher


def test_an_unrearmable_resumed_marker_refusal_names_the_working_call(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit.run_exit import working_exit

    _never_fired_run(tmp_path, 3600)
    monkeypatch.setattr(minted_run, "_self_resumed_launcher", lambda *_a: True)
    monkeypatch.setattr(halted_run, "repair_marker", lambda *_a: None)
    out = _call(tmp_path, "abandon")
    command = working_exit(tmp_path, RUN)["command"]
    assert out["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED) and command
    assert out["refusal"].endswith(f"; working call: {command}")


def test_start_admits_a_halt_marked_run_whose_launcher_never_fired_and_names_the_launcher(tmp_path, monkeypatch):
    from coordinator_core import warp_live

    _, launcher = _never_fired_run(tmp_path, warp_live.UNLAUNCHED_GRACE_SECONDS + 60)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)
    out = _call(tmp_path, "start")
    assert out["ok"] is True and out["refusal"] is None
    assert out["note"] == f"launcher_never_fired {launcher}"


def test_start_still_refuses_a_halt_marked_run_whose_launcher_has_a_live_fire(tmp_path, monkeypatch):
    from coordinator_core import warp_live

    _never_fired_run(tmp_path, warp_live.UNLAUNCHED_GRACE_SECONDS + 60)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: True)
    assert _call(tmp_path, "start")["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)


def test_start_still_refuses_a_halt_marked_run_whose_launcher_is_inside_its_grace(tmp_path, monkeypatch):
    _never_fired_run(tmp_path, 5)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)
    assert _call(tmp_path, "start")["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)


def _bind_fire(rdir, **extra):
    (rdir / "run-stage.json").write_text(json.dumps({"stage": "executing", "fire_id": "fire-1", **extra}), encoding="utf-8")


def _stamp_activity(rdir, epoch):
    from datetime import datetime, timezone

    stamp = datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _bind_fire(rdir, last_activity_at=stamp)
    return stamp


def test_start_refusal_of_a_resumed_run_names_launcher_launched_at_and_the_start_call(tmp_path, monkeypatch):
    rdir, launcher = _never_fired_run(tmp_path, 5)
    _bind_fire(rdir)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)
    monkeypatch.setattr(minted_run, "_native_caller", lambda: True)
    monkeypatch.setattr(minted_run, "_caller_autonomous", lambda: False)
    refusal = _call(tmp_path, "start")["refusal"]
    script = f"scratch/warp/{launcher}.workflow.mjs"
    assert refusal.startswith(minted_run.REFUSAL_PAST_MINTED)
    assert "resumed" in refusal and script in refusal and "launched_at 20" in refusal
    assert "no live driver" in refusal and "no last_activity_at" in refusal
    assert f'Workflow({json.dumps({"scriptPath": str(tmp_path.resolve() / script)})})' in refusal
    assert "working call:" not in refusal


@pytest.mark.parametrize("native,autonomous", [(False, False), (True, True)])
def test_start_refusal_of_a_resumed_run_names_no_workflow_call_to_a_headless_caller(tmp_path, monkeypatch, native, autonomous):
    rdir, launcher = _never_fired_run(tmp_path, 5)
    _bind_fire(rdir)
    (tmp_path / "scratch" / "warp").mkdir(parents=True, exist_ok=True)
    (tmp_path / f"scratch/warp/{launcher}.workflow.mjs").write_text("// resume\n", encoding="utf-8")
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)
    monkeypatch.setattr(minted_run, "_native_caller", lambda: native)
    monkeypatch.setattr(minted_run, "_caller_autonomous", lambda: autonomous)
    monkeypatch.setattr(minted_run, "attach_fire_params",
                        lambda out, *a, **k: out.update(fire_params={"script_path": out["script_path"]}))
    refusal = _call(tmp_path, "start")["refusal"]
    assert "Workflow(" not in refusal
    assert "coordinator-invoke workflow.fire " in refusal and "not shown in the TUI" in refusal


def test_start_refusal_of_a_resumed_run_with_a_live_fire_says_a_driver_exists_and_names_no_start_call(tmp_path, monkeypatch):
    rdir, _ = _never_fired_run(tmp_path, 5)
    _bind_fire(rdir)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: True)
    refusal = _call(tmp_path, "start")["refusal"]
    assert "resumed" in refusal and "a live driver exists" in refusal and "scriptPath" not in refusal


def test_start_refusal_of_a_resumed_run_reads_a_fresh_heartbeat_after_the_launch_as_live(tmp_path, monkeypatch):
    rdir, _ = _never_fired_run(tmp_path, 60)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)
    stamp = _stamp_activity(rdir, time.time() - 10)
    refusal = _call(tmp_path, "start")["refusal"]
    assert "a live driver exists" in refusal and stamp in refusal and "scriptPath" not in refusal


def test_start_refusal_of_a_resumed_run_with_a_stale_heartbeat_after_the_launch_has_no_live_driver_and_no_start_call(tmp_path, monkeypatch):
    rdir, _ = _never_fired_run(tmp_path, 700)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)
    _stamp_activity(rdir, time.time() - 650)
    refusal = _call(tmp_path, "start")["refusal"]
    assert "no live driver" in refusal and "scriptPath" not in refusal


def test_start_refusal_of_a_run_that_is_not_resumed_carries_no_resumed_detail(tmp_path):
    _repo(tmp_path, stage="executing")
    refusal = _call(tmp_path, "start")["refusal"]
    assert refusal.startswith(minted_run.REFUSAL_PAST_MINTED) and "resumed:" not in refusal


def _park_launcher(tmp_path, rel):
    rdir = tmp_path / "state" / "warp" / RUN
    (tmp_path / rel).write_text("// resume\n", encoding="utf-8")
    (rdir / "refire-pending.json").write_text(
        json.dumps({"script_path": rel, "kind": "launcher", "launched_at": time.time()}) + "\n", encoding="utf-8")


def test_start_args_names_the_resume_workflow_file_of_a_never_fired_launcher(tmp_path, monkeypatch):
    _repo(tmp_path)
    rel = f"scratch/warp/resume-{RUN}-a1b2c3.workflow.mjs"
    _park_launcher(tmp_path, rel)
    monkeypatch.setattr(minted_run, "_never_fired_launcher", lambda root, run_id: "resume-launcher")
    assert minted_run.start_args(tmp_path, RUN)["script_path"] == rel


def test_start_args_keeps_the_run_script_when_the_launcher_is_not_never_fired(tmp_path, monkeypatch):
    _repo(tmp_path)
    _park_launcher(tmp_path, f"scratch/warp/resume-{RUN}-a1b2c3.workflow.mjs")
    monkeypatch.setattr(minted_run, "_never_fired_launcher", lambda root, run_id: None)
    assert minted_run.start_args(tmp_path, RUN)["script_path"] == f"scratch/warp/{RUN}.workflow.mjs"


def test_start_args_keeps_the_run_script_for_a_launcher_naming_another_run(tmp_path, monkeypatch):
    _repo(tmp_path)
    _park_launcher(tmp_path, "scratch/warp/resume-ask-20261102T120000-other-a1b2c3.workflow.mjs")
    monkeypatch.setattr(minted_run, "_never_fired_launcher", lambda root, run_id: "resume-launcher")
    assert minted_run.start_args(tmp_path, RUN)["script_path"] == f"scratch/warp/{RUN}.workflow.mjs"


def test_a_no_wait_start_with_a_live_emit_answers_emit_pending_not_script_missing(tmp_path):
    _repo(tmp_path, script=False)
    with minted_run.emit_scope(tmp_path, RUN):
        out = minted_run.start_args(tmp_path, RUN, wait=False)
    assert out["ok"] is False and out["status"] == minted_run.STATUS_EMIT_PENDING
    assert out["refusal"].startswith(minted_run.REFUSAL_EMIT_PENDING)


def test_a_no_wait_start_just_after_the_mint_with_no_emit_record_reads_emit_pending(tmp_path, monkeypatch):
    _repo(tmp_path, script=False)
    run_token.mint(tmp_path, RUN, f"scratch/warp/{RUN}.workflow.mjs")
    out = minted_run.start_args(tmp_path, RUN, wait=False)
    assert out["status"] == minted_run.STATUS_EMIT_PENDING
    monkeypatch.setattr(minted_run, "EMIT_MINT_GRACE_SECS", 0.0)
    aged = minted_run.start_args(tmp_path, RUN, wait=False)
    assert aged["refusal"].startswith(minted_run.REFUSAL_NO_SCRIPT) and "after" not in aged["refusal"]
