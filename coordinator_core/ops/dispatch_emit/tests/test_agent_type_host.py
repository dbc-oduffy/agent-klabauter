"""
Tests for host agent-type degradation (S1-C5).

Spec backlink: docs/plans/2026-09-18-doe-holds-no-scripts.md, row S1-C5.

Covers the ``resolve_agent_type_host`` ladder (explicit
``COORDINATOR_AGENT_TYPE_HOST``, then ``CLAUDE_PLUGIN_ROOT``, then this
session's coordinator hook state, then the default-degrade) and
``compose_script``'s consumption of the resolved value: every emitted
``agentType`` literal substitutes through the host-native roster on
degrade, while every ``model:`` literal is untouched.
"""

from __future__ import annotations
from .conftest import REVIEW_KW, execute_section

import re

from coordinator_core.ops.dispatch_emit.emit import (
    _AGENT_TYPE_HOST_COORDINATOR,
    _AGENT_TYPE_HOST_DEGRADED,
    _ENRICHER_AGENT_TYPE,
    _EXECUTOR_AGENT_TYPE,
    _TEST_AGENT_TYPE,
    _degrade_agent_type,
    compose_script,
    resolve_agent_type_host,
)
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow
import pytest

_MODEL_LITERAL_RE = re.compile(r"model:\s*'([^']*)'")
_AGENT_TYPE_LITERAL_RE = re.compile(r"agentType:\s*'([^']*)'")


def _wave_row(id_, writes, agent_type=None, agent_model=None) -> WaveRow:
    return WaveRow(
        id=id_,
        title=f"title-{id_}",
        surface="dispatch_emit",
        writes=writes,
        reads=[],
        depends_on=[],
        agent_type=agent_type,
        agent_model=agent_model,
    )


def _one_wave_fixture() -> list[list[WaveRow]]:
    return [[_wave_row("C1", ["coordinator_core/ops/dispatch_emit/spine_read.py"])]]


def test_rung1_explicit_env_var_wins_over_everything() -> None:
    assert (
        resolve_agent_type_host(
            coordinator_agent_type_host="coordinator",
            claude_plugin_root=None,
            coordinator_hook_state=False,
        )
        == "coordinator"
    )
    assert (
        resolve_agent_type_host(
            coordinator_agent_type_host="host",
            claude_plugin_root="/some/plugin/root",
            coordinator_hook_state=True,
        )
        == "host"
    )


def test_rung2_claude_plugin_root_resolves_coordinator_absent_env_var() -> None:
    assert (
        resolve_agent_type_host(
            coordinator_agent_type_host=None,
            claude_plugin_root="/some/plugin/root",
            coordinator_hook_state=False,
        )
        == _AGENT_TYPE_HOST_COORDINATOR
    )


def test_rung3_coordinator_hook_state_resolves_coordinator_absent_env_and_plugin_root() -> None:
    assert (
        resolve_agent_type_host(
            coordinator_agent_type_host=None,
            claude_plugin_root=None,
            coordinator_hook_state=True,
        )
        == _AGENT_TYPE_HOST_COORDINATOR
    )


def test_default_degrade_when_no_rung_resolves() -> None:
    assert (
        resolve_agent_type_host(
            coordinator_agent_type_host=None,
            claude_plugin_root=None,
            coordinator_hook_state=False,
        )
        == _AGENT_TYPE_HOST_DEGRADED
    )


def test_resolve_agent_type_host_reads_no_environment_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", "/somewhere")
    assert (
        resolve_agent_type_host(
            coordinator_agent_type_host=None,
            claude_plugin_root=None,
            coordinator_hook_state=False,
        )
        == _AGENT_TYPE_HOST_DEGRADED
    )


def test_degrade_agent_type_unchanged_when_not_degraded() -> None:
    assert _degrade_agent_type(_EXECUTOR_AGENT_TYPE, None) == _EXECUTOR_AGENT_TYPE
    assert (
        _degrade_agent_type(_EXECUTOR_AGENT_TYPE, _AGENT_TYPE_HOST_COORDINATOR)
        == _EXECUTOR_AGENT_TYPE
    )


def test_degrade_agent_type_never_swaps_in_an_all_tools_type_on_degrade() -> None:
    for agent_type in (
        _EXECUTOR_AGENT_TYPE,
        _ENRICHER_AGENT_TYPE,
        _TEST_AGENT_TYPE,
    ):
        assert _degrade_agent_type(agent_type, _AGENT_TYPE_HOST_DEGRADED) == agent_type


def test_degrade_agent_type_leaves_unregistered_type_unchanged() -> None:
    assert (
        _degrade_agent_type("coordinator:workflow-maker", _AGENT_TYPE_HOST_DEGRADED)
        == "coordinator:workflow-maker"
    )


def test_compose_script_leaves_agent_types_untouched_absent_agent_type_host() -> None:
    waves = _one_wave_fixture()
    script = compose_script(waves, name="wf", description="one wave", **REVIEW_KW)

    assert f"agentType: '{_EXECUTOR_AGENT_TYPE}'" in script
    assert "general-purpose" not in script


def test_compose_script_on_a_degraded_host_names_no_all_tools_agent_type() -> None:
    waves = _one_wave_fixture()
    script = compose_script(
        waves, name="wf", description="one wave", agent_type_host=_AGENT_TYPE_HOST_DEGRADED, **REVIEW_KW
    )

    agent_types = set(_AGENT_TYPE_LITERAL_RE.findall(script))
    assert agent_types and all(t.startswith("coordinator:") for t in agent_types)
    assert "general-purpose" not in script
    assert _EXECUTOR_AGENT_TYPE in script
    assert "Review wave" in script and "acting as the" not in script


def test_compose_script_degraded_narrates_the_loss() -> None:
    waves = _one_wave_fixture()
    script = compose_script(
        waves, name="wf", description="one wave", agent_type_host=_AGENT_TYPE_HOST_DEGRADED, **REVIEW_KW
    )

    assert "Agent-type host degradation" in script
    assert "general-purpose" not in script


def test_compose_script_not_degraded_emits_no_narration() -> None:
    waves = _one_wave_fixture()
    script = compose_script(waves, name="wf", description="one wave", **REVIEW_KW)

    assert "Agent-type host degradation" not in script


def test_compose_script_degrade_never_touches_model_literal() -> None:
    waves = _one_wave_fixture()
    baseline = compose_script(waves, name="wf", description="one wave", **REVIEW_KW)
    degraded = compose_script(
        waves, name="wf", description="one wave", agent_type_host=_AGENT_TYPE_HOST_DEGRADED, **REVIEW_KW
    )

    baseline_models = _MODEL_LITERAL_RE.findall(baseline)
    degraded_models = _MODEL_LITERAL_RE.findall(degraded)
    assert baseline_models == degraded_models
    assert baseline_models
