"""mcp_isolation threading: workflow.fire refusal, start() validation, and the runner kwarg on every stage."""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from coordinator_core.ops.workflow_fire import headless, op

PRIVATE = {"example_retrieval_repo_url": "http://127.0.0.1:9911/mcp"}


def _record(tmp_path: Path, script: str, **extra) -> Path:
    source = tmp_path / "run.mjs"
    source.write_text("export const meta={};\n" + script, encoding="utf-8")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "start").touch()
    path = tmp_path / "record.json"
    path.write_text(json.dumps({
        "fire_id": "test", "script_path": str(source),
        "script_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "repo_root": str(tmp_path), "artifact_dir": str(artifacts), "backend": "codex",
        "journal_path": str(artifacts / "journal.jsonl"), "timeout_s": 10, **extra}), encoding="utf-8")
    return path


def _plan(**params):
    return op._fire_plan({"script_path": "x.workflow.mjs", **params})


def test_fire_plan_accepts_headless_codex_and_claude() -> None:
    assert _plan(backend="codex", executor="headless", mcp_isolation=PRIVATE)["executor"] == "headless"
    assert _plan(backend="claude", executor="headless", mcp_isolation=PRIVATE)["backend"] == "claude"


def test_fire_plan_refuses_claude_executor_naming_the_field() -> None:
    with pytest.raises(ValueError, match="mcp_isolation"):
        _plan(backend="claude", executor="claude", mcp_isolation=PRIVATE)
    with pytest.raises(ValueError, match="mcp_isolation"):
        _plan(mcp_isolation=PRIVATE)


@pytest.mark.parametrize("backend", ["grok", "agy", "muse", "mistral"])
def test_fire_plan_refuses_family_backends(backend) -> None:
    with pytest.raises(ValueError, match="mcp_isolation"):
        _plan(backend=backend, executor="headless", mcp_isolation=PRIVATE)


def test_fire_plan_refusal_set_is_the_runner_family_set() -> None:
    from coordinator_core.codex_runner.workflow import _FAMILY_BACKENDS

    for backend in _FAMILY_BACKENDS:
        with pytest.raises(ValueError, match="mcp_isolation"):
            _plan(backend=backend, executor="headless", mcp_isolation=PRIVATE)
    assert not hasattr(op, "_MCP_ISOLATION_REFUSED_BACKENDS")


def test_start_refuses_shared_8767_under_a_private_port_env_override(monkeypatch) -> None:
    monkeypatch.setenv("PROJECT_RAG_HTTP_PORT", "18867")
    with pytest.raises(ValueError, match="mcp_isolation"):
        headless.start("missing.workflow.mjs", mcp_isolation={"example_retrieval_repo_url": "http://127.0.0.1:8767/mcp"})
    with pytest.raises(ValueError, match="mcp_isolation"):
        headless.start("missing.workflow.mjs", mcp_isolation={"example_retrieval_repo_url": "http://127.0.0.1:18867/mcp"})


def test_fire_plan_without_the_option_is_unchanged() -> None:
    assert _plan(backend="grok", executor="headless")["backend"] == "grok"


def test_start_refuses_the_shared_listener_before_any_work() -> None:
    with pytest.raises(ValueError, match="mcp_isolation"):
        headless.start("missing.workflow.mjs", mcp_isolation={"example_retrieval_repo_url": "http://localhost:8767/mcp"})


pytestmark_node = pytest.mark.skipif(not shutil.which("node"), reason="node unavailable")


@pytestmark_node
def test_every_stage_receives_the_spec_and_the_journal_names_it(tmp_path: Path) -> None:
    path = _record(tmp_path, (
        "await parallel([()=>agent('a',{label:'prior-art'}),()=>agent('b',{label:'pre-vet'}),"
        "()=>agent('c',{label:'work'})]); return {};"), mcp_isolation=PRIVATE)
    calls = []

    def worker(prompt, options, **kwargs):
        calls.append((options.get("label"), kwargs))
        return {"done": prompt}

    result = headless.execute(path, agent_runner=worker)
    assert result["exit_code"] == 0
    assert sorted(label for label, _ in calls) == ["pre-vet", "prior-art", "work"]
    assert all(kwargs.get("mcp_isolation") == PRIVATE for _, kwargs in calls)
    events = [json.loads(line) for line in Path(result["journal_path"]).read_text().splitlines()]
    noted = [e for e in events if e["type"] == "mcp-isolation"]
    assert [e["url"] for e in noted] == [PRIVATE["example_retrieval_repo_url"]]


@pytestmark_node
def test_absent_option_leaves_runner_kwargs_without_the_key(tmp_path: Path) -> None:
    path = _record(tmp_path, "await agent('a',{label:'prior-art'}); return {};")
    calls = []

    def worker(prompt, options, **kwargs):
        calls.append(kwargs)
        return "ok"

    result = headless.execute(path, agent_runner=worker)
    assert result["exit_code"] == 0 and len(calls) == 1
    assert "mcp_isolation" not in calls[0]
    events = [json.loads(line) for line in Path(result["journal_path"]).read_text().splitlines()]
    assert not [e for e in events if e["type"] == "mcp-isolation"]
