"""The emit-time UE gate: a non-UE repo's composed text and signal map carry no game-dev reviewer."""

from __future__ import annotations

import json
from unittest import mock

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, ue_compose_gate
from coordinator_core.ops.dispatch_emit.agent_route import UE_STAFF_REVIEWER
from coordinator_core.ops.dispatch_emit.ask_compose import AskComposeRefused, compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.ue_compose_gate import (
    gate_blitz_text,
    gate_roadmap_text,
    gate_signal_selects,
    installed_plugin_names,
)
from coordinator_core.warm.caller_context import resolve_caller_context

_SELECTS = {"backend": "coordinator:staff-eng", "unreal": UE_STAFF_REVIEWER, "ux": "coordinator:staff-ux"}

_BLITZ = """const UE_FALLBACK_PLUGIN = 'game-dev'
const UE_FALLBACK_AGENT = 'game-dev:staff-game-dev'

function isUeRepo(args) {
  const a = args && typeof args === 'object' ? args : {}
  return a.ueSignal === true
}

const REVIEWER_CALL_TYPES = new Set([
  'coordinator:plan-reviewer', 'coordinator:docs-checker',
  'game-dev:staff-game-dev',
])

function reviewerCall(type, p, o) {
  switch (type) {
    case 'coordinator:docs-checker': return agent(p, { agentType: 'coordinator:docs-checker' })
    case 'game-dev:staff-game-dev': return agent(p, { label: 'reviewer-call', agentType: 'game-dev:staff-game-dev' })
    default: throw new Error(`no reviewerCall case for ${type}`)
  }
}
"""


def test_non_ue_signal_map_drops_the_unreal_entry_and_any_game_dev_value() -> None:
    out, flags = gate_signal_selects(_SELECTS, ue_repo=False, installed=frozenset({"game-dev"}))
    assert "unreal" not in out
    assert not any(v.startswith("game-dev:") for v in out.values())
    assert out == {"backend": "coordinator:staff-eng", "ux": "coordinator:staff-ux"}
    assert flags == []


def test_non_ue_signal_map_drops_a_ue_reviewer_filed_under_another_signal_id() -> None:
    out, _ = gate_signal_selects({"engine": UE_STAFF_REVIEWER}, ue_repo=False, installed=frozenset())
    assert out == {}


def test_non_ue_text_has_no_game_dev_and_no_ue_helpers() -> None:
    out, flags = gate_blitz_text(_BLITZ, ue_repo=False, installed=frozenset({"game-dev"}))
    assert "game-dev:" not in out
    assert "isUeRepo" not in out and "UE_FALLBACK" not in out
    assert "'coordinator:docs-checker'" in out and "case 'coordinator:docs-checker'" in out
    assert flags == []


def test_non_ue_text_that_still_asks_for_the_ue_reviewer_gets_null() -> None:
    asks = "function ueAgentFor(role, args) {\n  return isUeRepo(args) ? UE_FALLBACK_AGENT : null\n}\n"
    text = _BLITZ + asks + "const ue = ueAgentFor('reviewer', {})\n"
    out, _ = gate_blitz_text(text, ue_repo=False, installed=frozenset())
    assert out.count("const ueAgentFor = () => null\n") == 1 and "function ueAgentFor" not in out
    assert out.index("const ueAgentFor") < out.index("ueAgentFor('reviewer', {})")
    named = _BLITZ + "log(UE_FALLBACK_PLUGIN)\n"
    assert "function isUeRepo(args) {\n  return false\n}" in gate_blitz_text(named, ue_repo=False, installed=frozenset())[0]


@pytest.fixture(scope="module")
def roadmap_text() -> str:
    """trap: module scope, so it loads before the per-test fixtures switch off the plugin root."""
    from coordinator_core.ops.dispatch_emit.ask_roadmap import load_roadmap_blitz_text

    if not resolve_caller_context().plugin_root:
        pytest.skip("plugin root does not resolve; the installed roadmap text is unreachable")
    return load_roadmap_blitz_text()


_ROADMAP = """const UE_FALLBACK_PLUGIN = 'game-dev'
const UE_FALLBACK_AGENT = 'game-dev:staff-game-dev'
function isUeRepo(args) {
  return args.ue === true
}
function ueAgentFor(role, args) {
  if (!isUeRepo(args)) return null
  return UE_FALLBACK_PLUGIN ? UE_FALLBACK_AGENT : null
}
async function reviewed(parsedArgs, flavor, roles) {
  const ueReview = ueAgentFor('reviewer', { ...parsedArgs, flavor }) === 'game-dev:staff-game-dev'
  const missingReviews = []
  const review = await agent('review', { label: 'review' })
  if (!review) missingReviews.push(...roles)
  if (ueReview) {
    const ue = await agent('review as a game developer', { agentType: 'game-dev:staff-game-dev' })
    if (!ue) {
      missingReviews.push('staff-game-dev')
    }
  }
  return missingReviews
}
"""


