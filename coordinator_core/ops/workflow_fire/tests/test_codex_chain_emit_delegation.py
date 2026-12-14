"""A Codex workflow agent's tool shell drops env names containing KEY/SECRET/TOKEN, so its own-run
sizing-gate chain emit must carry the fire token back in through the Codex shell policy; direct,
unrelated and duplicate emits stay refused."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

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
    registry = tmp_path / "registry"
    registry.mkdir()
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
    assert "receipt token does not match" in out["chain_emit"]["error"] or "caller holds no active" in out["chain_emit"]["error"]


def test_direct_dispatch_emit_with_the_codex_env_stays_refused(codex_fire) -> None:
    params = {"ask": True, "chain_parent": RUN_ID, "launcher_child": True, "_own_run_chain_verified": True}
    with bind_caller_env(_codex_shell_env()):
        assert REFUSAL in emit_op._dispatch_emit(params, codex_fire["repo"])["error"]


def test_unrelated_run_id_stays_refused(codex_fire, monkeypatch) -> None:
    out = _chain_emit(codex_fire["repo"], _codex_shell_env(), monkeypatch, run_id="ask-20261213T000000-other0")
    assert REFUSAL in out["chain_emit"]["error"]
    assert re.search(r"\[own-run delegation: .+\]$", out["chain_emit"]["error"])


def test_duplicate_chain_emit_stays_refused(codex_fire, monkeypatch) -> None:
    monkeypatch.setattr(minted_run, "chained_child", lambda root, run_id: "ask-20261213T000001-child0")
    out = _chain_emit(codex_fire["repo"], _codex_shell_env(), monkeypatch)
    assert REFUSAL in out["chain_emit"]["error"]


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
