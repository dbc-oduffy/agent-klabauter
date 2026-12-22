"""run_agent applies a run-scoped mcp_isolation spec before the spawn; family backends fail closed.

No CLI is spawned: ``_run_admitted`` is replaced by a stub that records argv/env and raises.
"""
from __future__ import annotations

import json

import pytest

from coordinator_core.codex_runner import workflow
from coordinator_core.ops.workflow_fire import run_mcp_isolation

SPEC = {"example_retrieval_repo_url": "http://127.0.0.1:9911/mcp"}


class _Spawned(Exception):
    pass


@pytest.fixture
def rig(tmp_path, monkeypatch):
    for name in ("COORDINATOR_CODEX_WORKER_POLICY_FILE", "COORDINATOR_PROVIDER_EVIDENCE_DIR",
                 "COORDINATOR_LOOPBACK_FIXTURE_URL", "PROJECT_RAG_HTTP_HOST", "PROJECT_RAG_HTTP_PORT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("COORDINATOR_PERMISSION_MODE", "auto")
    repo = tmp_path / "repo"
    repo.mkdir()
    seen: dict = {}

    def spawn(argv, prompt, *, env, artifact_dir, **_kw):
        seen.update(argv=list(argv), env=dict(env), artifact_dir=artifact_dir)
        raise _Spawned

    monkeypatch.setattr(workflow, "_run_admitted", spawn)
    monkeypatch.setattr(workflow, "_persona", lambda _agent_type: "")
    monkeypatch.setattr(workflow, "preflight_auth", lambda **_kw: None)
    monkeypatch.setattr(workflow, "resolve_codex", lambda **_kw: ["codex"])
    monkeypatch.setattr(workflow, "shape_codex_child", lambda *a, **kw: None)
    monkeypatch.setattr(workflow, "writeback_codex_auth", lambda env: None)
    monkeypatch.setattr(workflow, "_codex_model", lambda options: None)
    monkeypatch.setattr(workflow, "_codex_effort", lambda *a, **kw: None)
    monkeypatch.setattr(workflow.shutil, "which", lambda name, path=None: f"/bin/{name}")
    monkeypatch.setattr(run_mcp_isolation, "tcp_probe", lambda url: True)
    return {"repo": repo, "seen": seen, "art": tmp_path / "art"}


def _run(rig, backend, options=None, **kwargs):
    with pytest.raises(_Spawned):
        workflow.run_agent("do it", options or {}, repo_root=rig["repo"], artifact_dir=rig["art"],
                           backend=backend, parent_session_id="sid", **kwargs)
    return rig["seen"]


def test_claude_gets_strict_private_config_env_and_receipt(rig):
    seen = _run(rig, "claude", mcp_isolation=SPEC)
    argv = seen["argv"]
    flag = argv.index("--strict-mcp-config")
    assert argv[flag + 1] == "--mcp-config"
    config = json.loads((rig["art"].resolve() / "mcp.json").read_text(encoding="utf-8"))
    assert config["mcpServers"]["project-rag"]["url"] == SPEC["example_retrieval_repo_url"]
    assert "8767" not in json.dumps(config)
    assert seen["env"]["PROJECT_RAG_HTTP_HOST"] == "127.0.0.1"
    assert seen["env"]["PROJECT_RAG_HTTP_PORT"] == "9911"
    receipt = json.loads((rig["art"].resolve() / "mcp-isolation.json").read_text(encoding="utf-8"))
    assert receipt["backend"] == "claude" and receipt["example_retrieval_repo_url"] == SPEC["example_retrieval_repo_url"]
    assert receipt["applied"] == argv[flag:]


def test_claude_without_the_option_is_unchanged(rig):
    seen = _run(rig, "claude")
    assert "--strict-mcp-config" not in seen["argv"] and "--mcp-config" not in seen["argv"]
    assert "PROJECT_RAG_HTTP_PORT" not in seen["env"]
    assert not (rig["art"].resolve() / "mcp-isolation.json").exists()


def test_claude_spec_adds_only_the_isolation_tail(rig):
    base = list(_run(rig, "claude")["argv"])
    isolated = _run(rig, "claude", mcp_isolation=SPEC)["argv"]
    assert isolated[:len(base)] == base
    assert isolated[len(base):][:2] == ["--strict-mcp-config", "--mcp-config"]


def test_codex_write_stage_blanks_then_adds_the_private_url_before_stdin_dash(rig):
    seen = _run(rig, "codex", mcp_isolation=SPEC)
    argv = seen["argv"]
    blank = argv.index("mcp_servers={}")
    private = argv.index("mcp_servers.project-rag.url=" + json.dumps(SPEC["example_retrieval_repo_url"]))
    assert blank < private < len(argv) - 1 and argv[-1] == "-"
    assert argv[blank - 1] == "-c" and argv[private - 1] == "-c"
    assert seen["env"]["PROJECT_RAG_HTTP_PORT"] == "9911"
    receipt = json.loads((rig["art"].resolve() / "mcp-isolation.json").read_text(encoding="utf-8"))
    timeout = "mcp_servers.project-rag.startup_timeout_sec=" + str(run_mcp_isolation.MCP_STARTUP_TIMEOUT_SEC)
    assert argv[private + 1:private + 5] == ["-c", "mcp_servers.project-rag.required=true", "-c", timeout]
    assert receipt["applied"] == argv[blank - 1:private + 5]


def test_codex_without_the_option_has_no_private_url(rig):
    argv = _run(rig, "codex")["argv"]
    assert not any(part.startswith("mcp_servers.") for part in argv)


def test_codex_read_only_keeps_a_single_blank_and_never_gains_the_url(rig):
    seen = _run(rig, "codex", {"read_only": True}, mcp_isolation=SPEC)
    argv = seen["argv"]
    assert argv.count("mcp_servers={}") == 1
    assert not any(part.startswith("mcp_servers.project-rag") for part in argv)
    receipt = json.loads((rig["art"].resolve() / "mcp-isolation.json").read_text(encoding="utf-8"))
    assert receipt["applied"] == ["-c", "mcp_servers={}"]


def test_codex_gate_reask_keeps_a_single_blank_and_never_gains_the_url(rig):
    seen = _run(rig, "codex", mcp_isolation=SPEC, _gate_reask=True)
    argv = seen["argv"]
    assert argv.count("mcp_servers={}") == 1
    assert not any(part.startswith("mcp_servers.project-rag") for part in argv)
    receipt = json.loads((rig["art"].resolve() / "mcp-isolation.json").read_text(encoding="utf-8"))
    assert receipt["applied"] == ["-c", "mcp_servers={}"]


PLANNER = {"agentType": "coordinator:plan-author"}


@pytest.fixture
def policy(rig, monkeypatch, tmp_path):
    path = tmp_path / "worker-policy.json"
    path.write_text(json.dumps({":root": "read"}), encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", str(path))
    monkeypatch.delenv("PROJECT_RAG_HTTP_HOST", raising=False)
    monkeypatch.delenv("PROJECT_RAG_HTTP_PORT", raising=False)
    return path


def test_policy_restricted_planner_gets_the_example_retrieval_repo_url_after_the_blank(rig, policy):
    argv = _run(rig, "codex", PLANNER)["argv"]
    blank = argv.index("mcp_servers={}")
    url = argv.index("mcp_servers.project-rag.url=" + json.dumps("http://127.0.0.1:8767/mcp"))
    assert blank < url < len(argv) - 1 and argv[-1] == "-" and argv[url - 1] == "-c"


def test_policy_restricted_planner_url_follows_the_example_retrieval_repo_env(rig, policy, monkeypatch):
    monkeypatch.setenv("PROJECT_RAG_HTTP_PORT", "9123")
    argv = _run(rig, "codex", PLANNER)["argv"]
    assert "mcp_servers.project-rag.url=" + json.dumps("http://127.0.0.1:9123/mcp") in argv


def test_policy_restricted_executor_argv_is_unchanged(rig, policy):
    argv = _run(rig, "codex", {"agentType": "coordinator:executor"})["argv"]
    assert argv.count("mcp_servers={}") == 1
    assert not any(part.startswith("mcp_servers.project-rag") for part in argv)


def test_read_only_planner_gets_the_example_retrieval_repo_url(rig):
    argv = _run(rig, "codex", {**PLANNER, "read_only": True})["argv"]
    assert argv.count("mcp_servers={}") == 1
    assert any(part.startswith("mcp_servers.project-rag.url=") for part in argv)


def test_planner_with_mcp_isolation_keeps_only_the_private_url(rig, policy):
    argv = _run(rig, "codex", PLANNER, mcp_isolation=SPEC)["argv"]
    urls = [part for part in argv if part.startswith("mcp_servers.project-rag.url=")]
    assert urls == ["mcp_servers.project-rag.url=" + json.dumps(SPEC["example_retrieval_repo_url"])]


@pytest.mark.parametrize("backend", ["grok", "agy", "muse", "mistral"])
def test_family_backend_fails_closed_before_any_spawn(rig, backend):
    with pytest.raises(workflow.AgentFailed, match=f"mcp_isolation is not supported on the {backend} backend"):
        workflow.run_agent("do it", {}, repo_root=rig["repo"], artifact_dir=rig["art"], backend=backend,
                           mcp_isolation=SPEC)
    assert rig["seen"] == {}
    assert not rig["art"].exists()


def test_ipv6_loopback_host_is_bracketed_for_nested_resolvers(rig):
    seen = _run(rig, "claude", mcp_isolation={"example_retrieval_repo_url": "http://[::1]:9911/mcp"})
    assert seen["env"]["PROJECT_RAG_HTTP_HOST"] == "[::1]"
