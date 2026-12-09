"""A resume script fired with no run token refuses at step 0, before any dispatch, and a no-token halt names the one-call recovery."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, halt_resume_build as hrb, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.halt_pauses import resume_command_for
from coordinator_core.ops.dispatch_emit.tests._node_support import payload_file
from coordinator_core.session.core import SESSION_ENV_PRECEDENCE

REL = "state/sizings/2026-10-16-resume-token.yaml"
RUN = "warp-2026-10-16-resume-token-20260101T000000-aaaaaa"
BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
BASE = "a" * 40
TOKEN = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    for name in SESSION_ENV_PRECEDENCE:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: BLITZ)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
        "interaction_mode": "pm", "deliverable_id": "dlv-refire-abc123",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-10-16", "mode": "pm"}},
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    return tmp_path


def _resume_text(repo: Path) -> str:
    halted_run.write_halt_marker(record_dir(repo, RUN), halted="criterion", sizing_rel=REL, run_base_sha=BASE)
    stored = hrb.build(repo, RUN)
    return (repo / stored["composed_script_rel"]).read_text(encoding="utf-8")


def _guard_line(text: str) -> str:
    lines = [ln for ln in text.splitlines() if ln.startswith("  if (!_RUN_TOKEN) { return { halted:")]
    assert len(lines) == 1, lines
    return lines[0]


def _step0(guard: str, args_js: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    program = (
        "(async () => {\n"
        f"const args = {args_js}; const _runId = {json.dumps(RUN)};\n"
        + ask_compose._RUN_TOKEN_DECL_JS + "\n"
        + guard + "\n"
        "console.log(JSON.stringify({ reached: true }));\n"
        "})().then((r) => { if (r) console.log(JSON.stringify(r)); });"
    )
    out = subprocess.run(
        [node, "-e", "eval(require('fs').readFileSync(process.env.PROG_FILE,'utf8'))"],
        env={**os.environ, "PROG_FILE": payload_file(program)},
        capture_output=True, text=True, timeout=30, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_the_resume_script_refuses_at_step_0_before_any_dispatch(repo: Path) -> None:
    text = _resume_text(repo)
    guard = text.index(_guard_line(text))
    assert text.index(ask_compose._RUN_TOKEN_DECL_JS) < guard
    first_dispatch = min(
        i for i in (text.find("phase('", guard), text.find("await _agent", guard), text.find("await agent(", guard)) if i >= 0
    )
    assert guard < first_dispatch


@pytest.mark.spawns_process
def test_a_resume_script_without_a_token_returns_a_refusal_naming_the_start_command(repo: Path) -> None:
    guard = _guard_line(_resume_text(repo))

    out = _step0(guard, "undefined")

    assert out["halted"] == out["kind"] == ask_compose.HALT_REFUSAL
    assert resume_command_for(RUN) in out["reason"]
    assert out["reason"].startswith("resume script refused at step 0")


@pytest.mark.spawns_process
def test_a_resume_script_with_a_token_passes_step_0(repo: Path) -> None:
    guard = _guard_line(_resume_text(repo))

    assert _step0(guard, json.dumps({"runToken": TOKEN})) == {"reached": True}


def test_a_script_that_is_not_a_resume_script_carries_no_step_0_refusal(repo: Path) -> None:
    text = ask_compose.compose_ask_script(
        repo_root=repo.as_posix(), prompt=None, sizing_rel=REL, run_id=RUN, session_id=None, in_run_commit=True,
    )
    assert "resume script refused at step 0" not in text


def test_a_no_token_commit_halt_names_the_one_call_recovery(repo: Path) -> None:
    halted_run.write_halt_marker(
        record_dir(repo, RUN), halted="commit", sizing_rel=REL, run_base_sha=BASE,
        reason=ask_compose.NO_RUN_TOKEN_COMMIT_REASON,
    )

    marker = halted_run._read(record_dir(repo, RUN))

    assert marker["reason"].startswith(ask_compose.NO_RUN_TOKEN_COMMIT_REASON)
    assert resume_command_for(RUN) in marker["reason"]


def test_any_other_halt_reason_is_left_unchanged(repo: Path) -> None:
    halted_run.write_halt_marker(
        record_dir(repo, RUN), halted="commit", sizing_rel=REL, run_base_sha=BASE, reason="tests red",
    )

    assert halted_run._read(record_dir(repo, RUN))["reason"] == "tests red"
