"""Pins the per-agent injection counter against a transcript shaped like a recorded claude -p session."""
from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.benchmarks import per_agent_injection_bytes as mod

SESSION = "02a0b3c9-ed5d-437c-a5dd-784ed9bd80ff"
MCP_BLOCK = "## gemini-notebook-mcp\nGemini Notebook MCP - Access (é)."
START_HOOK = 'EXAMPLE-RETRIEVAL-REPO-FIRST: example-retrieval-repo is running here.'
GREP_NAG = "Code lookup: example-retrieval-repo first. use project_symbol."


def _transcript_lines() -> list[str]:
    records = [
        {"type": "queue-operation"},
        {"type": "attachment", "attachment": {
            "type": "hook_success", "hookEvent": "SessionStart", "content": START_HOOK, "stdout": START_HOOK + "\n"}},
        {"type": "attachment", "attachment": {
            "type": "hook_success", "hookEvent": "PreToolUse", "content": "", "stdout": '{"hookSpecificOutput": {}}'}},
        {"type": "attachment", "attachment": {
            "type": "hook_additional_context", "hookEvent": "PreToolUse", "content": [GREP_NAG]}},
        {"type": "attachment", "attachment": {
            "type": "deferred_tools_delta", "addedNames": ["Read", "mcp__gemini-notebook-mcp__note"]}},
        {"type": "attachment", "attachment": {
            "type": "mcp_instructions_delta", "addedNames": ["gemini-notebook-mcp"], "addedBlocks": [MCP_BLOCK]}},
        {"type": "attachment", "attachment": {
            "type": "mcp_instructions_delta", "addedNames": ["project-rag"], "addedBlocks": ["rag instructions"]}},
    ]
    return [json.dumps(r) for r in records] + ["not json"]


def _agent(tmp_path: Path, name: str = "agent-0", prompt: str = "do work") -> Path:
    root = tmp_path / "transcripts" / "-repo-slug"
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{SESSION}.jsonl").write_text("\n".join(_transcript_lines()), encoding="utf-8")
    agent = tmp_path / "run" / name
    agent.mkdir(parents=True)
    (agent / "stdout.jsonl").write_text(json.dumps({"type": "result", "session_id": SESSION}), encoding="utf-8")
    (agent / "prompt.txt").write_text(prompt, encoding="utf-8")
    return agent


def test_measure_transcript_counts_servers_bytes_and_nags():
    servers, mcp_bytes, hook_bytes, nags = mod.measure_transcript(_transcript_lines())
    assert servers == ["gemini-notebook-mcp", "project-rag"]
    assert mcp_bytes == len(MCP_BLOCK.encode("utf-8")) + len(b"rag instructions")
    assert mcp_bytes > len(MCP_BLOCK) + len("rag instructions")  # utf-8 bytes, not characters
    assert hook_bytes == len(START_HOOK) + len(GREP_NAG)
    assert nags == 2


def test_measure_agent_adds_the_spawn_prompt_nag(tmp_path):
    agent = _agent(tmp_path, prompt="intro\nCode lookup: example-retrieval-repo first.\nrest")
    row = mod.measure_agent(agent, tmp_path / "transcripts")
    assert row.error is None
    assert row.session_id == SESSION
    assert row.mcp_servers == ["gemini-notebook-mcp", "project-rag"]
    assert row.rag_nag_count == 3


def test_missing_transcript_is_reported_not_zeroed(tmp_path):
    agent = _agent(tmp_path)
    row = mod.measure_agent(agent, tmp_path / "elsewhere")
    assert row.error and SESSION in row.error
    assert mod.main(["--artifact-dir", str(agent), "--transcript-root", str(tmp_path / "elsewhere")]) == 1


def test_stream_json_init_event_names_servers(tmp_path):
    stdout = tmp_path / "stdout.jsonl"
    stdout.write_text(
        json.dumps({"type": "system", "subtype": "init", "session_id": SESSION,
                    "mcp_servers": [{"name": "project-rag", "status": "connected"}]}) + "\n"
        + json.dumps({"type": "result", "session_id": SESSION}), encoding="utf-8")
    assert mod.read_envelope(stdout) == (SESSION, ["project-rag"])


def test_cli_prints_one_row_per_agent_of_a_run_dir(tmp_path, capsys):
    _agent(tmp_path, "agent-0")
    assert mod.main(["--artifact-dir", str(tmp_path / "run"), "--transcript-root", str(tmp_path / "transcripts")]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].split("\t") == [
        "agent", "mcp_servers", "mcp_instruction_bytes", "hook_context_bytes", "rag_nag_count"]
    assert len(out) == 2
    assert out[1].split("\t")[:2] == ["agent-0", "[gemini-notebook-mcp,example-retrieval-repo]"]


def test_empty_artifact_dir_is_a_refusal(tmp_path):
    assert mod.main(["--artifact-dir", str(tmp_path)]) == 2
