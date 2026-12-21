"""workflow.revise replies run_live false for a run no fire started (minted, or emitted and never fired) and
true for a started run, even when the run holds a live token, a fresh owner and a live stage predicate."""

from __future__ import annotations

import json

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.warm import live_runs

RUN = "ask-20261211T133156-04f5b2"
OTHER = "ask-20261211T140000-aaaaaa"
REL = "state/sizings/2026-12-11-revise-before-fire.yaml"


@pytest.fixture
def root(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    doc = {
        "schema": "sizing-object", "intent": "x", "estimate": {"tshirt": "S", "provisional": True},
        "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "do x"}],
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    rl.start(tmp_path, RUN)
    rl.bind(tmp_path, RUN, REL, ask_text="a raw ask")
    (record_dir(tmp_path, RUN) / "manifest.json").write_text(json.dumps({"ledger_item_ids": []}), encoding="utf-8")
    # Every other liveness witness reads live: only the fire evidence decides.
    monkeypatch.setattr(live_runs, "run_is_live", lambda *_a, **_k: True)
    monkeypatch.setattr(run_token, "is_live", lambda *_a, **_k: True)
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda *_a, **_k: True)
    monkeypatch.setattr(rl, "_token_not_a_runner", lambda *_a, **_k: False)
    return tmp_path


def _stage(root, **fields) -> None:
    (record_dir(root, RUN) / "run-stage.json").write_text(json.dumps(fields), encoding="utf-8")


def _receipt(root, **fields) -> None:
    warp = root / "scratch" / "warp"
    warp.mkdir(parents=True, exist_ok=True)
    (warp / f"{RUN}.workflow.mjs.emitted.json").write_text(json.dumps(fields), encoding="utf-8")


def _revise(root) -> dict:
    return rl._handler({"run_id": RUN, "note": "context only"}, repo_root=root)


def test_minted_run_with_a_live_token_replies_run_live_false(root):
    _stage(root, stage="minted")
    assert _revise(root)["run_live"] is False


def test_emitted_never_fired_run_replies_run_live_false(root):
    _receipt(root, fire=None, sha256="0" * 64)
    assert _revise(root)["run_live"] is False


def test_started_run_replies_run_live_true(root):
    _stage(root, stage="minted", plan_started_at="2026-12-11T13:40:00Z")
    assert _revise(root)["run_live"] is True


def test_run_past_minted_stage_replies_run_live_true(root):
    _stage(root, stage="plan")
    assert _revise(root)["run_live"] is True


def test_fired_run_with_a_live_driver_is_live_even_at_minted_stage(root, monkeypatch):
    _stage(root, stage="minted")
    from coordinator_core import warp_live

    monkeypatch.setattr(warp_live, "_fire_hosts_run", lambda *_a, **_k: True)
    assert _revise(root)["run_live"] is True


def test_run_without_a_stage_record_stays_live_unknown_is_not_unstarted(root):
    (record_dir(root, RUN) / "run-stage.json").unlink()
    assert _revise(root)["run_live"] is True


def test_another_runs_unstarted_token_for_the_sizing_does_not_count(root, monkeypatch):
    _stage(root, stage="minted")
    monkeypatch.setattr(
        run_token, "live_records", lambda *_a, **_k: [{"run_id": OTHER, "sizing_rel": REL}]
    )
    other = record_dir(root, OTHER)
    other.mkdir(parents=True, exist_ok=True)
    (other / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    assert _revise(root)["run_live"] is False
    (other / "run-stage.json").write_text(json.dumps({"stage": "plan"}), encoding="utf-8")
    assert _revise(root)["run_live"] is False
    _stage(root, stage="plan")
    assert _revise(root)["run_live"] is True
