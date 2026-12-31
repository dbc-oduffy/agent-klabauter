"""dispatch.minted_run: start says the run has not started and names one call; released runs can be seen and abandoned."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
from coordinator_core.ops.dispatch_emit import minted_run, run_close
from coordinator_core.ops.tests.test_research_close_releases_build_sibling import (
    _BUILD, _BUILD_SIZING, _PARENT, _RESEARCH, _SIZING, _split, repo,  # noqa: F401 - fixture
)
from coordinator_core.session import autonomous_sentinel

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
RUN = "ask-20261102T120000-abcdef"


def _cli(repo: Path, op: str, params: dict, cwd: Path, caller: "dict | None" = None) -> dict:
    """The op through ``python -m coordinator_core.invoke``, a Claude Code caller unless ``caller`` env says else."""
    engine_root = Path(__file__).resolve().parents[4]
    env = {k: v for k, v in os.environ.items()
           if k not in ("COORDINATOR_AGENT_VENDOR", "CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID", "COORDINATOR_SESSION_ID")}
    env.update(PYTHONPATH=str(engine_root), CLAUDECODE="1")
    env.update(caller or {})
    r = subprocess.run(
        [sys.executable, "-m", "coordinator_core.invoke", op, json.dumps(params),
         "--repo", str(repo), "--allow-unstamped-dispatch"],
        cwd=cwd, env=env, capture_output=True, text=True, creationflags=_NOWIN, timeout=300,
    )
    body = json.loads(r.stdout)
    return body.get("result", body)


def _start(repo: Path, cwd: Path, run_id: str, action: str = "start", caller: "dict | None" = None) -> dict:
    return _cli(repo, "dispatch.minted_run", {"run_id": run_id, "action": action}, cwd, caller)


def _minted(root: Path) -> None:
    rdir = root / "state" / "warp" / RUN
    rdir.mkdir(parents=True)
    (rdir / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    script = root / "scratch" / "warp" / f"{RUN}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// script\n", encoding="utf-8")


def _record(root: Path) -> dict:
    return json.loads((root / contract.parent_record_rel(_PARENT)).read_text(encoding="utf-8"))


def _view(root: Path) -> list:
    return run_close.release_view(root, contract.ParentRecord.from_json(_record(root)))[1]["released"]


def _released(root: Path) -> None:
    """A split whose research run was closed with evidence, so the build is released."""
    _split(root)
    run_close.sibling_release(root, _RESEARCH, landed_sha=None, closed_by="docs/trail.yaml")


def test_cli_start_names_the_native_call_with_the_real_args(repo, tmp_path):
    _minted(repo)
    out = _start(repo, tmp_path, RUN)
    assert out["ok"] is True and out["started"] is False and "NOT started" in out["message"], out
    call = out["next_action"]
    assert call["kind"] == "native-workflow"
    body = json.loads(call["command"].removeprefix("Workflow(").removesuffix(")"))
    assert body["scriptPath"] == out["script_path"]
    assert body["args"] == out["fire_params"]["args"] and list(body["args"]) == ["repoRoot"]
    assert "workflow.fire" not in json.dumps([call, out["message"]])


def _headless_caller(who: str, tmp_path: Path, monkeypatch) -> dict:
    """Child env for an autonomous Claude Code or a codex caller, on a temp dir of its own (the sentinel lives there)."""
    child_temp = tmp_path / "child-temp"
    child_temp.mkdir()
    env = {name: str(child_temp) for name in ("TMPDIR", "TEMP", "TMP")}
    if who == "non-native":
        return {**env, "COORDINATOR_AGENT_VENDOR": "codex", "CLAUDECODE": ""}
    sid = f"minted-run-test-{uuid.uuid4().hex}"
    with monkeypatch.context() as patch:
        patch.setattr(tempfile, "tempdir", str(child_temp))
        sentinel = autonomous_sentinel.sentinel_path(sid)
    assert child_temp in sentinel.parents, sentinel
    sentinel.parent.mkdir(parents=True, exist_ok=True)
    sentinel.write_text("", encoding="utf-8")
    return {**env, "CLAUDE_CODE_SESSION_ID": sid}


@pytest.mark.parametrize("who", ["autonomous", "non-native"])
def test_cli_start_names_a_headless_fire(repo, tmp_path, monkeypatch, who):
    _minted(repo)
    out = _start(repo, tmp_path, RUN, caller=_headless_caller(who, tmp_path, monkeypatch))
    assert out["ok"] is True and out["started"] is False, out
    call = out["next_action"]
    assert call["kind"] == "workflow-fire", out
    argv = shlex.split(call["command"])
    assert argv[:2] == ["coordinator-invoke", "workflow.fire"], call
    assert json.loads(argv[2]) == out["fire_params"] and out["fire_params"]["executor"] == "headless"
    assert "headless" in out["message"] and "will not show in the TUI" in out["message"], out


def test_cli_released_start_then_abandon(repo, tmp_path):
    _split(repo)
    scratch = tmp_path / "scratch-rr"
    scratch.mkdir()
    (scratch / "final.md").write_text("body\n", encoding="utf-8")
    closed = _cli(repo, "research.close", {
        "scratch_dir": str(scratch), "tier": "corpus", "run_id": _RESEARCH, "topic_slug": "topic-rr",
        "outputs": ["final.md"], "sizing": _SIZING}, tmp_path)
    assert closed["released_runs"] == [_BUILD], closed
    sibling = (repo / contract.status_rel(_RESEARCH)).read_bytes()

    out = _start(repo, tmp_path, _BUILD)
    assert out["ok"] is True and out["released"] is True and out["started"] is False, out
    assert "released" in out["message"] and "NOT started" in out["message"]
    assert out["next_action"]["command"] == closed["released_fires"][0]["fire"]

    dropped = _start(repo, tmp_path, _BUILD, "abandon")
    assert dropped["ok"] is True, dropped
    assert _view(repo) == []
    assert (repo / contract.status_rel(_RESEARCH)).read_bytes() == sibling
    assert _record(repo)["runs"][0]["run_id"] == _RESEARCH and "hold_reason" not in _record(repo)["runs"][0]

    after = _start(repo, tmp_path, _BUILD)
    assert after["ok"] is False and after["refusal"].startswith(minted_run.REFUSAL_ABANDONED), after
    assert "next_action" not in after
    again = _start(repo, tmp_path, _BUILD, "abandon")
    assert again["ok"] is True and again["note"] == "already abandoned", again


def _call(root: Path, run_id: str, action: str, **extra) -> dict:
    return minted_run._handler({"run_id": run_id, "action": action, **extra}, root)


def test_abandon_stays_after_the_status_file_is_reaped(repo):
    _released(repo)
    assert _call(repo, _BUILD, "abandon")["ok"] is True
    (repo / contract.status_rel(_BUILD)).unlink()
    assert _view(repo) == []


def test_dry_run_abandon_writes_nothing(repo):
    _released(repo)
    before = (_record(repo), (repo / contract.status_rel(_BUILD)).read_bytes())
    assert _call(repo, _BUILD, "abandon", dry_run=True)["ok"] is True
    assert (_record(repo), (repo / contract.status_rel(_BUILD)).read_bytes()) == before


@pytest.mark.parametrize("status", [
    None,
    '{"status": "running", "parent_id": "ask-p1"}',
    '{"status": "landed", "parent_id": "ask-p1", "sha": "a"}',
    "not json",
])
def test_waiting_started_landed_or_unreadable_is_not_released(repo, status):
    if status is None:
        _split(repo)
    else:
        _released(repo)
        (repo / contract.status_rel(_BUILD)).write_text(status, encoding="utf-8")
    before = _record(repo)
    for action in ("start", "abandon"):
        out = _call(repo, _BUILD, action)
        assert out["refusal"].startswith(minted_run.REFUSAL_NOT_FOUND), out
    assert _record(repo) == before


def test_unknown_id_is_still_run_not_found(repo):
    _released(repo)
    out = _call(repo, "nobody-knows", "start")
    assert out["refusal"].startswith(minted_run.REFUSAL_NOT_FOUND), out


@pytest.mark.parametrize("native,autonomous", [(False, False), (True, True)])
def test_headless_caller_is_told_the_run_will_not_show(tmp_path, monkeypatch, native, autonomous):
    (tmp_path / ".git").mkdir()
    _minted(tmp_path)
    monkeypatch.setattr(minted_run, "_native_caller", lambda: native)
    monkeypatch.setattr(minted_run, "_caller_autonomous", lambda: autonomous)
    out = _call(tmp_path, RUN, "start")
    assert out["next_action"]["kind"] == "workflow-fire", out
    assert out["next_action"]["command"].startswith("coordinator-invoke workflow.fire ")
    assert "headless" in out["message"] and "TUI" in out["message"]


def test_headless_caller_without_a_route_is_told_why(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    _minted(tmp_path)
    monkeypatch.setattr(minted_run, "_native_caller", lambda: False)
    monkeypatch.setattr(minted_run, "attach_fire_params", lambda *a, **k: "RoutingUnresolved: no route")
    out = _call(tmp_path, RUN, "start")
    assert out["next_action"]["command"] is None and "no route" in out["message"], out


def test_dry_run_start_says_nothing_was_prepared(tmp_path):
    (tmp_path / ".git").mkdir()
    _minted(tmp_path)
    out = _call(tmp_path, RUN, "start", dry_run=True)
    assert out["started"] is False and "nothing was prepared" in out["message"], out
    assert out["next_action"]["kind"] == "minted-run-start" and '"action":"start"' in out["next_action"]["command"]


def test_caller_autonomous_reads_the_session_sentinel(tmp_path, monkeypatch):
    from coordinator_core.session import core

    monkeypatch.setattr(core, "carried_session_id", lambda: "s-auto")
    monkeypatch.setattr(autonomous_sentinel, "sentinel_read_path", lambda sid: tmp_path if sid == "s-auto" else None)
    assert minted_run._caller_autonomous() is True
    monkeypatch.setattr(core, "carried_session_id", lambda: "s-attended")
    assert minted_run._caller_autonomous() is False


@pytest.mark.parametrize("native,autonomous", [(True, False), (False, False), (True, True)])
def test_staged_refire_reply_says_not_started(tmp_path, monkeypatch, native, autonomous):
    monkeypatch.setattr(minted_run, "_native_caller", lambda: native)
    monkeypatch.setattr(minted_run, "_caller_autonomous", lambda: autonomous)
    monkeypatch.setattr(minted_run, "_run_sizing", lambda root, run_id: "state/sizings/s.yaml")
    out = minted_run._resume_in_place(tmp_path, RUN, "start")
    assert out["started"] is False and "NOT started" in out["message"], out
    assert out["next_action"]["kind"] == "engine-ask-refire"
    attended = native and not autonomous
    assert out["next_action"]["command"].startswith("Workflow(") is attended
    assert ("headless" in out["message"] and "TUI" in out["message"]) is not attended


def test_staged_refire_without_a_recorded_sizing_names_no_call(tmp_path):
    out = minted_run._resume_in_place(tmp_path, RUN, "start")
    assert out["next_action"]["command"] is None and "no sizing is recorded" in out["message"], out


@pytest.mark.parametrize("who", ["autonomous", "non-native"])
def test_cli_released_start_names_a_headless_submit(repo, tmp_path, monkeypatch, who):
    _released(repo)
    out = _start(repo, tmp_path, _BUILD, caller=_headless_caller(who, tmp_path, monkeypatch))
    assert out["ok"] is True and out["released"] is True and out["started"] is False, out
    call = out["next_action"]
    assert call["kind"] == "engine-ask-submit", out
    argv = shlex.split(call["command"])
    assert argv[:2] == ["coordinator-invoke", "engine_ask.submit"], call
    assert json.loads(argv[2]) == {"sizing": out["sizing"], "executor": "headless"}
    assert "headless" in out["message"] and "TUI" in out["message"], out
