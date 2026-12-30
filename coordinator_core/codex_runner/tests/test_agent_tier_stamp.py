"""run_agent stamps resolved_tier/resolved_model/observed_model on the receipt and halts on a model mismatch."""
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from coordinator_core.agent_pipe.model_tiers import resolve
from coordinator_core.codex_runner import workflow


@pytest.fixture(autouse=True)
def _approval_grant(monkeypatch):
    monkeypatch.setenv("COORDINATOR_PERMISSION_MODE", "auto")


def _save(tmp_path, backend, options, stdout=""):
    (tmp_path / "stdout.jsonl").write_text(stdout, encoding="utf-8")
    return workflow._save_process(tmp_path, SimpleNamespace(pid=1, returncode=0), backend, options, None)


@pytest.mark.parametrize("backend", ["codex", "grok", "claude", "agy", "muse", "mistral"])
def test_receipt_carries_the_resolved_tier_and_model(tmp_path, backend):
    receipt = _save(tmp_path, backend, {"tier": 3})
    expected = resolve(backend, 2 if backend == "muse" else 3)
    assert (receipt["resolved_tier"], receipt["resolved_model"]) == expected
    assert receipt["observed_model"] is None
    assert json.loads((tmp_path / "process.json").read_text())["resolved_model"] == expected[1]


@pytest.mark.parametrize("backend", ["codex", "grok", "claude", "agy", "muse", "mistral"])
def test_a_missing_tier_stamps_the_fallback_tier(tmp_path, backend):
    receipt = _save(tmp_path, backend, {})
    assert (receipt["resolved_tier"], receipt["resolved_model"]) == resolve(backend, None)
    assert receipt["resolved_tier"] == 2


def test_resolve_down_stamps_the_tier_actually_used(tmp_path):
    receipt = _save(tmp_path, "grok", {"model": "mythos"})
    assert receipt["resolved_tier"] == 3
    assert receipt["resolved_model"] == resolve("grok", 3)[1]


@pytest.mark.parametrize("backend,key", [("codex", "codexModel"), ("grok", "grokModel"), ("agy", "agyModel")])
def test_explicit_model_is_the_named_bypass_with_a_null_tier(tmp_path, backend, key):
    receipt = _save(tmp_path, backend, {key: "gpt-6.2-astra", "tier": 3})
    assert receipt["resolved_tier"] is None
    assert receipt["resolved_model"] == "gpt-6.2-astra"


def test_a_backend_the_table_does_not_route_here_stamps_null(tmp_path):
    receipt = _save(tmp_path, "deepseek", {"tier": 3})
    assert receipt["resolved_tier"] is None and receipt["resolved_model"] is None


def test_observed_model_is_read_from_the_startup_event(tmp_path):
    event = json.dumps({"type": "system", "model": "claude-sonnet-5-5"})
    receipt = _save(tmp_path, "claude", {"tier": 2}, event)
    assert receipt["observed_model"] == "claude-sonnet-5-5"


def _receipt(backend, resolved, observed):
    return {"backend": backend, "resolved_tier": 3, "resolved_model": resolved, "observed_model": observed}


@pytest.mark.parametrize("backend,resolved,observed", [
    ("codex", "gpt-6.2-sol", "gpt-6.2-sol"),
    ("claude", "sonnet", "claude-sonnet-5-5"),
    ("codex", "gpt-6.2-sol", None),
    ("grok", None, "grok-4.7"),
    ("grok", "grok-4.5", "grok-4.5-build"),
    ("grok", "grok-4.7-build-fast", "grok-4.7-build-fast"),
    ("agy", "gemini-4-carbon", "gemini-4-carbon"),
    ("muse", "muse-wonder-1.0", None),
])
def test_matching_unobserved_or_unresolved_models_do_not_halt(backend, resolved, observed):
    workflow._halt_on_model_mismatch(_receipt(backend, resolved, observed))


