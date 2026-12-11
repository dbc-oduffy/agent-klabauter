"""lane_agent_opts pins the XS lane's agent type, model, MCP set and heavy-type exclusion."""
import pytest

from coordinator_core.ops.dispatch_emit import emit
from coordinator_core.ops.dispatch_emit import lane_agent_opts as lao

pytestmark = pytest.mark.complete


def test_xs_executor_is_lean_editor_sonnet_no_mcp() -> None:
    opts = lao.lane_agent_opts("xs", role="executor")
    assert opts["agentType"] == "coordinator:lean-editor"
    assert opts["model"] == "sonnet"
    assert opts["mcpServers"] == []
    assert opts["tools"] == ["Read", "Edit", "Bash"]


def test_xs_executor_tools_gain_powershell_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lao.sys, "platform", "win32")
    assert lao.lane_agent_opts("xs")["tools"] == ["Read", "Edit", "Bash", "PowerShell"]
    monkeypatch.setattr(lao.sys, "platform", "darwin")
    assert lao.lane_agent_opts("xs")["tools"] == ["Read", "Edit", "Bash"]


def test_xs_mechanical_is_haiku_lean_shell() -> None:
    opts = lao.lane_agent_opts("xs", role="mechanical")
    assert (opts["agentType"], opts["model"], opts["mcpServers"]) == ("coordinator:lean-shell", "haiku", [])


def test_opus_only_on_a_guarded_surface() -> None:
    assert lao.lane_agent_opts("xs", guarded_surface=False)["model"] == "sonnet"
    flagged = lao.lane_agent_opts("xs", guarded_surface=True)
    assert flagged["model"] == "opus"
    assert flagged["agentType"] not in lao.HEAVY_AGENT_TYPES
    assert lao.lane_agent_opts("xs", role="mechanical", guarded_surface=True)["model"] == "haiku"


def test_lean_unavailable_falls_back_to_general_purpose_never_heavy() -> None:
    opts = lao.lane_agent_opts("xs", lean_available=False)
    assert opts["agentType"] == "general-purpose"
    assert opts["agentType"] not in lao.HEAVY_AGENT_TYPES


@pytest.mark.parametrize("lean", [True, False])
@pytest.mark.parametrize("role", ["executor", "mechanical"])
@pytest.mark.parametrize("flagged", [True, False])
def test_no_xs_result_names_a_heavy_type(lean: bool, role: str, flagged: bool) -> None:
    js = lao.lane_agent_opts_js("xs", role, lean_available=lean, guarded_surface=flagged)
    for heavy in lao.HEAVY_AGENT_TYPES:
        assert heavy not in js


def test_tools_slot_is_executor_only_and_overridable() -> None:
    assert "tools" not in lao.lane_agent_opts("xs", role="mechanical")
    assert lao.lane_agent_opts("xs", tools=["Read"])["tools"] == ["Read"]
    assert lao.lane_agent_opts("xs", role="mechanical", tools=["Bash"])["tools"] == ["Bash"]


def test_unknown_lane_and_role_raise() -> None:
    with pytest.raises(ValueError):
        lao.lane_agent_opts("s")
    with pytest.raises(ValueError):
        lao.lane_agent_opts("xs", role="reviewer")


@pytest.mark.parametrize("role", ["executor", "mechanical"])
def test_every_xs_role_requests_worker_scope(role: str) -> None:
    assert lao.lane_agent_opts("xs", role=role)["workerScope"] is True
    assert 'workerScope: true' in lao.lane_agent_opts_js("xs", role)


def test_result_is_a_fresh_dict() -> None:
    first = lao.lane_agent_opts("xs")
    first["mcpServers"].append("x")
    assert lao.lane_agent_opts("xs")["mcpServers"] == []


def test_js_literal_carries_the_pins() -> None:
    js = lao.lane_agent_opts_js("xs")
    assert 'agentType: "coordinator:lean-editor"' in js
    assert 'model: "sonnet"' in js
    assert "mcpServers: []" in js
    assert '"Read", "Edit", "Bash"' in js


def test_lean_editor_row_in_the_model_table_agrees_with_the_helper() -> None:
    assert emit._AGENT_MODELS["coordinator:lean-editor"] == "sonnet"
    for role in lao.ROLES:
        opts = lao.lane_agent_opts("xs", role=role)
        assert emit.resolve_agent_model(opts["agentType"], opts["model"]) == opts["model"]
