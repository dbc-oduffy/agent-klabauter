"""A claude stage passes a validated --effort; grok and agy haiku/low argv carry values their CLIs accept.

No CLI is spawned: _run_admitted is replaced by a stub that writes a claude result envelope.
"""
import json
import subprocess
import sys

import pytest

from coordinator_core.agent_pipe.model_tiers import resolve
from coordinator_core.codex_runner import workflow


@pytest.fixture(autouse=True)
def _approval_grant(monkeypatch):
    monkeypatch.setenv("COORDINATOR_PERMISSION_MODE", "auto")


@pytest.fixture
def stub(monkeypatch):
    seen = []

    def spawn(argv, prompt, *, env, repo_root, stdout, stderr, **_kw):
        seen.append(list(argv))
        stdout.write(json.dumps({"result": "ok", "is_error": False}).encode())
        stdout.flush()
        child = subprocess.Popen([sys.executable, "-c", "raise SystemExit(0)"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        child.wait()
        return child

    monkeypatch.setattr(workflow, "_run_admitted", spawn)
    monkeypatch.setattr(workflow, "_persona", lambda _agent_type: "")
    monkeypatch.setattr(workflow.shutil, "which", lambda name, path=None: f"/bin/{name}")
    return seen


def _run(tmp_path, options):
    return workflow.run_agent("do it", options, repo_root=tmp_path, artifact_dir=tmp_path / "art",
                              backend="claude", parent_session_id="sid")


def test_haiku_low_stage_passes_model_and_effort(tmp_path, stub):
    assert _run(tmp_path, {"model": "haiku", "effort": "low"}) == "ok"
    argv, = stub
    assert argv[argv.index("--model") + 1] == "haiku"
    assert argv[argv.index("--effort") + 1] == "low"


def test_omitted_model_resolves_to_the_fallback_tier_alias(tmp_path, stub):
    _run(tmp_path, {})
    argv, = stub
    assert argv[argv.index("--model") + 1] == "sonnet"


def test_options_tier_selects_the_claude_column_alias(tmp_path, stub):
    _run(tmp_path, {"tier": 3, "model": "haiku"})
    argv, = stub
    assert argv[argv.index("--model") + 1] == "opus"


def test_omitted_effort_adds_no_flag(tmp_path, stub):
    _run(tmp_path, {"model": "haiku"})
    argv, = stub
    assert "--effort" not in argv


@pytest.mark.parametrize("effort", ["ultra", "none", "LOW", 3, ""])
def test_unsupported_effort_fails_loud_and_spawns_nothing(tmp_path, stub, effort):
    with pytest.raises(workflow.AgentFailed, match="Claude reasoning effort"):
        _run(tmp_path, {"model": "haiku", "effort": effort})
    assert stub == []


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_every_listed_effort_is_accepted(effort):
    assert workflow._claude_effort({"effort": effort}) == effort


def test_grok_haiku_low_argv(tmp_path, monkeypatch):
    monkeypatch.setattr(workflow, "resolve_grok", lambda: ["/bin/grok"])
    options = {"model": "haiku", "effort": "low"}
    argv = workflow._family_argv("grok", tmp_path, model=workflow._grok_model(options),
                                 effort=workflow._grok_effort(options))
    assert argv[argv.index("--model") + 1] == resolve("grok", 1)[1]
    assert argv[argv.index("--reasoning-effort") + 1] == "low"


def test_agy_haiku_low_argv(tmp_path, monkeypatch):
    monkeypatch.setattr(workflow, "resolve_agy", lambda: ["/bin/agy"])
    options = {"model": "haiku", "effort": "low"}
    argv = workflow._family_argv("agy", tmp_path, model=workflow._agy_model(options),
                                 effort=workflow._agy_effort(options))
    assert argv[argv.index("--model") + 1] == resolve("agy", 1)[1]
    assert argv[argv.index("--effort") + 1] == "low"


@pytest.mark.parametrize("effort", ["ultra", "none", "minimal", 3])
def test_agy_effort_its_cli_does_not_list_fails(effort):
    with pytest.raises(workflow.AgentFailed, match="Agy reasoning effort"):
        workflow._agy_effort({"effort": effort})


def _flag_values(argv, flag):
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


def test_read_only_claude_argv_allows_only_read_tools_and_denies_every_write_capable_one(tmp_path, stub):
    _run(tmp_path, {"read_only": True})
    argv, = stub
    allowed = _flag_values(argv, "--allowedTools")
    denied = _flag_values(argv, "--disallowedTools")
    assert allowed == ["Read", "Grep", "Glob"]
    assert {"Write", "Edit", "NotebookEdit", "Bash"} <= set(denied)
    assert not {"Write", "Edit", "NotebookEdit", "Bash"} & set(allowed)


@pytest.mark.parametrize("options", [{}, {"read_only": False}])
def test_undeclared_read_only_adds_no_tool_flags(tmp_path, stub, options):
    _run(tmp_path, options)
    argv, = stub
    assert "--allowedTools" not in argv and "--disallowedTools" not in argv


@pytest.mark.parametrize("options", [{"read_only": "yes"}, {"read_only": True, "op_id": "plan.read"}])
def test_malformed_or_conflicting_read_only_fails_and_spawns_nothing(tmp_path, stub, options):
    with pytest.raises(workflow.AgentFailed, match="read_only"):
        _run(tmp_path, options)
    assert stub == []


@pytest.fixture
def codex_stub(tmp_path, monkeypatch):
    seen = []

    def spawn(argv, prompt, *, env, repo_root, stdout, stderr, **_kw):
        seen.append(list(argv))
        (tmp_path / "art" / "last.txt").write_text('{"verdict": "v", "rationale": "r"}', encoding="utf-8")
        child = subprocess.Popen([sys.executable, "-c", "raise SystemExit(0)"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        child.wait()
        return child

    from coordinator_core.warm import sandboxed_spawn

    monkeypatch.delenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", raising=False)
    monkeypatch.delenv("COORDINATOR_PROVIDER_EVIDENCE_DIR", raising=False)
    monkeypatch.setattr(sandboxed_spawn, "caller_is_sandboxed", lambda: False)
    monkeypatch.setattr(workflow, "_run_admitted", spawn)
    monkeypatch.setattr(workflow, "_persona", lambda _agent_type: "")
    monkeypatch.setattr(workflow, "preflight_auth", lambda **_kw: None)
    monkeypatch.setattr(workflow, "resolve_codex", lambda **_kw: ["/bin/codex"])
    monkeypatch.setattr(workflow, "shape_codex_child", lambda *a, **k: None)
    monkeypatch.setattr(workflow, "writeback_codex_auth", lambda env: None)
    monkeypatch.setattr(workflow, "_save_process", lambda *a, **k: {})
    monkeypatch.setattr(workflow, "_halt_on_model_mismatch", lambda receipt: None)
    return seen


def _run_codex(tmp_path, options):
    schema = {"type": "object", "properties": {"verdict": {"type": "string"}, "rationale": {"type": "string"}},
              "required": ["verdict", "rationale"], "additionalProperties": False}
    return workflow.run_agent("do it", {"schema": schema, **options}, repo_root=tmp_path,
                              artifact_dir=tmp_path / "art", backend="codex", parent_session_id="sid")


def test_read_only_codex_argv_runs_the_read_only_sandbox_with_shell_disabled(tmp_path, codex_stub):
    _run_codex(tmp_path, {"read_only": True, "codexModel": "gpt-x"})
    argv, = codex_stub
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    assert {"shell_tool", "unified_exec"} <= set(_flag_values(argv, "--disable"))
    assert argv[argv.index("--model") + 1] == "gpt-x"


def test_undeclared_read_only_codex_argv_carries_no_read_only_sandbox(tmp_path, codex_stub):
    _run_codex(tmp_path, {"codexModel": "gpt-x"})
    argv, = codex_stub
    assert "--sandbox" not in argv or argv[argv.index("--sandbox") + 1] != "read-only"


@pytest.mark.parametrize("backend", ["grok", "agy", "muse", "mistral"])
def test_read_only_on_a_family_backend_without_a_no_write_mode_fails_naming_it_and_spawns_nothing(tmp_path, stub, backend):
    with pytest.raises(workflow.AgentFailed, match=f"read_only is not supported on the {backend} backend"):
        workflow.run_agent("do it", {"read_only": True}, repo_root=tmp_path, artifact_dir=tmp_path / "art",
                           backend=backend, parent_session_id="sid")
    assert stub == []
