"""A `halted.json` reading `resumed` beside a `halted` run stage with nothing running is repaired to `halted`,
so `dispatch.resume_paused` recovers it, and `dispatch.minted_run` abandon also admits it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import abandoned_runs, halt_pauses, halt_resume_build, halted_run, minted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.warm import live_runs

pytestmark = pytest.mark.timeout(60)

REL = "state/sizings/2026-10-16-refire-c2.yaml"
RUN = "warp-2026-10-16-refire-c2-20260101T000000-aaaaaa"
BASE = "a" * 40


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
    return tmp_path


def _wedge(repo: Path, stage: str = "halted") -> Path:
    """The ask-20261208T201602-5df8df state: a run_failed halt marked resumed, its stage still `halted`, no fire."""
    rd = record_dir(repo, RUN)
    halted_run.write_halt_marker(rd, halted="run_failed", sizing_rel=REL, run_base_sha=BASE)
    assert halted_run.mark_resumed(rd)
    (rd / "run-stage.json").write_text(json.dumps({"stage": stage}), encoding="utf-8")
    return rd


def _marker(rd: Path) -> dict:
    return json.loads((rd / halted_run.HALTED_FILE).read_text(encoding="utf-8"))


def _stub_compose(monkeypatch: pytest.MonkeyPatch) -> None:
    def compose(root, run_id):
        (record_dir(root, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        return "// script\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda s, a, r: {"native": False, "no_native_path": "headless"})


def test_the_wedged_state_is_repaired_to_halted_and_resume_paused_serves_it(repo, monkeypatch):
    rd = _wedge(repo)
    _stub_compose(monkeypatch)
    assert _marker(rd)["status"] == "resumed"
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 0, reply
    assert Path(reply["script_path"]) == rd / halt_resume_build.COMPOSED_SCRIPT_FILE
    assert _marker(rd)["status"] == "halted" and _marker(rd)["halted"] == "run_failed"


def test_a_live_fire_keeps_the_resumed_marker_and_resume_paused_still_refuses(repo, monkeypatch):
    rd = _wedge(repo)
    _stub_compose(monkeypatch)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: True)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 1 and "has no halted marker" in reply["error"]
    assert _marker(rd)["status"] == "resumed"


def test_a_live_owner_keeps_the_resumed_marker(repo, monkeypatch):
    rd = _wedge(repo)
    monkeypatch.setattr(live_runs, "run_owner_holds", lambda root, run_id: True)
    assert halted_run.repair_marker(rd) is None
    assert _marker(rd)["status"] == "resumed"


@pytest.mark.parametrize("stage", ["executing", "landed", "staged"])
def test_a_resumed_marker_beside_a_running_stage_is_not_repaired(repo, stage):
    rd = _wedge(repo, stage=stage)
    assert halted_run.repair_marker(rd) is None
    assert _marker(rd)["status"] == "resumed"


def test_minted_run_abandon_admits_the_wedged_run(repo, monkeypatch):
    rd = _wedge(repo)
    monkeypatch.setattr(abandoned_runs, "_handler", lambda params, repo_root=None: {"ok": True, "skipped": []})
    out = minted_run._handler({"run_id": RUN, "action": "abandon"}, repo)
    assert out["ok"] is True and out["refusal"] is None
    assert _marker(rd)["halted"] == "abandoned"


def test_minted_run_abandon_refuses_a_run_with_a_live_fire(repo, monkeypatch):
    rd = _wedge(repo)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: True)
    out = minted_run._handler({"run_id": RUN, "action": "abandon"}, repo)
    assert out["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)
    assert _marker(rd)["status"] == "resumed"
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: False)
    monkeypatch.setattr(abandoned_runs, "_handler", lambda params, repo_root=None: {"ok": True, "skipped": []})
    assert minted_run._handler({"run_id": RUN, "action": "abandon"}, repo)["refusal"] is None


def test_minted_run_start_still_refuses_the_wedged_run(repo):
    _wedge(repo)
    out = minted_run._handler({"run_id": RUN, "action": "start"}, repo)
    assert out["ok"] is False and out["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)


def test_minted_run_abandon_refuses_a_landed_run_and_a_live_owned_one(repo, monkeypatch):
    rd = _wedge(repo, stage="landed")
    assert minted_run._handler({"run_id": RUN, "action": "abandon"}, repo)["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)
    (rd / "run-stage.json").write_text(json.dumps({"stage": "halted"}), encoding="utf-8")
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: True)
    assert minted_run._handler({"run_id": RUN, "action": "abandon"}, repo)["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)
    assert _marker(rd)["status"] == "resumed"


def _refused_refire(repo: Path, monkeypatch: pytest.MonkeyPatch, stage: str = "staged", tool_use_id: str = "toolu_1") -> Path:
    """A refire whose door flipped the marker `resumed` and logged a launcher line, but no fire ever attached."""
    from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr

    rd = _wedge(repo, stage=stage)
    hrr.write_refire_record(rd, rd / "resume-script.workflow.mjs", "launcher", None, 100.0, tool_use_id=tool_use_id)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)
    monkeypatch.setattr(live_runs, "run_owner_holds", lambda root, run_id: False)
    return rd


@pytest.mark.parametrize("stage", ["staged", "executing"])
def test_a_refused_refire_with_no_attached_fire_is_repaired_to_halted(repo, monkeypatch, stage):
    rd = _refused_refire(repo, monkeypatch, stage=stage)
    assert halted_run.refire_unattached(rd, repo) is True
    assert halted_run.resumed_marker_is_wedged(rd, repo) is True
    repaired = halted_run.repair_marker(rd, repo)
    assert repaired is not None and repaired["status"] == "halted"
    assert _marker(rd)["status"] == "halted"
    assert json.loads((rd / "run-stage.json").read_text(encoding="utf-8"))["stage"] == "halted"


def test_an_attached_fire_or_a_fire_id_keeps_the_resumed_marker(repo, monkeypatch):
    rd = _refused_refire(repo, monkeypatch)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: since is not None)
    assert halted_run.refire_unattached(rd, repo) is False
    assert halted_run.repair_marker(rd, repo) is None
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)
    (rd / "run-stage.json").write_text(json.dumps({"stage": "executing", "fire_id": "f1"}), encoding="utf-8")
    assert halted_run.resumed_marker_is_wedged(rd, repo) is False
    assert _marker(rd)["status"] == "resumed"


def test_a_live_owner_or_no_refire_line_keeps_the_resumed_marker(repo, monkeypatch):
    rd = _refused_refire(repo, monkeypatch)
    monkeypatch.setattr(live_runs, "run_owner_holds", lambda root, run_id: True)
    assert halted_run.refire_unattached(rd, repo) is False
    monkeypatch.setattr(live_runs, "run_owner_holds", lambda root, run_id: False)
    (rd / "refire-launches.jsonl").unlink()
    assert halted_run.refire_unattached(rd, repo) is False
    assert halted_run.repair_marker(rd, repo) is None


def test_rollback_refused_refire_flips_back_marks_the_line_and_is_idempotent(repo, monkeypatch):
    rd = _refused_refire(repo, monkeypatch, tool_use_id="toolu_9")
    assert halted_run.rollback_refused_refire(rd, repo, "toolu_9") is True
    assert _marker(rd)["status"] == "halted"
    assert json.loads((rd / "run-stage.json").read_text(encoding="utf-8"))["stage"] == "halted"
    line = json.loads((rd / "refire-launches.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert line["refused"] is True and line["tool_use_id"] == "toolu_9"
    assert halted_run.rollback_refused_refire(rd, repo, "toolu_9") is False
    assert _marker(rd)["status"] == "halted"


def test_rollback_refused_refire_leaves_a_run_with_an_attached_fire_resumed(repo, monkeypatch):
    rd = _refused_refire(repo, monkeypatch)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: True)
    assert halted_run.rollback_refused_refire(rd, repo, "toolu_1") is False
    assert _marker(rd)["status"] == "resumed"


def test_mark_refire_refused_matches_the_tool_use_id_only(repo, monkeypatch):
    """Only the line carrying the named `tool_use_id` is stamped, once."""
    from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr

    rd = _refused_refire(repo, monkeypatch, tool_use_id="toolu_1")
    assert hrr.mark_refire_refused(rd, "toolu_other") is False
    assert hrr.mark_refire_refused(rd, "toolu_1") is True
    assert hrr.mark_refire_refused(rd, "toolu_1") is False
    assert hrr.mark_refire_refused(rd.parent / "missing") is False
