
from __future__ import annotations

import json
from pathlib import Path

import pytest

import coordinator_core.hooks.block_ungranted_opus_subagent as opus_gate_mod
import coordinator_core.hooks.block_unenumerated_agent_type as mod


def _patch_opus_gate_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Composition (2026-09-18): `check()` now also delegates to
    `block_ungranted_opus_subagent`, an orthogonal concern (Opus/Fable
    persona-or-grant gating) this module's own test suite predates and does
    not exercise. Tests here that assert on ENUMERATION behavior alone stub
    this leg to a no-op so they are not incidentally coupled to real
    pin-resolution/transcript-resolution state -- that gate has its own
    dedicated test module, `test_block_ungranted_opus_subagent.py`.
    """
    monkeypatch.setattr(opus_gate_mod, "check", lambda payload: None)


@pytest.fixture(autouse=True)
def _sized_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pins every test here to a sized session so `check()` never reads live
    session sizing state; the unsized-dispatch leaf has its own tests."""
    from coordinator_core.session import engine_route_state

    monkeypatch.setattr(engine_route_state, "session_sizing_state", lambda p, s: (True, False))


def _write_policy_yaml(content_root: Path, extra_type: str = "coordinator:executor") -> None:
    policy_dir = content_root / "coordinator"
    policy_dir.mkdir(parents=True, exist_ok=True)
    (policy_dir / "subagent-sandbox-policy.yaml").write_text(
        "report_sidecar:\n"
        f"  - {extra_type}\n"
        "report_type_map:\n"
        f"  {extra_type}: run-report\n"
        "contract_blocks:\n"
        f"  {extra_type}: []\n"
        "dispatch_tier:\n"
        f"  {extra_type}: review-execution\n",
        encoding="utf-8",
    )


def _write_agents_dir(content_root: Path, names: "list[str]") -> None:
    agents_dir = content_root / "coordinator" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        (agents_dir / f"{name}.md").write_text(
            f'---\nname: {name}\ndescription: "test agent"\n---\nbody\n',
            encoding="utf-8",
        )


@pytest.fixture()
def content_root(tmp_path: Path) -> Path:
    root = tmp_path / "coordinator-content-repo"
    _write_policy_yaml(root)
    _write_agents_dir(root, ["executor", "code-reviewer"])
    return root


