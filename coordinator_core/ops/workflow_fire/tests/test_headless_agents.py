"""Real scratch CLI processes exercise the headless agent wire, not a Popen mock."""
from __future__ import annotations

import json
import os
import sys
from types import SimpleNamespace
from pathlib import Path

import pytest

from coordinator_core.agent_pipe import model_tiers
from coordinator_core.codex_runner import review
from coordinator_core.codex_runner import workflow as agents
from coordinator_core.install.example_retrieval_repo_mcp_timeout import EXAMPLE_RETRIEVAL_REPO_MCP_TOOL_TIMEOUT_MS
from coordinator_core.ops.workflow_fire import headless_agents
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from subprocess import Popen

_REAL_ADMIT_BEFORE_SPAWN = agents.capacity.admit_before_spawn


SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}},
          "required": ["ok"], "additionalProperties": False}


@pytest.fixture(autouse=True)
def admission(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Every CLI probe stays hermetic: no real box ledger or Group EM messages."""
    events = []
    (tmp_path / '.git').mkdir(exist_ok=True)
    host = SimpleNamespace(admission_file=lambda: "unused-test-ledger",
                           read_recorded_peak=lambda *_a: None)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "01a1b63b-acfb-78d1-86f2-a74ad6ca4572")
    monkeypatch.setattr(agents.capacity, "_load_box_memory_host", lambda: host)
    def admit(key, peak, **kwargs) -> SimpleNamespace:
        events.append(("reserve", {"key": key, "peak": peak, **kwargs}))
        return SimpleNamespace(admitted=True, peak_gib=peak, reason="test admitted")
    monkeypatch.setattr(agents.capacity, "admit_before_spawn", admit)
    monkeypatch.setattr(agents.capacity, "release_spawn", lambda *a, **kw: events.append(("release", a)))
    monkeypatch.setattr(agents.admission_post, "post", lambda phase, *a, **kw:
                        events.append((phase, {"session_id": a[0], **kw})) or {"delivered": True})
    monkeypatch.setattr(agents.slot_grant, "check_slot_grant", lambda *a, **kw: (False, None))
    monkeypatch.setattr(agents.slot_wait, "request_and_wait", lambda *a, **kw: {"admitted": False, "reason": "test ungranted"})
    return events, host


def fake_cli(tmp_path, monkeypatch, *, result: str = '{"ok":true}', exit_code: int = 0, delay: int = 0, events=None):
    script = tmp_path / "cli.py"
    script.write_text(
        "import sys,json,os,time\n"
        f"time.sleep({delay!r})\n"
        "args=sys.argv[1:]\n"
        "prompt=sys.stdin.buffer.read().decode('utf-8')\n"
        f"open({str(tmp_path / 'capture.json')!r},'w',encoding='utf-8').write(json.dumps({{'argv':args,'prompt':prompt,'env':{{k:v for k,v in os.environ.items() if k=='PATH' or k.startswith(('COORDINATOR_','CODEX_','OPENAI_'))}},'cwd':os.getcwd()}}))\n"
        f"open(args[args.index('-o')+1],'w',encoding='utf-8').write({result!r})\n"
        f"events={events!r}\n"
        "for event in (events if events is not None else [{'type':'turn.completed'}]): print(json.dumps(event))\n"
        f"sys.exit({exit_code})\n", encoding="utf-8",
    )
    monkeypatch.setattr(agents, "resolve_codex", lambda **_kw: [sys.executable, str(script)])
    # The fake script IS the native exec; no npm launcher for darwin_observed_exec to unwrap.
    monkeypatch.setattr(agents, "darwin_observed_exec", lambda prefix: prefix)
    monkeypatch.setattr(agents, "preflight_auth", lambda **_kw: None)
    return tmp_path / "capture.json"


def test_codex_schema_prompt_label_and_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = fake_cli(tmp_path, monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "never-forward")
    monkeypatch.setenv("CODEX_API_KEY", "never-forward")
    monkeypatch.setenv("CODEX_RUNNER_ALLOW_API_KEY", "1")
    monkeypatch.setenv("CODEX_THREAD_ID", "parent-id-never-forward")
    pids = []
    assert agents.run_agent("Do a thing: café", {"label": "size", "schema": SCHEMA, "model": "sonnet"},
        repo_root=tmp_path, artifact_dir=tmp_path / "agent", on_spawn=pids.append) == {"ok": True}
    wire = json.loads(capture.read_text())
    assert wire["prompt"].endswith("Do a thing: café")
    assert wire["argv"][0] == "exec"
    assert "--dangerously-bypass-approvals-and-sandbox" in wire["argv"] and "--sandbox" not in wire["argv"]
    assert not any("default_permissions" in arg or "permissions.coordinator_workflow" in arg for arg in wire["argv"])
    assert "--output-schema" in wire["argv"]
    assert wire["argv"][wire["argv"].index("--model") + 1] == model_tiers.resolve("codex", 2)[1]
    assert wire["argv"][-1] == "-"
    from coordinator_core.agent_pipe.start_context import reduction
    keep = list(reduction("codex", "code"))
    assert keep and all(tok in wire["argv"] for tok in keep) and wire["argv"].index("--disable") < wire["argv"].index("--model")
    assert all(key not in wire["env"] for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_RUNNER_ALLOW_API_KEY", "CODEX_THREAD_ID"))
    assert wire["env"]["COORDINATOR_PARENT_SESSION_ID"] == "01a1b63b-acfb-78d1-86f2-a74ad6ca4572"
    assert "COORDINATOR_WARM" not in wire["env"]
    assert wire["env"]["COORDINATOR_WARM_LISTENER_AUTOSTART"] == "0"
    assert wire["env"]["COORDINATOR_WARM_SERVER_AUTOSTART"] == "0"
    assert wire["env"]["COORDINATOR_ENGINE_ROOT"] == str(Path(__import__("coordinator_core").__file__).resolve().parent.parent)
    assert wire["env"]["COORDINATOR_AGENT_PROVIDER"] == "codex"
    assert wire["env"]["COORDINATOR_AGENT_VENDOR"] == "codex"
    assert wire["env"]["COORDINATOR_AGENT_ROLE"] == "workflow-agent"
    assert wire["env"]["COORDINATOR_WORKFLOW_AGENT_LABEL"] == "size"
    assert "COORDINATOR_SESSION_ID" not in wire["env"]
    assert pids and (tmp_path / "agent/stdout.jsonl").is_file()
    assert json.loads((tmp_path / "agent/process.json").read_text())["label"] == "size"


def test_worker_door_is_bound_to_the_host_engine_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """The native door ranks COORDINATOR_DOOR_ENGINE_ROOT above its installed sidecar and ignores
    COORDINATOR_ENGINE_ROOT; unpinned, a worker's ops reach whichever engine the sidecar names."""
    monkeypatch.setenv("COORDINATOR_DOOR_ENGINE_ROOT", "stranger")
    env = headless_agents._environment()
    assert env["COORDINATOR_DOOR_ENGINE_ROOT"] == env["COORDINATOR_ENGINE_ROOT"]


def test_invalid_worker_schema_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_cli(tmp_path, monkeypatch, result='{"ok":"false"}')
    with pytest.raises(agents.AgentFailed, match="schema-valid"):
        agents.run_agent("x", {"schema": SCHEMA}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")


def test_first_json_value_tolerates_trailing_prose(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A reply that appends prose after the complete JSON blob parses to the blob
    (first-JSON-value), never a fatal "Extra data" -- burned live mistral fire 9d454f0f
    (lo-10 re-probe run ask-20261202T191428-0a7d3e); narration opening a reply that
    ends with the JSON verdict parses too (first-candidate decode, fire 7045dfa0).
    A truncated blob or a reply with no complete value still raises, so the codex
    repair re-ask and the loud AgentFailed keep their shape."""
    assert headless_agents._first_json_value('{"arm": "a"}') == {"arm": "a"}
    assert headless_agents._first_json_value('{"arm": "a"}\nDone as asked.') == {"arm": "a"}
    assert headless_agents._first_json_value('prose before {"arm": "a"}') == {"arm": "a"}
    with pytest.raises(ValueError):
        headless_agents._first_json_value('{"arm": "a"')


def test_open_fire_args_preserves_dynamic_map_without_native_schema(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"fire_args": {"run_id": "run-1", "path": "state/run.mjs", "nested": {"flag": True}}}
    capture = fake_cli(tmp_path, monkeypatch, result=json.dumps(payload))
    schema = {"type": "object", "required": ["fire_args"], "properties": {"fire_args": {"type": "object"}}}
    original = json.loads(json.dumps(schema))
    assert agents.run_agent("emit", {"schema": schema}, repo_root=tmp_path, artifact_dir=tmp_path / "agent") == payload
    wire = json.loads(capture.read_text())
    assert "--output-schema" not in wire["argv"]
    assert "exactly one raw JSON value" in wire["prompt"]
    assert json.loads(wire["prompt"].split("field semantics; do not replace argument objects with empty objects:\n", 1)[1]) == schema
    assert schema == original
    assert json.loads((tmp_path / "agent/schema.json").read_text()) == original


@pytest.mark.parametrize("payload", [{"ok": True}, {"ok": True, "optional": None}, {"ok": True, "optional": "value"}])
def test_optional_nullable_fields_keep_original_semantics(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload) -> None:
    capture = fake_cli(tmp_path, monkeypatch, result=json.dumps(payload))
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}, "optional": {"type": ["string", "null"]}},
              "required": ["ok"], "additionalProperties": False}
    assert agents.run_agent("x", {"schema": schema}, repo_root=tmp_path, artifact_dir=tmp_path / "agent") == payload
    assert "--output-schema" not in json.loads(capture.read_text())["argv"]


def test_closed_nullable_required_schema_stays_native(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = fake_cli(tmp_path, monkeypatch, result='{"value":null}')
    schema = {"type": "object", "properties": {"value": {"type": ["string", "null"]}},
              "required": ["value"], "additionalProperties": False}
    assert agents.run_agent("x", {"schema": schema}, repo_root=tmp_path, artifact_dir=tmp_path / "agent") == {"value": None}
    assert "--output-schema" in json.loads(capture.read_text())["argv"]


def test_open_map_fallback_still_rejects_invalid_original_schema_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_cli(tmp_path, monkeypatch, result='{"fire_args":"wrong"}')
    schema = {"type": "object", "required": ["fire_args"], "properties": {"fire_args": {"type": "object"}}}
    with pytest.raises(agents.AgentFailed, match="schema-valid"):
        agents.run_agent("x", {"schema": schema}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")


def test_nonzero_exit_fails_even_with_valid_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_cli(tmp_path, monkeypatch, exit_code=7)
    with pytest.raises(agents.AgentFailed, match="exited 7") as failure:
        agents.run_agent("x", {"schema": SCHEMA}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    for name in ("stdout.jsonl", "stderr.txt"):
        artifact = tmp_path / "agent" / name
        assert artifact.is_file() and str(artifact) in str(failure.value)


_SYNTH_EVENTS = [
    {"type": "item", "text": 'client_secret = "synthSecretValue99" and "db_password": "synthPassValue88"'},
    {"type": "item", "text": json.dumps({"lan_serving": {"local_client_token": "synthLocalTok1234"},
                                         "project_rag": {"lan_gate_code_token": "synthCodeTok5678",
                                                         "lan_gate_text_token": "synthTextTok9012"}})},
    {"type": "item", "text": "echo synthCodeTok5678 again"},
    {"type": "usage", "input_tokens": 12345, "max_tokens": 4096, "note": "ordinary field kept"},
]
_SYNTH_VALUES = ("synthSecretValue99", "synthPassValue88", "synthLocalTok1234", "synthCodeTok5678", "synthTextTok9012")


def test_kept_stdout_redacts_credential_values_and_keeps_ordinary_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _headless_cli(tmp_path, monkeypatch, events=_SYNTH_EVENTS)
    headless_agents.run_agent("x", {"schema": SCHEMA}, repo_root=tmp_path, artifact_dir=tmp_path / "agents" / "1")
    kept = (tmp_path / "agents" / "1" / "stdout.jsonl").read_text(encoding="utf-8")
    assert not any(value in kept for value in _SYNTH_VALUES)
    assert kept.count(headless_agents.REDACTED) >= 6
    lines = [json.loads(line) for line in kept.splitlines()]
    assert lines[-1] == {"type": "usage", "input_tokens": 12345, "max_tokens": 4096, "note": "ordinary field kept"}
    assert "local_client_token" in kept


def test_retry_copies_of_stdout_are_redacted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(headless_agents, "_PROVIDER_STREAM_ERR", __import__("re").compile(""))
    _headless_cli(tmp_path, monkeypatch, exit_code=1, events=_SYNTH_EVENTS)
    with pytest.raises(headless_agents.AgentFailed):
        headless_agents.run_agent("x", {"schema": SCHEMA}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    copies = sorted((tmp_path / "agent").glob("stdout.jsonl.attempt*"))
    assert len(copies) == 2
    for path in [*copies, tmp_path / "agent" / "stdout.jsonl"]:
        assert not any(value in path.read_text(encoding="utf-8") for value in _SYNTH_VALUES)


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
def test_agent_artifact_dir_is_owner_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _headless_cli(tmp_path, monkeypatch)
    headless_agents.run_agent("x", {"schema": SCHEMA}, repo_root=tmp_path, artifact_dir=tmp_path / "agents" / "1")
    assert (tmp_path / "agents" / "1").stat().st_mode & 0o777 == 0o700
    assert (tmp_path / "agents").stat().st_mode & 0o777 == 0o700


def test_credential_pattern_leaves_non_credential_text_alone() -> None:
    plain = '{"input_tokens": 5, "token_count": 3, "path": "a/b", "tokens": [1]}'
    assert headless_agents.redact_credentials(plain) == plain
    assert headless_agents.redact_credentials("API_TOKEN=abcdef123456").count(headless_agents.REDACTED) == 1


def test_quota_marker_on_nonzero_exit_raises_typed_exhaustion_and_marks_family(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import family_availability

    marked = []
    monkeypatch.setattr(family_availability, "mark_unavailable", lambda family, reason, now=None: marked.append((family, reason)))
    _headless_cli(tmp_path, monkeypatch, exit_code=1,
                 events=[{"type": "error", "message": "429 RESOURCE_EXHAUSTED"}])
    with pytest.raises(headless_agents.AgentBackendExhausted) as failure:
        headless_agents.run_agent("x", {"schema": SCHEMA}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    assert failure.value.reason == "credit_exhausted" and failure.value.backend == "codex"
    assert str(failure.value).startswith("codex credit_exhausted:")
    assert isinstance(failure.value, headless_agents.AgentFailed)
    assert marked and marked[0][0] == "codex" and "429" in marked[0][1]


def test_agent_prose_mentioning_rate_limit_stays_plain_agent_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import family_availability

    monkeypatch.setattr(family_availability, "mark_unavailable", lambda *a, **k: pytest.fail("marked on prose"))
    _headless_cli(tmp_path, monkeypatch, exit_code=3,
                 events=[{"type": "agent_message", "text": "the API has a rate limit I worked around"}])
    with pytest.raises(headless_agents.AgentFailed, match="exited 3") as failure:
        headless_agents.run_agent("x", {"schema": SCHEMA}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    assert not isinstance(failure.value, headless_agents.AgentBackendExhausted)


def test_backend_exhaustion_reads_stderr_tail_and_marks_only_credit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import family_availability

    marked = []
    monkeypatch.setattr(family_availability, "mark_unavailable", lambda family, reason, now=None: marked.append(family))
    (tmp_path / "stderr.txt").write_text("boot\n429 RESOURCE_EXHAUSTED\n", encoding="utf-8")
    (tmp_path / "stdout.jsonl").write_text("", encoding="utf-8")
    error = headless_agents.backend_exhaustion(tmp_path, "agy")
    assert (error.reason, error.backend) == ("credit_exhausted", "agy") and str(error).startswith("agy credit_exhausted:")
    assert marked == ["agy"]
    (tmp_path / "stderr.txt").write_text("401 unauthorized: please run login\n", encoding="utf-8")
    error = headless_agents.backend_exhaustion(tmp_path, "agy")
    assert error.reason == "auth_expired" and marked == ["agy"]
    (tmp_path / "stderr.txt").write_text("segfault\n", encoding="utf-8")
    assert headless_agents.backend_exhaustion(tmp_path, "agy") is None
    assert headless_agents.backend_exhaustion(tmp_path, "claude") is None


def test_timeout_kills_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The budget must outlast spawn latency under suite load: a deadline spent before communicate() reads as "deadline exhausted", not a worker timeout.
    fake_cli(tmp_path, monkeypatch, delay=60)
    with pytest.raises(agents.AgentFailed, match="timed out"):
        agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent", timeout_s=4.0)
    process = json.loads((tmp_path / "agent/process.json").read_text())
    assert process["pid"] > 0 and process["exit_code"] != 0
    assert process["native_thread_id"] == "unknown"


def test_persona_loaded_from_content_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import content_root
    capture = fake_cli(tmp_path, monkeypatch)
    folder = tmp_path / "content/agents"
    folder.mkdir(parents=True)
    (folder / "executor.md").write_text("You are the executor. Write only the declared files.")
    monkeypatch.setattr(content_root, "read_content_root", lambda: str(folder.parent))
    agents.run_agent("Implement C1", {"agentType": "coordinator:executor"}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    assert "Write only the declared files" in json.loads(capture.read_text())["prompt"]


def test_unknown_persona_fails_before_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(agents.AgentFailed, match="unsupported agentType"):
        agents.run_agent("x", {"agentType": "../../escape"}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")


def test_api_key_login_opt_in_not_admitted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "auth.json").write_text('{"auth_mode":"apikey"}')
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("CODEX_RUNNER_ALLOW_API_KEY", "1")
    from coordinator_core.codex_runner.resolve import ApiKeyRefused
    with pytest.raises(ApiKeyRefused):
        agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")


def test_claude_alternate_structured_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Exercise command construction and structured envelope with a tiny CLI process.
    script = tmp_path / "fake-claude.py"
    script.write_text("import json,sys\nsys.stdin.read()\nprint(json.dumps({'is_error':False,'structured_output':{'ok':True}}))\n")
    original = agents.subprocess.Popen
    monkeypatch.setattr(agents.shutil, "which", lambda *_a, **_k: "claude")
    def launch(argv, **kwargs) -> Popen[str]:
        assert argv[:6] == ["claude", "-p", "--disable-slash-commands", "--output-format", "stream-json", "--verbose"]
        assert "--json-schema" in argv
        return original([sys.executable, str(script)], **kwargs)
    monkeypatch.setattr(agents.subprocess, "Popen", launch)
    assert agents.run_agent("x", {"schema": SCHEMA}, repo_root=tmp_path, artifact_dir=tmp_path / "agent", backend="claude") == {"ok": True}


def test_claude_stream_json_result_event_carries_the_structured_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = tmp_path / "fake-claude-stream.py"
    script.write_text(
        "import json,sys\nsys.stdin.read()\n"
        "print(json.dumps({'type':'system','subtype':'init'}))\n"
        "print(json.dumps({'type':'assistant','message':{'content':[{'type':'tool_use','id':'t1','name':'Read','input':{}}]}}))\n"
        "print(json.dumps({'type':'result','is_error':False,'structured_output':{'ok':True}}))\n")
    original = agents.subprocess.Popen
    monkeypatch.setattr(agents.shutil, "which", lambda *_a, **_k: "claude")
    monkeypatch.setattr(agents.subprocess, "Popen", lambda argv, **kw: original([sys.executable, str(script)], **kw))
    artifact = tmp_path / "agent"
    assert agents.run_agent("x", {"schema": SCHEMA}, repo_root=tmp_path, artifact_dir=artifact, backend="claude") == {"ok": True}
    assert len((artifact / "stdout.jsonl").read_text().splitlines()) == 3


_RAG_ENTRY = {"type": "stdio", "command": "/opt/rag/project-rag-mcp", "args": []}


def _seed_user_mcp_servers(servers: dict) -> None:
    from coordinator_core._settings_home import home_dir

    (home_dir() / ".claude.json").write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")


def _claude_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str) -> list[str]:
    _seed_user_mcp_servers({"project-rag": _RAG_ENTRY, "gemini-notebook-mcp": {"type": "stdio", "command": "nlm"}})
    script = tmp_path / "fake-agent.py"
    script.write_text("import json,sys\nsys.stdin.read()\nprint(json.dumps({'is_error':False,'result':'ok'}))\n")
    seen: list[list[str]] = []
    original = headless_agents.subprocess.Popen
    monkeypatch.setattr(headless_agents.shutil, "which", lambda *_a, **_k: "claude")

    def launch(argv, **kwargs):
        seen.append(list(argv))
        return original([sys.executable, str(script)], **kwargs)

    monkeypatch.setattr(headless_agents.subprocess, "Popen", launch)
    headless_agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent", backend=backend)
    return seen[0]


def _claude_argv_with_options(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: dict) -> list[str]:
    script = tmp_path / "fake-agent.py"
    script.write_text("import json,sys\nsys.stdin.read()\nprint(json.dumps({'is_error':False,'result':'ok'}))\n")
    seen: list[list[str]] = []
    original = headless_agents.subprocess.Popen
    monkeypatch.setattr(headless_agents.shutil, "which", lambda *_a, **_k: "claude")

    def launch(argv, **kwargs):
        seen.append(list(argv))
        return original([sys.executable, str(script)], **kwargs)

    monkeypatch.setattr(headless_agents.subprocess, "Popen", launch)
    headless_agents.run_agent("x", options, repo_root=tmp_path, artifact_dir=tmp_path / "agent", backend="claude")
    return seen[0]


def test_empty_mcp_servers_grants_no_example_retrieval_repo_and_loads_no_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_user_mcp_servers({"project-rag": _RAG_ENTRY})
    argv = _claude_argv_with_options(tmp_path, monkeypatch, {"mcpServers": []})
    assert "--strict-mcp-config" in argv
    assert "--mcp-config" not in argv and "--allowedTools" not in argv
    assert not any("project-rag" in a for a in argv)
    assert not (tmp_path / "agent" / "mcp.json").exists()


def test_absent_mcp_servers_still_grants_example_retrieval_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_user_mcp_servers({"project-rag": _RAG_ENTRY})
    argv = _claude_argv_with_options(tmp_path, monkeypatch, {})
    assert "--mcp-config" in argv and "mcp__project-rag__project_symbol" in argv


def test_unresolved_scope_advisory_lands_in_the_process_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _scoped_launch(tmp_path, monkeypatch, None)
    receipt = json.loads((tmp_path / "agent" / "process.json").read_text(encoding="utf-8"))
    assert "worker scope not applied" in receipt["worker_scope_advisory"]


def test_resolved_scope_leaves_no_advisory_in_the_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "plugin"
    root.mkdir()
    _scoped_launch(tmp_path, monkeypatch, root)
    receipt = json.loads((tmp_path / "agent" / "process.json").read_text(encoding="utf-8"))
    assert "worker_scope_advisory" not in receipt


def test_claude_worker_env_carries_user_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USER", "someone")
    monkeypatch.setenv("LOGNAME", "someone-else")
    monkeypatch.setenv("HOME", str(tmp_path))
    _, env = _scoped_launch(tmp_path, monkeypatch, None)
    assert env.get("USER") == "someone"
    assert env.get("LOGNAME") == "someone-else"
    assert env.get("HOME") == str(tmp_path)


def test_claude_worker_passes_lane_tools_list_and_keeps_strict_mcp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit.lane_agent_opts import lane_agent_opts

    _seed_user_mcp_servers({"project-rag": _RAG_ENTRY})
    opts = lane_agent_opts("xs", role="executor")
    argv = _claude_argv_with_options(tmp_path, monkeypatch, {k: v for k, v in opts.items() if k != "agentType"})
    assert argv[argv.index("--tools") + 1] == ",".join(opts["tools"])
    assert {"Read", "Edit", "Bash"} <= set(opts["tools"])
    assert "--strict-mcp-config" in argv and "--mcp-config" not in argv


def test_claude_worker_without_tools_option_passes_no_tools_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_user_mcp_servers({"project-rag": _RAG_ENTRY})
    argv = _claude_argv_with_options(tmp_path, monkeypatch, {})
    assert "--tools" not in argv
    assert "--setting-sources" not in argv and "--bare" not in argv


def test_claude_worker_malformed_tools_option_is_refused_before_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_user_mcp_servers({"project-rag": _RAG_ENTRY})
    monkeypatch.setattr(headless_agents.shutil, "which", lambda *_a, **_k: "claude")
    with pytest.raises(headless_agents.AgentFailed, match="tools"):
        headless_agents.run_agent("x", {"tools": "Read"}, repo_root=tmp_path, artifact_dir=tmp_path / "agent", backend="claude")


def _scoped_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugin_root: Path | None) -> tuple[list[str], dict]:
    """Launch run_agent with default xs lane opts and a plugin root; returns the child argv and env."""
    import functools

    from coordinator_core.ops.dispatch_emit.lane_agent_opts import lane_agent_opts
    from coordinator_core.ops.workflow_fire import worker_scope

    _seed_user_mcp_servers({"project-rag": _RAG_ENTRY})
    script = tmp_path / "fake-agent.py"
    script.write_text("import json,sys\nsys.stdin.read()\nprint(json.dumps({'is_error':False,'result':'ok'}))\n")
    seen: list[tuple[list[str], dict]] = []
    original = headless_agents.subprocess.Popen
    monkeypatch.setattr(headless_agents.shutil, "which", lambda *_a, **_k: "claude")
    monkeypatch.setattr(
        headless_agents, "resolve_worker_scope",
        functools.partial(
            worker_scope.resolve_worker_scope,
            plugin_root_resolver=lambda: str(plugin_root) if plugin_root else None,
        ),
    )

    def launch(argv, **kwargs):
        seen.append((list(argv), dict(kwargs.get("env") or {})))
        return original([sys.executable, str(script)], **kwargs)

    monkeypatch.setattr(headless_agents.subprocess, "Popen", launch)
    opts = {k: v for k, v in lane_agent_opts("xs", role="executor").items() if k != "agentType"}
    headless_agents.run_agent("x", opts, repo_root=tmp_path, artifact_dir=tmp_path / "agent", backend="claude")
    return seen[0]


def test_default_xs_lane_opts_launch_claude_with_worker_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "plugin"
    root.mkdir()
    argv, env = _scoped_launch(tmp_path, monkeypatch, root)
    assert argv[argv.index("--setting-sources") + 1] == "project"
    assert argv[argv.index("--plugin-dir") + 1] == str(root)
    assert env.get("COORDINATOR_WORKER_SCOPE") == "1"
    assert "--settings" not in argv and "--bare" not in argv
    assert "--tools" in argv
    assert "--strict-mcp-config" in argv


def test_a_claude_worker_finds_the_settings_bin_when_the_engine_path_lacks_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings_bin = tmp_path / "settings" / "bin"
    settings_bin.mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_bin.parent))
    monkeypatch.setenv("PATH", "base")
    _, env = _scoped_launch(tmp_path, monkeypatch, None)
    assert env["PATH"].split(os.pathsep)[-2:] == ["base", str(settings_bin)]


def test_unresolved_plugin_root_launches_as_before_with_an_advisory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("WARNING"):
        argv, env = _scoped_launch(tmp_path, monkeypatch, None)
    assert "--setting-sources" not in argv and "--plugin-dir" not in argv and "--settings" not in argv
    assert "COORDINATOR_WORKER_SCOPE" not in env
    assert "--tools" in argv
    assert "worker scope not applied" in caplog.text


def test_claude_worker_argv_grants_example_retrieval_repo_read_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    argv = _claude_argv(tmp_path, monkeypatch, "claude")
    granted = argv[argv.index("--allowedTools") + 1:]
    assert argv[:5] == ["claude", "-p", "--output-format", "stream-json", "--verbose"]
    assert "mcp__project-rag__project_symbol" in granted
    assert "mcp__project-rag__project_semantic_search" in granted
    assert tuple(t for t in granted if t.startswith("mcp__")) == headless_agents.CLAUDE_WORKER_RAG_TOOLS


def test_claude_worker_loads_only_the_servers_its_grant_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    argv = _claude_argv(tmp_path, monkeypatch, "claude")
    assert "--strict-mcp-config" in argv
    config = Path(argv[argv.index("--mcp-config") + 1])
    assert config == (tmp_path / "agent" / "mcp.json").resolve()
    assert json.loads(config.read_text(encoding="utf-8")) == {
        "mcpServers": {"project-rag": {**_RAG_ENTRY, "timeout": EXAMPLE_RETRIEVAL_REPO_MCP_TOOL_TIMEOUT_MS}}}
    assert argv.index("--mcp-config") > argv.index("--allowedTools") + len(headless_agents.CLAUDE_WORKER_RAG_TOOLS)


def test_claude_worker_without_a_server_entry_is_refused_before_any_spawn(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_user_mcp_servers({"gemini-notebook-mcp": {"type": "stdio", "command": "nlm"}})
    monkeypatch.setattr(headless_agents.shutil, "which", lambda *_a, **_k: "claude")
    spawned: list = []
    monkeypatch.setattr(headless_agents.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    with pytest.raises(headless_agents.AgentFailed, match="project-rag"):
        headless_agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent", backend="claude")
    assert spawned == [] and not (tmp_path / "agent" / "mcp.json").exists()


def test_claude_worker_grant_is_read_only_rag_tools_and_nothing_wider() -> None:
    odd = [t for t in headless_agents.CLAUDE_WORKER_RAG_TOOLS if not t.startswith("mcp__project-rag__project_")]
    assert odd == ["mcp__project-rag__engine_domain_status"]
    assert not any(w in t for t in headless_agents.CLAUDE_WORKER_RAG_TOOLS for w in ("write", "edit", "reindex", "Bash"))


def test_claude_worker_rag_grant_covers_every_lookup_the_prefetch_prompt_names() -> None:
    from coordinator_core.ops.dispatch_emit import pipeline_compose

    prompt = pipeline_compose._RAG_PREFETCH_TASK
    granted = {t.removeprefix("mcp__project-rag__") for t in headless_agents.CLAUDE_WORKER_RAG_TOOLS}
    split = {t.rpartition("__")[2] for t in headless_agents.CLAUDE_WORKER_SPLIT_TOOLS}
    for lookup, tool, split_tool in (
        ("semantic search", "project_semantic_search", "search"),
        ("symbol lookups", "project_symbol", "symbol"),
        ("folder outlines", "project_subsystem_profile", "outline"),
    ):
        assert lookup in prompt and tool in granted and split_tool in split
    assert set(headless_agents.re.findall(r"project_[a-z_]+", prompt)) <= granted
    assert {"project_engine_document_symbols", "project_engine_examples", "project_engine_list_modules",
            "project_engine_symbol_graph", "project_engine_type_hierarchy", "project_cpp_symbol"} <= granted


@pytest.mark.parametrize("os_name", ["posix", "nt"])
def test_claude_worker_argv_carries_no_coordinator_invoke_allowlist(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, os_name: str) -> None:
    monkeypatch.setattr(headless_agents, "_host_os_name", lambda: os_name)
    argv = _claude_argv(tmp_path, monkeypatch, "claude")
    granted = argv[argv.index("--allowedTools") + 1:]
    assert tuple(t for t in granted if not t.startswith("--"))[:len(headless_agents.CLAUDE_WORKER_RAG_TOOLS)] \
        == headless_agents.CLAUDE_WORKER_RAG_TOOLS
    assert not any("coordinator-invoke" in t or "(" in t for t in granted)


def test_per_command_invoke_allowlist_is_deleted() -> None:
    assert not hasattr(headless_agents, "claude_worker_invoke_tools")
    assert not [n for n in dir(headless_agents) if n.startswith("CLAUDE_WORKER_" "INVOKE")]


def test_muse_backend_delegates_to_workflow_muse_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = tmp_path / "fake-muse.py"
    event = {"payload_type": "run.terminal.completed", "payload": {"text": '{"ok":true}'}}
    script.write_text(f"import json,sys\nsys.stdin.read()\nprint(json.dumps({event!r}))\n")
    seen: list[list[str]] = []
    original = headless_agents.subprocess.Popen
    monkeypatch.setattr(agents, "resolve_native_cli", lambda family: "muse")

    def launch(argv, **kwargs):
        seen.append(list(argv))
        return original([sys.executable, str(script)], **kwargs)

    monkeypatch.setattr(headless_agents.subprocess, "Popen", launch)
    assert headless_agents.run_agent("x", {"schema": SCHEMA}, repo_root=tmp_path,
                                     artifact_dir=tmp_path / "agent", backend="muse") == {"ok": True}
    argv = seen[0]
    assert argv[:3] == ["muse", "exec", "--json"]
    assert "--prompt-file" in argv and "--contributor-mode" in argv
    assert argv[argv.index("--model") + 1] == model_tiers.resolve("muse", 2)[1]
    assert "JSON Schema" in (tmp_path / "agent/prompt.txt").read_text(encoding="utf-8")


def test_non_claude_leg_records_its_transcript_and_exports_the_index_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = tmp_path / "fake-muse.py"
    event = {"payload_type": "run.terminal.completed", "payload": {"text": '{"ok":true}'}}
    script.write_text(f"import json,sys\nsys.stdin.read()\nprint(json.dumps({event!r}))\n")
    original = headless_agents.subprocess.Popen
    spawn_env: list[dict] = []
    monkeypatch.setattr(agents, "resolve_native_cli", lambda family: "muse")

    def launch(argv, **kwargs):
        spawn_env.append(dict(kwargs.get("env") or {}))
        return original([sys.executable, str(script)], **kwargs)

    monkeypatch.setattr(headless_agents.subprocess, "Popen", launch)
    artifact_dir = tmp_path / "agents" / "scout-a"
    assert headless_agents.run_agent("x", {"schema": SCHEMA, "label": "A"}, repo_root=tmp_path,
                                     artifact_dir=artifact_dir, backend="muse") == {"ok": True}
    index = tmp_path / "agents" / "transcript-index.jsonl"
    assert spawn_env[0]["COORDINATOR_TRANSCRIPT_INDEX"] == str(index)
    rows = [json.loads(line) for line in index.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["chunk_label"] == "A" and rows[0]["host"] == "muse"
    assert Path(rows[0]["transcript_path"]) == artifact_dir.resolve() / "stdout.jsonl"
    assert rows[0]["exists"] is True and Path(rows[0]["transcript_path"]).is_file()


@pytest.mark.parametrize("exit_code", [0, 1])
def test_claude_scout_records_its_chunk_and_transcript_on_exit(tmp_path, monkeypatch, exit_code):
    artifact_dir = tmp_path / "agents" / "request-17"
    index = artifact_dir.parent / "transcript-index.jsonl"
    event = {"type": "result", "structured_output": {"ok": True}}
    monkeypatch.setattr(headless_agents.shutil, "which", lambda *_a, **_kw: "claude")

    def launch(_argv, _prompt, *, env, stdout, **_kwargs):
        assert env["COORDINATOR_TRANSCRIPT_INDEX"] == str(index)
        assert not index.exists()
        stdout.write((json.dumps(event) + "\n").encode("utf-8"))
        return SimpleNamespace(pid=1, returncode=exit_code)

    monkeypatch.setattr(headless_agents, "_run_admitted", launch)
    options = {"schema": SCHEMA, "label": "project:scout-sonnet:2", "chunkKey": "A", "mcpServers": []}

    def run():
        return headless_agents.run_agent("Scout A", options, repo_root=tmp_path,
                                         artifact_dir=artifact_dir, backend="claude")

    if exit_code:
        with pytest.raises(headless_agents.AgentFailed, match="claude agent exited 1"):
            run()
    else:
        assert run() == {"ok": True}

    row = json.loads(index.read_text(encoding="utf-8"))
    assert row["chunk_key"] == "A" and row["chunk_label"] == options["label"]
    assert row["host"] == row["backend"] == "claude"
    assert row["exists"] is True
    assert Path(row["transcript_path"]) == artifact_dir / "stdout.jsonl"
    assert json.loads(Path(row["transcript_path"]).read_text(encoding="utf-8")) == event


def test_muse_non_completed_terminal_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = tmp_path / "fake-muse.py"
    event = {"payload_type": "run.terminal.failed", "payload": {"reason": "boom"}}
    script.write_text(f"import json,sys\nsys.stdin.read()\nprint(json.dumps({event!r}))\n")
    original = headless_agents.subprocess.Popen
    monkeypatch.setattr(agents, "resolve_native_cli", lambda family: "muse")
    monkeypatch.setattr(headless_agents.subprocess, "Popen",
                        lambda argv, **kw: original([sys.executable, str(script)], **kw))
    with pytest.raises(headless_agents.AgentFailed, match="boom"):
        headless_agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent", backend="muse")


def test_muse_completed_with_non_dict_payload_fails_as_agent_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = tmp_path / "fake-muse.py"
    event = {"payload_type": "run.terminal.completed", "payload": "oops"}
    script.write_text(f"import json,sys\nsys.stdin.read()\nprint(json.dumps({event!r}))\n")
    original = headless_agents.subprocess.Popen
    monkeypatch.setattr(agents, "resolve_native_cli", lambda family: "muse")
    monkeypatch.setattr(headless_agents.subprocess, "Popen",
                        lambda argv, **kw: original([sys.executable, str(script)], **kw))
    with pytest.raises(headless_agents.AgentFailed, match="no reply text"):
        headless_agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent", backend="muse")


def test_unknown_backend_still_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(headless_agents.AgentFailed, match="unknown agent backend: gemini"):
        headless_agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent", backend="gemini")


def test_codex_worker_argv_carries_no_allowed_tools_grant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    monkeypatch.setattr(headless_agents, "preflight_auth", lambda **_k: None)
    monkeypatch.setattr(headless_agents, "resolve_codex", lambda **_k: "codex")
    monkeypatch.setattr(headless_agents, "shape_codex_child", lambda *_a, **_k: None)

    def fake_run(argv, *_a, **_k):
        seen.append(list(argv))
        raise headless_agents.AgentFailed("stop after argv")

    monkeypatch.setattr(headless_agents, "_run_admitted", fake_run)
    with pytest.raises(headless_agents.AgentFailed):
        headless_agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent", backend="codex")
    assert "--allowedTools" not in seen[0]


def test_admission_reservation_spans_native_child_and_accounts_actual_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admission) -> None:
    events, _ = admission
    fake_cli(tmp_path, monkeypatch)
    native_pids = []
    agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent", on_spawn=native_pids.append,
                     parent_session_id="explicit-real-parent")
    assert [name for name, _ in events] == ["reserve", "START", "END", "release"]
    reserve = events[0][1]
    start = events[1][1]
    assert reserve["register_pid"] == os.getpid()
    assert reserve["session_id"] == start["session_id"] == "explicit-real-parent"
    assert start["pids"] == native_pids and native_pids[0] != os.getpid()
    assert start["run"] == reserve["key"]
    assert events[-1][1] == (reserve["key"], os.getpid())


def test_recorded_three_gib_peak_requests_and_rechecks_real_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admission) -> None:
    events, host = admission
    fake_cli(tmp_path, monkeypatch)
    host.read_recorded_peak = lambda _path, key: 3.0 if key == "codex-workflow" else None
    grant = {"live": False}
    checks = []
    def check(sid, run, **kwargs):
        checks.append((sid, run, kwargs))
        return grant["live"], None
    def wait(sid, run, peak, **kwargs):
        events.append(("WAIT", {"session_id": sid, "run": run, "peak": peak}))
        grant["live"] = True
        return {"admitted": True, "reason": "granted"}
    monkeypatch.setattr(agents.slot_grant, "check_slot_grant", check)
    monkeypatch.setattr(agents.slot_wait, "request_and_wait", wait)
    agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    assert events[0][1]["peak"] == 3
    assert [name for name, _ in events] == ["reserve", "WAIT", "START", "END", "release"]
    assert events[1][1]["peak"] == events[2][1]["declared_peak_mb"] == 3072
    assert len(checks) == 2 and all(call[2]["peak_mb"] == 3072 for call in checks)


def test_start_echoes_slot_id_from_the_final_grant_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admission) -> None:
    events, host = admission
    fake_cli(tmp_path, monkeypatch)
    host.read_recorded_peak = lambda _path, key: 3.0 if key == "codex-workflow" else None
    monkeypatch.setattr(agents.slot_grant, "check_slot_grant", lambda *a, **kw: (True, {"slot_id": "slot-echo-1"}))
    agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    start = next(data for name, data in events if name == "START")
    assert start["slot_id"] == "slot-echo-1"


def test_ungranted_large_peak_never_spawns_and_releases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admission) -> None:
    events, _ = admission
    capture = fake_cli(tmp_path, monkeypatch)
    with pytest.raises(agents.AgentFailed, match="slot admission refused"):
        agents.run_agent("x", {"declaredPeakMb": 4096}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    assert not capture.exists()
    assert [name for name, _ in events] == ["reserve", "release"]


def test_reservation_write_failure_is_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admission) -> None:
    from dataclasses import dataclass
    # Call the genuine checked reservation helper with a filesystem-failing host.
    @dataclass
    class Memory:
        avail_phys: int = 32 * 1024 ** 3
        commit_used: int = 0
    def write_failed(*_args):
        raise OSError("ledger write denied")
    host = SimpleNamespace(
        GIB=1024**3, admission_file=lambda: "unused-test-ledger",
        read_recorded_peak=lambda *_a: None, read_memory_status=Memory,
        reserved_bytes=lambda *_a: 0,
        admit=lambda *_a: SimpleNamespace(admit=True), register_command=write_failed,
    )
    monkeypatch.setattr(agents.capacity, "_load_box_memory_host", lambda: host)
    monkeypatch.setattr(agents.capacity, "admit_before_spawn", _REAL_ADMIT_BEFORE_SPAWN)
    capture = fake_cli(tmp_path, monkeypatch)
    with pytest.raises(agents.AgentFailed, match="reservation write failed"):
        agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    assert not capture.exists()


def test_start_delivery_failure_fails_open_and_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admission, capsys: pytest.CaptureFixture[str]) -> None:
    events, _ = admission
    fake_cli(tmp_path, monkeypatch)
    def post(phase, sid, **kwargs):
        events.append((phase, kwargs))
        return {"delivered": phase != "START", "reason": "short_write", "path": "ledger"}
    monkeypatch.setattr(agents.admission_post, "post", post)
    assert agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent") == '{"ok":true}'
    assert [name for name, _ in events] == ["reserve", "START", "END", "release"]
    record = json.loads((tmp_path / "agent" / "admission-undelivered.json").read_text(encoding="utf-8"))
    assert record == {"phase": "START", "reason": "short_write", "path": "ledger",
                      "degraded": False, "spooled": False}
    assert "undelivered" in capsys.readouterr().err


def test_parallel_agents_use_distinct_reservation_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admission) -> None:
    events, _ = admission
    fake_cli(tmp_path, monkeypatch)
    for index in range(2):
        agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / f"agent-{index}")
    reserved = [data["key"] for name, data in events if name == "reserve"]
    assert len(set(reserved)) == 2


def test_missing_parent_identity_fails_before_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = fake_cli(tmp_path, monkeypatch)
    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    with pytest.raises(agents.AgentFailed, match="real parent session ID"):
        agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    assert not capture.exists()


def test_late_slot_grant_cannot_spawn_after_agent_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admission) -> None:
    events, _ = admission
    clock = [100.0]
    monkeypatch.setattr(agents, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    capture = fake_cli(tmp_path, monkeypatch)
    granted = [False]
    monkeypatch.setattr(agents.slot_grant, "check_slot_grant", lambda *a, **kw: (granted[0], None))
    def wait(*args, **kwargs):
        assert kwargs["timeout_s"] == 5
        clock[0] += 6
        granted[0] = True
        return {"admitted": True, "reason": "granted"}
    monkeypatch.setattr(agents.slot_wait, "request_and_wait", wait)
    def forbidden_spawn(*a, **kw) -> None:
        pytest.fail("a late admission grant must not spawn a native worker")
    monkeypatch.setattr(agents.subprocess, "Popen", forbidden_spawn)
    with pytest.raises(agents.AgentFailed, match="deadline exhausted"):
        agents.run_agent("x", {"declaredPeakMb": 3072}, repo_root=tmp_path,
                         artifact_dir=tmp_path / "agent", timeout_s=5)
    assert not capture.exists()
    assert [name for name, _ in events] == ["reserve", "release"]


def test_native_communicate_receives_only_budget_left_after_admission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admission) -> None:
    events, _ = admission
    clock = [100.0]
    monkeypatch.setattr(agents, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    fake_cli(tmp_path, monkeypatch)
    original_admit = agents.capacity.admit_before_spawn
    def admit(*args, **kwargs):
        result = original_admit(*args, **kwargs)
        clock[0] += 4
        return result
    monkeypatch.setattr(agents.capacity, "admit_before_spawn", admit)
    original_popen = agents.subprocess.Popen
    timeouts = []
    def popen(*args, **kwargs) -> Popen[str]:
        proc = original_popen(*args, **kwargs)
        original_communicate = proc.communicate
        def communicate(*a, **kw) -> tuple[str, str]:
            timeouts.append(kw.get("timeout"))
            return original_communicate(*a, **kw)
        proc.communicate = communicate
        return proc
    monkeypatch.setattr(agents.subprocess, "Popen", popen)
    agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent", timeout_s=10)
    assert timeouts == [6]
    assert [name for name, _ in events] == ["reserve", "START", "END", "release"]


def test_mac_provider_helper_reinsertion_cannot_impersonate_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = fake_cli(tmp_path, monkeypatch)
    original = agents._unattended_env
    def reinsert(*a, **kw) -> dict[str, str]:
        return {**original(*a, **kw), **{key: "parent-identity" for key in agents._OWN_IDENTITY_ENV}}
    monkeypatch.setattr(agents, "_unattended_env", reinsert)
    monkeypatch.setenv(agents.FIRE_TOKEN_ENV, "existing-fire-token")
    agents.run_agent("x", {"label": "execute"}, repo_root=tmp_path, artifact_dir=tmp_path / "agent", parent_session_id="real-parent")
    env = json.loads(capture.read_text())["env"]
    for key in agents._OWN_IDENTITY_ENV:
        if key in ("COORDINATOR_AGENT_PROVIDER", "COORDINATOR_AGENT_VENDOR"):
            assert env[key] == "codex"
        else:
            assert key not in env
    assert env["COORDINATOR_PARENT_SESSION_ID"] == "real-parent"
    assert env[agents.FIRE_TOKEN_ENV] == "existing-fire-token"
    assert env["COORDINATOR_AGENT_ROLE"] == "workflow-agent"


def test_fire_token_is_never_minted_when_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = fake_cli(tmp_path, monkeypatch)
    monkeypatch.delenv(agents.FIRE_TOKEN_ENV, raising=False)
    agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    assert agents.FIRE_TOKEN_ENV not in json.loads(capture.read_text())["env"]


@pytest.mark.parametrize("tier,number", [("haiku", 1), ("sonnet", 2), ("opus", 3)])
def test_tier_model_reuses_shared_catalogue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tier, number) -> None:
    capture = fake_cli(tmp_path, monkeypatch)
    agents.run_agent("x", {"model": tier}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    argv = json.loads(capture.read_text())["argv"]
    assert argv[argv.index("--model") + 1] == model_tiers.resolve("codex", number)[1]


@pytest.mark.parametrize("tier,number", [("fable", 3), ("mythos", 3)])
def test_tier_with_a_null_codex_cell_resolves_down_within_the_family(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tier, number
) -> None:
    capture = fake_cli(tmp_path, monkeypatch)
    agents.run_agent("x", {"model": tier}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    argv = json.loads(capture.read_text())["argv"]
    assert argv[argv.index("--model") + 1] == model_tiers.resolve("codex", number)[1]


@pytest.mark.parametrize("tier", ["unknown", "", 8])
def test_explicit_unmapped_tier_fails_before_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tier) -> None:
    capture = fake_cli(tmp_path, monkeypatch)
    with pytest.raises(agents.AgentFailed, match="mapping|tier"):
        agents.run_agent("x", {"model": tier}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    assert not capture.exists()


def test_explicit_native_model_wins_and_absent_model_takes_the_fallback_tier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = fake_cli(tmp_path, monkeypatch)
    agents.run_agent("x", {"model": "unknown", "codexModel": "native-explicit"}, repo_root=tmp_path, artifact_dir=tmp_path / "explicit")
    argv = json.loads(capture.read_text())["argv"]
    assert argv[argv.index("--model") + 1] == "native-explicit"
    agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "default")
    argv = json.loads(capture.read_text())["argv"]
    assert argv[argv.index("--model") + 1] == model_tiers.resolve("codex", None)[1]


def test_explicit_effort_catalogue_validation_and_native_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = fake_cli(tmp_path, monkeypatch)
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "models_cache.json").write_text(json.dumps({"models": [{"slug": "test-model", "supported_reasoning_levels": [{"effort": "low"}]}]}))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    agents.run_agent("x", {"codexModel": "test-model", "effort": "low"}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    argv = json.loads(capture.read_text())["argv"]
    assert 'model_reasoning_effort="low"' in [argv[i + 1] for i, value in enumerate(argv[:-1]) if value == '-c']
    with pytest.raises(agents.AgentFailed, match="unsupported"):
        agents.run_agent("x", {"codexModel": "test-model", "effort": "ultra"}, repo_root=tmp_path, artifact_dir=tmp_path / "bad")


def test_process_provenance_uses_native_thread_and_observed_usage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native = "01a1b82a-7064-7342-9eda-a5d50fcbf3eb"
    events = [
        {"type": "thread.started", "thread_id": native, "parent_thread_id": "not-the-native-thread"},
        {"type": "turn.started", "model": "observed-model", "reasoning_effort": "high"},
        {"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 4, "cache_write_input_tokens": 2, "output_tokens": 3}},
        {"type": "turn.completed", "usage": {"input_tokens": 7, "cached_input_tokens": 1, "cache_write_input_tokens": 0, "output_tokens": 2}},
    ]
    fake_cli(tmp_path, monkeypatch, events=events)
    agents.run_agent("x", {"codexModel": "observed-model", "effort": "low"}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    process = json.loads((tmp_path / "agent/process.json").read_text())
    assert process["native_thread_id"] == native
    assert process["model"] == "observed-model" and process["effort"] == "high"
    assert process["requested_model"] == "observed-model" and process["requested_effort"] == "low"
    assert process["usage"] == {"input_tokens": 17, "cached_input_tokens": 5, "cache_write_input_tokens": 2, "output_tokens": 5}
    assert len(process["usage_events"]) == 2
    assert "parent_thread_id" not in process


def test_missing_native_provenance_stays_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_cli(tmp_path, monkeypatch, events=[{"type": "turn.started", "parent_thread_id": "01a1b82a-7064-7342-9eda-a5d50fcbf3eb"}])
    agents.run_agent("x", {"codexModel": "requested-model", "effort": "low"}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    process = json.loads((tmp_path / "agent/process.json").read_text())
    assert all(process[key] == "unknown" for key in ("native_thread_id", "model", "effort", "usage"))


def test_native_observer_callback_wiring_uses_protected_artifacts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # This is synthetic CLI wiring, not actual-native provenance proof.
    sid='01a1b826-0012-72a0-a4d0-eae0ae828f4c'
    fake_cli(tmp_path, monkeypatch, events=[{'type':'thread.started','thread_id':sid}])
    monkeypatch.setattr(agents,'_native_child_facts',lambda proc,repo,parent,fire,request,argv:
        {'pid':proc.pid,'start_epoch':1.0,'parent_session_id':parent,'fire_id':fire,'request_id':request})
    seen=[]
    assert agents.run_agent('x',{'schema':SCHEMA},repo_root=tmp_path,
        artifact_dir=tmp_path/'.git/private-fire/agent',on_native_thread=seen.append,
        fire_id='fire-1',request_id=4)=={'ok':True}
    assert len(seen)==1 and seen[0]['session_id']==sid
    assert seen[0]['parent_session_id']!=sid
    assert seen[0]['fire_id']=='fire-1' and seen[0]['request_id']==4


def test_native_observer_binding_starts_after_start_delivery_and_pending_record(tmp_path: Path,monkeypatch: pytest.MonkeyPatch,admission) -> None:
    sid='01a1b826-0012-72a0-a4d0-eae0ae828f4c'
    fake_cli(tmp_path,monkeypatch,events=[{'type':'thread.started','thread_id':sid}])
    monkeypatch.setattr(agents,'_native_child_facts',lambda *_: {})
    order=[]
    def pending(pid) -> None:
        assert any(event[0]=='START' for event in admission[0])
        order.append('pending')
    def ready(facts) -> None:
        assert order==['pending']
        order.append('ready')
    agents.run_agent('x',{'schema':SCHEMA},repo_root=tmp_path,artifact_dir=tmp_path/'.git/private-fire/agent',
        on_spawn=pending,on_native_thread=ready)
    assert order==['pending','ready']


def test_native_observer_callback_error_cannot_return_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_cli(tmp_path,monkeypatch,events=[{'type':'thread.started','thread_id':'01a1b826-0012-72a0-a4d0-eae0ae828f4c'}])
    monkeypatch.setattr(agents,'_native_child_facts',lambda *_: {})
    def failed(_):raise RuntimeError('binding callback failed')
    with pytest.raises(agents.AgentFailed,match='binding callback failed'):
        agents.run_agent('x',{'schema':SCHEMA},repo_root=tmp_path,
            artifact_dir=tmp_path/'.git/private-fire/agent',on_native_thread=failed)
    assert not (tmp_path/'.git/private-fire/agent/result.json').exists()


def test_native_observer_rejects_workspace_artifact_before_spawn(tmp_path: Path,monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(**_) -> None:pytest.fail('auth/spawn reached for unsafe artifacts')
    monkeypatch.setattr(agents,'preflight_auth',unexpected)
    with pytest.raises(agents.AgentFailed,match='protected repo .git'):
        agents.run_agent('x',{},repo_root=tmp_path,artifact_dir=tmp_path/'workspace',on_native_thread=lambda _:None)


def private_cli_fixture(tmp_path):
    """Synthetic protected owner metadata; never starts an engine or native door."""
    import hashlib,psutil
    fire='a'*32;request=7;parent='01a1b63b-acfb-78d1-86f2-a74ad6ca4572'
    base=tmp_path/'.git/fire-private';private_bin=base/'private-bin';private_bin.mkdir(parents=True)
    engine=tmp_path/'private-engine';engine.mkdir();settings=tmp_path/'private-settings';settings.mkdir()
    aliases=['coordinator-invoke','dispatch-emit'];image=b'fake-reviewed-native-image'
    for name in aliases:(private_bin/(name+'.exe')).write_bytes(image)
    bindings=base/'worker-bindings.json'
    common={'schema_version':1,'fire_id':fire,'engine_root':str(engine),'repo_root':str(tmp_path),
        'engine_token':'fake-generation','source_sha':'b'*40,'script_sha256':'c'*64}
    sidecar={**common,'settings_home':str(settings),'bindings_path':str(bindings),
        'server_pid':123,'server_creation_time_ft':'123456789'}
    roster={**common,'owner':{'pid':os.getpid(),'birth':psutil.Process().create_time()},
        'parent_session_id':parent,'private_bin':str(private_bin),'allowed_cli':aliases,
        'native_door_sha256':hashlib.sha256(image).hexdigest(),'workers':[]}
    sidecar_path=private_bin/'door.private.json';sidecar_path.write_text(json.dumps(sidecar));bindings.write_text(json.dumps(roster))
    contract={'env':{'COORDINATOR_ENGINE_ROOT':str(engine),'COORDINATOR_WARM':'0',
        'COORDINATOR_WARM_LISTENER_AUTOSTART':'0','PATH':str(private_bin)+os.pathsep+os.environ.get('PATH','')},
        'private_bin':str(private_bin),'allowed_cli':aliases,'fire_id':fire,'request_id':request,'bindings_path':str(bindings)}
    args={'repo_root':tmp_path,'artifact_dir':base/'steps/1','parent_session_id':parent,'fire_id':fire,'request_id':request}
    return contract,args,sidecar,roster


def test_private_cli_fake_wire_resolves_native_before_private_path(tmp_path: Path,monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path/'extra').mkdir();monkeypatch.setenv('PATH',os.environ.get('PATH','')+os.pathsep+str(tmp_path/'extra')+os.sep+os.pathsep)  # trailing-separator entry
    contract,kwargs,_,_=private_cli_fixture(tmp_path)
    capture=fake_cli(tmp_path,monkeypatch,events=[{'type':'thread.started','thread_id':'01a1b826-0012-72a0-a4d0-eae0ae828f4c'}])
    original=agents.resolve_codex;resolve_env=[]
    def resolve(**kw) -> list[str]:resolve_env.append(dict(kw['env']));return original(**kw)
    monkeypatch.setattr(agents,'resolve_codex',resolve)
    monkeypatch.setattr(agents,'_native_child_facts',lambda *_:{})
    assert agents.run_agent('Preserve --params-file abc.json',{'schema':SCHEMA},**kwargs,
        on_spawn=lambda _:None,on_native_thread=lambda _:None,private_cli=contract)=={'ok':True}
    wire=json.loads(capture.read_text());audit=json.loads((kwargs['artifact_dir']/'private-cli.json').read_text())
    assert resolve_env[0]['PATH']!=contract['env']['PATH']
    for key,value in contract['env'].items():
        if key=='PATH':
            # The final-env shaper may put PowerShell 7 first and drop WindowsApps pwsh alias dirs; private-bin stays first.
            from coordinator_core.codex_runner.sandbox_preflight import is_windowsapps_path
            norm=lambda e:os.path.normcase(os.path.normpath(e.strip('"')))
            wire_path=[norm(e) for e in wire['env'][key].split(os.pathsep) if e.strip()]
            assert wire_path[0]==norm(contract['private_bin'])
            kept={e for e in value.split(os.pathsep) if not(is_windowsapps_path(e) and os.path.isfile(os.path.join(e.strip('"'),'pwsh.exe')))}
            assert {norm(e) for e in kept if e.strip()}<=set(wire_path)
        else:assert wire['env'][key]==value
    assert 'COORDINATOR_SESSION_ID' not in wire['env'] and 'CODEX_THREAD_ID' not in wire['env']
    assert wire['env']['COORDINATOR_PARENT_SESSION_ID']==kwargs['parent_session_id']
    assert '--dangerously-bypass-approvals-and-sandbox' in wire['argv'] and '--sandbox' not in wire['argv']
    assert not any('default_permissions' in arg for arg in wire['argv'])
    assert 'Preserve every argument exactly' in wire['prompt']
    assert '--params-file abc.json' in wire['prompt']
    assert contract['private_bin'] in wire['prompt']
    assert audit['runtime_verified'] is False and len(audit['images'])==2
    assert json.loads((kwargs['artifact_dir']/'process.json').read_text())['private_cli']==audit


@pytest.mark.parametrize('case',['identity-env','warm','listener','path','request','owner','sidecar-extra','image','catalog','source','other-fire-bindings'])
def test_private_cli_contract_rejects_authority_or_path_changes(tmp_path: Path,case) -> None:
    contract,kwargs,sidecar,roster=private_cli_fixture(tmp_path)
    if case=='identity-env':contract['env']['COORDINATOR_SESSION_ID']='parent-spoof'
    elif case=='warm':contract['env']['COORDINATOR_WARM']='1'
    elif case=='listener':contract['env']['COORDINATOR_WARM_LISTENER_AUTOSTART']='1'
    elif case=='path':contract['env']['PATH']='C:/installed/shared'
    elif case=='request':contract['request_id']=8
    elif case=='owner':roster['owner']['pid']+=1
    elif case=='sidecar-extra':sidecar['request_id']=kwargs['request_id']
    elif case=='image':(Path(contract['private_bin'])/'coordinator-invoke.exe').write_bytes(b'changed')
    elif case=='catalog':contract['allowed_cli']=['../escape']
    elif case=='source':roster['source_sha']='d'*40
    elif case=='other-fire-bindings':
        p=tmp_path/'.git/other-fire';p.mkdir();other=p/'worker-bindings.json';other.write_text(json.dumps(roster));contract['bindings_path']=str(other)
    (Path(contract['private_bin'])/'door.private.json').write_text(json.dumps(sidecar))
    Path(contract['bindings_path']).write_text(json.dumps(roster))
    with pytest.raises(agents.AgentFailed,match='private CLI'):
        agents._private_cli_settings(contract,**kwargs)


@pytest.mark.parametrize("environment", [agents._environment, headless_agents._environment])
def test_windows_parent_env_reaches_headless_spawn_env(monkeypatch: pytest.MonkeyPatch, environment) -> None:
    keys = ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "COMSPEC")
    for k in keys:
        monkeypatch.setenv(k, f"v-{k}")
    monkeypatch.setenv("OPENAI_API_KEY", "sk")
    monkeypatch.setattr(review, "sys", SimpleNamespace(platform="win32"))
    env = environment()
    assert all(env[k] == f"v-{k}" for k in keys)
    assert "OPENAI_API_KEY" not in env


def test_model_options_cannot_select_private_cli(tmp_path: Path,monkeypatch: pytest.MonkeyPatch) -> None:
    capture=fake_cli(tmp_path,monkeypatch)
    agents.run_agent('x',{'schema':SCHEMA,'private_cli':{'env':{'COORDINATOR_WARM':'1'}}},repo_root=tmp_path,artifact_dir=tmp_path/'agent')
    assert not (tmp_path/'agent/private-cli.json').exists()
    assert 'COORDINATOR_WARM' not in json.loads(capture.read_text())['env']


class _Spawned(Exception):
    pass


def _headless_shape_rig(tmp_path, monkeypatch, *, ps7):
    import functools
    from coordinator_core.codex_runner import codex_spawn_env, sandbox_preflight
    pf = tmp_path / "ProgramFiles"
    apps = tmp_path / "WindowsApps"
    apps.mkdir()
    (apps / "pwsh.exe").write_text("")
    if ps7:
        (pf / "PowerShell" / "7").mkdir(parents=True)
        (pf / "PowerShell" / "7" / "pwsh.exe").write_text("")
    repo = tmp_path / "repo"
    repo.mkdir()
    seen = {}
    def spawn(argv, prompt, *, env, **_kw):
        seen["env"] = dict(env)
        raise _Spawned
    monkeypatch.setattr(sandbox_preflight, "_is_windows", lambda: True)
    monkeypatch.setattr(headless_agents, "shape_codex_child", functools.partial(
        codex_spawn_env.shape_codex_child, environ={"ProgramFiles": str(pf)}, windows=True))
    monkeypatch.setattr(headless_agents, "preflight_auth", lambda **_kw: None)
    monkeypatch.setattr(headless_agents, "resolve_codex", lambda **_kw: ["codex"])
    monkeypatch.setattr(headless_agents, "_environment",
                        lambda: {"PATH": str(apps), "TEMP": "denied-temp", "TMP": "denied-temp"})
    monkeypatch.setattr(headless_agents, "_run_admitted", spawn)
    return repo, seen, str(pf / "PowerShell" / "7"), str(apps)


def test_headless_codex_spawn_env_has_ps7_first_windowsapps_dropped_and_writable_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, seen, ps7, apps = _headless_shape_rig(tmp_path, monkeypatch, ps7=True)
    with pytest.raises(_Spawned):
        headless_agents.run_agent("x", {}, repo_root=repo, artifact_dir=tmp_path / "agent")
    env = seen["env"]
    assert env["PATH"].split(os.pathsep) == [ps7]
    expected = repo.resolve() / "scratch" / "codex-tmp"
    assert expected.is_dir() and env["TEMP"] == env["TMP"] == str(expected)


def test_headless_codex_windowsapps_only_path_refuses_before_admission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, seen, _, _ = _headless_shape_rig(tmp_path, monkeypatch, ps7=False)
    with pytest.raises(headless_agents.AgentFailed, match="WindowsApps|pwsh"):
        headless_agents.run_agent("x", {}, repo_root=repo, artifact_dir=tmp_path / "agent")
    assert "env" not in seen


def test_headless_em_token_is_stripped_from_agent_child_env(tmp_path, monkeypatch):
    capture = fake_cli(tmp_path, monkeypatch)
    monkeypatch.setenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", "em-secret")
    agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")
    assert "COORDINATOR_ALLOW_HEADLESS_EM_TOKEN" not in json.loads(capture.read_text())["env"]
    assert "COORDINATOR_ALLOW_HEADLESS_EM_TOKEN" not in headless_agents._environment()


REFUSAL_OUTPUT = '[warm-client] x\n{\n  "jsonrpc": "2.0",\n  "id": 1,\n  "result": {\n    "refused": "bad-request",\n    "reason": "session_id is required."\n  }\n}\n'


def _headless_cli(tmp_path, monkeypatch, **kwargs):
    capture = fake_cli(tmp_path, monkeypatch, **kwargs)
    monkeypatch.setattr(headless_agents, "resolve_codex", agents.resolve_codex)
    monkeypatch.setattr(headless_agents, "preflight_auth", lambda **_kw: None)
    return capture


def _submit_event(command="coordinator-invoke engine_ask.submit --params-file p.json", output=REFUSAL_OUTPUT):
    return {"type": "item.completed", "item": {"type": "command_execution", "command": command,
                                              "aggregated_output": output, "exit_code": 0}}


def test_worker_whose_only_output_is_refused_submit_fails(tmp_path, monkeypatch):
    _headless_cli(tmp_path, monkeypatch, result=REFUSAL_OUTPUT, events=[_submit_event()])
    with pytest.raises(headless_agents.AgentFailed, match="only output is a refused engine_ask.submit"):
        headless_agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")


def test_schema_value_that_is_only_the_refusal_fails(tmp_path, monkeypatch):
    schema = {"type": "object"}
    refusal = {"jsonrpc": "2.0", "id": 1, "result": {"refused": "bad-request", "reason": "session_id is required."}}
    _headless_cli(tmp_path, monkeypatch, result=json.dumps(refusal), events=[_submit_event()])
    with pytest.raises(headless_agents.AgentFailed, match="only output is a refused engine_ask.submit"):
        headless_agents.run_agent("x", {"schema": schema}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")


def test_schema_output_with_refused_submit_in_transcript_is_ok(tmp_path, monkeypatch):
    _headless_cli(tmp_path, monkeypatch, result='{"ok":true}', events=[_submit_event()])
    assert headless_agents.run_agent("x", {"schema": SCHEMA}, repo_root=tmp_path,
                                     artifact_dir=tmp_path / "agent") == {"ok": True}


def test_text_output_beyond_refusal_and_other_commands_are_ok(tmp_path, monkeypatch):
    _headless_cli(tmp_path, monkeypatch, result="sized S; submit refused, continued", events=[_submit_event()])
    assert headless_agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "a1") == "sized S; submit refused, continued"
    _headless_cli(tmp_path, monkeypatch, result=REFUSAL_OUTPUT, events=[_submit_event(command="coordinator-invoke other.op")])
    assert headless_agents.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "a2") == REFUSAL_OUTPUT


_ARM_SCHEMA = {"type": "object", "properties": {"arm": {"type": ["string", "null"]}, "n": {"type": "integer"}},
               "required": ["arm", "n"], "additionalProperties": False}


def test_omitted_required_nullable_property_validates_as_null(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_cli(tmp_path, monkeypatch, result='{"n":1}')
    assert agents.run_agent("x", {"schema": _ARM_SCHEMA}, repo_root=tmp_path,
                            artifact_dir=tmp_path / "agent") == {"arm": None, "n": 1}


def test_omitted_required_non_nullable_property_still_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_cli(tmp_path, monkeypatch, result='{"arm":"a"}')
    with pytest.raises(agents.AgentFailed, match="'n' is a required property"):
        agents.run_agent("x", {"schema": _ARM_SCHEMA}, repo_root=tmp_path, artifact_dir=tmp_path / "agent")


def test_headless_runner_fills_omitted_nullable_and_keeps_others_strict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_cli(tmp_path, monkeypatch, result='{"n":2}')
    monkeypatch.setattr(headless_agents, "resolve_codex", agents.resolve_codex)
    monkeypatch.setattr(headless_agents, "preflight_auth", lambda **_kw: None)
    assert headless_agents.run_agent("x", {"schema": _ARM_SCHEMA}, repo_root=tmp_path,
                                     artifact_dir=tmp_path / "agent2") == {"arm": None, "n": 2}
    assert headless_agents.fill_omitted_nullable({"arm": "a"}, _ARM_SCHEMA) == {"arm": "a"}
    assert headless_agents.fill_omitted_nullable({"n": 1, "extra": 1}, _ARM_SCHEMA) == {"arm": None, "n": 1, "extra": 1}


_FIXTURES = Path(__file__).parent / "fixtures" / "codex_arm_omitted"


@pytest.mark.parametrize("fire", ["fdb5e0ca", "7a532721"])
def test_live_fire_jsonrpc_wrapped_reply_replays_to_its_inner_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fire: str) -> None:
    """Witness fires: Codex wrapped the reply in a JSON-RPC envelope, so root `arm` looked omitted."""
    schema = json.loads((_FIXTURES / f"{fire}-schema.json").read_text(encoding="utf-8"))
    last = (_FIXTURES / f"{fire}-last.json").read_text(encoding="utf-8")
    inner = json.loads(last)["result"]
    fake_cli(tmp_path, monkeypatch, result=last)
    monkeypatch.setattr(headless_agents, "resolve_codex", agents.resolve_codex)
    monkeypatch.setattr(headless_agents, "preflight_auth", lambda **_kw: None)
    got = headless_agents.run_agent("x", {"schema": schema}, repo_root=tmp_path, artifact_dir=tmp_path / "a")
    assert got == inner and got["arm"] == "m_plus"


def test_wrong_shape_object_is_not_padded_with_null_members() -> None:
    assert headless_agents.fill_omitted_nullable({"unrelated": 1}, _ARM_SCHEMA) == {"unrelated": 1}


def test_explicit_null_on_optional_non_nullable_member_is_omitted() -> None:
    """A model emitting ``"optional_enum": null`` on an optional enum member (mistral
    scout "probe_signal": null, fire 7cf95fe8) is leaving the field out -- the null is
    treated as omitted, never an enum validation failure. A null on a REQUIRED
    non-null-admitting member still fails loud, and non-null wrong values are untouched."""
    schema = {"type": "object",
              "properties": {"arm": {"type": ["string", "null"]}, "n": {"type": "integer"},
                             "probe_signal": {"enum": ["collapse", "raise"]}},
              "required": ["arm", "n"], "additionalProperties": False}
    filled = headless_agents.fill_omitted_nullable({"arm": "a", "n": 1, "probe_signal": None}, schema)
    assert filled == {"arm": "a", "n": 1}
    assert "probe_signal" not in filled
    kept = headless_agents.fill_omitted_nullable({"arm": "a", "n": 1, "probe_signal": "raise"}, schema)
    assert kept == {"arm": "a", "n": 1, "probe_signal": "raise"}
    strict = {"type": "object", "properties": {"n": {"type": "integer"}},
              "required": ["n"], "additionalProperties": False}
    assert headless_agents.fill_omitted_nullable({"n": None}, strict) == {"n": None}


def _counting_cli(tmp_path, monkeypatch, replies):
    """A CLI that answers each spawn with the next reply and counts spawns."""
    script = tmp_path / "seq.py"
    count = tmp_path / "count.txt"
    script.write_text(
        "import sys,json,pathlib\n"
        f"c=pathlib.Path({str(count)!r}); n=int(c.read_text()) if c.exists() else 0; c.write_text(str(n+1))\n"
        f"replies={replies!r}\nsys.stdin.read()\n"
        "a=sys.argv[1:]; open(a[a.index('-o')+1],'w',encoding='utf-8').write(replies[min(n,len(replies)-1)])\n"
        "print(json.dumps({'type':'turn.completed'}))\n", encoding="utf-8")
    monkeypatch.setattr(agents, "resolve_codex", lambda **_kw: [sys.executable, str(script)])
    # The fake script IS the native exec; no npm launcher for darwin_observed_exec to unwrap.
    monkeypatch.setattr(agents, "darwin_observed_exec", lambda prefix: prefix)
    monkeypatch.setattr(agents, "preflight_auth", lambda **_kw: None)
    monkeypatch.setattr(headless_agents, "resolve_codex", lambda **_kw: [sys.executable, str(script)])
    monkeypatch.setattr(headless_agents, "preflight_auth", lambda **_kw: None)
    return count


def test_headless_parse_failure_gets_exactly_one_reask(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    count = _counting_cli(tmp_path, monkeypatch, ['{"arm": "a", "n": ', '{"arm": "a", "n": 1}'])
    got = headless_agents.run_agent("x", {"schema": _ARM_SCHEMA}, repo_root=tmp_path, artifact_dir=tmp_path / "a")
    assert got == {"arm": "a", "n": 1} and count.read_text() == "2"


def test_headless_parse_failure_twice_raises_after_one_reask(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    count = _counting_cli(tmp_path, monkeypatch, ['{"arm": "a", "n": '])
    with pytest.raises(headless_agents.AgentFailed, match="schema-valid"):
        headless_agents.run_agent("x", {"schema": _ARM_SCHEMA}, repo_root=tmp_path, artifact_dir=tmp_path / "a")
    assert count.read_text() == "2"


def test_schema_invalid_reply_gets_one_reask_naming_the_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    count = _counting_cli(tmp_path, monkeypatch, ['{"arm": "a"}', '{"arm": "a", "n": 1}'])
    got = headless_agents.run_agent("x", {"schema": _ARM_SCHEMA}, repo_root=tmp_path, artifact_dir=tmp_path / "a")
    assert got == {"arm": "a", "n": 1} and count.read_text() == "2"
    repair = (tmp_path / "a" / "reply-reask" / "prompt.txt").read_text(encoding="utf-8")
    assert "'n' is a required property" in repair and "conforming to the schema" in repair


def test_schema_invalid_reply_twice_raises_after_one_reask(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    count = _counting_cli(tmp_path, monkeypatch, ['{"arm": "a"}'])
    with pytest.raises(headless_agents.AgentFailed, match="one repair re-ask also failed"):
        headless_agents.run_agent("x", {"schema": _ARM_SCHEMA}, repo_root=tmp_path, artifact_dir=tmp_path / "a")
    assert count.read_text() == "2"


def test_live_fire_53662a32_malformed_reply_is_reasked_once_then_halts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    schema = json.loads((_FIXTURES / "53662a32-schema.json").read_text(encoding="utf-8"))
    bad = (_FIXTURES / "53662a32-last.json").read_text(encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        json.loads(bad)
    count = _counting_cli(tmp_path, monkeypatch, [bad])
    with pytest.raises(headless_agents.AgentFailed, match="Expecting ','"):
        headless_agents.run_agent("x", {"schema": schema}, repo_root=tmp_path, artifact_dir=tmp_path / "a")
    assert count.read_text() == "2"


def test_codex_runner_route_reasks_a_malformed_commit_leg_reply_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """headless.execute drives every leg, commit and halt-commit included, through codex_runner.workflow.run_agent."""
    count = _counting_cli(tmp_path, monkeypatch, ['{"arm": "a", "n": 1,}', '{"arm": "a", "n": 1}'])
    got = agents.run_agent("commit", {"schema": _ARM_SCHEMA, "label": "halt-commit"}, repo_root=tmp_path,
                           artifact_dir=tmp_path / "a")
    assert got == {"arm": "a", "n": 1} and count.read_text() == "2"


def test_codex_runner_route_names_the_parse_failure_after_one_reask(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    count = _counting_cli(tmp_path, monkeypatch, ['{"arm": "a", "n": 1,}'])
    with pytest.raises(agents.AgentFailed, match="Illegal trailing comma|Expecting property name"):
        agents.run_agent("commit", {"schema": _ARM_SCHEMA, "label": "halt-commit"}, repo_root=tmp_path,
                         artifact_dir=tmp_path / "a")
    assert count.read_text() == "2"


def test_codex_runner_route_tolerates_trailing_prose_after_the_json_blob(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The non-structured-reply parse site (workflow.py, strict=False branch) extracts
    the first JSON value: trailing prose after the blob burned mistral fire 88564ff9."""
    count = _counting_cli(tmp_path, monkeypatch, ['{"arm": "a", "n": 1} Done as asked.'])
    got = agents.run_agent("commit", {"schema": _ARM_SCHEMA, "label": "halt-commit"}, repo_root=tmp_path,
                           artifact_dir=tmp_path / "a")
    assert got == {"arm": "a", "n": 1} and count.read_text() == "1"


def test_first_json_value_walks_candidates_past_leading_narration() -> None:
    """A zai-glm worker reply that OPENS with narration and ENDS with the JSON verdict
    parses to the verdict (fire 7045dfa0, plan-prep-gate agent 4, burned "Expecting
    value: line 1 column 1 (char 0)"); a reply with no complete value still raises."""
    burned = 'Sidecar written. A guard WARN fired. Final result:\n\n{"verdict": "PREPPED"}'
    assert headless_agents._first_json_value(burned, strict=False, trailing_prose_only=True) == {"verdict": "PREPPED"}
    with pytest.raises(ValueError):
        headless_agents._first_json_value('a { stray brace and no verdict at all')


def test_clamp_max_length_truncates_over_long_capped_strings() -> None:
    """The pinned return-tldr caps (decisions[].item 200, anchor 240) burned headless
    mistral EM starts when zai-glm wrote 300+ char decision prose; the clamp normalizes
    the shape instead of failing loud (fill_omitted_nullable philosophy)."""
    schema = {"type": "object", "properties": {"tldr": {"type": "object", "properties": {"decisions": {
        "type": "array", "maxItems": 5, "items": {"type": "object", "properties": {
            "item": {"type": "string", "maxLength": 200}, "anchor": {"type": "string", "maxLength": 240}}}}}}}}
    payload = {"tldr": {"decisions": [{"item": "d" * 302, "anchor": "a" * 250},
                                       {"item": "short", "anchor": "kept"}]}}
    clamped = headless_agents.clamp_max_length(payload, schema)
    assert len(clamped["tldr"]["decisions"][0]["item"]) == 200 and clamped["tldr"]["decisions"][0]["item"].endswith("...")
    assert len(clamped["tldr"]["decisions"][0]["anchor"]) == 240 and clamped["tldr"]["decisions"][0]["anchor"].endswith("...")
    assert clamped["tldr"]["decisions"][1] == {"item": "short", "anchor": "kept"}
    assert headless_agents.clamp_max_length({"n": 5}, {"type": "object", "properties": {"n": {"type": "integer"}}}) == {"n": 5}


@pytest.mark.parametrize("schema, given, read", [
    ({"type": "integer", "minimum": 0}, "None", 0),
    ({"type": "integer", "minimum": 0}, "several", "several"),
    ({"type": "integer"}, "none", "none"),
    ({"type": "integer", "minimum": 1}, "none", "none"),
    ({"type": "string"}, "none", "none"),
])
def test_none_is_zero_only_where_the_schema_asks_for_a_tally(schema, given, read) -> None:
    counts = {"type": "object", "additionalProperties": schema}
    assert headless_agents.clamp_max_length({"rules": given}, counts) == {"rules": read}


def test_clamp_max_length_coerces_string_decisions_and_caps_max_items_for_return_tldr() -> None:
    import jsonschema

    tldr_schema = {
        "type": "object",
        "required": ["planPath", "sidecarPath", "tldr"],
        "properties": {
            "planPath": {"type": "string"},
            "sidecarPath": {"type": "string"},
            "tldr": {
                "type": "object",
                "additionalProperties": False,
                "required": ["verdict", "decisions", "counts", "sidecar"],
                "properties": {
                    "verdict": {"type": "string", "enum": ["OK", "WARN", "BLOCKED", "PIVOT", "FAILED"]},
                    "decisions": {
                        "type": "array",
                        "maxItems": 5,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["item", "anchor"],
                            "properties": {
                                "item": {"type": "string", "maxLength": 200},
                                "anchor": {"type": "string", "maxLength": 240},
                            },
                        },
                    },
                    "counts": {
                        "type": "object",
                        "maxProperties": 2,
                        "additionalProperties": {"type": "integer", "minimum": 0},
                    },
                    "sidecar": {"type": ["string", "null"], "maxLength": 240},
                },
            },
        },
    }
    sidecar = "scratch/warp/run-1/hnd-idempotent-closeout.planning-report.md"
    raw = {
        "planPath": "docs/plans/2026-12/2026-12-07-plan.md",
        "sidecarPath": sidecar,
        "tldr": {
            "verdict": "OK",
            "decisions": [
                "Memo claim: " + ("x" * 260),
                {"decision": "Aliased dict key without anchor", "extra": "dropped"},
                "Third string decision",
                "Fourth string decision",
                "Fifth string decision",
                "Sixth overflow decision sliced by maxItems",
            ],
            "counts": {"chunks": 5, "waves": 3, "width": 3},
            "sidecar": sidecar,
        },
    }
    normalized = headless_agents.clamp_max_length(raw, tldr_schema)
    jsonschema.validate(normalized, tldr_schema)
    assert len(normalized["tldr"]["decisions"]) == 5
    assert normalized["tldr"]["decisions"][0]["anchor"] == sidecar
    assert len(normalized["tldr"]["decisions"][0]["item"]) == 200
    assert normalized["tldr"]["decisions"][1] == {"item": "Aliased dict key without anchor", "anchor": sidecar}
    assert len(normalized["tldr"]["counts"]) == 2


def test_family_schema_reply_recovers_via_single_repair_reask(tmp_path, monkeypatch) -> None:
    marker = tmp_path / "attempt.count"
    bad_event = {"type": "message", "role": "assistant", "sessionId": "vibe-1",
                 "content": [{"type": "text", "text": '{"ok": "not-a-bool"}'}]}
    good_event = {"type": "message", "role": "assistant", "sessionId": "vibe-2",
                  "content": [{"type": "text", "text": '{"ok": true}'}]}
    script = tmp_path / "vibe_reask.py"
    script.write_text(
        "import pathlib, sys\n"
        f"m = pathlib.Path({str(marker)!r})\n"
        "n = int(m.read_text()) + 1 if m.exists() else 1\n"
        "m.write_text(str(n))\n"
        f"print({json.dumps(bad_event)!r} if n == 1 else {json.dumps(good_event)!r})\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(agents, "_resolve_family_cli", lambda _family: [sys.executable, str(script)])
    got = agents.run_agent(
        "Review prep", {"schema": SCHEMA}, repo_root=tmp_path, artifact_dir=tmp_path / "agent", backend="mistral"
    )
    assert got == {"ok": True}
    assert marker.read_text() == "2"


def test_mistral_schema_reply_clamps_an_over_long_capped_field(tmp_path, monkeypatch) -> None:
    """An over-long capped string in a mistral reply passes validation clamped, never an AgentFailed."""
    schema = {"type": "object", "properties": {"summary": {"type": "string", "maxLength": 20}}, "required": ["summary"]}
    event = {"type": "message", "role": "assistant", "sessionId": "vibe-session",
             "content": [{"type": "text", "text": json.dumps({"summary": "s" * 32})}]}
    script = tmp_path / "vibe.py"
    script.write_text(f"print({json.dumps(event)!r})\n", encoding="utf-8")
    monkeypatch.setattr(agents, "_resolve_family_cli", lambda _family: [sys.executable, str(script)])
    got = agents.run_agent("Review prep", {"schema": schema}, repo_root=tmp_path,
                           artifact_dir=tmp_path / "agent", backend="mistral")
    assert len(got["summary"]) == 20 and got["summary"].endswith("...")


@pytest.mark.parametrize(("reply", "error"), [
    ('  {"ok": true}\nReview prep completed.', None),
    ('Review prep completed.\n{"ok": true}', None),
    ('Sidecar written. A guard WARN fired. Final result:\n\n{"ok": true}', None),
    ('{"ok": "yes"}\n{"ok": true}', "is not of type 'boolean'"),
], ids=["trailing-narration", "leading-prose", "narration-wrapped-verdict", "invalid-first-object"])
def test_mistral_schema_reply_uses_the_leading_value(tmp_path, monkeypatch, reply, error):
    event = {"type": "message", "role": "assistant", "sessionId": "vibe-session",
             "content": [{"type": "text", "text": reply}]}
    script = tmp_path / "vibe.py"
    script.write_text(f"print({json.dumps(event)!r})\n", encoding="utf-8")
    monkeypatch.setattr(agents, "_resolve_family_cli", lambda _family: [sys.executable, str(script)])

    options = {"schema": SCHEMA}
    kwargs = {"repo_root": tmp_path, "artifact_dir": tmp_path / "agent", "backend": "mistral"}
    if error:
        with pytest.raises(agents.AgentFailed, match=f"mistral returned no schema-valid result: .*{error}"):
            agents.run_agent("Review prep", options, **kwargs)
    else:
        assert agents.run_agent("Review prep", options, **kwargs) == {"ok": True}


def test_native_policy_denial_is_typed_with_tool_command_decision(tmp_path):
    (tmp_path / "stderr.txt").write_text(
        "permission required: Execute `Get-Item r.md | Select-Object Length, Full… was not run, "
        "as a headless run cannot ask for approval\n", encoding="utf-8")
    denial = headless_agents.policy_denial(tmp_path)
    assert denial["tool"] == "Execute" and denial["command"].startswith("Get-Item r.md")
    assert "headless run cannot ask" in denial["decision"]
    err = headless_agents.AgentPolicyDenied(denial)
    assert isinstance(err, headless_agents.AgentFailed) and err.denial == denial


def test_ordinary_stderr_is_no_policy_denial(tmp_path):
    (tmp_path / "stderr.txt").write_text("boom\n", encoding="utf-8")
    assert headless_agents.policy_denial(tmp_path) is None


def test_provider_stream_interruption_is_retryable_and_other_errors_are_not() -> None:
    """The 1110 class (fires 5b7a42c3, 02230946: two run-killing provider blips in one
    night) names a transient interruption; any other nonzero-exit stderr does not."""
    prod = ("Error: Mistral stream error (1110): The model stream was interrupted "
            "before it completed.\n")
    assert headless_agents._PROVIDER_STREAM_ERR.search(prod)
    assert headless_agents._PROVIDER_STREAM_ERR.search(
        "Mistral stream error (400): The model stream was interrupted before it completed")
    assert not headless_agents._PROVIDER_STREAM_ERR.search("Error: bad request (400)\n")
    assert not headless_agents._PROVIDER_STREAM_ERR.search("")
    assert headless_agents._PROVIDER_STREAM_RETRIES == 2


def test_vibe_harness_denial_is_a_policy_denial(tmp_path):
    """The vibe harness refusal text (probe 021b24c8, agent 18) types as a policy denial,
    not a schema-validity failure: a reask cannot fix a refused tool call."""
    (tmp_path / "stderr.txt").write_text(
        "Reading API keys from the macOS Keychain (set them as environment variables to skip this)\n"
        "Tool call denied: file_system.read_file (Tool execution denied by approval policy)\n",
        encoding="utf-8")
    denial = headless_agents.policy_denial(tmp_path)
    assert denial == {"tool": "file_system.read_file", "command": "",
                      "decision": "Tool execution denied by approval policy"}
    err = headless_agents.AgentPolicyDenied(denial)
    assert isinstance(err, headless_agents.AgentFailed) and "file_system.read_file" in str(err)


def _workflow_agent_emit(tmp_path, monkeypatch, delegation, env=None):
    from coordinator_core.ops.dispatch_emit import op as emit_op
    from coordinator_core.ops.workflow_fire import authority, headless
    from coordinator_core.session.caller_env import bind_caller_env
    from coordinator_core.warm import skew

    monkeypatch.setattr(skew, "compute_client_token", lambda root: "fixture")
    monkeypatch.setattr(authority, "resolve_own_run_chain_emit", lambda *a, **k: (*delegation, "run", tmp_path))
    monkeypatch.setattr(emit_op, "_dispatch_emit_body", lambda *a, **k: {"path": "p.mjs", "run_id": "child"})
    with bind_caller_env(env or {"COORDINATOR_AGENT_ROLE": "workflow-agent", "COORDINATOR_PARENT_SESSION_ID": "parent"}):
        return headless._invoke_source("dispatch.emit", {"ask": "x", "chain_parent": "run"},
                                       str(tmp_path), tmp_path / "op", 5)


def test_headless_source_emit_under_workflow_agent_passes_when_run_bound(tmp_path, monkeypatch) -> None:
    got = _workflow_agent_emit(tmp_path, monkeypatch, (True, "own run"))
    assert got == {"path": "p.mjs", "run_id": "child"}


def test_headless_source_emit_under_workflow_agent_refuses_outside_own_run(tmp_path, monkeypatch) -> None:
    got = _workflow_agent_emit(tmp_path, monkeypatch, (False, "not mine"))
    assert "engine-fire-refused" in got["error"] and "own-run delegation: not mine" in got["error"]


def test_headless_source_emit_under_workflow_agent_worker_flag_stays_refused(tmp_path, monkeypatch) -> None:
    from coordinator_core.session.agent_role import WORKER_MARKER_ENV

    env = {"COORDINATOR_AGENT_ROLE": "workflow-agent", WORKER_MARKER_ENV: "1"}
    got = _workflow_agent_emit(tmp_path, monkeypatch, (True, "own run"), env)
    assert "engine-fire-refused" in got["error"]


def _plugin_root_seen_by_shape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module, **kwargs) -> object:
    """The `plugin_root` a codex run_agent hands shape_codex_child, with the launch stopped right there."""
    seen: list[object] = []
    monkeypatch.setattr(module, "preflight_auth", lambda **_k: None)
    monkeypatch.setattr(module, "resolve_codex", lambda **_k: "codex")

    def fake_shape(env, **k):
        seen.append(k.get("plugin_root", "absent"))
        raise module.SandboxSetupRefused("stop after shape")

    monkeypatch.setattr(module, "shape_codex_child", fake_shape)
    with pytest.raises(module.AgentFailed):
        module.run_agent("x", {}, repo_root=tmp_path, artifact_dir=tmp_path / "agent", backend="codex", **kwargs)
    return seen[0]


@pytest.mark.parametrize("module", [headless_agents, agents], ids=["headless_agents", "codex_runner.workflow"])
def test_fire_content_root_reaches_shape_codex_child_as_plugin_root(tmp_path, monkeypatch, module) -> None:
    pinned = tmp_path / "checkout" / "coordinator"
    assert _plugin_root_seen_by_shape(tmp_path, monkeypatch, module, content_root=str(pinned)) == pinned
    assert _plugin_root_seen_by_shape(tmp_path, monkeypatch, module) is None


def _stale_cache_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = tmp_path / "home"
    cache = home / ".claude" / "plugins" / "cache" / "agent-coordinator" / "coordinator"
    old, new = cache / "0.1.10", cache / "0.1.13"
    old.mkdir(parents=True)
    new.mkdir(parents=True)
    (home / ".claude" / "plugins" / "installed_plugins.json").write_text(
        json.dumps({"plugins": {"coordinator@agent-coordinator": [{"installPath": str(new), "version": "0.1.13"}]}}),
        encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return old, new


def _caller(monkeypatch: pytest.MonkeyPatch, env: dict) -> None:
    from coordinator_core.session import caller_env

    monkeypatch.setattr(caller_env, "effective_caller_env", lambda: env)


@pytest.mark.parametrize("stored", [True, False])
def test_execute_hands_every_worker_the_fire_records_content_root(tmp_path, stored) -> None:
    import hashlib
    import shutil

    from coordinator_core.ops.workflow_fire import headless

    if not shutil.which("node"):
        pytest.skip("node unavailable")
    source = tmp_path / "run.mjs"
    source.write_text("export const meta={};\nawait parallel([()=>agent('a',{label:'x'}),()=>agent('b',{label:'y'})]); return {};\n",
                      encoding="utf-8")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "start").touch()
    record = {"fire_id": "t", "script_path": str(source), "script_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
              "repo_root": str(tmp_path), "artifact_dir": str(artifacts), "backend": "codex",
              "journal_path": str(artifacts / "journal.jsonl"), "timeout_s": 10}
    if stored:
        record["content_root"] = str(tmp_path / "checkout")
    record_path = tmp_path / "record.json"
    record_path.write_text(json.dumps(record), encoding="utf-8")
    calls: list[dict] = []

    def worker(prompt, options, **kwargs):
        calls.append(kwargs)
        return "ok"

    assert headless.execute(record_path, agent_runner=worker)["exit_code"] == 0
    assert len(calls) == 2
    if stored:
        assert all(k.get("content_root") == str(tmp_path / "checkout") for k in calls)
    else:
        assert all("content_root" not in k for k in calls)


def test_fire_content_root_pins_the_callers_checkout_and_skips_a_stale_cache(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.workflow_fire import headless

    old, new = _stale_cache_home(tmp_path, monkeypatch)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    _caller(monkeypatch, {"COORDINATOR_ROOT": str(checkout), "CLAUDE_PLUGIN_ROOT": str(old)})
    assert headless._fire_content_root() == str(checkout)
    _caller(monkeypatch, {"CLAUDE_PLUGIN_ROOT": str(old)})
    assert headless._fire_content_root() == ""
    _caller(monkeypatch, {"CLAUDE_PLUGIN_ROOT": str(new)})
    assert headless._fire_content_root() == str(new)
    _caller(monkeypatch, {})
    assert headless._fire_content_root() == ""


def test_fire_content_root_prefers_plugin_root_over_coordinator_root_like_the_bare_resolver(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.workflow_fire import headless

    _old, new = _stale_cache_home(tmp_path, monkeypatch)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    _caller(monkeypatch, {"COORDINATOR_ROOT": str(checkout), "CLAUDE_PLUGIN_ROOT": str(new)})
    assert headless._fire_content_root() == str(new)
    _caller(monkeypatch, {"COORDINATOR_ROOT": str(checkout)})
    assert headless._fire_content_root() == str(checkout)