@pytest.mark.parametrize("backend,resolved,observed", [
    ("codex", "gpt-6.2-sol", "gpt-6.2-astra"),
    ("grok", "grok-4.7", "grok-4.6"),
    ("grok", "grok-4.5", "grok-4.7-build"),
    ("claude", "sonnet", "claude-opus-5"),
    ("agy", "gemini-4-carbon", "gemini-4-neon"),
    ("mistral", "mistral-large-4", "deepseek-v4-1-flash-1017"),
])
def test_a_differing_observed_model_halts_naming_both(backend, resolved, observed):
    with pytest.raises(workflow.AgentFailed) as caught:
        workflow._halt_on_model_mismatch(_receipt(backend, resolved, observed))
    assert resolved in str(caught.value) and observed in str(caught.value)


def test_an_explicit_model_bypass_never_halts_on_a_differing_observed_model():
    workflow._halt_on_model_mismatch(
        {"backend": "codex", "resolved_tier": None, "resolved_model": "alias-x", "observed_model": "gpt-6.2-sol"})


@pytest.fixture
def spawn_claude(monkeypatch):
    def make(startup_model):
        def spawn(argv, prompt, *, env, repo_root, stdout, stderr, **_kw):
            envelope = {"result": "ok", "is_error": False}
            if startup_model:
                envelope.update(type="system", model=startup_model)
            stdout.write(json.dumps(envelope).encode())
            stdout.flush()
            child = subprocess.Popen([sys.executable, "-c", "raise SystemExit(0)"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            child.wait()
            return child
        monkeypatch.setattr(workflow, "_run_admitted", spawn)
    monkeypatch.setattr(workflow, "_persona", lambda _agent_type: "")
    monkeypatch.setattr(workflow.shutil, "which", lambda name, path=None: f"/bin/{name}")
    return make


def _run(tmp_path, options):
    return workflow.run_agent("do it", options, repo_root=tmp_path, artifact_dir=tmp_path / "art",
                              backend="claude", parent_session_id="sid")


def test_run_agent_halts_when_the_spawn_ran_another_model(tmp_path, spawn_claude):
    spawn_claude("claude-opus-5")
    with pytest.raises(workflow.AgentFailed, match="'sonnet'"):
        _run(tmp_path, {"tier": 2})
    receipt = json.loads((tmp_path / "art" / "process.json").read_text())
    assert receipt["resolved_model"] == "sonnet" and receipt["observed_model"] == "claude-opus-5"


def test_run_agent_without_a_startup_event_stamps_null_and_completes(tmp_path, spawn_claude):
    spawn_claude(None)
    assert _run(tmp_path, {"tier": 2}) == "ok"
    receipt = json.loads((tmp_path / "art" / "process.json").read_text())
    assert receipt["resolved_tier"] == 2 and receipt["observed_model"] is None


def test_run_agent_with_a_matching_startup_event_completes(tmp_path, spawn_claude):
    spawn_claude("claude-sonnet-5-5")
    assert _run(tmp_path, {"tier": 2}) == "ok"


def test_claude_model_accepts_a_column_alias_and_refuses_a_full_id():
    tier, model = workflow._resolve_launch("claude", {"model": "sonnet"})
    assert (tier, model) == resolve("claude", workflow._TIER_OF_ALIAS["sonnet"])
    with pytest.raises(workflow.AgentFailed, match="explicit known Workflow tier"):
        workflow._resolve_launch("claude", {"model": "claude-opus-4-1"})


@pytest.mark.parametrize("family", ["codex", "grok", "claude", "agy", "muse", "mistral"])
@pytest.mark.parametrize("agent_type", ["coordinator:executor", "coordinator:staff-eng"])
def test_the_model_dispatch_emit_writes_for_a_family_launches_on_that_family(family, agent_type):
    from coordinator_core.ops.dispatch_emit.em_family import family_model

    model = family_model(family, agent_type)
    assert workflow._resolve_launch(family, {"model": model})[1] == model


@pytest.mark.parametrize("family,model", [("claude", "gpt-6.2-sol"), ("codex", "grok-4.7"), ("grok", "gpt-6.2-sol")])
def test_another_familys_model_is_still_refused(family, model):
    with pytest.raises(workflow.AgentFailed, match="explicit known Workflow tier"):
        workflow._resolve_launch(family, {"model": model})
