"""A blank or general-purpose agentType maps to the coordinator:lean-* type its prompt needs, in both headless runners."""

from __future__ import annotations

import pytest

from coordinator_core.codex_runner import workflow
from coordinator_core.hooks import block_unenumerated_agent_type as roster
from coordinator_core.hooks.support import narrow_agent_type as nat
from coordinator_core.ops.workflow_fire import headless_agents

RUNNERS = (headless_agents, workflow)
LEAN = frozenset({"coordinator:lean-reader", "coordinator:lean-shell", "coordinator:lean-editor", "coordinator:lean-web"})


@pytest.fixture
def lean_roster(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nat, "_roster_names", lambda: LEAN)


@pytest.mark.parametrize("mod", RUNNERS)
@pytest.mark.parametrize("blank", [None, "", "general-purpose"])
@pytest.mark.parametrize(
    "prompt,expected",
    [
        ("Summarize and explain the module", "coordinator:lean-reader"),
        ("Edit foo.py to fix the bug", "coordinator:lean-editor"),
        ("Run pytest on the tests", "coordinator:lean-shell"),
    ],
)
def test_blank_type_routes_by_prompt(mod, blank, prompt, expected, lean_roster) -> None:
    assert mod._routed_agent_type(blank, prompt) == expected


@pytest.mark.parametrize("mod", RUNNERS)
def test_named_type_is_never_rerouted(mod, lean_roster) -> None:
    assert mod._routed_agent_type("coordinator:executor", "edit foo.py") == "coordinator:executor"
    assert mod._routed_agent_type("game-dev:staff-game-dev", "edit foo.py") == "game-dev:staff-game-dev"


@pytest.mark.parametrize("mod", RUNNERS)
@pytest.mark.parametrize("blank", [None, "general-purpose"])
def test_no_lean_type_on_roster_stays_blank_with_no_persona(mod, blank, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nat, "_roster_names", lambda: frozenset())
    routed = mod._routed_agent_type(blank, "edit foo.py")
    assert routed == blank
    assert mod._persona(routed) == ""


@pytest.mark.parametrize("mod", RUNNERS)
def test_routed_type_loads_its_persona(mod, lean_roster, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    agents = tmp_path / "coordinator" / "agents"
    agents.mkdir(parents=True)
    (agents / "lean-editor.md").write_text("You are the lean editor.", encoding="utf-8")
    monkeypatch.setattr("coordinator_core.content_root.read_content_root", lambda *a, **k: str(tmp_path))
    monkeypatch.setattr(roster, "plugin_agent_model", lambda t: (None, None))
    routed = mod._routed_agent_type(None, "edit foo.py")
    assert mod._persona(routed) == "You are the lean editor."
