"""A script naming a coordinator: agent the runner's content root lacks is refused at emit, naming agent and root."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.emit import UnresolvedAgentTypeError, check_runner_agent_definitions

_SCRIPT = "await agent(p, { agentType: 'coordinator:coverage-auditor', model: 'sonnet' });\n"


@pytest.fixture
def root(tmp_path, monkeypatch):
    (tmp_path / "coordinator" / "agents").mkdir(parents=True)
    monkeypatch.setattr("coordinator_core.content_root.read_content_root", lambda *a, **k: str(tmp_path))
    monkeypatch.setattr("coordinator_core.hooks.block_unenumerated_agent_type.plugin_agent_model", lambda t: (None, None))
    return tmp_path


def test_missing_definition_is_refused_naming_agent_and_root(root):
    with pytest.raises(UnresolvedAgentTypeError) as caught:
        check_runner_agent_definitions(_SCRIPT)
    assert "coordinator:coverage-auditor" in str(caught.value) and str(root) in str(caught.value)


def test_present_definition_passes(root):
    (root / "coordinator" / "agents" / "coverage-auditor.md").write_text("persona", encoding="utf-8")
    check_runner_agent_definitions(_SCRIPT)


def test_a_type_quoted_inside_a_prompt_string_is_not_checked(root):
    check_runner_agent_definitions("const t = \"agentType: 'coordinator:coverage-auditor'\";\n")
