"""A claude stage passes a validated --effort; grok and agy haiku/low argv carry values their CLIs accept.

No CLI is spawned: _run_admitted is replaced by a stub that writes a claude result envelope.
"""
import json
import subprocess
import sys

import pytest

from coordinator_core.agent_pipe.model_tiers import resolve
from coordinator_core.codex_runner import workflow


@pytest.fixture
def stub(monkeypatch):
    seen = []

    def spawn(argv, prompt, *, env, repo_root, stdout, stderr, **_kw):
        seen.append(list(argv))
        stdout.write(json.dumps({"result": "ok", "is_error": False}).encode())
        stdout.flush()
        child = subprocess.Popen([sys.executable, "-c", "raise SystemExit(0)"])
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
