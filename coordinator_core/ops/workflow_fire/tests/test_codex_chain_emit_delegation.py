"""A Codex workflow agent's tool shell drops env names containing KEY/SECRET/TOKEN, so its own-run
sizing-gate chain emit must carry the fire token back in through the Codex shell policy; direct,
unrelated and duplicate emits stay refused."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from coordinator_core import session_hub_path
from coordinator_core.testing import git_setup
from coordinator_core.codex_runner import workflow as native_agents
from coordinator_core.ops.dispatch_emit import ask_gate, minted_run, staged_stall
from coordinator_core.ops.dispatch_emit import op as emit_op
from coordinator_core.ops.workflow_fire import authority, headless_agents
from coordinator_core.ops.workflow_fire.receipt import (
    FIRE_CARRIER_ENV, FIRE_TOKEN_ENV, carry_fire_token, fire_token_digest)
from coordinator_core.ops.workflow_fire.tests.test_headless_agents import SCHEMA, admission, fake_cli  # noqa: F401
from coordinator_core.session.caller_env import bind_caller_env

RUN_ID = "ask-20261213T000000-codex1"
OWNER = "afeafcd3-8600-4000-8000-000000000001"
FIRE_TOKEN = "codex-fire-token"
REFUSAL = "engine-fire-refused: dispatch.emit fires an engine run and is refused from a subagent or engine child"
AGENT_ENV = {
    FIRE_TOKEN_ENV: FIRE_TOKEN,
    "COORDINATOR_AGENT_ROLE": "workflow-agent",
    "COORDINATOR_PARENT_SESSION_ID": OWNER,
    "COORDINATOR_AGENT_PROVIDER": "codex",
    "PATH": "p",
}


def codex_tool_shell_env(env: dict[str, str]) -> dict[str, str]:
    """The env Codex hands a tool shell: default excludes drop KEY/SECRET/TOKEN names."""
    return {k: v for k, v in env.items() if not re.search(r"KEY|SECRET|TOKEN", k, re.IGNORECASE)}


@pytest.fixture
def codex_fire(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    script = tmp_path / "run.mjs"
    script.write_text("export const meta={}; return {};")
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    registry = tmp_path / "hub" / "workflow-fires"
    registry.mkdir(parents=True)
    monkeypatch.setattr(session_hub_path, "hub_for_common", lambda common: tmp_path / "hub")
    fire_id = "c" * 32
    script.with_name(script.name + ".emitted.json").write_text(
        json.dumps({"fire": {"fire_id": fire_id, "token_sha256": fire_token_digest(FIRE_TOKEN)}}))
    record = {"caller_session_id": OWNER, "backend": "codex", "fire_id": fire_id, "sha256": digest,
              "script_path": str(script.resolve()), "repo_root": str(tmp_path), "state": "running", "run_id": RUN_ID}
    path = registry / (fire_id + ".json")
    path.write_text(json.dumps(record))
    monkeypatch.setattr(authority.fire, "_resolve_target_repo", lambda *a: str(tmp_path))
    monkeypatch.setattr(authority.fire, "_registry_dir", lambda *a: registry)
    monkeypatch.setattr(staged_stall, "fire_records_for_run",
                        lambda root, run_id: [(path, json.loads(path.read_text()))] if run_id == RUN_ID else [])
    monkeypatch.setattr(minted_run, "chained_child", lambda root, run_id: None)
    return {"repo": tmp_path}


def _codex_shell_env() -> dict[str, str]:
    agent_env = dict(AGENT_ENV)
    carry_fire_token(agent_env)
    return codex_tool_shell_env(agent_env)


def _chain_emit(repo: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch, run_id: str = RUN_ID) -> dict:
    monkeypatch.setattr(ask_gate, "load_sizing", lambda root, rel: {"estimate": {"tshirt": "M"}})
    monkeypatch.setattr(ask_gate, "main_worktree_root", lambda root: root)
    monkeypatch.setattr(emit_op, "_dispatch_emit_body", lambda params, *a, **k: {"path": "p.mjs", "run_id": "child"})
    params = {"sizing_path": "state/sizings/x.yaml", "run_id": run_id, "chain_emit": True,
              "target_root": "REPO", "stop_after": None}
    with bind_caller_env(env):
        return ask_gate._close_gate_leg(params, {"arm": ask_gate.ARM_M_PLUS, "halt": None}, repo)


def test_codex_default_shell_filter_drops_the_fire_token_but_keeps_the_carrier() -> None:
    assert FIRE_TOKEN_ENV not in codex_tool_shell_env(AGENT_ENV)
    assert FIRE_TOKEN_ENV not in _codex_shell_env()
    assert _codex_shell_env()[FIRE_CARRIER_ENV] == FIRE_TOKEN
    assert not re.search(r"KEY|SECRET|TOKEN", FIRE_CARRIER_ENV)
    bare: dict[str, str] = {}
    carry_fire_token(bare)
    assert bare == {}


def test_codex_own_run_chain_emit_does_not_hit_the_generic_engine_fire_refusal(codex_fire, monkeypatch) -> None:
    out = _chain_emit(codex_fire["repo"], _codex_shell_env(), monkeypatch)
    assert out["chain_emit"] == {"path": "p.mjs", "run_id": "child"}
    assert REFUSAL not in json.dumps(out)


def test_codex_chain_emit_with_the_token_stripped_is_refused_and_names_its_cause(codex_fire, monkeypatch) -> None:
    out = _chain_emit(codex_fire["repo"], codex_tool_shell_env(AGENT_ENV), monkeypatch)
    assert REFUSAL in out["chain_emit"]["error"]
    assert "caller holds no active assigned fire for this run" in out["chain_emit"]["error"]


def test_direct_dispatch_emit_for_the_codex_callers_own_run_is_not_refused(codex_fire, monkeypatch) -> None:
    monkeypatch.setattr(emit_op, "_dispatch_emit_body", lambda params, *a, **k: {"path": "p.mjs", "run_id": "child"})
    params = {"ask": True, "chain_parent": RUN_ID, "launcher_child": True}
    with bind_caller_env(_codex_shell_env()):
        reply = emit_op._dispatch_emit(params, codex_fire["repo"])
    assert REFUSAL not in json.dumps(reply)


def test_chain_emit_without_a_request_repo_resolves_it_from_the_caller_cwd_and_is_admitted(
        codex_fire, monkeypatch) -> None:
    (codex_fire["repo"] / ".git").mkdir(exist_ok=True)
    monkeypatch.setattr(emit_op, "_dispatch_emit_body", lambda params, *a, **k: {"path": "p.mjs", "run_id": "child"})
    params = {"ask": True, "chain_parent": RUN_ID, "launcher_child": True, "_caller_cwd": str(codex_fire["repo"])}
    with bind_caller_env(_codex_shell_env()):
        reply = emit_op._dispatch_emit(params, None)
    assert REFUSAL not in json.dumps(reply)
    assert "no run id or repository" not in json.dumps(reply)
    forged = {**params, "chain_parent": "ask-20261213T000000-other0"}
    with bind_caller_env(_codex_shell_env()):
        error = emit_op._dispatch_emit(forged, None)["error"]
    assert REFUSAL in error and "no run id or repository" not in error
    stripped = codex_tool_shell_env(AGENT_ENV)
    with bind_caller_env(stripped):
        error = emit_op._dispatch_emit(params, None)["error"]
    assert "caller holds no active assigned fire for this run" in error


def test_an_admitted_chain_emit_carries_the_fire_owner_session_not_the_resolved_one(codex_fire, monkeypatch) -> None:
    seen: list[dict] = []
    monkeypatch.setattr(emit_op, "_dispatch_emit_body", lambda params, *a, **k: seen.append(params) or {"run_id": "child"})
    params = {"ask": True, "chain_parent": RUN_ID, "launcher_child": True}
    with bind_caller_env(_codex_shell_env()):
        emit_op._dispatch_emit(params, str(codex_fire["repo"]))
        emit_op._dispatch_emit({**params, "session_id": "explicit-claim"}, str(codex_fire["repo"]))
    assert seen[0]["session_id"] == OWNER
    assert seen[1]["session_id"] == "explicit-claim"


def test_direct_dispatch_emit_for_an_unrelated_chain_parent_stays_refused(codex_fire) -> None:
    params = {"ask": True, "chain_parent": "ask-20261213T000000-other0", "launcher_child": True}
    with bind_caller_env(_codex_shell_env()):
        error = emit_op._dispatch_emit(params, codex_fire["repo"])["error"]
    assert REFUSAL in error and re.search(r"\[own-run delegation: .+\]$", error)


def test_direct_dispatch_emit_without_a_chain_parent_derives_the_callers_own_run(codex_fire, monkeypatch) -> None:
    seen: list[dict] = []
    monkeypatch.setattr(emit_op, "_dispatch_emit_body", lambda params, *a, **k: seen.append(params) or {"run_id": "child"})
    with bind_caller_env(_codex_shell_env()):
        reply = emit_op._dispatch_emit({"ask": True, "launcher_child": True}, codex_fire["repo"])
    assert REFUSAL not in json.dumps(reply)
    assert seen[0]["chain_parent"] == RUN_ID


def test_direct_dispatch_emit_without_a_chain_parent_and_a_stripped_token_stays_refused(codex_fire) -> None:
    with bind_caller_env(codex_tool_shell_env(AGENT_ENV)):
        error = emit_op._dispatch_emit({"ask": True, "launcher_child": True}, codex_fire["repo"])["error"]
    assert REFUSAL in error and re.search(r"\[own-run delegation: .+\]$", error)


def test_chain_emit_without_a_run_id_derives_the_callers_own_run(codex_fire, monkeypatch) -> None:
    seen: list[dict] = []
    monkeypatch.setattr(emit_op, "_dispatch_emit_body", lambda params, *a, **k: seen.append(params) or {"path": "p.mjs", "run_id": "child"})
    monkeypatch.setattr(ask_gate, "load_sizing", lambda root, rel: {"estimate": {"tshirt": "M"}})
    monkeypatch.setattr(ask_gate, "main_worktree_root", lambda root: root)
    params = {"sizing_path": "state/sizings/x.yaml", "chain_emit": True, "target_root": "REPO"}
    with bind_caller_env(_codex_shell_env()):
        out = ask_gate._close_gate_leg(params, {"arm": ask_gate.ARM_M_PLUS, "halt": None}, codex_fire["repo"])
    assert out["chain_emit"] == {"path": "p.mjs", "run_id": "child"}
    assert seen[0]["chain_parent"] == RUN_ID


def test_codex_dispatch_emit_with_payload_agent_id_is_decided_by_the_own_run_chain(codex_fire, monkeypatch) -> None:
    monkeypatch.setattr(emit_op, "_dispatch_emit_body", lambda params, *a, **k: {"path": "p.mjs", "run_id": "child"})
    own = {"ask": True, "chain_parent": RUN_ID, "launcher_child": True, "agent_id": "codex-agent-1"}
    with bind_caller_env(_codex_shell_env()):
        reply = emit_op._dispatch_emit(own, codex_fire["repo"])
    assert REFUSAL not in json.dumps(reply)
    with bind_caller_env(_codex_shell_env()):
        error = emit_op._dispatch_emit({**own, "chain_parent": "ask-20261213T000000-other0"}, codex_fire["repo"])["error"]
    assert REFUSAL in error and re.search(r"\[own-run delegation: .+\]$", error)
    with bind_caller_env(_codex_shell_env()):
        omitted = emit_op._dispatch_emit({**own, "chain_parent": None}, codex_fire["repo"])
    assert REFUSAL not in json.dumps(omitted)


def test_unrelated_run_id_stays_refused(codex_fire, monkeypatch) -> None:
    out = _chain_emit(codex_fire["repo"], _codex_shell_env(), monkeypatch, run_id="ask-20261213T000000-other0")
    assert REFUSAL in out["chain_emit"]["error"]
    assert re.search(r"\[own-run delegation: .+\]$", out["chain_emit"]["error"])


def test_duplicate_chain_emit_stays_refused(codex_fire, monkeypatch) -> None:
    monkeypatch.setattr(minted_run, "chained_child", lambda root, run_id: "ask-20261213T000001-child0")
    out = _chain_emit(codex_fire["repo"], _codex_shell_env(), monkeypatch)
    assert REFUSAL in out["chain_emit"]["error"]


@pytest.fixture
def real_fire(tmp_path: Path) -> dict:
    """A real reserved headless fire record and stamped receipt in a git repo with a linked worktree."""
    import subprocess

    from coordinator_core.ops.workflow_fire import fire
    from coordinator_core.ops.workflow_fire.receipt import stamp_fire_ownership

    main = tmp_path / "main"
    main.mkdir()

    def git(*args: str) -> None:
        git_setup.run(["git", *args], cwd=main, check=True, capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    git("init", "-q")
    git("-c", "user.email=a@b", "-c", "user.name=n", "commit", "-q", "--allow-empty", "-m", "x")
    side = tmp_path / "side"
    git("worktree", "add", "-q", str(side), "-b", "side")
    script = main / "state" / "warp" / RUN_ID / f"{RUN_ID}.workflow.mjs"
    script.parent.mkdir(parents=True)
    script.write_text("export const meta={}; return {};")
    script.with_name(script.name + ".emitted.json").write_text(json.dumps({"sha256": "x"}))
    script = script.resolve()
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    repo = fire._resolve_target_repo(script, str(main))
    _reg, fire_id, record_path, record = fire.reserve_fire(script, repo, digest, expected=digest)
    record.update(backend="codex", executor="headless", run_id=RUN_ID, caller_session_id=OWNER, state="running")
    fire._write_record(record_path, record)
    assert stamp_fire_ownership(script, fire_id, FIRE_TOKEN)
    return {"main": main, "side": side}


@pytest.mark.parametrize("root", ["main", "side"])
def test_own_run_chain_emit_is_admitted_from_the_main_tree_and_a_linked_worktree(real_fire, root) -> None:
    ok, reason = authority.own_run_chain_emit_delegation(RUN_ID, real_fire[root], _codex_shell_env())
    assert ok, reason


@pytest.mark.parametrize("root", ["main", "side"])
def test_real_fire_record_refuses_an_unrelated_run_and_a_stripped_token(real_fire, root) -> None:
    other = authority.own_run_chain_emit_delegation(
        "ask-20261213T000000-other0", real_fire[root], _codex_shell_env())
    assert other[0] is False
    stripped = authority.own_run_chain_emit_delegation(
        RUN_ID, real_fire[root], codex_tool_shell_env(AGENT_ENV))
    assert stripped[0] is False


@pytest.mark.parametrize("module", [native_agents, headless_agents])
def test_codex_agent_launch_carries_the_fire_token_by_env_never_argv(
        module, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = fake_cli(tmp_path, monkeypatch)
    if module is headless_agents:
        monkeypatch.setattr(headless_agents, "resolve_codex", native_agents.resolve_codex)
        monkeypatch.setattr(headless_agents, "preflight_auth", lambda **_kw: None)
    monkeypatch.setenv(FIRE_TOKEN_ENV, FIRE_TOKEN)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "01a1b63b-acfb-78d1-86f2-a74ad6ca4572")
    module.run_agent("x", {"schema": SCHEMA}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    launch = json.loads(capture.read_text())
    assert not any(FIRE_TOKEN in arg for arg in launch["argv"])
    assert launch["argv"][-1] == "-"
    assert launch["env"][FIRE_CARRIER_ENV] == FIRE_TOKEN
