"""A Claude EM's halted or stalled run resumes in its visible Workflow tool; a handed-off run counts as attached."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.agent_pipe import notice_ledger
from coordinator_core.ops.dispatch_emit import halt_pauses, halt_resume_build, halt_resume_record, halted_run, staged_stall
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.workflow_fire import native_route
from coordinator_core.ops.workflow_fire.notify import FROM_IDENTITY

RUN = "warp-2026-10-16-refire-c2-20260101T000000-aaaaaa"
SESSION = "sess-em-1"
REL = "state/sizings/2026-10-16-refire-c2.yaml"
BASE = "a" * 40


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    monkeypatch.setattr("coordinator_core.agent_pipe.contract._pipe_root", lambda: tmp_path / "pipe")
    return tmp_path


def _stage(repo: Path) -> None:
    rd = record_dir(repo, RUN)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run-stage.json").write_text(json.dumps({"stage": "staged", "session_id": SESSION}), encoding="utf-8")


def _hand_off(repo: Path, target: str = SESSION) -> None:
    delivery_text = f"handoff {RUN}"
    path = notice_ledger._path(RUN, FROM_IDENTITY, target)
    path.parent.mkdir(parents=True, exist_ok=True)
    notice_ledger._set(path, {}, notice_ledger._sha(delivery_text), notice_ledger.DELIVERED, "m1")


def test_a_delivered_handoff_to_the_run_session_is_attached(repo: Path) -> None:
    _stage(repo)
    assert staged_stall.fire_in_flight(repo, RUN, 0.0) is False
    _hand_off(repo)
    assert staged_stall.native_handoff_attached(repo, RUN) is True
    assert staged_stall.fire_in_flight(repo, RUN, 0.0) is True


def test_a_handoff_to_a_session_that_never_drove_the_run_is_not_attached(repo: Path) -> None:
    _stage(repo)
    _hand_off(repo, target="some-other-session")
    assert staged_stall.native_handoff_attached(repo, RUN) is False


def test_an_attempting_handoff_is_not_attached(repo: Path) -> None:
    _stage(repo)
    path = notice_ledger._path(RUN, FROM_IDENTITY, SESSION)
    path.parent.mkdir(parents=True, exist_ok=True)
    notice_ledger._set(path, {}, notice_ledger._sha("x"), notice_ledger.ATTEMPTING, "m1")
    assert staged_stall.native_handoff_attached(repo, RUN) is False


def test_quota_wait_reports_a_native_handoff_as_an_attached_wait_and_none_otherwise(repo: Path) -> None:
    _stage(repo)
    assert halt_pauses.quota_wait(repo, RUN, None) is None
    _hand_off(repo)
    wait = halt_pauses.quota_wait(repo, RUN, None)
    assert wait is not None and wait.owner == "native workflow handoff" and wait.witness is None


def _compose(monkeypatch: pytest.MonkeyPatch) -> None:
    def compose(root, run_id):
        (record_dir(root, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// s\n", encoding="utf-8")
        return "// s\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)


def _owner_live(monkeypatch: pytest.MonkeyPatch, live: bool = True) -> None:
    from coordinator_core.ops.dispatch_emit import requirements_ledger

    monkeypatch.setattr(requirements_ledger, "route_takeover_available", lambda *a: not live)


def _halt(repo: Path) -> None:
    halted_run.write_halt_marker(record_dir(repo, RUN), halted="criterion_not_met", sizing_rel=REL, run_base_sha=BASE)


def _owned_by_live_session(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stage(repo)
    monkeypatch.setattr("coordinator_core.session.liveness.session_live", lambda sid: sid == SESSION)


def test_resume_paused_hands_a_claude_em_the_native_workflow_call(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(repo)
    _owned_by_live_session(repo, monkeypatch)
    _compose(monkeypatch)
    _owner_live(monkeypatch)
    monkeypatch.setattr(halted_run, "halted_run_named", lambda base, run_id, sizing: run_id)
    monkeypatch.setattr(native_route, "resolve", lambda *a: native_route.NativeRoute(native_route.NATIVE, "claude", "t"))
    monkeypatch.setattr(halt_pauses, "_journaled_provider_hash", lambda base, run_id: halt_resume_record.provider_prompt_sha256())
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 0, reply
    assert reply["native"] is True and reply["native_call"].startswith('Workflow({"scriptPath": ')
    assert json.dumps(reply["script_path"])[1:-1] in reply["native_call"]
    assert native_route.NO_NATIVE_PATH not in reply


@pytest.mark.parametrize("host", ["codex", "agy", "grok"])
def test_resume_paused_names_the_host_that_has_no_native_path(repo: Path, monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    _halt(repo)
    _owned_by_live_session(repo, monkeypatch)
    _compose(monkeypatch)
    _owner_live(monkeypatch)
    monkeypatch.setattr(halted_run, "halted_run_named", lambda base, run_id, sizing: run_id)
    monkeypatch.setattr(native_route, "resolve", lambda *a: native_route.NativeRoute(native_route.HEADLESS, host, f"no_native_path: {host}"))
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["native"] is False and reply[native_route.NO_NATIVE_PATH] == host
    assert "native_call" not in reply


def test_resume_paused_takeover_of_a_dead_owner_offers_no_native_call(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(repo)
    _compose(monkeypatch)
    _owner_live(monkeypatch, False)
    monkeypatch.setattr(halted_run, "halted_run_named", lambda base, run_id, sizing: run_id)
    monkeypatch.setattr(native_route, "resolve", lambda *a: native_route.NativeRoute(native_route.NATIVE, "claude", "t"))
    reply = halt_pauses.resume_paused({"run_id": RUN, "session_id": SESSION}, repo)
    assert reply["native"] is False and reply[native_route.NO_NATIVE_PATH] == "ownership takeover", reply
    assert "native_call" not in reply


def test_resume_fields_resolve_the_route_from_the_callers_env_not_the_process_env(monkeypatch):
    seen = {}
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: {"CALLER": "x"})
    def fake_resolve(env=None):
        seen["env"] = env
        return type("R", (), {"kind": "other", "host": "codex"})()

    monkeypatch.setattr(native_route, "resolve", fake_resolve)
    fields = halt_pauses._native_resume_fields("s.mjs", {}, RUN)
    assert seen["env"] == {"CALLER": "x"}
    assert fields["native"] is False
