"""A fire that ended on an engine defect is re-fired in place by `refire`; a live fire never is."""
import hashlib
import time
from pathlib import Path

import pytest

from coordinator_core.hooks.tests.test_submit_engine_ask_real_emit import repo  # noqa: F401
from coordinator_core.ops.workflow_fire import fire


@pytest.fixture
def target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    script = tmp_path / "flow.mjs"
    script.write_text("// emitted flow\n", encoding="utf-8")
    registry = tmp_path / "fires"
    monkeypatch.setattr(fire, "_resolve_target_repo", lambda *a: str(tmp_path))
    monkeypatch.setattr(fire, "_registry_dir", lambda *a: registry)
    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda: str(tmp_path))
    monkeypatch.setattr(fire, "_publish_lag_message", lambda *a: None)
    monkeypatch.setattr(fire, "_driver_live", lambda record: True)
    monkeypatch.setattr(fire.time, "sleep", lambda *a: None)
    started = []

    class Child:
        pid = 4242

        def __init__(self, *a, **kw) -> None:
            started.append(kw)

        def poll(self) -> None:
            return None

    monkeypatch.setattr(fire.subprocess, "Popen", Child)
    return script, hashlib.sha256(script.read_bytes()).hexdigest(), started


def _end(previous: dict) -> None:
    path = fire._record_path(fire._registry_dir(), previous["fire_id"])
    fire._write_record(path, {**previous, "state": "exited", "execution_started": True, "exit_code": 1})


def test_terminal_match_names_the_refire_route(target) -> None:
    script, digest, started = target
    previous = fire.fire_workflow(str(script), expected=digest)
    _end(previous)
    again = fire.fire_workflow(str(script), expected=digest)
    assert again["already_fired"] and again["fire_id"] == previous["fire_id"]
    assert "refire: true" in again["refire_hint"]
    assert len(started) == 1


def test_refire_starts_a_new_fire_past_an_ended_one(target) -> None:
    script, digest, started = target
    previous = fire.fire_workflow(str(script), expected=digest)
    _end(previous)
    again = fire.fire_workflow(str(script), expected=digest, refire=True)
    assert again["fire_id"] != previous["fire_id"] and not again.get("already_fired")
    assert len(started) == 2


def test_authority_refused_mint_keeps_its_run_and_fires_later_from_a_verified_em(repo, monkeypatch) -> None:
    import json

    from coordinator_core.invoke.__main__ import _dispatch_argv
    from coordinator_core.ops import engine_ask_submit
    from coordinator_core.ops.dispatch_emit import minted_run, run_token
    from coordinator_core.ops.workflow_fire import authority, headless
    from coordinator_core.ops.workflow_fire.op import _workflow_fire
    from coordinator_core.session import host_session_registry

    root = repo
    sid = "11111111-2222-3333-4444-555555555555"
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(sid, "unknown", {}))
    monkeypatch.setattr(host_session_registry, "lookup", lambda s: None)
    monkeypatch.setattr(engine_ask_submit, "_with_bound_identity",
                        lambda ident, repo_root: {**ident, "session_id": sid, "caller": "grok-em", "cwd": str(root)})
    started = []
    monkeypatch.setattr(headless, "start", lambda *a, **kw: started.append((a, kw)) or {"fire_id": "later"})
    params = {"ask": "add an offline fixture", "ask_source": "relayed", "caller": "grok-em",
              "session_id": sid, "cwd": str(root), "backend": "grok"}
    stdout, _, _ = _dispatch_argv(
        ["engine_ask.submit", json.dumps(params), "--repo", str(root), "--bare"], str(root.parent), allow_warm=False)
    minted = json.loads(stdout)
    # A submit that outlives the emit answers with the refused start instead of `emit_pending`.
    assert minted.get("status") == "emit_pending" or (minted.get("fire_params") and minted.get("fire_error")), minted
    assert not started
    assert run_token._read_rec(root, minted["run_id"]) is not None
    refused = minted_run._start(root, minted["run_id"])
    for _ in range(45):
        if refused.get("status") != "emit_pending":
            break
        time.sleep(2)
        refused = minted_run._start(root, minted["run_id"])
    assert not started
    route = refused["fire_params"]
    script = Path(route["script_path"])
    assert script.is_file()
    assert hashlib.sha256(script.read_bytes()).hexdigest() == route["expected"]
    refused = {"run_id": minted["run_id"], "sha256": route["expected"], "fire_args": route.get("args")}

    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(sid, "em", {}))
    fire_params = {"script_path": str(script), "expected": refused["sha256"], "executor": "headless",
                   "backend": "grok", "caller_session_id": sid, "run_id": refused["run_id"]}
    if refused.get("fire_args"):
        fire_params["args"] = refused["fire_args"]
    fired = _workflow_fire(fire_params, root)
    assert fired["fire_id"] == "later" and len(started) == 1


