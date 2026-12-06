"""dispatch.minted_run refresh: a restaged minted run's token is rebound to its current script, run id kept."""

from __future__ import annotations

import json

from coordinator_core.ops.dispatch_emit import minted_run, run_token

RUN = "ask-20261204T010203-d6cd54"
SCRIPT = f"scratch/warp/{RUN}.workflow.mjs"


def _repo(tmp_path):
    (tmp_path / ".git").mkdir(exist_ok=True)
    rdir = tmp_path / "state" / "warp" / RUN
    rdir.mkdir(parents=True)
    (rdir / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    script = tmp_path / SCRIPT
    script.parent.mkdir(parents=True)
    script.write_text("// restaged\n", encoding="utf-8")
    return rdir


def _call(tmp_path, action, **extra):
    return minted_run._handler({"run_id": RUN, "action": action, **extra}, tmp_path)


def test_refresh_a_stale_live_record_rebinds_the_token_and_drops_the_stale_escrow(tmp_path):
    _repo(tmp_path)
    stale = run_token.mint(tmp_path, RUN, SCRIPT, sizing_rel="state/sizings/x.yaml", session_id="s-1")
    run_token.escrow(tmp_path, RUN, stale)
    assert _call(tmp_path, "start")["ok"]
    out = _call(tmp_path, "refresh")
    assert out["ok"] is True and out["run_id"] == RUN and out["action"] == "refresh"
    fresh = run_token.escrowed(tmp_path, RUN)
    assert fresh and fresh != stale
    assert run_token.admits(tmp_path, RUN, fresh, SCRIPT)
    assert not run_token.admits(tmp_path, RUN, stale, SCRIPT)
    live = run_token._read_rec(tmp_path, RUN)
    assert live["sizing_rel"] == "state/sizings/x.yaml" and live["session_id"] == "s-1"
    assert fresh in (tmp_path / out["script_path"]).read_text(encoding="utf-8")
    assert stale not in (tmp_path / out["script_path"]).read_text(encoding="utf-8")


def test_refresh_a_stale_retired_receipt_mints_a_live_record_under_the_same_run_id(tmp_path):
    _repo(tmp_path)
    stale = run_token.mint(tmp_path, RUN, SCRIPT)
    run_token.escrow(tmp_path, RUN, stale)
    run_token.discard(tmp_path, RUN)
    assert run_token._read_rec(tmp_path, RUN) is None
    assert run_token._read_rec(tmp_path, RUN, retired=True) is not None
    out = _call(tmp_path, "refresh")
    assert out["ok"] is True and out["run_id"] == RUN
    fresh = run_token.escrowed(tmp_path, RUN)
    assert fresh and fresh != stale
    assert run_token.admits(tmp_path, RUN, fresh, SCRIPT)
    assert not run_token.admits(tmp_path, RUN, stale, SCRIPT)
    assert run_token._read_rec(tmp_path, RUN, retired=True) is None
    assert not run_token.readmit_reviewed(tmp_path, RUN, stale, SCRIPT)


def test_start_alone_keeps_handing_out_the_stale_escrow(tmp_path):
    _repo(tmp_path)
    stale = run_token.mint(tmp_path, RUN, SCRIPT)
    run_token.escrow(tmp_path, RUN, stale)
    _call(tmp_path, "start")
    assert run_token.escrowed(tmp_path, RUN) == stale


def test_refresh_refuses_a_claimed_record_naming_started_and_abandon(tmp_path):
    _repo(tmp_path)
    token = run_token.mint(tmp_path, RUN, SCRIPT)
    assert run_token.redeem(tmp_path, RUN, token, SCRIPT)
    out = _call(tmp_path, "refresh")
    assert out["ok"] is False and out["refusal"].startswith("run-started")
    assert '"action":"abandon"' in out["refusal"]
    assert run_token._read_rec(tmp_path, RUN, claimed=True) is not None


def test_refresh_refuses_a_spent_record(tmp_path):
    _repo(tmp_path)
    token = run_token.mint(tmp_path, RUN, SCRIPT)
    assert run_token.redeem(tmp_path, RUN, token, SCRIPT)
    run_token.consume(tmp_path, RUN, landed={"sha": "abc123", "rows": [], "paths": []})
    out = _call(tmp_path, "refresh")
    assert out["ok"] is False and out["refusal"].startswith("run-started")


def test_refresh_without_a_script_refuses_and_keeps_the_token(tmp_path):
    _repo(tmp_path)
    token = run_token.mint(tmp_path, RUN, SCRIPT)
    (tmp_path / SCRIPT).unlink()
    out = _call(tmp_path, "refresh")
    assert out["ok"] is False and out["refusal"].startswith("script-missing")
    assert run_token.admits(tmp_path, RUN, token, SCRIPT)


def test_refresh_dry_run_rebinds_nothing(tmp_path):
    _repo(tmp_path)
    token = run_token.mint(tmp_path, RUN, SCRIPT)
    out = _call(tmp_path, "refresh", dry_run=True)
    assert out["ok"] is True and "dry-run" in out["note"]
    assert run_token.admits(tmp_path, RUN, token, SCRIPT)


def test_refresh_refuses_a_run_past_minted(tmp_path):
    rdir = _repo(tmp_path)
    (rdir / "run-stage.json").write_text(json.dumps({"stage": "executing"}), encoding="utf-8")
    out = _call(tmp_path, "refresh")
    assert out["ok"] is False and out["refusal"].startswith("run-past-minted")


def _roadmap_child(tmp_path, statement):
    import yaml

    rel = "state/sizings/2026-12/child.yaml"
    doc = {"em_analysis": {"roadmap_row": "C1"}}
    if statement is not None:
        doc["exit_criterion"] = {"statement": statement}
    (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / rel).write_text(yaml.safe_dump(doc), encoding="utf-8")
    run_token.escrow(tmp_path, RUN, run_token.mint(tmp_path, RUN, SCRIPT, sizing_rel=rel))
    return rel


def test_start_and_refresh_refuse_a_roadmap_child_with_no_exit_criterion_at_mint_time(tmp_path):
    _repo(tmp_path)
    rel = _roadmap_child(tmp_path, None)
    for action in ("start", "refresh"):
        out = _call(tmp_path, action)
        assert out["ok"] is False and out["refusal"].startswith("no-exit-criterion") and rel in out["refusal"]


def test_start_and_refresh_return_an_absolute_script_path_that_exists(tmp_path):
    from pathlib import Path

    _repo(tmp_path)
    run_token.escrow(tmp_path, RUN, run_token.mint(tmp_path, RUN, SCRIPT))
    for action in ("start", "refresh"):
        out = _call(tmp_path, action)
        assert out["ok"] is True
        got = Path(out["script_path"])
        assert got.is_absolute() and got.is_file()
        assert got.resolve().is_relative_to(tmp_path.resolve())


def test_start_returns_an_absolute_script_path_for_a_workflow_reader_script(tmp_path):
    from pathlib import Path

    _repo(tmp_path)
    (tmp_path / SCRIPT).write_text("await workflow(x)\n", encoding="utf-8")
    out = _call(tmp_path, "start")
    assert out["ok"] is True and Path(out["script_path"]).is_absolute()
    assert Path(out["script_path"]).resolve() == (tmp_path / SCRIPT).resolve()


def test_start_admits_a_roadmap_child_that_carries_its_exit_criterion(tmp_path):
    _repo(tmp_path)
    _roadmap_child(tmp_path, "the row's criterion")
    assert _call(tmp_path, "start")["ok"] is True
