"""engine_corpus_only end to end: dispatch.emit on a served UE repo at M with both belts, the prompts its script
spawns, a workflow.fire worker carrying one of them, and the re-emit of the halted run."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import coordinator_core.sizing_assemble as sa
from coordinator_core.testing import git_setup
from coordinator_core.bash_guards import _rag_serving
from coordinator_core.hooks import event_dispatch as ed
from coordinator_core.ops import research_rerun_emit_op
from coordinator_core.ops.dispatch_emit import op as op_module
from coordinator_core.ops.dispatch_emit import pipeline_run, rag_use, research_belts, ue_mandatory_belt
from coordinator_core.ops.dispatch_emit.code_lookup import CODE_LOOKUP_MARK
from coordinator_core.ops.dispatch_emit.tests import test_cli_research_route as route
from coordinator_core.ops.dispatch_emit.tests.pipeline_graph import agent_graph
from coordinator_core.ops.tests.test_research_rerun_emit_op import _journal
from coordinator_core.session import record_homes

_ENGINE = "engine_corpus_only"
_KEY = "repos.fixture"
_FORBIDDEN = (
    "Code lookup: example-retrieval-repo first", "Cadence: ", "example-retrieval-repo repo key", _KEY, "PROJECT-RAG-FIRST",
    "rag-prefetch", "zed:probe", "pre-planning-research", "end-of-run-research",
)
_COLLECTOR = "python -m project_rag_ue_addon.research_belts collect --calls calls.json --out envelopes.json"

_NODE = """
const src = require('fs').readFileSync(process.argv[2], 'utf8').replace(/^export const meta/m, 'const meta');
const prompts = [];
const agent = async (prompt) => { prompts.push(String(prompt)); return {}; };
const parallel = async (jobs) => Promise.all(jobs.map((job) => job()));
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
new AsyncFunction('args', 'agent', 'parallel', 'pipeline', 'phase', 'log', 'workflow', src)(
  {}, agent, parallel, async () => ({}), () => {}, () => {}, async () => ({}))
  .catch(() => {}).finally(() => process.stdout.write(JSON.stringify(prompts)));
"""


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=root, check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _belt_plugin(base: Path) -> Path:
    root = base / "zed"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "zed"}), encoding="utf-8")
    (root / "agents").mkdir()
    (root / "agents" / "probe.md").write_text("---\nname: probe\nmodel: sonnet\n---\nProbe.\n", encoding="utf-8")
    for slot, schema, extra in (
        (research_belts.SLOT_PRE_PLANNING, "plugin-pre-planning-stage", {}),
        (research_belts.SLOT_END_OF_RUN, "plugin-end-of-run-research-check",
         {"aligns_against": "research-found-material"}),
    ):
        doc = {"schema": schema, "schema_version": 1, "selects": "zed:probe", "min_sizing": "M",
               "write_triggers": [{"kind": "ue-territory"}], **extra}
        (root / research_belts.DECLARATION_FILE[slot]).write_text(json.dumps(doc), encoding="utf-8")
    # A UE repo cannot emit at all without the research stop guard installed beside the pre-planner.
    guard = "hooks/scripts/ue_research_first_stop_guard.py"
    (root / guard).parent.mkdir(parents=True)
    (root / guard).write_text("", encoding="utf-8")
    hook = {"type": "command", "command": "python3 ${CLAUDE_PLUGIN_ROOT}/" + guard}
    (root / "hooks" / "hooks.json").write_text(
        json.dumps({"hooks": {"SubagentStop": [{"hooks": [hook]}]}}), encoding="utf-8")
    return root


@pytest.fixture
def ue(monkeypatch, tmp_path):
    """`(repo root, sizing rel)`: a served UE repo at HEAD, an M research sizing and both belts installed."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "Game.uproject").write_text("{}", encoding="utf-8")
    _settings(root)
    home = Path(record_homes.home_dir(str(root), "sizings"))
    home.mkdir(parents=True, exist_ok=True)
    name = "2026-10-08-ue.yaml"
    (home / name).write_text(route._DRAFT, encoding="utf-8")
    rel = Path(record_homes.record_path("", "sizings", name)).as_posix()
    monkeypatch.chdir(root)
    assert sa.main(["--tshirt", "M", "--interaction-mode", "pm", "--write", rel, "--research-class", "scouts",
                    "--research-question", "Which movement APIs does this repo call?"]) == sa.EXIT_OK
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "one")

    plugin = _belt_plugin(tmp_path)
    for module in (research_belts, ue_mandatory_belt):
        monkeypatch.setattr(module, "installed_plugin_roots", lambda: [plugin])
    monkeypatch.setattr(_rag_serving, "serves_repo", lambda cwd=None: True)
    monkeypatch.setattr(_rag_serving, "rag_repo_key", lambda cwd=None: _KEY)
    monkeypatch.setattr(rag_use, "rag_installed", lambda _root: True)
    monkeypatch.setattr(research_rerun_emit_op, "_fire_registry", lambda _root: tmp_path / "fires")
    monkeypatch.setattr(op_module, "_pipeline_content_root", lambda: route._FIXTURE)
    monkeypatch.setattr(route._pkg, "admission", route._Admitted, raising=False)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-research")
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    return root, rel


def _settings(root: Path, *extra: str) -> None:
    lines = ["---", "project_type: unreal-engine", *extra, "---", ""]
    (root / "coordinator.local.md").write_text("\n".join(lines), encoding="utf-8")