def test_the_installed_roadmap_text_names_no_ue_reviewer_outside_a_ue_repo(roadmap_text) -> None:
    out = gate_roadmap_text(roadmap_text, ue_repo=False)
    assert [g for g in ("staff-game-dev", "ueReview", "ueAgentFor", "isUeRepo", "UE_FALLBACK") if g in out] == []
    assert "missingReviews.push(...roles)" in out and out.count("{") - out.count("}") == roadmap_text.count("{") - roadmap_text.count("}")


def test_roadmap_text_loses_its_ue_leg_only_outside_a_ue_repo() -> None:
    """trap: an installed plugin can be older than the leg (coordinator-content-repo 2acb54c7c5c), so its text proves nothing here."""
    text = _ROADMAP
    assert gate_roadmap_text(text, ue_repo=True) == text
    out = gate_roadmap_text(text, ue_repo=False)
    for gone in ("staff-game-dev", "ueReview", "ueAgentFor", "isUeRepo", "UE_FALLBACK"):
        assert gone in text and gone not in out
    assert "missingReviews.push(...roles)" in out and out.count("{") - out.count("}") == text.count("{") - text.count("}")
    assert gate_roadmap_text("const x = 1\n", ue_repo=False) == "const x = 1\n"


def test_ue_repo_without_the_plugin_drops_the_reviewer_and_flags_it() -> None:
    out, flags = gate_blitz_text(_BLITZ, ue_repo=True, installed=frozenset({"coordinator"}))
    assert "game-dev:" not in out
    assert "function isUeRepo(args) {\n  return true\n}" in out
    assert flags == [f"UE reviewer {UE_STAFF_REVIEWER} not installed; skipped"]
    selects, select_flags = gate_signal_selects(_SELECTS, ue_repo=True, installed=frozenset({"coordinator"}))
    assert "unreal" not in selects
    assert select_flags == [f"UE reviewer {UE_STAFF_REVIEWER} not installed; skipped"]


def test_ue_repo_with_the_plugin_installed_is_byte_equal() -> None:
    installed = frozenset({"game-dev", "coordinator"})
    assert gate_blitz_text(_BLITZ, ue_repo=True, installed=installed) == (_BLITZ, [])
    out, flags = gate_signal_selects(_SELECTS, ue_repo=True, installed=installed)
    assert out == _SELECTS and flags == []


def test_a_residual_game_dev_agent_after_the_strip_refuses_naming_the_line() -> None:
    text = _BLITZ + "const EXTRA = 'game-dev:other-agent'\n"
    with pytest.raises(AskComposeRefused, match="game-dev:other-agent"):
        gate_blitz_text(text, ue_repo=False, installed=frozenset())


def test_installed_plugin_names_reads_the_plugin_json_name(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    root = tmp_path / "some-dir"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "game-dev"}), encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_PLUGIN_ROOTS", str(root))
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "no-home"))
    assert "game-dev" in installed_plugin_names()


def _compose(tmp_path, **extra) -> tuple[str, list[str]]:
    seen: list[str] = []

    def wrap(text: str):
        seen.append(text)
        return "  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]

    with mock.patch.object(ask_compose._emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9), mock.patch.object(
        ask_compose, "_known_arm", return_value=ask_compose.ARM_M_PLUS
    ):
        script = compose_ask_script(
            repo_root=str(tmp_path), prompt="add a thing", sizing_rel=None, run_id="run-1", session_id=None,
            wrap_stage=wrap, plan_blitz_text=_BLITZ, run_base_sha="a" * 40, **REVIEW_KW, **extra,
        )
    return script, seen


def test_compose_for_a_ue_repo_without_the_plugin_flags_the_skip_once(tmp_path) -> None:
    skips: list = []
    with mock.patch.object(ask_compose, "_ue_docs_checker", return_value=(True, "haiku")), mock.patch.object(
        ue_compose_gate, "installed_plugin_names", return_value=frozenset({"coordinator"})
    ):
        script, seen = _compose(tmp_path, ue_skips=skips)
    assert "game-dev:" not in script and all("game-dev:" not in t for t in seen)
    assert script.count("// ue-gate:") == 1
    assert [s["reason"] for s in skips] == [f"UE reviewer {UE_STAFF_REVIEWER} not installed; skipped"]
    assert set(skips[0]) == {"question", "target", "reason", "remedy"}


def test_compose_for_a_non_ue_repo_flags_nothing(tmp_path) -> None:
    skips: list = []
    script, _ = _compose(tmp_path, ue_skips=skips)
    assert "// ue-gate:" not in script and skips == []


def test_compose_for_a_non_ue_repo_carries_no_game_dev(tmp_path) -> None:
    script, seen = _compose(tmp_path)
    assert "game-dev:" not in script
    assert seen and all("game-dev:" not in t for t in seen)
