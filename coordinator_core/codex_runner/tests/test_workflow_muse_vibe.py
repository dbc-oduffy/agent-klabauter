"""run_agent for the muse and mistral (vibe) family backends: argv, reply parsing from the captured fixtures, refusals.

No CLI is spawned: _run_admitted is replaced by a stub that writes a fixture to the stage's stdout.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.agent_pipe.start_context import reduction, reduction_env
from coordinator_core.codex_runner import workflow

_FIXTURES = Path(__file__).parent / "fixtures"
_FIXTURE = {"muse": "muse-exec.jsonl", "mistral": "vibe-streaming.jsonl"}


@pytest.fixture
def stub(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    seen = []
    box = {"stdout": None, "returncode": 0}

    def spawn(argv, prompt, *, env, repo_root, stdout, stderr, **_kw):
        seen.append({"argv": list(argv), "stdin": prompt, "env": env})
        if box["stdout"] is not None:
            stdout.write(box["stdout"])
            stdout.flush()
        child = subprocess.Popen([sys.executable, "-c", f"raise SystemExit({box['returncode']})"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        child.wait()
        return child

    monkeypatch.setattr(workflow, "_run_admitted", spawn)
    monkeypatch.setattr(workflow, "_persona", lambda _agent_type: "")
    monkeypatch.setattr(workflow, "resolve_native_cli", lambda family: f"/bin/{ {'mistral': 'vibe'}.get(family, family)}")
    return seen, box


def _run(tmp_path, backend, options=None, fixture=True, box=None):
    if box is not None and fixture:
        box["stdout"] = (_FIXTURES / _FIXTURE[backend]).read_bytes()
    return workflow.run_agent("do it", options or {}, repo_root=tmp_path, artifact_dir=tmp_path / "art",
                              backend=backend, parent_session_id="sid")


def test_muse_argv_and_reply(tmp_path, stub):
    seen, box = stub
    assert _run(tmp_path, "muse", box=box) == "PONG"
    call, = seen
    prompt = str(tmp_path / "art" / "prompt.txt")
    assert call["argv"] == ["/bin/muse", "exec", "--json", "--contributor-mode", "off", "--prompt-file", prompt,
                            *reduction("muse", "code"), "--model", "muse-wonder-1.0",
                            "--context-compaction-soft-threshold", "0.396827",
                            "--context-compaction-hard-threshold", "1.0"]
    assert "--disable-web-tools" in call["argv"]
    assert "--yolo" not in call["argv"]
    assert call["stdin"] == ""
    receipt = json.loads((tmp_path / "art/process.json").read_text(encoding="utf-8"))
    assert receipt["backend"] == "muse"
    assert receipt["model"] == "muse-wonder-1.0"
    assert receipt["usage"] == {"input_tokens": 67322, "output_tokens": 143,
                                 "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    assert receipt["native_thread_id"] == "00000000-0000-4000-8000-000000000002"


def test_vibe_argv_and_last_assistant_reply(tmp_path, stub):
    seen, box = stub
    reply = _run(tmp_path, "mistral", box=box)
    last = [json.loads(line) for line in (_FIXTURES / "vibe-streaming.jsonl").read_text().splitlines()
            if '"role": "assistant"' in line or '"role":"assistant"' in line][-1]
    assert reply == "\n".join(b["text"] for b in last["content"] if b["type"] == "text")
    call, = seen
    prompt = str(tmp_path / "art" / "prompt.txt")
    assert call["argv"] == ["/bin/vibe", "--prompt-file", prompt, "--output", "streaming", "--auto-approve", "--trust",
                            "--output-dir", str(tmp_path / "art" / "vibe-export"),
                            *reduction("mistral", "code"), "--model", "mistral-5-0-flash", "--thinking", "high"]
    assert "--enabled-tools" in call["argv"]
    assert call["stdin"] == ""


@pytest.mark.parametrize("backend", ["muse", "mistral"])
@pytest.mark.parametrize("agent_type,profile", [
    ("coordinator:op-relay", "relay"), ("coordinator:code-reviewer", "read"), ("coordinator:executor", "code"), (None, "code"),
])
def test_stage_argv_and_env_follow_the_profile_table(tmp_path, stub, backend, agent_type, profile):
    seen, box = stub
    _run(tmp_path, backend, {"agentType": agent_type} if agent_type else {}, box=box)
    call = seen[-1]
    expected = list(reduction(backend, profile))
    model_at = call["argv"].index("--model")
    assert expected and call["argv"][model_at - len(expected):model_at] == expected
    if backend == "mistral":
        assert "grep" not in call["argv"]
    assert all(call["env"].get(k) == v for k, v in reduction_env(backend, profile))


def test_stage_argv_loses_its_reduction_when_the_table_entry_is_removed(tmp_path, stub, monkeypatch):
    from coordinator_core.agent_pipe import start_context

    seen, box = stub
    monkeypatch.setitem(start_context._ARGV, ("muse", "code"), ())
    _run(tmp_path, "muse", box=box)
    assert "--disable-web-tools" not in seen[-1]["argv"]


def test_vibe_relay_env_disables_mcp_and_code_does_not(tmp_path, stub):
    seen, box = stub
    _run(tmp_path, "mistral", {"agentType": "coordinator:op-relay"}, box=box)
    assert seen[-1]["env"]["VIBE_ENABLE_MCP"] == "false"
    _run(tmp_path, "mistral", box=box)
    assert seen[-1]["env"].get("VIBE_ENABLE_MCP") != "false"


def test_tier_maps_to_native_model_and_effort_flags(tmp_path, stub):
    seen, box = stub
    _run(tmp_path, "muse", {"model": "sonnet", "effort": "medium"}, box=box)
    argv = seen[-1]["argv"]
    assert argv[argv.index("--model") + 1] == "muse-wonder-1.0"
    assert argv[argv.index("--reasoning-effort") + 1] == "medium"
    receipt = json.loads((tmp_path / "art/process.json").read_text(encoding="utf-8"))
    assert receipt["requested_model"] == "muse-wonder-1.0"
    _run(tmp_path, "mistral", {"model": "sonnet", "effort": "high"}, box=box)
    argv = seen[-1]["argv"]
    assert argv[argv.index("--model") + 1] == "mistral-5-0-flash"
    assert argv[argv.index("--thinking") + 1] == "high"
    receipt = json.loads((tmp_path / "art/process.json").read_text(encoding="utf-8"))
    assert receipt["requested_model"] == "mistral-5-0-flash"


def test_vibe_stage_runs_and_records_nano_where_the_list_refuses_flash(tmp_path, stub, capsys):
    seen, box = stub
    models = [{"id": "mistral-5-0-flash", "requires": {"kind": "higher_plan"}}, {"id": "mistral-5-0-nano"}]
    cache = {"a": {"stored_at_timestamp": 1, "payload": {"models": models}}}
    (tmp_path / "model_catalog_cache.json").write_text(json.dumps(cache), encoding="utf-8")
    _run(tmp_path, "mistral", box=box)
    argv = seen[-1]["argv"]
    assert argv[argv.index("--model") + 1] == "mistral-5-0-nano"
    receipt = json.loads((tmp_path / "art/process.json").read_text(encoding="utf-8"))
    assert receipt["requested_model"] == receipt["resolved_model"] == "mistral-5-0-nano"
    assert "this plan does not serve mistral-5-0-flash; starting mistral-5-0-nano" in capsys.readouterr().err


@pytest.mark.parametrize("backend,fallback", [("muse", "muse-wonder-1.0"), ("mistral", "mistral-5-0-flash")])
def test_omitted_tier_runs_fallback_tier(tmp_path, stub, backend, fallback):
    seen, box = stub
    _run(tmp_path, backend, box=box)
    argv = seen[-1]["argv"]
    assert argv[argv.index("--model") + 1] == fallback
    if backend == "muse":
        assert "--reasoning-effort" not in argv and "--thinking" not in argv
    receipt = json.loads((tmp_path / "art/process.json").read_text(encoding="utf-8"))
    assert receipt["resolved_tier"] == 2 and receipt["resolved_model"] == fallback


@pytest.mark.parametrize("agent_type,requested,expected", [
    ("coordinator:executor", None, "high"),
    ("coordinator:sizing-scout", None, "low"),
    ("coordinator:planner", None, "max"),
    ("coordinator:code-reviewer", None, "max"),
    ("coordinator:executor", "medium", "high"),
    ("coordinator:code-reviewer", "medium", "high"),
    ("coordinator:code-reviewer", "minimal", "low"),
    ("coordinator:executor", "xhigh", "max"),
    ("coordinator:code-reviewer", "xhigh", "max"),
    ("coordinator:executor", "low", "low"),
    ("coordinator:code-reviewer", "high", "high"),
    ("coordinator:sizing-scout", "max", "max"),
])
def test_vibe_thinking_preserves_supported_effort_and_defaults_by_role(tmp_path, stub, agent_type, requested, expected):
    seen, box = stub
    _run(tmp_path, "mistral", {"agentType": agent_type, "effort": requested}, box=box)
    argv = seen[-1]["argv"]
    assert argv.count("--model") == argv.count("--thinking") == 1
    assert argv[-4:] == ["--model", "mistral-5-0-flash", "--thinking", expected]


@pytest.mark.parametrize("backend,options,match", [
    ("muse", {"model": "bogus"}, "explicit known Workflow tier"),
    ("mistral", {"model": "bogus"}, "explicit known Workflow tier"),
    ("muse", {"effort": "turbo"}, "muse reasoning effort"),
    ("mistral", {"effort": "Not Valid"}, "thinking level"),
])
def test_unmapped_tier_and_bad_effort_raise(tmp_path, stub, backend, options, match):
    seen, box = stub
    with pytest.raises(workflow.AgentFailed, match=match):
        _run(tmp_path, backend, options, box=box)
    assert seen == []


@pytest.mark.parametrize("backend", ["muse", "mistral"])
def test_empty_reply_fails(tmp_path, stub, backend):
    seen, box = stub
    box["stdout"] = b""
    with pytest.raises(workflow.AgentFailed):
        _run(tmp_path, backend, fixture=False)


def test_muse_non_completed_terminal_fails(tmp_path, stub):
    seen, box = stub
    event = {"payload_type": "run.terminal.failed", "payload": {"terminal": "failed", "text": "x", "reason": "boom"}}
    box["stdout"] = (json.dumps(event) + "\n").encode()
    with pytest.raises(workflow.AgentFailed, match="boom"):
        _run(tmp_path, "muse", fixture=False)


def test_nonzero_exit_fails(tmp_path, stub):
    seen, box = stub
    box["returncode"] = 3
    with pytest.raises(workflow.AgentFailed, match="exited 3"):
        _run(tmp_path, "mistral", box=box)


def test_schema_reply_is_the_trailing_json(tmp_path, stub):
    seen, box = stub
    box["stdout"] = (json.dumps({"payload_type": "run.terminal.completed",
                                 "payload": {"text": 'done\n{"a": 1}'}}) + "\n").encode()
    schema = {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]}
    assert workflow.run_agent("x", {"schema": schema}, repo_root=tmp_path, artifact_dir=tmp_path / "art",
                              backend="muse", parent_session_id="sid") == {"a": 1}
    assert "JSON Schema" in (tmp_path / "art/prompt.txt").read_text(encoding="utf-8")


def test_unknown_backend_raises_in_every_family_helper(tmp_path):
    with pytest.raises(workflow.AgentFailed, match="unknown family backend"):
        workflow._family_argv("gemini", tmp_path)
    with pytest.raises(workflow.AgentFailed, match="unknown family backend"):
        workflow._family_text("gemini", tmp_path / "missing")
    with pytest.raises(workflow.AgentFailed, match="unknown agent backend"):
        workflow.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "art", backend="gemini",
                           parent_session_id="sid")


def test_missing_cli_is_agent_failed(tmp_path, monkeypatch):
    monkeypatch.setattr(workflow, "resolve_native_cli", lambda family: None)
    with pytest.raises(workflow.AgentFailed, match="vibe|mistral executable unavailable"):
        workflow._family_argv("mistral", tmp_path)


def test_operation_allow_admits_the_staged_prompt_pointer_it_names() -> None:
    """A claude child with an op_id is allowed its one Bash op AND the record-dir prompt file its
    own prompt names (a staged prompt is a pointer the agent must Read) - fire 744ddb55 burned
    with 'read_file on .../prompts/halt-commit.md was denied by approval policy'."""
    options = {"op_id": "dispatch.land_run"}
    bare = workflow._operation_allow(options, "Run the command.")
    assert all(rule.startswith(("Bash(", "PowerShell(")) for rule in bare if rule != "--allowedTools")
    prompt = ("Read /Users/example-operator/X/agent-klabauter/state/warp/ask-20261202T231245-13ce60/prompts/halt-commit.md "
              "in full and follow it as the rest of this brief.")
    allow = workflow._operation_allow(options, prompt)
    assert (f"Read(/Users/example-operator/X/agent-klabauter/state/warp/ask-20261202T231245-13ce60/prompts/halt-commit.md)"
            in allow)
    assert allow.count("--allowedTools") == len([r for r in allow if r != "--allowedTools"])
    # No op_id declared: no allowlist at all.
    assert workflow._operation_allow({"schema": {}}, prompt) == []
    with pytest.raises(workflow.AgentFailed, match="invalid op_id"):
        workflow._operation_allow({"op_id": "not an op"}, prompt)


def test_strip_persona_frontmatter_drops_yaml_header_and_keeps_body() -> None:
    raw = "---\nname: lean-reader\ndescription: Read only\ntools: [Read]\n---\n\nYou are a lean reader.\n"
    assert workflow._strip_persona_frontmatter(raw) == "You are a lean reader.\n"
    assert workflow._strip_persona_frontmatter("Plain body\n") == "Plain body\n"


def test_muse_no_session_log_and_vibe_withheld_mcp_wired(tmp_path, stub, monkeypatch) -> None:
    seen, box = stub
    _run(tmp_path, "muse", {"noSessionLog": True}, box=box)
    assert "--no-session-log" in seen[-1]["argv"]
    monkeypatch.setattr("coordinator_core.ops.workflow_fire.rag_tools.repo_opts_out", lambda _r: True)
    _run(tmp_path, "mistral", box=box)
    assert seen[-1]["env"]["VIBE_ENABLE_MCP"] == "false"