def _emit(root: Path, rel: str, **extra) -> dict:
    reply = op_module._dispatch_emit(
        {"from_sizing": rel, "target_root": root.as_posix(), "session_id": "sess-research", **extra})
    assert reply.get("ok"), reply
    return reply


def _spawned_prompts(script_path: str, tmp_path: Path) -> list[str]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    runner = tmp_path / "run.js"
    runner.write_text(_NODE, encoding="utf-8")
    proc = subprocess.run(
        [node, str(runner), script_path], capture_output=True, text=True, encoding="utf-8", timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _decision(tmp_path: Path, prompt: str, tool: str, tool_input: dict) -> str:
    """The PreToolUse decision for a workflow.fire worker spawned with `prompt`."""
    spawn = tmp_path / "sess" / "subagents" / "workflows" / "wf_1" / "agent-abc123.jsonl"
    spawn.parent.mkdir(parents=True, exist_ok=True)
    spawn.write_text(json.dumps({"type": "user", "message": {"content": prompt}}) + "\n", encoding="utf-8")
    envelope = ed.dispatch_event({
        "hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input,
        "transcript_path": str(tmp_path / "sess.jsonl"), "agent_id": "abc123", "cwd": str(tmp_path / "repo"),
    })
    return (envelope.get("hookSpecificOutput") or {}).get("permissionDecision") or ""


def test_without_the_setting_the_same_fixture_is_rag_first_and_belted(ue, tmp_path):
    root, rel = ue
    reply = _emit(root, rel)
    script = Path(reply["path"]).read_text(encoding="utf-8")

    for text in ("Code lookup: example-retrieval-repo first", "Cadence: ", _KEY, "rag-prefetch", "zed:probe",
                 "pre-planning-research", "end-of-run-research"):
        assert text in script, text
    assert "code_lookup" not in reply


@pytest.mark.parametrize("source", ["param", "repo"])
def test_engine_corpus_only_from_emit_to_worker_to_re_emit(ue, tmp_path, source):
    root, rel = ue
    if source == "repo":
        _settings(root, f"code_lookup: {_ENGINE}")
    head = _git(root, "rev-parse", "HEAD")

    reply = _emit(root, rel, **({"code_lookup": _ENGINE} if source == "param" else {}))

    block = reply["code_lookup"]
    assert (block["mode"], block["commit"], block["source"], block["applied"]) == (_ENGINE, head, source, True)
    assert block["prefetch"] in ("skipped", "not_applicable")
    assert sorted((b["provider"], b["slot"], b["status"]) for b in block["belts"]) == [
        ("zed", "end-of-run", "skipped"), ("zed", "pre-planning", "skipped")]
    assert all(_ENGINE in b["reason"] for b in block["belts"])

    script = Path(reply["path"]).read_text(encoding="utf-8")
    for text in _FORBIDDEN:
        assert text not in script, text

    prompts = _spawned_prompts(reply["path"], tmp_path)
    assert prompts and agent_graph(script)
    marked = [p for p in prompts if CODE_LOOKUP_MARK in p]
    assert marked
    for prompt in prompts:
        for text in _FORBIDDEN:
            assert text not in prompt, text

    worker = marked[0]
    for tool, tool_input in (
        ("Bash", {"command": _COLLECTOR}),
        ("Bash", {"command": "example-retrieval-repo --help"}),
        ("Bash", {"command": "project-rag-cli search x"}),
        ("mcp__project-rag__project_semantic_search", {"query": "q", "source": "project"}),
    ):
        assert _decision(tmp_path, worker, tool, tool_input) == "deny", tool_input
    for tool, tool_input in (
        ("Bash", {"command": f"git grep -n Jump {head}"}),
        ("Bash", {"command": f"git show {head}:Game.uproject"}),
        ("mcp__project-rag__project_semantic_search", {"query": "q", "search_scope": "unreal"}),
    ):
        assert _decision(tmp_path, worker, tool, tool_input) != "deny", tool_input

    run_id = reply["run_id"]
    emit_input = {"from_sizing": rel, "target_root": root.as_posix()}
    if source == "param":
        emit_input["code_lookup"] = _ENGINE
    else:
        _settings(root)
    _git(root, "commit", "-q", "--allow-empty", "-m", "two")
    pipeline_run.mark_halted(root, run_id, "test halt")
    _journal(tmp_path / "fires", "f1", run_id, emit_input, 1000)

    params = research_rerun_emit_op._handler({"run_id": run_id}, root)["params"]
    assert params["code_lookup"] == {"mode": _ENGINE, "commit": head}


@pytest.mark.parametrize("source", ["param", "repo"])
def test_engine_corpus_only_emits_with_no_belt_plugin_installed(ue, tmp_path, monkeypatch, source):
    root, rel = ue
    for module in (research_belts, ue_mandatory_belt):
        monkeypatch.setattr(module, "installed_plugin_roots", lambda: [])

    refused = op_module._dispatch_emit(
        {"from_sizing": rel, "target_root": root.as_posix(), "session_id": "sess-research"})
    assert "blocked for " + root.name in refused["error"]

    if source == "repo":
        _settings(root, f"code_lookup: {_ENGINE}")
    reply = _emit(root, rel, **({"code_lookup": _ENGINE} if source == "param" else {}))

    assert [(b["provider"], b["slot"], b["status"]) for b in reply["code_lookup"]["belts"]] == [
        (None, "pre-planning", "skipped"), (None, "end-of-run", "skipped")]
    prompts = _spawned_prompts(reply["path"], tmp_path)
    assert prompts
    for prompt in prompts:
        for text in _FORBIDDEN:
            assert text not in prompt, text
