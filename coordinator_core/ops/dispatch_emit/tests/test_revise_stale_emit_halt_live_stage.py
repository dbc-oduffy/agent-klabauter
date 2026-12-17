"""A stale detached-emit `run_failed` halt over a run its own stage shows executing is superseded, so
`workflow.revise` reports the run live (the interactive Workflow start leaves no fire record to do it)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from coordinator_core import warp_live
from coordinator_core.ops.dispatch_emit import halted_run, requirements_ledger as rl, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.nested_run_contract import RUN_SCRIPT_SUFFIX
from coordinator_core.warm import live_runs

pytestmark = pytest.mark.complete

RUN = "ask-20261217T144756-4a7cea"
REL = "state/sizings/2026-12-17-stale-emit-halt.yaml"


def _stage(repo: Path, **over) -> None:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    data = {"stage": "staged", "staged_at": now, "plan_started_at": now, "last_activity_at": now,
            "session_id": "sess-1", "phase": "executing"}
    data.update(over)
    (record_dir(repo, RUN) / "run-stage.json").write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    sizing = {
        "schema": "sizing-object", "intent": "install", "estimate": {"tshirt": "M", "provisional": True},
        "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "install"}],
    }
    (tmp_path / REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda *_a, **_k: True)
    monkeypatch.setattr(run_token, "is_live", lambda _r, run_id: run_id == RUN)
    monkeypatch.setattr(run_token, "live_records", lambda _r: iter(()))
    monkeypatch.setattr(warp_live, "runner_unproven", lambda _r, run_id: False)
    monkeypatch.setattr(live_runs, "_owner_live", lambda sid, memo=None: sid == "sess-1")
    monkeypatch.setattr(live_runs, "_token_held", lambda _r, _id: True)
    rl.start(tmp_path, RUN)
    rl.bind(tmp_path, RUN, REL, ask_text="a raw ask")
    rd = record_dir(tmp_path, RUN)
    (rd / "halted.json").write_text(json.dumps({
        "status": "halted", "halted": "run_failed", "sizing_rel": REL,
        "reason": f"the detached emit of {RUN} failed: another live process holds the emit record",
    }), encoding="utf-8")
    script = tmp_path / RUN_DIR_ROOT / f"{RUN}{RUN_SCRIPT_SUFFIX}"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// run", encoding="utf-8")
    return tmp_path


def _marker(repo: Path) -> dict:
    return json.loads((record_dir(repo, RUN) / "halted.json").read_text(encoding="utf-8"))


def test_live_stage_supersedes_the_stale_emit_halt_and_revise_reports_live(repo: Path) -> None:
    _stage(repo)
    out = rl._handler({"run_id": RUN, "note": "n"}, repo_root=repo)
    assert _marker(repo)["status"] == "superseded"
    assert _marker(repo)["superseded_evidence"]["kind"] == "stage-live"
    assert out["run_live"] is True


def test_stage_halted_keeps_the_halt(repo: Path) -> None:
    _stage(repo, stage="halted")
    assert halted_run.supersede_emit_halt_by_live_stage(repo, RUN) is False
    assert _marker(repo)["status"] == "halted"


def test_stale_activity_keeps_the_halt(repo: Path) -> None:
    _stage(repo, last_activity_at="2020-01-01T00:00:00Z")
    assert halted_run.supersede_emit_halt_by_live_stage(repo, RUN) is False


def test_a_halt_that_is_not_an_emit_failure_is_kept(repo: Path) -> None:
    _stage(repo)
    marker = _marker(repo)
    marker["halted"] = "usage_limit"
    (record_dir(repo, RUN) / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    assert halted_run.supersede_emit_halt_by_live_stage(repo, RUN) is False
