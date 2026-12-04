"""Each family's EM session-start surface routes dispatch to the engine and names a worker-tier model."""
import pytest

from coordinator_core.agent_pipe import model_tiers
from coordinator_core.host_hooks import session_context

SID = "00000000-0000-4000-8000-000000000002"
START = {"hook_event_name": "SessionStart", "session_id": SID, "source": "startup"}
EM = {"native_main": True, "exec_worker": False}
FAMILIES = [("codex", "codex"), ("vibe", "mistral"), ("muse", "muse")]


@pytest.fixture
def plugin_root(tmp_path):
    adapter = tmp_path / "hooks" / "scripts" / "codex-session-context.py"
    adapter.parent.mkdir(parents=True)
    adapter.write_text("def is_unreal(payload):\n    return False\n"
                       "def render_context(payload, role, route=None):\n    return 'BASE ' + role\n", encoding="utf-8")
    return tmp_path


def _text(plugin_root, tmp_path, provider, event="SessionStart", env=None, observed=EM):
    payload = {**START, "hook_event_name": event, "cwd": str(tmp_path), "provider": provider}
    return session_context.context(payload, env or {}, plugin_root=plugin_root, observed=observed)["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("provider,family", FAMILIES)
def test_em_session_start_names_engine_route_and_worker_model(plugin_root, tmp_path, provider, family):
    text = _text(plugin_root, tmp_path, provider)
    assert text.startswith("BASE em")
    assert "coordinator-invoke engine_ask.submit" in text
    assert "work already requiring formal engine routing" in text
    assert "direct PM asks and expressly authorized relays" in text
    assert "specific gap and a good-faith statement that they tried the corpus" in text
    assert "Ask for specifics when the report is vague" in text
    assert "A PM quotation or query log is optional" in text
    assert f"model={model_tiers.model_for_agent(family, 'coordinator:executor')}" in text


def test_codex_worker_default_is_sol_and_names_no_astra(plugin_root, tmp_path):
    text = _text(plugin_root, tmp_path, "codex")
    assert "model=gpt-6.2-sol" in text and "gpt-6.2-astra" not in text


@pytest.mark.parametrize("provider", ["codex", "vibe", "muse"])
def test_non_em_and_subagent_start_carry_no_steer(plugin_root, tmp_path, provider):
    worker = _text(plugin_root, tmp_path, provider, env={"COORDINATOR_AGENT_ROLE": "worker"})
    assert "engine_ask.submit" not in worker
    child = _text(plugin_root, tmp_path, provider, event="SubagentStart")
    assert "engine_ask.submit" not in child


def test_unverified_worker_slot_still_steers_to_engine_without_inventing_a_model(monkeypatch):
    for tier in model_tiers.TIER_NUMBERS:
        monkeypatch.setitem(model_tiers._TABLE["tiers"][str(tier)], "muse", None)
    text = session_context.engine_dispatch_steer("muse")
    assert "engine_ask.submit" in text and "model=" not in text


def test_absent_provider_steers_without_naming_another_family_model(plugin_root, tmp_path):
    payload = {**START, "cwd": str(tmp_path)}
    text = session_context.context(payload, {}, plugin_root=plugin_root, observed=EM)["hookSpecificOutput"]["additionalContext"]
    assert "engine_ask.submit" in text and "model=" not in text


def test_unknown_family_steers_without_a_model():
    text = session_context.engine_dispatch_steer("nonesuch")
    assert "engine_ask.submit" in text and "model=" not in text