def test_refire_never_duplicates_a_live_fire(target) -> None:
    script, digest, started = target
    previous = fire.fire_workflow(str(script), expected=digest)
    again = fire.fire_workflow(str(script), expected=digest, refire=True)
    assert again["fire_id"] == previous["fire_id"] and again["already_fired"]
    assert "refire_hint" not in again
    assert len(started) == 1


def _ask_script(tmp_path: Path) -> tuple[Path, str]:
    script = tmp_path / "scratch" / "warp" / "ask-20261203T203209-e2633e.workflow.mjs"
    script.parent.mkdir(parents=True)
    script.write_text("// resume script\n", encoding="utf-8")
    return script, hashlib.sha256(script.read_bytes()).hexdigest()


def _op_fire(script: Path, digest: str, tmp_path: Path, **extra) -> dict:
    from types import SimpleNamespace

    from coordinator_core.ops.workflow_fire.op import _fire_authorized

    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger

    ledger.bind_verified_route(tmp_path, ASK_RUN, {"version": 1, "session_id": OWNER, "provider": "claude"})
    params = {"script_path": str(script), "expected": digest, "executor": "claude", "backend": "claude", **extra}
    return _fire_authorized(params, tmp_path, SimpleNamespace(role="em", session_id="s"))


def test_op_fire_of_a_failed_resume_script_starts_a_new_claude_fire(target, tmp_path: Path) -> None:
    _, _, started = target
    script, digest = _ask_script(tmp_path)
    previous = _op_fire(script, digest, tmp_path)
    _end(previous)
    again = _op_fire(script, digest, tmp_path)
    assert again["fire_id"] != previous["fire_id"]
    assert not again.get("already_fired") and again.get("started") is not False
    assert len(started) == 2


def test_op_fire_of_a_live_resume_script_says_it_started_nothing(target, tmp_path: Path) -> None:
    _, _, started = target
    script, digest = _ask_script(tmp_path)
    previous = _op_fire(script, digest, tmp_path)
    again = _op_fire(script, digest, tmp_path)
    assert again["fire_id"] == previous["fire_id"] and again["already_fired"] is True
    assert again["started"] is False and "no new fire started" in again["not_started"]
    assert len(started) == 1


def test_op_fire_of_a_succeeded_resume_script_says_it_started_nothing(target, tmp_path: Path) -> None:
    _, _, started = target
    script, digest = _ask_script(tmp_path)
    previous = _op_fire(script, digest, tmp_path)
    _clean_exit(previous, tmp_path, "landed")
    again = _op_fire(script, digest, tmp_path)
    assert again["fire_id"] == previous["fire_id"] and again["started"] is False
    assert len(started) == 1


ASK_RUN = "ask-20261203T203209-e2633e"
OWNER = "11111111-1111-4111-8111-111111111111"