def _write_agent_md(path: Path, name: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {name}\n---\nbody\n", encoding="utf-8")


@pytest.fixture()
def plugin_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    plugins = home / ".claude" / "plugins"

    _write_agent_md(plugins / "claude-unreal-holodeck" / "game-dev" / "agents" / "staff-game-dev.md", "staff-game-dev")

    _write_agent_md(
        plugins / "cache" / "claude-plugins-official" / "feature-dev" / "abdaf0fadd68" / "agents" / "code-explorer.md",
        "code-explorer",
    )
    _write_agent_md(
        plugins / "cache" / "claude-plugins-official" / "feature-dev" / "0371a29ed35d" / "agents" / "code-explorer.md",
        "code-explorer",
    )

    _write_agent_md(
        plugins / "marketplaces" / "claude-plugins-official" / "plugins" / "agent-sdk-dev" / "agents" / "sdk-reviewer.md",
        "sdk-reviewer",
    )

    manifest_install_root = tmp_path / "manifest-installs" / "project-rag"
    _write_agent_md(manifest_install_root / "plugin" / "agents" / "example-retrieval-repo-researcher.md", "example-retrieval-repo-researcher")
    plugins.mkdir(parents=True, exist_ok=True)
    (plugins / "installed_plugins.json").write_text(
        json.dumps(
            {
                "version": 2,
                "plugins": {
                    "example-retrieval-repo@example-retrieval-repo": [
                        {"scope": "user", "installPath": str(manifest_install_root), "version": "0.1.0"}
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    _write_agent_md(
        plugins / "_pre-refresh-snapshots" / "game-dev" / "agents" / "deleted-ghost.md", "deleted-ghost"
    )

    return home


def _agent_payload(subagent_type: str, name: str = "", prompt: str = "do the thing") -> dict:
    tool_input = {"subagent_type": subagent_type, "prompt": prompt}
    if name:
        tool_input["name"] = name
    return {"tool_name": "Agent", "tool_input": tool_input}


_SCOUT_WARN = {
    "hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "allow",
        "additionalContext": "scout-warn-text",
    }
}


def _scout_at_warn(monkeypatch: pytest.MonkeyPatch, roster: "set[str]") -> None:
    import coordinator_core.hooks.hand_dispatch_deny as ask_mod

    monkeypatch.setattr(ask_mod, "hand_dispatch_deny", lambda payload, subagent_type: _SCOUT_WARN)
    monkeypatch.setattr(mod, "resolve_roster", lambda *a, **k: (roster, None))
    _patch_opus_gate_noop(monkeypatch)


def test_a_warned_scout_dispatch_of_an_unrostered_shape_is_still_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _scout_at_warn(monkeypatch, {"general-purpose"})
    out = mod.check(_agent_payload("coordinator:sizing-scout"))
    assert out["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert "not on the enumerated roster" in out["hookSpecificOutput"]["additionalContext"]


def test_a_warned_scout_dispatch_of_an_opus_ungranted_shape_is_still_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _scout_at_warn(monkeypatch, {"coordinator:sizing-scout"})
    import coordinator_core.hooks.enforce_agent_model_pin as pin_mod

    monkeypatch.setattr(pin_mod, "check", lambda payload: None)
    deny_env = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": "opus not granted"}}
    monkeypatch.setattr(opus_gate_mod, "check", lambda payload: deny_env)
    out = mod.check(_agent_payload("coordinator:sizing-scout"))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert out["hookSpecificOutput"]["permissionDecisionReason"] == "opus not granted"


def test_a_warned_scout_text_survives_when_the_later_legs_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    _scout_at_warn(monkeypatch, {"coordinator:sizing-scout"})
    import coordinator_core.hooks.enforce_agent_model_pin as pin_mod

    monkeypatch.setattr(pin_mod, "check", lambda payload: None)
    out = mod.check(_agent_payload("coordinator:sizing-scout"))
    assert out["hookSpecificOutput"]["additionalContext"] == "scout-warn-text"


def test_a_scout_deny_is_returned_before_the_roster_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    import coordinator_core.hooks.hand_dispatch_deny as ask_mod

    scout_deny = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                         "permissionDecisionReason": "run live"}}
    monkeypatch.setattr(ask_mod, "hand_dispatch_deny", lambda payload, subagent_type: scout_deny)
    monkeypatch.setattr(mod, "resolve_roster", lambda *a, **k: pytest.fail("roster read"))
    assert mod.check(_agent_payload("coordinator:sizing-scout")) is scout_deny


def test_a_top_level_plan_author_is_denied_before_the_roster_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    import coordinator_core.machine_profile as profile_mod

    monkeypatch.setattr(profile_mod, "apply_guard_level", lambda name, env: env)
    monkeypatch.setattr(mod, "resolve_roster", lambda *a, **k: pytest.fail("roster read"))
    out = mod.check(_agent_payload("coordinator:plan-author"))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "Skill(coordinator:plan)" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_a_mise_prep_plan_author_passes_the_planner_leg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod, "resolve_roster", lambda *a, **k: ({"coordinator:plan-author"}, None))
    _patch_opus_gate_noop(monkeypatch)
    import coordinator_core.hooks.enforce_agent_model_pin as pin_mod

    monkeypatch.setattr(pin_mod, "check", lambda payload: None)
    out = mod.check(_agent_payload("coordinator:plan-author", prompt="mise-prep-gate: draft plan"))
    assert out is None


def test_a_warn_level_planner_advisory_survives_the_later_legs(monkeypatch: pytest.MonkeyPatch) -> None:
    import coordinator_core.machine_profile as profile_mod

    warn = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                   "additionalContext": "planner-warn"}}
    monkeypatch.setattr(profile_mod, "apply_guard_level", lambda name, env: warn)
    monkeypatch.setattr(mod, "resolve_roster", lambda *a, **k: ({"coordinator:plan-author"}, None))
    _patch_opus_gate_noop(monkeypatch)
    import coordinator_core.hooks.enforce_agent_model_pin as pin_mod

    monkeypatch.setattr(pin_mod, "check", lambda payload: None)
    out = mod.check(_agent_payload("coordinator:plan-author"))
    assert out["hookSpecificOutput"]["additionalContext"] == "planner-warn"


def test_resolve_roster_unions_all_three_sources(content_root: Path, plugin_home: Path) -> None:
    roster, reason = mod.resolve_roster(content_root=str(content_root), home=str(plugin_home))
    assert reason is None
    assert roster is not None
    assert "coordinator:executor" in roster
    assert "coordinator:code-reviewer" in roster
    assert "Explore" in roster
    assert "Plan" in roster
    assert "general-purpose" in roster
    assert "game-dev:staff-game-dev" in roster
    assert "feature-dev:code-explorer" in roster
    assert "agent-sdk-dev:sdk-reviewer" in roster
    assert "example-retrieval-repo:example-retrieval-repo-researcher" in roster
    assert "game-dev:deleted-ghost" not in roster


def test_repo_style_plugin_leg_alone(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write_agent_md(
        home / ".claude" / "plugins" / "claude-unreal-holodeck" / "holodeck-control" / "agents" / "ue-asset-author.md",
        "ue-asset-author",
    )
    names = mod._repo_style_plugin_roster(home / ".claude" / "plugins")
    assert "example-game-repo-control:ue-asset-author" in names


def test_cache_style_plugin_leg_alone(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write_agent_md(
        home / ".claude" / "plugins" / "cache" / "claude-plugins-official" / "feature-dev" / "abdaf0fadd68" / "agents" / "code-explorer.md",
        "code-explorer",
    )
    names = mod._cache_style_plugin_roster(home / ".claude" / "plugins")
    assert "feature-dev:code-explorer" in names
    assert "abdaf0fadd68:code-explorer" not in names


def test_marketplace_style_plugin_leg_alone(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write_agent_md(
        home / ".claude" / "plugins" / "marketplaces" / "claude-plugins-official" / "plugins" / "agent-sdk-dev" / "agents" / "sdk-reviewer.md",
        "sdk-reviewer",
    )
    names = mod._marketplace_style_plugin_roster(home / ".claude" / "plugins")
    assert "agent-sdk-dev:sdk-reviewer" in names


def test_manifest_style_plugin_leg_with_plugin_subdir_nesting(tmp_path: Path) -> None:
    plugins_root = tmp_path / "home" / ".claude" / "plugins"
    install_root = tmp_path / "manifest-installs" / "project-rag"
    _write_agent_md(install_root / "plugin" / "agents" / "example-retrieval-repo-researcher.md", "example-retrieval-repo-researcher")
    plugins_root.mkdir(parents=True, exist_ok=True)
    (plugins_root / "installed_plugins.json").write_text(
        json.dumps(
            {
                "version": 2,
                "plugins": {
                    "example-retrieval-repo@example-retrieval-repo": [{"scope": "user", "installPath": str(install_root)}]
                },
            }
        ),
        encoding="utf-8",
    )
    names = mod._manifest_style_plugin_roster(plugins_root)
    assert "example-retrieval-repo:example-retrieval-repo-researcher" in names


def test_manifest_style_plugin_leg_malformed_json_degrades_to_empty(tmp_path: Path) -> None:
    plugins_root = tmp_path / "home" / ".claude" / "plugins"
    plugins_root.mkdir(parents=True, exist_ok=True)
    (plugins_root / "installed_plugins.json").write_text("{not valid json", encoding="utf-8")
    assert mod._manifest_style_plugin_roster(plugins_root) == set()


def test_manifest_leg_failure_does_not_blank_filesystem_legs(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugins_root = home / ".claude" / "plugins"
    _write_agent_md(
        plugins_root / "claude-unreal-holodeck" / "game-dev" / "agents" / "staff-game-dev.md",
        "staff-game-dev",
    )
    plugins_root.mkdir(parents=True, exist_ok=True)
    (plugins_root / "installed_plugins.json").write_text("{not valid json", encoding="utf-8")
    names = mod._load_plugin_roster(str(home))
    assert "game-dev:staff-game-dev" in names


def test_resolve_roster_content_root_unresolved_fails_closed() -> None:
    roster, reason = mod.resolve_roster(content_root="", home=None)
    assert roster is None
    assert reason is not None
    assert "MISSING ENTIRELY" in reason
    assert mod._OVERRIDE_MARKER_PREFIX not in reason


def test_resolve_roster_policy_yaml_missing_fails_closed_as_missing(tmp_path: Path) -> None:
    root = tmp_path / "coordinator-content-repo"
    _write_agents_dir(root, ["executor"])
    roster, reason = mod.resolve_roster(content_root=str(root), home=None)
    assert roster is None
    assert "subagent-sandbox-policy.yaml" in reason
    assert "MISSING ENTIRELY" in reason


def test_resolve_roster_policy_yaml_unparseable_fails_closed_as_unparseable(tmp_path: Path) -> None:
    root = tmp_path / "coordinator-content-repo"
    policy_dir = root / "coordinator"
    policy_dir.mkdir(parents=True)
    (policy_dir / "subagent-sandbox-policy.yaml").write_text(
        "report_sidecar: [unterminated\n", encoding="utf-8"
    )
    _write_agents_dir(root, ["executor"])
    roster, reason = mod.resolve_roster(content_root=str(root), home=None)
    assert roster is None
    assert "UNPARSEABLE" in reason
    assert "subagent-sandbox-policy.yaml" in reason


def test_resolve_roster_agents_dir_missing_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "coordinator-content-repo"
    _write_policy_yaml(root)
    roster, reason = mod.resolve_roster(content_root=str(root), home=None)
    assert roster is None
    assert "coordinator" in reason and "agents" in reason
    assert "MISSING ENTIRELY" in reason


# ---------------------------------------------------------------------------
# Mirror-clone layout — content at the root, not nested under `coordinator/`.
#
# A dev clone nests plugin content under `coordinator/`; a marketplace/OSS-
# mirror clone holds it directly at the root. Both roster sources probed only
# the first shape and fail CLOSED, so on a mirror install the guard reported
# "roster source MISSING ENTIRELY (path/install defect)" and refused every
# `coordinator:*` dispatch — including `coordinator:executor`. Reproduced on
# the 2026-09-05 Linux cloud dogfood.
# ---------------------------------------------------------------------------


def _write_mirror_tree(root: Path, extra_type: str = "coordinator:executor") -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "subagent-sandbox-policy.yaml").write_text(
        "report_sidecar:\n"
        f"  - {extra_type}\n"
        "report_type_map:\n"
        f"  {extra_type}: run-report\n"
        "contract_blocks:\n"
        f"  {extra_type}: []\n"
        "dispatch_tier:\n"
        f"  {extra_type}: review-execution\n",
        encoding="utf-8",
    )
    agents_dir = root / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / "executor.md").write_text(
        '---\nname: executor\ndescription: "test agent"\n---\nbody\n', encoding="utf-8"
    )


def test_resolve_roster_reads_a_mirror_clone_holding_content_at_the_root(tmp_path: Path) -> None:
    root = tmp_path / "coordinator-claude"
    _write_mirror_tree(root)
    roster, reason = mod.resolve_roster(content_root=str(root), home=None)
    assert reason is None, f"mirror layout must resolve, not fail closed: {reason}"
    assert roster is not None
    assert "coordinator:executor" in roster


def test_resolve_roster_still_prefers_the_dev_clone_nesting(content_root: Path) -> None:
    roster, reason = mod.resolve_roster(content_root=str(content_root), home=None)
    assert reason is None
    assert roster is not None
    assert "coordinator:executor" in roster


def test_resolve_roster_missing_in_both_shapes_still_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "empty"
    root.mkdir()
    roster, reason = mod.resolve_roster(content_root=str(root), home=None)
    assert roster is None
    assert "MISSING ENTIRELY" in reason
    assert "subagent-sandbox-policy.yaml" in reason


def test_resolve_roster_plugin_dir_absent_degrades_not_fatal(content_root: Path) -> None:
    roster, reason = mod.resolve_roster(content_root=str(content_root), home=None)
    assert reason is None
    assert roster is not None
    assert "coordinator:executor" in roster
    assert "Explore" in roster


def _patch_roster(monkeypatch: pytest.MonkeyPatch, roster, reason=None) -> None:
    def _fake_resolve_roster(*, content_root=None, home=None):
        del content_root, home
        return (roster, reason)

    monkeypatch.setattr(mod, "resolve_roster", _fake_resolve_roster)


def test_named_and_unnamed_invented_type_both_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_roster(monkeypatch, frozenset({"coordinator:executor"}))

    unnamed = mod.check(_agent_payload("hookprobe-invented"))
    named = mod.check(_agent_payload("hookprobe-invented", name="hookprobe-named"))

    assert unnamed is not None
    assert named is not None
    for env in (unnamed, named):
        assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
        assert env["hookSpecificOutput"]["additionalContext"].startswith("Advisory: ")


def test_enumerated_coordinator_type_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_roster(monkeypatch, frozenset({"coordinator:executor"}))
    _patch_opus_gate_noop(monkeypatch)
    assert mod.check(_agent_payload("coordinator:executor")) is None


def test_unreadable_roster_denies_with_ac10_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    reason = (
        "roster source MISSING ENTIRELY (path/install defect): "
        "/fake/coordinator/agents is not a directory. Override (last "
        "resort, clears THIS dispatch only): add a line "
        f"`{mod._OVERRIDE_MARKER_PREFIX} <reason>` to the dispatch prompt."
    )
    _patch_roster(monkeypatch, None, reason)
    envelope = mod.check(_agent_payload("coordinator:executor"))
    assert envelope is not None
    reason_text = envelope["hookSpecificOutput"]["additionalContext"]
    assert "MISSING ENTIRELY" in reason_text
    assert mod._OVERRIDE_MARKER_PREFIX in reason_text


def test_unreadable_roster_reason_distinguishes_missing_vs_unparseable() -> None:
    missing_reason = None
    unparseable_reason = None
    try:
        raise mod._RosterError("roster source MISSING ENTIRELY (path/install defect): x")
    except mod._RosterError as exc:
        missing_reason = exc.reason
    try:
        raise mod._RosterError(
            "roster source present but UNPARSEABLE (peer-repo edit in flight?): x"
        )
    except mod._RosterError as exc:
        unparseable_reason = exc.reason
    assert "MISSING ENTIRELY" in missing_reason
    assert "UNPARSEABLE" in unparseable_reason
    assert missing_reason != unparseable_reason


def test_override_marker_suppresses_deny(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_roster(monkeypatch, frozenset({"coordinator:executor"}))
    prompt = (
        "Do the task.\n"
        f"{mod._OVERRIDE_MARKER_PREFIX} testing the escape hatch\n"
    )
    payload = _agent_payload("hookprobe-invented", prompt=prompt)
    assert mod.check(payload) is None


def test_override_marker_with_empty_reason_does_not_suppress(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_roster(monkeypatch, frozenset({"coordinator:executor"}))
    prompt = f"Do the task.\n{mod._OVERRIDE_MARKER_PREFIX}\n"
    payload = _agent_payload("hookprobe-invented", prompt=prompt)
    envelope = mod.check(payload)
    assert envelope is not None
    assert envelope["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert envelope["hookSpecificOutput"]["additionalContext"].startswith("Advisory: ")


def test_named_and_unnamed_fork_type_both_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_roster(monkeypatch, frozenset({"coordinator:executor"}) | mod._HARNESS_BUILTIN_TYPES)
    _patch_opus_gate_noop(monkeypatch)

    unnamed = mod.check(_agent_payload("fork"))
    named = mod.check(_agent_payload("fork", name="fork-named"))

    assert unnamed is None
    assert named is None


def test_fork_is_harness_owned_not_filesystem_derivable(content_root: Path, plugin_home: Path) -> None:
    """Pins that `fork` is carried ONLY by `_HARNESS_BUILTIN_TYPES` and never
    by any of the three filesystem-derived roster legs. A failure here means
    someone assumed the filesystem legs (policy YAML, coordinator/agents/*.md,
    or ~/.claude/plugins/**/agents/*.md) cover `fork` -- they cannot, because
    `fork` is a harness dispatch shape with no agent-definition file anywhere
    on disk, not an omission from any of those trees.
    """
    assert "fork" in mod._HARNESS_BUILTIN_TYPES

    policy_roster = mod._load_policy_roster(str(content_root))
    agents_roster = mod._load_agents_roster(str(content_root))
    plugin_roster = mod._load_plugin_roster(str(plugin_home))

    assert "fork" not in policy_roster
    assert "fork" not in agents_roster
    assert "fork" not in plugin_roster


def test_workflow_subagent_is_harness_owned_not_filesystem_derivable(
    content_root: Path, plugin_home: Path
) -> None:
    """Pins `workflow-subagent` -- the identity of an agent a Workflow script
    spawns without an `agentType` -- to `_HARNESS_BUILTIN_TYPES`. No
    filesystem leg can carry it, so dropping it from the constant takes it
    off the roster and confines every such workflow agent's Bash.
    """
    assert "workflow-subagent" in mod._HARNESS_BUILTIN_TYPES

    assert "workflow-subagent" not in mod._load_policy_roster(str(content_root))
    assert "workflow-subagent" not in mod._load_agents_roster(str(content_root))
    assert "workflow-subagent" not in mod._load_plugin_roster(str(plugin_home))


def test_non_agent_tool_name_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_roster(monkeypatch, frozenset())
    payload = {"tool_name": "Bash", "tool_input": {"subagent_type": "invented"}}
    assert mod.check(payload) is None


def test_absent_subagent_type_resolves_to_harness_default(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_roster(monkeypatch, mod._HARNESS_BUILTIN_TYPES)
    seen = []
    monkeypatch.setattr(opus_gate_mod, "check", lambda payload: seen.append(payload) or None)
    payload = {"tool_name": "Agent", "tool_input": {"prompt": "no type given"}}
    assert mod.check(payload) is None
    assert seen == [payload]
    assert mod.resolve_subagent_type(payload["tool_input"]) == "general-purpose"


def test_fixture_roster_allows_harness_builtins_and_regression_plugin_types(
    content_root: Path, plugin_home: Path
) -> None:
    roster, reason = mod.resolve_roster(content_root=str(content_root), home=str(plugin_home))
    assert reason is None, reason
    assert roster is not None
    for expected in ("Explore", "Plan", "general-purpose"):
        assert expected in roster, f"{expected!r} missing from roster — three-source union regressed"
    assert "example-retrieval-repo:example-retrieval-repo-researcher" in roster
    assert "feature-dev:code-explorer" in roster


def test_fixture_roster_allows_via_check_not_just_resolve_roster(
    monkeypatch: pytest.MonkeyPatch, content_root: Path, plugin_home: Path
) -> None:
    monkeypatch.setattr(mod, "read_content_root", lambda: str(content_root))
    monkeypatch.setattr(mod, "_home_dir", lambda: str(plugin_home))
    _patch_opus_gate_noop(monkeypatch)
    for subagent_type in (
        "Explore",
        "Plan",
        "general-purpose",
        "example-retrieval-repo:example-retrieval-repo-researcher",
        "feature-dev:code-explorer",
    ):
        envelope = mod.check(_agent_payload(subagent_type))
        # An unpinned type may carry an allow-with-advisory envelope; nothing else.
        decision = (envelope or {}).get("hookSpecificOutput", {}).get("permissionDecision")
        assert envelope is None or decision == "allow", (
            f"check() emitted {envelope!r} for enumerated type {subagent_type!r}"
        )


def _plugin_agent(root: Path, rel: str, body: str) -> Path:
    path = root / ".claude" / "plugins" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def test_plugin_agent_model_reads_the_manifest_install_path(tmp_path: Path) -> None:
    install = tmp_path / "elsewhere" / "game-dev"
    path = install / "agents" / "staff-game-dev.md"
    path.parent.mkdir(parents=True)
    path.write_text("---\nmodel: opus\n---\n", encoding="utf-8")
    plugins = tmp_path / ".claude" / "plugins"
    plugins.mkdir(parents=True)
    (plugins / "installed_plugins.json").write_text(
        json.dumps({"plugins": {"game-dev@m": [{"installPath": str(install)}]}}), encoding="utf-8"
    )
    assert mod.plugin_agent_model("game-dev:staff-game-dev", home=tmp_path) == ("opus", path)


def test_plugin_agent_model_skips_a_pre_refresh_snapshot(tmp_path: Path) -> None:
    _plugin_agent(tmp_path, "_pre-refresh-snapshots/game-dev/agents/staff-game-dev.md", "---\nmodel: opus\n---\n")
    model, path = mod.plugin_agent_model("game-dev:staff-game-dev", home=tmp_path)
    assert model is None
    assert path == tmp_path / ".claude" / "plugins" / "game-dev" / "agents" / "staff-game-dev.md"


@pytest.mark.parametrize("agent_type", ["no-colon", ":stem", "plugin:", "a/b:c", r"a:..\c"])
def test_plugin_agent_model_rejects_malformed_types(tmp_path: Path, agent_type: str) -> None:
    assert mod.plugin_agent_model(agent_type, home=tmp_path) == (None, None)


def test_roster_load_failure_reasons_carry_no_machine_absolute_path_under_quarantined_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quarantine = tmp_path / "home-quarantine0"
    quarantine.mkdir()
    monkeypatch.setenv("HOME", str(quarantine))
    monkeypatch.setenv("USERPROFILE", str(quarantine))
    root = quarantine / ".coordinator-claude-settings" / "stub-root"
    root.mkdir(parents=True)

    reasons = [mod.resolve_roster(content_root=str(root), home=str(quarantine))[1]]
    _write_agents_dir(root, ["executor"])
    reasons.append(mod.resolve_roster(content_root=str(root), home=str(quarantine))[1])
    (root / "coordinator" / "subagent-sandbox-policy.yaml").write_text("[x\n", encoding="utf-8")
    reasons.append(mod.resolve_roster(content_root=str(root), home=str(quarantine))[1])
    (root / "coordinator" / "subagent-sandbox-policy.yaml").write_text("- a\n", encoding="utf-8")
    reasons.append(mod.resolve_roster(content_root=str(root), home=str(quarantine))[1])
    (root / "coordinator" / "subagent-sandbox-policy.yaml").unlink()
    (root / "coordinator" / "subagent-sandbox-policy.yaml").mkdir()
    reasons.append(mod.resolve_roster(content_root=str(root), home=str(quarantine))[1])

    for reason in reasons:
        assert reason is not None
        assert str(quarantine) not in reason and str(tmp_path) not in reason
        assert "subagent-sandbox-policy.yaml" in reason


def _count_yaml_parses(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []
    real = mod.yaml.safe_load

    def counting(stream):
        calls.append(1)
        return real(stream)

    monkeypatch.setattr(mod.yaml, "safe_load", counting)
    return calls


def test_a_repeat_roster_resolve_parses_no_yaml_and_still_sees_an_edit(
    content_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod._FRONTMATTER_CACHE.clear()
    mod._POLICY_ROSTER_CACHE.clear()
    calls = _count_yaml_parses(monkeypatch)

    first, _ = mod.resolve_roster(content_root=str(content_root), home=None)
    cold = len(calls)
    assert cold > 0
    for _ in range(3):
        again, _ = mod.resolve_roster(content_root=str(content_root), home=None)
        assert again == first
    assert len(calls) == cold

    new_agent = content_root / "coordinator" / "agents" / "late-addition.md"
    _write_agent_md(new_agent, "late-addition")
    edited, _ = mod.resolve_roster(content_root=str(content_root), home=None)
    assert "coordinator:late-addition" in edited
    assert len(calls) == cold + 1

    executor_md = content_root / "coordinator" / "agents" / "executor.md"
    executor_md.write_text("---\nname: renamed-executor\n---\nbody longer\n", encoding="utf-8")
    renamed, _ = mod.resolve_roster(content_root=str(content_root), home=None)
    assert "coordinator:renamed-executor" in renamed


@pytest.mark.parametrize("subagent_type", ["general-purpose", "claude", "Explore"])
def test_composed_check_rewrites_unmodeled_builtin_on_opus_parent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, subagent_type: str
) -> None:
    """Builtin type, no model, parent model read from the transcript: rewritten, never denied."""
    monkeypatch.setattr(mod, "resolve_roster", lambda **_: (mod._HARNESS_BUILTIN_TYPES, None))
    monkeypatch.setattr(opus_gate_mod, "resolve_model_pins", lambda **_: ({}, None))
    import coordinator_core.hooks.enforce_agent_model_pin as pin_mod

    monkeypatch.setattr(pin_mod, "resolve_model_pins", lambda **_: ({}, None))
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-5[1m]"}}) + "\n",
        encoding="utf-8",
    )
    tool_input = {"subagent_type": subagent_type, "prompt": "map the landmarks", "description": "x"}
    payload = {"tool_name": "Agent", "tool_input": tool_input, "transcript_path": str(transcript)}

    hso = mod.check(payload)["hookSpecificOutput"]

    assert "permissionDecision" not in hso
    assert hso["updatedInput"] == {**tool_input, "model": "sonnet"}


def _plugin_stem_agent(home: Path, plugin: str, stem: str) -> None:
    agents = home / ".claude" / "plugins" / plugin / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / f"{stem}.md").write_text("---\nname: x\n---\n", encoding="utf-8")


def test_plugin_qualified_candidates_lists_every_plugin_holding_the_stem(tmp_path):
    _plugin_stem_agent(tmp_path, "zeta", "likeness")
    _plugin_stem_agent(tmp_path, "alpha", "likeness")
    _plugin_stem_agent(tmp_path, "alpha", "other")
    assert mod.plugin_qualified_candidates("likeness", home=str(tmp_path)) == [
        "alpha:likeness",
        "zeta:likeness",
    ]


def test_plugin_qualified_candidates_is_empty_for_unknown_qualified_or_homeless(tmp_path):
    _plugin_stem_agent(tmp_path, "alpha", "likeness")
    assert mod.plugin_qualified_candidates("missing", home=str(tmp_path)) == []
    assert mod.plugin_qualified_candidates("alpha:likeness", home=str(tmp_path)) == []
    assert mod.plugin_qualified_candidates("likeness", home=None) == []


def test_lazy_agent_definitions_match_the_installed_catalog(plugin_home, content_root, tmp_path):
    plugins = plugin_home / ".claude" / "plugins"
    manifest_agents = tmp_path / "manifest-installs" / "project-rag" / "plugin" / "agents"
    repo_agents = plugins / "external-repo" / "project-rag" / "agents"
    _write_agent_md(repo_agents / "example-retrieval-repo-researcher.md", "lower-precedence")
    _write_agent_md(repo_agents / "fallback.md", "fallback")
    _write_agent_md(manifest_agents / "fallback.md", "unparseable")
    (manifest_agents / "fallback.md").write_text("---\nname: [broken\n---\n", encoding="utf-8")
    _write_agent_md(plugins / "external-repo" / "coordinator" / "agents" / "alias.md", "plugin-collision")
    _write_agent_md(content_root / "coordinator" / "agents" / "different-filename.md", "alias")

    options = {"home": str(plugin_home), "content_root": str(content_root)}
    exhaustive = mod.scan_agent_definitions(**options)
    lookup = mod.AgentDefinitionLookup(**options)
    installed = mod._load_plugin_roster(str(plugin_home)) | exhaustive.keys()
    assert {key: lookup.get(key) for key in installed} == {key: exhaustive.get(key) for key in installed}
    assert lookup.get("example-retrieval-repo:example-retrieval-repo-researcher")["name"] == "example-retrieval-repo-researcher"
    assert lookup.get("example-retrieval-repo:fallback")["name"] == "fallback"
    assert lookup.get("coordinator:alias")["name"] == "alias"
    assert lookup.get("uninstalled:missing") is None


def test_compose_only_reads_frontmatter_for_requested_plugin_keys(plugin_home, content_root, monkeypatch):
    from coordinator_core.ops.dispatch_emit import agent_route

    monkeypatch.setattr(mod, "_home_dir", lambda: str(plugin_home))
    monkeypatch.setattr(mod, "read_content_root", lambda: str(content_root))
    read_frontmatter = mod._frontmatter_of
    parsed = []

    def record(path):
        parsed.append(path.stem)
        return read_frontmatter(path)

    monkeypatch.setattr(mod, "_frontmatter_of", record)

    @agent_route.with_compose_definitions
    def compose():
        assert agent_route._Definitions().get("game-dev:staff-game-dev")["name"] == "staff-game-dev"
        assert agent_route._Definitions().get("game-dev:missing") is None
        assert agent_route._Definitions().get("game-dev:staff-game-dev")["name"] == "staff-game-dev"
        assert agent_route._Definitions().get("agent-sdk-dev:sdk-reviewer")["name"] == "sdk-reviewer"
        return ""

    compose()
    assert parsed == ["staff-game-dev", "sdk-reviewer"]
    compose()
    assert parsed == ["staff-game-dev", "sdk-reviewer"] * 2


def test_is_harness_builtin_type():
    assert mod.is_harness_builtin_type("general-purpose")
    assert not mod.is_harness_builtin_type("likeness")


def _stale_cache_and_source(home: Path, *, source_version: str, directory: bool) -> "tuple[Path, Path]":
    plugins = home / ".claude" / "plugins"
    cache = plugins / "cache" / "mkt" / "rag-ue" / "0.1.0" / "agents" / "belt.md"
    cache.parent.mkdir(parents=True)
    cache.write_text("---\nmodel: sonnet\n---\nSTALE CACHE TEXT\n", encoding="utf-8")
    if directory:
        source_root = home / "checkout" / "rag-ue"
    else:
        source_root = plugins / "marketplaces" / "mkt" / "plugins" / "rag-ue"
    source = source_root / "agents" / "belt.md"
    source.parent.mkdir(parents=True)
    source.write_text("---\nmodel: opus\n---\nCURRENT SOURCE TEXT\n", encoding="utf-8")
    (source_root / ".claude-plugin").mkdir()
    (source_root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "rag-ue", "version": source_version}), encoding="utf-8"
    )
    installed = {"rag-ue@mkt": [{"installPath": str(cache.parent.parent), "version": "0.1.0"}]}
    (plugins / "installed_plugins.json").write_text(json.dumps({"version": 2, "plugins": installed}), encoding="utf-8")
    if directory:
        known = {"mkt": {"source": {"source": "directory", "path": str(source_root)}, "installLocation": str(source_root)}}
        (plugins / "known_marketplaces.json").write_text(json.dumps(known), encoding="utf-8")
    return cache, source


@pytest.mark.parametrize("directory", [False, True])
def test_a_stale_cache_never_beats_a_newer_source_checkout(tmp_path: Path, directory: bool) -> None:
    cache, source = _stale_cache_and_source(tmp_path, source_version="0.2.0", directory=directory)
    assert mod.plugin_agent_model("rag-ue:belt", home=tmp_path) == ("opus", source)
    resolved = mod.resolve_plugin_agent("rag-ue:belt", home=tmp_path)
    assert resolved.path == source
    assert resolved.version == "0.2.0"
    assert resolved.superseded_path == cache
    assert resolved.superseded_version == "0.1.0"
    assert "claude plugin update rag-ue" in (resolved.refresh_remedy or "")


def test_a_cache_not_older_than_its_source_is_still_chosen(tmp_path: Path) -> None:
    cache, _ = _stale_cache_and_source(tmp_path, source_version="0.1.0", directory=False)
    resolved = mod.resolve_plugin_agent("rag-ue:belt", home=tmp_path)
    assert resolved.path == cache
    assert resolved.version == "0.1.0"
    assert resolved.superseded_path is None
    assert resolved.refresh_remedy is None


def test_an_unparseable_source_version_does_not_displace_the_cache(tmp_path: Path) -> None:
    cache, _ = _stale_cache_and_source(tmp_path, source_version="e599fbcef8b3", directory=False)
    assert mod.resolve_plugin_agent("rag-ue:belt", home=tmp_path).path == cache


def test_a_hash_versioned_cache_is_not_displaced_by_a_newer_source(tmp_path: Path) -> None:
    cache, _ = _stale_cache_and_source(tmp_path, source_version="0.2.0", directory=False)
    hashed = cache.parent.parent.parent / "e599fbcef8b3"
    cache.parent.parent.rename(hashed)
    installed = {"rag-ue@mkt": [{"installPath": str(hashed), "version": "e599fbcef8b3"}]}
    (tmp_path / ".claude" / "plugins" / "installed_plugins.json").write_text(
        json.dumps({"version": 2, "plugins": installed}), encoding="utf-8"
    )
    resolved = mod.resolve_plugin_agent("rag-ue:belt", home=tmp_path)
    assert resolved.path == hashed / "agents" / "belt.md"
    assert resolved.superseded_path is None
    assert resolved.refresh_remedy is None
