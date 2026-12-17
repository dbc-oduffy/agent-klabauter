"""A Codex worker waits for its required MCP server through a cold start and halts naming it at the deadline."""
from __future__ import annotations

import json

import pytest

from coordinator_core.codex_runner import workflow
from coordinator_core.ops.workflow_fire import run_mcp_isolation as iso

SPEC = {"example_retrieval_repo_url": "http://127.0.0.1:9911/mcp"}
PLANNER = {"agentType": "coordinator:plan-author"}


class _Spawned(Exception):
    pass


@pytest.fixture
def rig(tmp_path, monkeypatch):
    for name in ("COORDINATOR_CODEX_WORKER_POLICY_FILE", "COORDINATOR_PROVIDER_EVIDENCE_DIR",
                 "COORDINATOR_LOOPBACK_FIXTURE_URL", "PROJECT_RAG_HTTP_HOST", "PROJECT_RAG_HTTP_PORT"):
        monkeypatch.delenv(name, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    seen: dict = {}

    def spawn(argv, prompt, *, env, artifact_dir, **_kw):
        seen.update(argv=list(argv))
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
    return {"repo": repo, "seen": seen, "art": tmp_path / "art"}


def _call(rig, options=None, **kwargs):
    return workflow.run_agent("do it", options or {}, repo_root=rig["repo"], artifact_dir=rig["art"],
                              backend="codex", parent_session_id="sid", **kwargs)


class _Clock:
    """Fake monotonic clock; sleeping advances it."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def test_argv_carries_the_cold_start_deadline_from_the_shared_constant():
    argv = iso.codex_argv(SPEC)
    assert argv[-2:] == ["-c", f"mcp_servers.project-rag.startup_timeout_sec={iso.MCP_STARTUP_TIMEOUT_SEC}"]
    assert iso.server_argv("project-rag", SPEC["example_retrieval_repo_url"]) == argv[2:]


def test_slow_startup_is_waited_for_not_omitted():
    clock = _Clock()
    answers = iter([False, False, False, True])
    iso.wait_ready({"project-rag": SPEC["example_retrieval_repo_url"]}, deadline_s=60,
                   probe=lambda url: next(answers), sleep=clock.sleep, clock=clock)
    assert clock.now > 0


def test_server_still_down_at_the_deadline_halts_naming_it():
    clock = _Clock()
    with pytest.raises(iso.McpServerUnavailable, match="project-rag"):
        iso.wait_ready({"project-rag": SPEC["example_retrieval_repo_url"]}, deadline_s=5,
                       probe=lambda url: False, sleep=clock.sleep, clock=clock)
    assert clock.now >= 5


def test_ready_server_returns_without_sleeping():
    iso.wait_ready({"project-rag": SPEC["example_retrieval_repo_url"]}, probe=lambda url: True,
                   sleep=lambda s: pytest.fail("slept"))


def test_tcp_probe_refuses_a_closed_port():
    assert iso.tcp_probe("http://127.0.0.1:1/mcp") is False


def test_run_agent_holds_the_spawn_until_the_server_answers(rig, monkeypatch):
    clock = _Clock()
    answers = iter([False, False, True])
    monkeypatch.setattr(iso, "tcp_probe", lambda url: next(answers))
    monkeypatch.setattr(iso.time, "sleep", clock.sleep)
    monkeypatch.setattr(iso.time, "monotonic", clock)
    with pytest.raises(_Spawned):
        _call(rig, mcp_isolation=SPEC)
    assert "mcp_servers.project-rag.url=" + json.dumps(SPEC["example_retrieval_repo_url"]) in rig["seen"]["argv"]
    assert clock.now > 0


def test_run_agent_halts_with_the_server_named_when_never_ready(rig, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(iso, "tcp_probe", lambda url: False)
    monkeypatch.setattr(iso.time, "sleep", clock.sleep)
    monkeypatch.setattr(iso.time, "monotonic", clock)
    with pytest.raises(workflow.AgentFailed, match="project-rag"):
        _call(rig, mcp_isolation=SPEC)
    assert rig["seen"] == {}


def test_planner_site_carries_the_same_deadline_and_waits(rig, monkeypatch, tmp_path):
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({":root": "read"}), encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", str(policy))
    probed: list[str] = []
    monkeypatch.setattr(iso, "tcp_probe", lambda url: probed.append(url) or True)
    with pytest.raises(_Spawned):
        _call(rig, PLANNER)
    argv = rig["seen"]["argv"]
    assert argv[-3:-1] == ["-c", f"mcp_servers.project-rag.startup_timeout_sec={iso.MCP_STARTUP_TIMEOUT_SEC}"]
    assert probed == ["http://127.0.0.1:8767/mcp"]


def test_read_only_stage_with_isolation_adds_no_server_and_waits_for_none(rig, monkeypatch):
    monkeypatch.setattr(iso, "tcp_probe", lambda url: pytest.fail("probed"))
    with pytest.raises(_Spawned):
        _call(rig, {"read_only": True}, mcp_isolation=SPEC)
    assert not any(p.startswith("mcp_servers.project-rag") for p in rig["seen"]["argv"])


def test_one_required_server():
    assert iso.required_servers(SPEC["example_retrieval_repo_url"]) == {iso.MCP_SERVER_NAME: SPEC["example_retrieval_repo_url"]}


def test_undeclared_required_server_halts_naming_it():
    with pytest.raises(iso.McpServerUnavailable, match="project-rag"):
        iso.assert_declared(["-c", "mcp_servers={}"], iso.required_servers(SPEC["example_retrieval_repo_url"]))
    iso.assert_declared(iso.codex_argv(SPEC), iso.required_servers(SPEC["example_retrieval_repo_url"]))
