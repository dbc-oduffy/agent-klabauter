"""A worker's Bash call must not walk every installed plugin to learn that a known type is known."""

from __future__ import annotations

import pytest

from coordinator_core.bash_guards import _helpers
from coordinator_core.hooks import block_unenumerated_agent_type as source


@pytest.fixture
def content_root(tmp_path, monkeypatch):
    root = tmp_path / "content"
    agents = root / "coordinator" / "agents"
    agents.mkdir(parents=True)
    (agents / "executor.md").write_text("---\nname: executor\n---\nbody\n", encoding="utf-8")
    (root / "coordinator" / "subagent-sandbox-policy.yaml").write_text(
        "report_sidecar:\n  coordinator:enricher: x\n", encoding="utf-8"
    )
    monkeypatch.setattr(source, "read_content_root", lambda: str(root))
    monkeypatch.setattr(_helpers, "resolve_roster", source.resolve_roster)
    return root


@pytest.fixture
def walks(monkeypatch):
    seen = []

    def _walk(_home):
        seen.append(1)
        return frozenset({"addon:helper"})

    monkeypatch.setattr(source, "_load_plugin_roster", _walk)
    return seen


@pytest.mark.parametrize("known", ["coordinator:executor", "coordinator:enricher", "general-purpose"])
def test_known_type_is_exempt_without_a_plugin_walk(content_root, walks, known):
    assert _helpers.is_confined_by_roster_absence(known) is False
    assert walks == []


@pytest.mark.parametrize("name, confined", [("addon:helper", False), ("made-up:type", True)])
def test_other_types_still_get_the_full_roster(content_root, walks, name, confined):
    assert _helpers.is_confined_by_roster_absence(name) is confined
    assert walks == [1]


@pytest.mark.parametrize("broken", ["policy", "agents"])
def test_an_unreadable_source_still_confines_a_type_the_other_source_names(content_root, walks, broken):
    if broken == "policy":
        (content_root / "coordinator" / "subagent-sandbox-policy.yaml").write_text("[unclosed", encoding="utf-8")
        known = "coordinator:executor"
    else:
        agents = content_root / "coordinator" / "agents"
        (agents / "executor.md").unlink()
        agents.rmdir()
        known = "coordinator:enricher"
    assert _helpers.is_confined_by_roster_absence(known) is True


def test_an_unresolved_content_root_still_confines(walks, monkeypatch):
    monkeypatch.setattr(source, "read_content_root", lambda: "")
    monkeypatch.setattr(_helpers, "resolve_roster", source.resolve_roster)
    assert _helpers.is_confined_by_roster_absence("general-purpose") is True
