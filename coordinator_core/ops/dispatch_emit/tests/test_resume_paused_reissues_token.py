"""dispatch.resume_paused on a wedged resumed run re-issues the escrowed token for the current script."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import halt_pauses, halt_resume_build, halted_run, run_token
from coordinator_core.ops.dispatch_emit import run_terminality
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir

pytestmark = pytest.mark.complete

REL = "state/sizings/2026-10-16-refire-c2.yaml"
RUN = "warp-2026-10-16-refire-c2-20260101T000000-aaaaaa"
BASE = "a" * 40
_SCRIPT_REL = f"state/warp/{RUN}/{halt_resume_build.COMPOSED_SCRIPT_FILE}"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
        "interaction_mode": "pm", "deliverable_id": "dlv-refire-abc123",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-10-16", "mode": "pm"}},
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    def compose(root, run_id):
        (record_dir(root, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script v1\n", encoding="utf-8")
        return "// script v1\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda s, a, r: {"native": False})
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)
    from coordinator_core.warm import live_runs

    monkeypatch.setattr(live_runs, "run_owner_holds", lambda root, run_id: False)
    return tmp_path


def _wedge(repo: Path) -> Path:
    rd = record_dir(repo, RUN)
    halted_run.write_halt_marker(rd, halted="run_failed", sizing_rel=REL, run_base_sha=BASE)
    assert halted_run.mark_resumed(rd)
    (rd / "run-stage.json").write_text(json.dumps({"stage": "halted"}), encoding="utf-8")
    return rd


def test_wedged_run_reads_resumable_then_resume_paused_returns_a_token_admitting_the_current_script(repo: Path) -> None:
    rd = _wedge(repo)
    stale = run_token.mint(repo, RUN, _SCRIPT_REL, sizing_rel=REL)
    assert run_token.escrow(repo, RUN, stale)
    (rd / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script v0\n", encoding="utf-8")

    seen = run_terminality._handler({"run_dir": f"{RECORD_DIR_ROOT}/{RUN}"}, repo)
    assert seen["resumable"] is True and seen["terminal"] is False
    assert "dispatch.resume_paused" in seen["reason"]

    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 0, reply
    token = reply["fire_args"]["runToken"]
    assert run_token.admits(repo, RUN, token, _SCRIPT_REL)
    assert (rd / halt_resume_build.COMPOSED_SCRIPT_FILE).read_text(encoding="utf-8") == "// script v1\n"
    assert json.loads((rd / halted_run.HALTED_FILE).read_text(encoding="utf-8"))["status"] == "halted"


def test_a_resumed_run_with_a_live_fire_is_still_refused_by_resume_paused(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _wedge(repo)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: True)
    seen = run_terminality._handler({"run_dir": f"{RECORD_DIR_ROOT}/{RUN}"}, repo)
    assert seen["resumable"] is False
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 1 and "has no halted marker" in reply["error"]
