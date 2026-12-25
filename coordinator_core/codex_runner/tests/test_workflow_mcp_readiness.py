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
    assert argv[-4:] == ["-c", "mcp_servers.project-rag.required=true",
                         "-c", f"mcp_servers.project-rag.startup_timeout_sec={iso.MCP_STARTUP_TIMEOUT_SEC}"]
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
    assert argv[-5:-1] == ["-c", "mcp_servers.project-rag.required=true",
                           "-c", f"mcp_servers.project-rag.startup_timeout_sec={iso.MCP_STARTUP_TIMEOUT_SEC}"]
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


def _codex_home(tmp_path, monkeypatch, body):
    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "config.toml").write_text(body, encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home


DECLARED = '[mcp_servers."project-rag"]\nurl = "http://127.0.0.1:8767/mcp"\n'
REQUIRED = ["-c", "mcp_servers.project-rag.required=true",
            "-c", f"mcp_servers.project-rag.startup_timeout_sec={iso.MCP_STARTUP_TIMEOUT_SEC}"]


def _has_pairs(argv, pairs):
    return any(argv[i:i + len(pairs)] == pairs for i in range(len(argv)))


def test_ordinary_worker_with_a_declared_answering_server_marks_it_required(rig, monkeypatch, tmp_path):
    _codex_home(tmp_path, monkeypatch, DECLARED)
    probed = []
    monkeypatch.setattr(iso, "tcp_probe", lambda url: probed.append(url) or True)
    with pytest.raises(_Spawned):
        _call(rig)
    argv = rig["seen"]["argv"]
    assert _has_pairs(argv, REQUIRED)
    assert not any(p.startswith("mcp_servers.project-rag.url=") for p in argv)
    assert probed == ["http://127.0.0.1:8767/mcp"]


def test_ordinary_worker_with_a_declared_dead_server_still_launches_and_leaves_a_note(rig, monkeypatch, tmp_path):
    _codex_home(tmp_path, monkeypatch, DECLARED)
    clock = _Clock()
    monkeypatch.setattr(iso, "tcp_probe", lambda url: False)
    monkeypatch.setattr(iso.time, "sleep", clock.sleep)
    monkeypatch.setattr(iso.time, "monotonic", clock)
    with pytest.raises(_Spawned):
        _call(rig)
    assert not any("required" in p for p in rig["seen"]["argv"])
    assert clock.now <= iso.ORDINARY_PROBE_DEADLINE_S + 1
    assert "project-rag" in (rig["art"] / "mcp-readiness.txt").read_text(encoding="utf-8")


def test_ordinary_worker_without_a_declared_server_is_unchanged(rig, monkeypatch, tmp_path):
    _codex_home(tmp_path, monkeypatch, "[mcp_servers.other]\nurl = \"http://127.0.0.1:1/mcp\"\n")
    monkeypatch.setattr(iso, "tcp_probe", lambda url: pytest.fail("probed"))
    with pytest.raises(_Spawned):
        _call(rig)
    assert not any("mcp_servers" in p for p in rig["seen"]["argv"])
    assert not (rig["art"] / "mcp-readiness.txt").exists()


@pytest.mark.parametrize("body", [
    '[mcp_servers."project-rag"]\ncommand = "x"\n',
    '[mcp_servers."project-rag"]\nurl = "http://127.0.0.1:8767/mcp"\nenabled = false\n',
])
def test_declared_urls_ignore_stdio_and_disabled_entries(tmp_path, body):
    (tmp_path / "config.toml").write_text(body, encoding="utf-8")
    assert iso.declared_urls({"CODEX_HOME": str(tmp_path)}) == {}


def test_every_declared_lookup_server_is_waited_for_and_marked_required(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text("".join(
        f'[mcp_servers.{name}]\nurl = "http://127.0.0.1:8767/mcp/{name}"\n'
        for name in ("this-repo", "reference-library", "index-builder")), encoding="utf-8")
    probed = []
    monkeypatch.setattr(iso, "tcp_probe", lambda url: probed.append(url) or True)
    argv, note = iso.ordinary_argv({"CODEX_HOME": str(tmp_path)})
    assert note is None and argv == [*iso.required_argv("this-repo"), *iso.required_argv("reference-library")]
    assert probed == ["http://127.0.0.1:8767/mcp/this-repo", "http://127.0.0.1:8767/mcp/reference-library"]


def test_read_only_worker_with_a_declared_server_is_untouched(rig, monkeypatch, tmp_path):
    _codex_home(tmp_path, monkeypatch, DECLARED)
    monkeypatch.setattr(iso, "tcp_probe", lambda url: pytest.fail("probed"))
    with pytest.raises(_Spawned):
        _call(rig, {"read_only": True})
    assert not any(p.startswith("mcp_servers.project-rag") for p in rig["seen"]["argv"])
