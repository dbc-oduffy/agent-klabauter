"""Check operator override instructions for the remaining write guards."""

from __future__ import annotations

import pytest

from coordinator_core.bash_guards._helpers import operator_override_note
from coordinator_core.bash_guards.tests.test_deny_text_reachable_override import (
    assert_render_carries_reachability_constraint,
)
from coordinator_core.write_guards import (
    block_unauthorized_claude_md_write,
)

_EM_SHAPED_PAYLOAD = {"tool_name": "Write", "tool_input": {}}


@pytest.fixture(autouse=True)
def _no_override_env_leaks(monkeypatch):
    for name in (
        block_unauthorized_claude_md_write._OVERRIDE_ENV_VAR,
    ):
        monkeypatch.delenv(name, raising=False)


def test_block_unauthorized_claude_md_write_deny_reason():
    rendered = block_unauthorized_claude_md_write._deny_reason("agent-123", "CLAUDE.md")
    assert_render_carries_reachability_constraint(rendered, context="block_unauthorized_claude_md_write._deny_reason")
    assert operator_override_note(block_unauthorized_claude_md_write._OVERRIDE_ENV_VAR, payload=_EM_SHAPED_PAYLOAD) in rendered
