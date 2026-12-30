"""An M+ ask run fired through `headless.start` on the Codex backend chains into its own emit: the
record `start` writes, the receipt it stamps and the env `run_agent` hands a Codex worker (after the
Codex tool-shell filter) admit the owning worker; another session, no token and another run stay refused."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.codex_runner import workflow as native_agents
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import ask_gate
from coordinator_core.ops.dispatch_emit import op as emit_op
from coordinator_core.ops.workflow_fire import fire, headless, headless_agents
from coordinator_core.ops.workflow_fire.receipt import FIRE_TOKEN_ENV
from coordinator_core.ops.workflow_fire.tests.test_headless_agents import SCHEMA, admission, fake_cli  # noqa: F401
from coordinator_core.session.caller_env import bind_caller_env

RUN_ID = "ask-20261219T000000-codex1"
OTHER_RUN = "ask-20261219T000000-other0"
OWNER = "afeafcd3-8600-4000-8000-000000000001"
STRANGER = "afeafcd3-8600-4000-8000-000000000002"
REFUSAL = "engine-fire-refused: dispatch.emit fires an engine run and is refused from a subagent or engine child"
OWN_RUN_REFUSED = re.compile(r"\[own-run delegation: .+\]$")


def codex_tool_shell_env(env: dict[str, str]) -> dict[str, str]:
    """The env Codex hands a tool shell: default excludes drop KEY/SECRET/TOKEN names."""
    return {k: v for k, v in env.items() if not re.search(r"KEY|SECRET|TOKEN", k, re.IGNORECASE)}


@pytest.fixture
def worker_shell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admission) -> dict:  # noqa: F811
    """`headless.start` on a real git repo (spawn stubbed), then `run_agent` on a fake Codex CLI.

    Returns the repo, the written fire record and the env the Codex worker's tool shell receives."""
    main = tmp_path / "main"
    main.mkdir()
    for args in (("init", "-q"), ("-c", "user.email=a@b", "-c", "user.name=n", "commit", "-q", "--allow-empty", "-m", "x")):
        git_setup.run(["git", *args], cwd=main, check=True, capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    script = main / "state" / "warp" / RUN_ID / f"{RUN_ID}.workflow.mjs"
    script.parent.mkdir(parents=True)
    script.write_text("export const meta = {}; return {};")
    script.with_name(script.name + ".emitted.json").write_text(json.dumps({"sha256": "x"}))
    monkeypatch.delenv("COORDINATOR_DOOR_ENGINE_ROOT", raising=False)
    monkeypatch.setattr("coordinator_core.install.engine_root_for_install.resolve_engine_root_for_install",
                        lambda: SimpleNamespace(kind="published", root=tmp_path / "published", stamp=None))
    monkeypatch.setattr(headless, "_worker_engine_root", lambda: tmp_path / "published")
    monkeypatch.setattr(headless.backend_preflight, "preflight", lambda backend: {"status": "ok"})
    monkeypatch.setattr(headless.shutil, "which", lambda name, **k: "/usr/bin/node")
    monkeypatch.setattr(headless.fire, "build_fire_env", lambda: {})
    monkeypatch.setattr(headless, "_pid_birth", lambda _: None)
    monkeypatch.setattr(headless, "_publish_owned_fire", lambda *a, **k: None)
    monkeypatch.setattr(headless.fire, "_LIVENESS_POLL_ATTEMPTS", 1)
    monkeypatch.setattr(headless.fire, "_LIVENESS_POLL_INTERVAL_S", 0.0)
    monkeypatch.setattr("coordinator_core.bash_guards._heavy_command_class.admit_before_spawn_in_process",
                        lambda *a: SimpleNamespace(admitted=True))
    spawned: list[dict] = []
    monkeypatch.setattr(headless, "_spawn_worker", lambda command, *, cwd, env, stdout, **k:
                        spawned.append(dict(env)) or SimpleNamespace(pid=12345, poll=lambda: None))
    result = headless.start(str(script), cwd=str(main), backend="codex", run_id=RUN_ID, caller_session_id=OWNER)
    record = fire._read_record(fire._record_path(fire._registry_dir(str(main)), result["fire_id"]))
    assert record["state"] == "running" and record["caller_session_id"] == OWNER
    token = spawned[0][FIRE_TOKEN_ENV]

    capture = fake_cli(tmp_path, monkeypatch)
    monkeypatch.setattr(headless_agents, "resolve_codex", native_agents.resolve_codex)
    monkeypatch.setattr(headless_agents, "preflight_auth", lambda **_kw: None)
    monkeypatch.setenv(FIRE_TOKEN_ENV, token)
    native_agents.run_agent("x", {"schema": SCHEMA}, repo_root=main, artifact_dir=tmp_path / "agent",
                            parent_session_id=record.get("caller_session_id"))
    worker_env = json.loads(capture.read_text())["env"]
    return {"main": main, "record": record, "env": codex_tool_shell_env(worker_env)}


def _chain_emit(repo: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch, run_id: str | None = RUN_ID) -> dict:
    monkeypatch.setattr(ask_gate, "load_sizing", lambda root, rel: {"estimate": {"tshirt": "M"}})
    monkeypatch.setattr(emit_op, "_dispatch_emit_body", lambda params, *a, **k: {"path": "p.mjs", "run_id": "child"})
    params = {"sizing_path": "state/sizings/x.yaml", "run_id": run_id, "chain_emit": True,
              "target_root": "REPO", "stop_after": None}
    with bind_caller_env(env):
        return ask_gate._close_gate_leg(params, {"arm": ask_gate.ARM_M_PLUS, "halt": None}, repo)


def test_the_headless_start_record_and_codex_worker_env_describe_one_owner(worker_shell) -> None:
    env = worker_shell["env"]
    assert worker_shell["record"]["caller_session_id"] == OWNER
    assert env["COORDINATOR_PARENT_SESSION_ID"] == OWNER and env["COORDINATOR_AGENT_ROLE"] == "workflow-agent"
    assert FIRE_TOKEN_ENV not in env and env["COORDINATOR_ALLOW_FIRE_CARRIER"]


def test_the_owning_codex_worker_chains_an_m_plus_ask_into_its_own_emit(worker_shell, monkeypatch) -> None:
    for run_id in (RUN_ID, None):
        out = _chain_emit(worker_shell["main"], worker_shell["env"], monkeypatch, run_id=run_id)
        assert out["chain_emit"] == {"path": "p.mjs", "run_id": "child"}
        assert REFUSAL not in json.dumps(out)


def test_the_owning_codex_worker_emits_directly_with_chain_parent_set_to_its_run(worker_shell, monkeypatch) -> None:
    seen: list[dict] = []
    monkeypatch.setattr(emit_op, "_dispatch_emit_body", lambda params, *a, **k: seen.append(params) or {"run_id": "child"})
    with bind_caller_env(worker_shell["env"]):
        reply = emit_op._dispatch_emit({"ask": True, "launcher_child": True}, worker_shell["main"])
    assert REFUSAL not in json.dumps(reply)
    assert seen[0]["chain_parent"] == RUN_ID


def test_another_parent_session_is_refused(worker_shell, monkeypatch) -> None:
    env = {**worker_shell["env"], "COORDINATOR_PARENT_SESSION_ID": STRANGER}
    out = _chain_emit(worker_shell["main"], env, monkeypatch)
    assert REFUSAL in out["chain_emit"]["error"] and OWN_RUN_REFUSED.search(out["chain_emit"]["error"])


def test_a_worker_without_the_fire_token_is_refused(worker_shell, monkeypatch) -> None:
    env = {k: v for k, v in worker_shell["env"].items() if k != "COORDINATOR_ALLOW_FIRE_CARRIER"}
    for run_id in (RUN_ID, None):
        out = _chain_emit(worker_shell["main"], env, monkeypatch, run_id=run_id)
        assert REFUSAL in out["chain_emit"]["error"] and OWN_RUN_REFUSED.search(out["chain_emit"]["error"])


def test_another_run_is_refused(worker_shell, monkeypatch) -> None:
    out = _chain_emit(worker_shell["main"], worker_shell["env"], monkeypatch, run_id=OTHER_RUN)
    assert REFUSAL in out["chain_emit"]["error"] and OWN_RUN_REFUSED.search(out["chain_emit"]["error"])


def test_a_record_with_no_owner_admits_no_worker(worker_shell, monkeypatch) -> None:
    path = fire._record_path(fire._registry_dir(str(worker_shell["main"])), worker_shell["record"]["fire_id"])
    fire._write_record(path, {**worker_shell["record"], "caller_session_id": None})
    out = _chain_emit(worker_shell["main"], worker_shell["env"], monkeypatch)
    assert REFUSAL in out["chain_emit"]["error"] and OWN_RUN_REFUSED.search(out["chain_emit"]["error"])


def test_a_finished_fire_admits_no_worker(worker_shell, monkeypatch) -> None:
    path = fire._record_path(fire._registry_dir(str(worker_shell["main"])), worker_shell["record"]["fire_id"])
    fire._write_record(path, {**worker_shell["record"], "state": "exited"})
    out = _chain_emit(worker_shell["main"], worker_shell["env"], monkeypatch)
    assert REFUSAL in out["chain_emit"]["error"] and OWN_RUN_REFUSED.search(out["chain_emit"]["error"])


def test_a_busy_registry_of_newer_records_still_admits_the_owner_within_the_scan_window(worker_shell, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import staged_stall

    registry = fire._registry_dir(str(worker_shell["main"]))
    for index in range(staged_stall.MAX_FIRE_RECORDS - 1):
        (registry / f"{index:032x}.json").write_text(json.dumps({"fire_id": f"{index:032x}", "state": "exited"}))
    out = _chain_emit(worker_shell["main"], worker_shell["env"], monkeypatch)
    assert out["chain_emit"] == {"path": "p.mjs", "run_id": "child"}
