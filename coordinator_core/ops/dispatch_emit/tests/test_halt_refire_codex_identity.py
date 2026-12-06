"""A Codex halt next_action prints a submit carrying session_id and caller, or names the missing key."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import engine_ask_submit
from coordinator_core.ops.dispatch_emit import halt_refire as hr
from coordinator_core.win_portability import no_console_creationflags

_ASK_CALL = 'Workflow({name: "coordinator:engine-ask", args: {"sizing": "state/sizings/s.yaml", "resume_run_id": "r1"}})'
_IDENTITY_ENVS = ("CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID", "COORDINATOR_AGENT_VENDOR", "COORDINATOR_AGENT_SESSION")


@pytest.fixture
def clean_env(monkeypatch):
    for key in _IDENTITY_ENVS:
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


def _envelope(**kw):
    return hr.refire_next_action(call=_ASK_CALL, run_id="r1", sizing="s.yaml", halted="review_blocked", host="codex", **kw)


def _printed_args(call: str) -> dict:
    prefix = hr.INVOKE_SUBMIT + " '"
    assert call.startswith(prefix) and call.endswith("'")
    return json.loads(call[len(prefix):-1])


def test_printed_codex_refire_carries_session_id_from_the_host_env(clean_env) -> None:
    clean_env.setenv("CODEX_THREAD_ID", "thread-abc")
    env = _envelope()
    args = _printed_args(env["call"])
    assert args["session_id"] == "thread-abc" and args["caller"] == "codex-em"
    assert env["detail"] is None


def test_printed_refire_passes_the_submit_identity_resolution_as_is(clean_env) -> None:
    clean_env.setenv("CODEX_THREAD_ID", "thread-abc")
    args = _printed_args(_envelope()["call"])
    resolved = engine_ask_submit._with_bound_identity(args, None)
    assert all(engine_ask_submit._present(resolved.get(k)) for k in ("session_id", "caller"))


def test_bound_resume_session_wins_over_the_env(clean_env) -> None:
    clean_env.setenv("CODEX_THREAD_ID", "thread-env")
    token = hr.RESUME_SESSION_ID.set("bound-sid")
    try:
        assert _printed_args(_envelope()["call"])["session_id"] == "bound-sid"
    finally:
        hr.RESUME_SESSION_ID.reset(token)


def test_no_resolvable_session_names_the_missing_key_in_detail(clean_env) -> None:
    env = _envelope()
    assert "session_id" not in _printed_args(env["call"])
    assert env["detail"].startswith("identity-unresolved: session_id missing")


def test_a_resolved_session_leaves_the_refusal_out_and_a_claude_host_is_unchanged(clean_env) -> None:
    clean_env.setenv("CODEX_THREAD_ID", "thread-abc")
    assert hr.identity_refusal("codex") is None
    clean_env.delenv("CODEX_THREAD_ID")
    claude = hr.refire_next_action(call=_ASK_CALL, run_id="r1", sizing="s.yaml", halted="review_blocked", host=None)
    assert claude["call"] == _ASK_CALL and claude["detail"] is None


def test_the_env_session_of_another_vendor_does_not_stand_in(clean_env) -> None:
    clean_env.setenv("ANTIGRAVITY_CONVERSATION_ID", "agy-1")
    assert hr.composing_session_id("codex") is None
    assert hr.composing_session_id("agy") == "agy-1"


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
def test_js_path_prints_session_id_from_the_host_env(clean_env, tmp_path: Path) -> None:
    clean_env.setenv("CODEX_THREAD_ID", "thread-abc")
    js = hr.refire_next_action_js(json.dumps(_ASK_CALL), "_halted.next_action", "'refusal'", "'why'", host="codex")
    script = (
        "let _runId='r1', _sizingRel='s';\nlet _halted={refused:'', next_action:'x'};\n" + js
        + "\n_refireNextAction();\nconsole.log(_halted.next_action.call);"
    )
    f = tmp_path / "t.js"
    f.write_text(script)
    out = subprocess.run(["node", str(f)], capture_output=True, text=True, check=True, **no_console_creationflags()).stdout
    assert _printed_args(out.strip()) == {
        "sizing": "state/sizings/s.yaml", "resume_run_id": "r1", "session_id": "thread-abc", "caller": "codex-em",
    }
