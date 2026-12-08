"""workflow.revise renders its refire next.call in the calling host family's native form."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.pipeline_run import REVISIONS_MARKER as MARKER
from coordinator_core.warp_fire import NO_WORKFLOW_HOSTS

SIZING = "state/sizings/2026-12/x.yaml"
PIPE = "pipeline-research-20261205T100000-a4edbd"
SESSION = "sess-refire-1"
_HOST_ENV = ("COORDINATOR_AGENT_VENDOR", "COORDINATOR_AGENT_SESSION", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in _HOST_ENV:
        monkeypatch.delenv(key, raising=False)
    (tmp_path / ".git").mkdir()
    d = tmp_path / RUN_DIR_ROOT
    (d / PIPE).mkdir(parents=True)
    (d / f"{PIPE}.workflow.mjs").write_text(
        f'// {MARKER}\nresearch.close({{"sizing": {json.dumps(SIZING)}}})\n', encoding="utf-8"
    )
    (d / f"{PIPE}.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")
    (d / PIPE / "halted.md").write_text("halted", encoding="utf-8")
    return tmp_path


def _revise_call(root: Path) -> str:
    reply = rl._handler({"run_id": PIPE, "note": "x"}, repo_root=root)
    assert reply["next"]["kind"] == "refire", reply
    return reply["next"]["call"]


@pytest.mark.parametrize("host", sorted(NO_WORKFLOW_HOSTS))
def test_workflow_less_host_gets_the_cli_submit(repo: Path, monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    monkeypatch.setenv("COORDINATOR_AGENT_VENDOR", host)
    monkeypatch.setenv("COORDINATOR_AGENT_SESSION", SESSION)
    call = _revise_call(repo)
    assert call.startswith("coordinator-invoke engine_ask.submit ")
    assert "Workflow(" not in call
    args = json.loads(call.split(" ", 2)[2].strip("'"))
    assert args["sizing"] == SIZING and args["session_id"] == SESSION and args["caller"] == f"{host}-em"


def test_claude_host_keeps_exactly_one_workflow_call(repo: Path) -> None:
    call = _revise_call(repo)
    assert call.count("Workflow(") == 1
    assert "engine_ask.submit" not in call


@pytest.mark.parametrize("host", sorted(NO_WORKFLOW_HOSTS))
def test_every_refire_caller_shape_is_host_native(monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    monkeypatch.setenv("COORDINATOR_AGENT_VENDOR", host)
    monkeypatch.setenv("COORDINATOR_AGENT_SESSION", SESSION)
    for kwargs in ({}, {"halted": True}, {"unclaimed": (None, [])}):
        call = rl._refire(SIZING, None, **kwargs)["next"]["call"]
        assert call.startswith("coordinator-invoke engine_ask.submit ") and "Workflow(" not in call

