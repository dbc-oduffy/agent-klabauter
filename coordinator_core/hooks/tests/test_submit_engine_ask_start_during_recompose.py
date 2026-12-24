"""A halted run started while its recompose claim is held never fires an unbound script.

The compose-time fallback in `ask_compose._gate_verdict_call` (reason phrase `no engine op bound`) is reached when the
started script has no `engineOp` or an empty `_runId`, or when the host gate answers for a different run id
(`_gateReplyOk`). These tests interleave the start (the hook's refire path) with a recompose whose claim is held and
assert the script the start hands out is bound to the halted run's id and never the interim or prior resume script.
"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.ops.dispatch_emit import halt_resume_build, halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir
from coordinator_core.hooks.tests.test_submit_engine_ask_recompose_emit_race import (  # noqa: F401
    _REFIRER,
    _emit,
    _first_refire,
    _halt_revised,
    _recompose,
    composed,
    repo,
)
from coordinator_core.ops.dispatch_emit.tests.test_refire_inherits_halted_base import REL, WARP

pytestmark = pytest.mark.complete

_NO_ENGINE_PHRASE = "no engine op bound"
_STALE_BODY = "// stale prior resume script: no engineOp, no _runId bound\n"


@pytest.fixture(autouse=True)
def _plugin_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")


def _payload(repo: Path) -> dict:
    return {
        "tool_name": "Workflow", "cwd": str(repo), "session_id": _REFIRER, "tool_use_id": "toolu_refire",
        "tool_input": {"name": "coordinator:engine-ask", "args": {"sizing": REL}},
    }


def _bound_run_id(script_text: str) -> str:
    """The run id a script binds: `const _runId = '<id>'`, or the minified `const <name>='<id>';` ahead of the gate call."""
    found = re.findall(r"const _runId = '([^']*)';", script_text) or re.findall(
        r"const \w+='(warp-[^']*)';", script_text
    )
    (only,) = set(found)
    return only


def _fallback_is_guarded(script_text: str) -> None:
    """Every in-process fallback literal sits behind the `engineOp` and non-empty `_runId` guard."""
    hits = [m.start() for m in re.finditer(_NO_ENGINE_PHRASE, script_text)]
    assert hits
    for at in hits:
        # minified: the 'function' literal and the run-id const carry short names
        assert re.search(r"typeof engineOp === [\w$']+ && [\w$]+ \?", script_text[max(0, at - 700) : at])


def _launched_child(env: dict) -> dict:
    """The one child of the launcher the hook wrote for the start."""
    script = Path(env["hookSpecificOutput"]["updatedInput"]["scriptPath"])
    line = next(x for x in script.read_text(encoding="utf-8").splitlines() if x.startswith("const EMITTED = "))
    (child,) = json.loads(line[len("const EMITTED = "):].rstrip().rstrip(";"))
    return child


@pytest.mark.parametrize("arm", ["stale-prior-script", "script-not-yet-present"])
def test_a_start_beside_a_held_recompose_claim_fires_the_bound_emit_script_not_the_resume_script(
    repo, composed, monkeypatch, arm
):
    _halt_revised(repo, with_peer=False)
    rd = record_dir(repo, WARP)
    resume = rd / halt_resume_build.COMPOSED_SCRIPT_FILE
    if arm == "stale-prior-script":
        resume.write_text(_STALE_BODY, encoding="utf-8")
    assert hrr.claim_recompose(rd, time.time(), hrr.RECOMPOSE_TTL_S)
    monkeypatch.setattr(hook, "_spawn_recompose", lambda root, run_id: pytest.fail("spawned beside a live claim"))

    env = hook.evaluate(_payload(repo), emit=lambda p, r: pytest.fail("plain emit"))

    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    assert "an earlier background recompose is still running" in json.dumps(env)
    child = _launched_child(env)
    assert child["run_id"] == WARP
    assert child["path"] == f"{RUN_DIR_ROOT}/{WARP}.workflow.mjs"
    assert not child["path"].endswith(halt_resume_build.COMPOSED_SCRIPT_FILE)
    if arm == "stale-prior-script":
        assert resume.read_text(encoding="utf-8") == _STALE_BODY
    started = (repo / child["path"]).read_text(encoding="utf-8")
    assert _bound_run_id(started) == WARP
    _fallback_is_guarded(started)


@pytest.mark.parametrize("order", ["recompose-then-emit", "emit-then-recompose", "at-once"])
def test_every_interleaving_of_emit_and_recompose_starts_a_script_bound_to_the_reserved_run_id(
    repo, composed, monkeypatch, order
):
    _halt_revised(repo, with_peer=False)
    child, recompose_run = _first_refire(repo, monkeypatch)
    assert recompose_run == child.run_id == WARP
    errors: list = []

    def build() -> None:
        try:
            _recompose(repo, recompose_run)
        except Exception as exc:  # noqa: BLE001 -- surfaced by the assertion below
            errors.append(exc)

    if order == "recompose-then-emit":
        build()
        reply = _emit(repo, child)
    elif order == "emit-then-recompose":
        reply = _emit(repo, child)
        build()
    else:
        worker = threading.Thread(target=build)
        worker.start()
        try:
            reply = _emit(repo, child)
        finally:
            worker.join(timeout=60)

    assert not errors, errors
    assert reply["run_id"] == WARP
    started = Path(reply["path"]).read_text(encoding="utf-8")
    assert _bound_run_id(started) == reply["run_id"]
    resume = record_dir(repo, WARP) / halt_resume_build.COMPOSED_SCRIPT_FILE
    if resume.is_file():
        assert _bound_run_id(resume.read_text(encoding="utf-8")) == WARP