def _clean_exit(previous: dict, tmp_path: Path, stage: "str | None") -> None:
    import json

    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if stage is not None:
        rd = record_dir(tmp_path, ASK_RUN)
        rd.mkdir(parents=True, exist_ok=True)
        (rd / "run-stage.json").write_text(json.dumps({"stage": stage}), encoding="utf-8")
    path = fire._record_path(fire._registry_dir(), previous["fire_id"])
    fire._write_record(path, {**previous, "state": "exited", "execution_started": True, "exit_code": 0,
                              "run_id": ASK_RUN, "repo_root": str(tmp_path)})


@pytest.mark.parametrize("stage", ["halted", None])
def test_default_retry_of_a_clean_exit_not_landed_ask_fire_starts_a_new_fire(target, tmp_path: Path, stage) -> None:
    _, _, started = target
    script, digest = _ask_script(tmp_path)
    previous = _op_fire(script, digest, tmp_path)
    _clean_exit(previous, tmp_path, stage)
    again = _op_fire(script, digest, tmp_path)
    assert again["fire_id"] != previous["fire_id"]
    assert not again.get("already_fired") and again.get("started") is not False
    assert len(started) == 2


def test_default_retry_of_a_chained_clean_exit_ask_fire_still_dedupes(
        target, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import minted_run

    monkeypatch.setattr(minted_run, "pending_chained_child", lambda root, run_id: "ask-child")
    _, _, started = target
    script, digest = _ask_script(tmp_path)
    previous = _op_fire(script, digest, tmp_path)
    _clean_exit(previous, tmp_path, "halted")
    again = _op_fire(script, digest, tmp_path)
    assert again["fire_id"] == previous["fire_id"] and again["already_fired"] is True and again["started"] is False
    assert len(started) == 1


def test_an_unreadable_chained_child_check_dedupes_rather_than_refires(
        target, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import minted_run

    def _unreadable(root, run_id):
        raise OSError("registry unreadable")

    monkeypatch.setattr(minted_run, "pending_chained_child", _unreadable)
    _, _, started = target
    script, digest = _ask_script(tmp_path)
    previous = _op_fire(script, digest, tmp_path)
    _clean_exit(previous, tmp_path, "halted")
    again = _op_fire(script, digest, tmp_path)
    assert again["fire_id"] == previous["fire_id"] and again["already_fired"] is True
    assert len(started) == 1


def test_default_retry_of_a_landed_ask_fire_still_dedupes(target, tmp_path: Path) -> None:
    _, _, started = target
    script, digest = _ask_script(tmp_path)
    previous = _op_fire(script, digest, tmp_path)
    _clean_exit(previous, tmp_path, "landed")
    again = _op_fire(script, digest, tmp_path)
    assert again["fire_id"] == previous["fire_id"] and again["already_fired"] is True and again["started"] is False
    assert len(started) == 1


def test_a_terminal_match_texts_name_the_one_recovery(target, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, started = target
    script, digest = _ask_script(tmp_path)
    previous = _op_fire(script, digest, tmp_path)
    _clean_exit(previous, tmp_path, "landed")
    again = _op_fire(script, digest, tmp_path)
    assert "refire: true" in again["not_started"] and "refire: true" in again["refire_hint"]
    assert "coordinator-invoke" in again["refire_hint"]

    from types import SimpleNamespace

    from coordinator_core.ops.workflow_fire import headless, op

    monkeypatch.setattr(headless, "start", lambda *a, **kw: {"fire_id": "f9", "state": "exited",
                                                              "execution_started": False, "exit_code": 2})
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger

    halt_root = tmp_path / "halt-root"
    halt_script, _ = _ask_script(halt_root)
    ledger.bind_verified_route(halt_root, ASK_RUN, {"version": 1, "session_id": OWNER, "provider": "codex"})
    halted = op._fire_authorized({"script_path": str(halt_script), "executor": "headless", "backend": "codex",
                                  "run_id": ASK_RUN}, halt_root, SimpleNamespace(role="em", session_id="s"))
    assert "refire: true" in halted["halt_cause"]
    assert "not cleared by a refire" not in halted["halt_cause"]
