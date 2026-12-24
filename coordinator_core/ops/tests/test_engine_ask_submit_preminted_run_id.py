"""`workflow.revise stop_after=plan` on a staged run returns a `next.call` naming `preminted_run_id`; handed
verbatim to `engine_ask.submit` as a Codex host runs it, the submit binds the emit to the reserved plan-only
child and an id that is no such reserved child is refused before any mint."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.ops import engine_ask_submit as op
from coordinator_core.ops.dispatch_emit import ask_contract as ac
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.halt_refire import host_native_call
from coordinator_core.ops.dispatch_emit.tests.test_revise_reused_sizing import REL, _bound, repo as _sizing_repo  # noqa: F401
from coordinator_core.ops.workflow_fire import authority
from coordinator_core.ops.workflow_fire import op as fire_op

pytestmark = pytest.mark.complete

SESSION = "11111111-2222-3333-4444-555555555555"
NATIVE_PREFIX = "coordinator-invoke engine_ask.submit "


@pytest.fixture
def repo(_sizing_repo: Path) -> Path:
    path = _sizing_repo / REL
    path.write_text(path.read_text(encoding="utf-8").replace("tshirt: XS", "tshirt: M"), encoding="utf-8", newline="\n")
    return _sizing_repo


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list:
    """An owner session through the op's real gates; the emit is recorded and the fire is never taken."""
    seen: list = []

    def emit(params, root):
        seen.append(params)
        script = Path(root) / "emitted.js"
        script.write_text("// emitted\n", encoding="utf-8")
        return {"path": str(script), "run_id": params.get("preminted_run_id"), "fire_args": {}}

    monkeypatch.setenv("COORDINATOR_SESSION_ID", SESSION)
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(SESSION, "em", {}))
    monkeypatch.setattr(authority, "require_submission_em", lambda *a, **k: None)
    def mint(params, root):
        seen.append(params)
        return {"ok": True, "run_id": params.get("preminted_run_id")}

    monkeypatch.setattr(hook, "_default_emit", emit)
    monkeypatch.setattr(hook, "_mint_run", mint)
    monkeypatch.setattr(hook, "_EMIT_HAND_OFF", lambda root, params, run_id: True)
    monkeypatch.setattr(fire_op,"_workflow_fire", lambda params, cwd: {"fire_id": "f1"})
    return seen


def _revise_staged(repo: Path) -> dict:
    _bound(repo, "run-one", ask="first ask")
    (rl.run_dir(repo, "run-one") / "manifest.json").write_text("{}", encoding="utf-8")
    reply = rl._handler({"run_id": "run-one", "stop_after": "plan", "from": "em-1"}, repo_root=repo)
    assert reply["ok"] is True, reply
    return reply


def _next_call_params(reply: dict, repo: Path) -> dict:
    """The revise reply's own next.call as a Codex host runs it, plus the submit's session and cwd."""
    native = host_native_call(reply["next"]["call"], "codex")
    assert native.startswith(NATIVE_PREFIX) and native.endswith("'"), native
    params = json.loads(native[len(NATIVE_PREFIX) + 1:-1])
    assert params["stop_after"] == "plan" and params["preminted_run_id"] == reply["successor"]
    return {**params, "session_id": SESSION, "cwd": str(repo), "fire": False}


def test_the_revises_next_call_binds_the_emit_to_the_reserved_child_with_stop_after_plan(repo, emitted) -> None:
    reply = _revise_staged(repo)
    succ = reply["successor"]
    out = op._engine_ask_submit(_next_call_params(reply, repo), repo)
    assert "refused" not in out, out
    assert out["run_id"] == succ and out["resumed_from"] == "run-one" and out["stop_after"] == "plan"
    assert out["sizing_rel"] == REL
    assert [(p["preminted_run_id"], p["stop_after"], p["sizing_path"]) for p in emitted] == [(succ, "plan", REL)]
    assert ac.stop_after_plan_live(ac.record_dir(repo, succ))


@pytest.mark.parametrize("case", ["unknown-id", "wrong-sizing-shape", "no-resumed-from", "emitted", "other-sizing", "ask-form"])
def test_a_preminted_id_that_is_no_reserved_child_is_refused_before_any_emit(repo, emitted, case: str) -> None:
    reply = _revise_staged(repo)
    succ = reply["successor"]
    params = _next_call_params(reply, repo)
    rd = rl.run_dir(repo, succ)
    if case == "unknown-id":
        params["preminted_run_id"] = succ[:-6] + "ffffff"
    elif case == "wrong-sizing-shape":
        params["preminted_run_id"] = "warp-other-stem-20261216T000000-abcdef"
    elif case == "no-resumed-from":
        data = rl.read_run(rd)
        data.pop(rl.RESUMED_FROM_FIELD)
        (rd / rl.RUN_FILE).write_text(json.dumps(data), encoding="utf-8")
    elif case == "emitted":
        (rd / "manifest.json").write_text("{}", encoding="utf-8")
    elif case == "other-sizing":
        data = rl.read_run(rd)
        data["sizing_rel"] = "state/sizings/2026-10-02-else.yaml"
        (rd / rl.RUN_FILE).write_text(json.dumps(data), encoding="utf-8")
    else:
        params = {k: v for k, v in params.items() if k != "sizing"}
        params["ask"], params["ask_source"] = "do the thing", "pm"
    out = op._engine_ask_submit(params, repo)
    assert out.get("refused") in ("gate-refused", "bad-request"), out
    assert "preminted_run_id" in out["reason"]
    assert emitted == []
