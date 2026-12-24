"""A run resumed through `dispatch.resume_paused` reads as live to workflow.revise once its fire runs."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_pauses, halt_resume_build, halted_run
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.session_hub_path import hub_for_common

SIZING = "state/sizings/2026-12/x.yaml"
WARP = "warp-2026-12-12-resumed-live-20261212T100000-bbbbbb"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / SIZING).parent.mkdir(parents=True)
    (tmp_path / SIZING).write_text("schema: sizing-object\nestimate:\n  tshirt: M\n", encoding="utf-8")

    def _compose(base, run_id):
        script = f"// script\n{rl._LATE_LEG_MARKER}\n"
        (record_dir(base, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text(script, encoding="utf-8")
        return script, None

    monkeypatch.setattr(halt_resume_build, "recompose_script", _compose)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda *a, **k: {})
    return tmp_path


def _fire(root: Path, run_id: str, reserved_at: float) -> None:
    registry = hub_for_common(root / ".git") / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    from coordinator_core.ops.workflow_fire.fire import _pid_birth

    (registry / f"{'f' * 32}.json").write_text(
        json.dumps({
            "fire_id": "f" * 32, "run_id": run_id, "state": "running", "pid": os.getpid(),
            "pid_birth": _pid_birth(os.getpid()), "reserved_at": reserved_at,
        }),
        encoding="utf-8",
    )


def _halt(root: Path) -> Path:
    rl.start(root, WARP)
    rd = record_dir(root, WARP)
    halted_run.write_halt_marker(rd, halted="criterion_not_met", sizing_rel=SIZING)
    return rd


def _resume(root: Path) -> dict:
    reply = halt_pauses.resume_paused({"run_id": WARP, "session_id": "s-1"}, root)
    assert reply.get("exit_code") == 0, reply
    return reply


def _revise(root: Path) -> dict:
    return rl._handler({"run_id": WARP, "note": "carry on"}, repo_root=root)


def test_resumed_run_with_a_running_fire_replies_live_and_offers_no_refire(repo: Path) -> None:
    rd = _halt(repo)
    _resume(repo)
    assert halted_run._read(rd)["status"] == "halted"
    _fire(repo, WARP, time.time() + 1)
    reply = _revise(repo)
    assert reply["ok"] is True and reply["run_live"] is True
    assert reply.get("next", {}).get("kind") != "refire"
    assert "never reads this revision" not in str(reply.get("note", ""))
    assert halted_run._read(rd)["status"] == "resumed"


def test_halted_run_resumed_but_never_fired_still_names_the_refire(repo: Path) -> None:
    rd = _halt(repo)
    _resume(repo)
    reply = _revise(repo)
    assert reply["run_live"] is False
    assert reply["next"]["kind"] == "refire"
    assert halted_run._read(rd)["status"] == "halted"


def test_a_fire_older_than_the_resume_does_not_supersede_the_halt(repo: Path) -> None:
    rd = _halt(repo)
    _fire(repo, WARP, time.time() - 3600)
    _resume(repo)
    reply = _revise(repo)
    assert reply["run_live"] is False
    assert halted_run._read(rd)["status"] == "halted"


def test_halted_run_never_resumed_with_a_live_fire_is_still_not_live(repo: Path) -> None:
    rd = _halt(repo)
    _fire(repo, WARP, time.time() + 1)
    reply = _revise(repo)
    assert reply["run_live"] is False
    assert halted_run._read(rd)["status"] == "halted"


def test_a_re_halt_clears_the_resume_stamp_so_a_later_fire_does_not_supersede(repo: Path) -> None:
    rd = _halt(repo)
    _resume(repo)
    assert (rd / halted_run.RESUME_REQUESTED_FILE).exists()
    halted_run.mark_resumed(rd)
    halted_run.write_halt_marker(rd, halted="fire_ended", sizing_rel=SIZING)
    assert not (rd / halted_run.RESUME_REQUESTED_FILE).exists()
    _fire(repo, WARP, time.time() + 1)
    assert halted_run.supersede_if_resume_fire_live(repo, WARP) is False
    assert halted_run._read(rd)["status"] == "halted"


def test_fire_live_without_since_uses_the_pid_check(repo: Path) -> None:
    _fire(repo, WARP, time.time() - 3600)
    assert halted_run.fire_live(repo, WARP) is True
    assert halted_run.fire_live(repo, WARP, since=time.time()) is False
