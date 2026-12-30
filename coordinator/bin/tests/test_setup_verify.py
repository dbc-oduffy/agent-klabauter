"""test_setup_verify — pytest tests for coordinator/bin/setup-verify.py.

Spec backlink: coordinator-content-repo coordinator/skills/setup/SKILL.md (Steps 1, 3, 4, 6
  Probes 2/3) — this CLI is the ported destination for that skill's genuine
  imperative bash logic (layout detection, visited-set init, paired-flag
  validation, hooks.json presence check, SKILL.md frontmatter parse,
  settings.json enabledPlugins membership check).

Coverage: one test per subcommand's PASS and FAIL/edge branches, plus the
visited-init stale-cleanup path (a file older than 60 minutes must be deleted;
a fresh file must survive).
"""
from __future__ import annotations

import importlib.util
import json
import os
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_BIN_DIR = Path(__file__).parent.parent


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "setup_verify",
        _BIN_DIR / "setup-verify.py",
    )
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


_mod = _load_module()
_real_doe_tree_from_evidence = _mod._doe_tree_from_evidence


@pytest.fixture(autouse=True)
def _no_ambient_doe_tree(monkeypatch) -> None:
    """Launcher-delivery evidence is box state; default it off so tests are hermetic."""
    monkeypatch.setattr(_mod, "_doe_tree_from_evidence", lambda: None)


def test_doe_tree_wrapper_delegates_to_shared_predicate(tmp_path: Path, monkeypatch) -> None:
    """The wrapper reaches the real installer predicate, not just its None fallback."""
    monkeypatch.syspath_prepend(str(_BIN_DIR.parent / "lib" / "install"))
    import coordinator_install
    monkeypatch.setattr(coordinator_install, "doe_tree_from_evidence", lambda: tmp_path)
    assert _real_doe_tree_from_evidence() == tmp_path


# ---------------------------------------------------------------------------
# layout
# ---------------------------------------------------------------------------

def test_layout_flat_detected(tmp_path: Path, capsys) -> None:
    (tmp_path / "docs" / "install").mkdir(parents=True)
    (tmp_path / "docs" / "install" / "AGENT.md").write_text("x")
    (tmp_path / "docs" / "install" / "agent-install-manifest.json").write_text("{}")

    ns = _mod.build_parser().parse_args(["layout", "--plugin-root", str(tmp_path)])
    rc = ns.func(ns)
    out = capsys.readouterr().out

    assert rc == 0
    assert "Layout: flat" in out


def test_layout_nested_when_no_flat_agent_md(tmp_path: Path, capsys) -> None:
    (tmp_path / "docs" / "install").mkdir(parents=True)
    (tmp_path / "docs" / "install" / "agent-install-manifest.json").write_text("{}")

    ns = _mod.build_parser().parse_args(["layout", "--plugin-root", str(tmp_path)])
    rc = ns.func(ns)
    out = capsys.readouterr().out

    assert rc == 0
    assert "Layout: nested" in out


def test_layout_missing_manifest_exits_1(tmp_path: Path, capsys) -> None:
    ns = _mod.build_parser().parse_args(["layout", "--plugin-root", str(tmp_path)])
    rc = ns.func(ns)
    err = capsys.readouterr().err

    assert rc == 1
    assert "Manifest not found" in err


# ---------------------------------------------------------------------------
# visited-init
# ---------------------------------------------------------------------------

def test_visited_init_creates_file_with_empty_visited(tmp_path: Path, capsys) -> None:
    ns = _mod.build_parser().parse_args(["visited-init", "--settings-home", str(tmp_path)])
    rc = ns.func(ns)
    out = capsys.readouterr().out

    assert rc == 0
    assert "Session ID:" in out
    assert "Visited-set:" in out

    visited_dir = tmp_path / "coordinator-claude"
    files = list(visited_dir.glob("chain-walk-*.json"))
    assert len(files) == 1

    data = json.loads(files[0].read_text())
    assert data["visited"] == []
    assert "started_at" in data

    # Three-way identity check: the session id must agree across the
    # printed stdout line, the payload's `session_id` field, and the
    # `chain-walk-<sid>.json` filename -- a broken identity thread between
    # any two of these would previously pass under a bare "in data" check.
    stdout_sid = next(
        line.split("Session ID:", 1)[1].strip()
        for line in out.splitlines()
        if "Session ID:" in line
    )
    filename_sid = files[0].stem.removeprefix("chain-walk-")
    assert data["session_id"] == stdout_sid == filename_sid


def test_visited_init_deletes_stale_files(tmp_path: Path) -> None:
    visited_dir = tmp_path / "coordinator-claude"
    visited_dir.mkdir(parents=True)

    stale = visited_dir / "chain-walk-stale.json"
    stale.write_text("{}")
    # Backdate mtime beyond the 60-minute cutoff.
    old_time = time.time() - (61 * 60)
    os.utime(stale, (old_time, old_time))

    fresh = visited_dir / "chain-walk-fresh.json"
    fresh.write_text("{}")

    ns = _mod.build_parser().parse_args(["visited-init", "--settings-home", str(tmp_path)])
    ns.func(ns)

    assert not stale.exists()
    assert fresh.exists()


# ---------------------------------------------------------------------------
# check-override-flags
# ---------------------------------------------------------------------------

def test_override_flags_both_present_ok() -> None:
    rc = _mod.main(["check-override-flags", "--", "--skip-dep-check", "--accept-missing-deps-risk"])
    assert rc == 0


def test_override_flags_neither_present_ok() -> None:
    rc = _mod.main(["check-override-flags", "--", "--check"])
    assert rc == 0


def test_override_flags_only_skip_exits_93(capsys) -> None:
    rc = _mod.main(["check-override-flags", "--", "--skip-dep-check"])
    err = capsys.readouterr().err
    assert rc == 93
    assert "must be passed together" in err


def test_override_flags_only_risk_exits_93(capsys) -> None:
    rc = _mod.main(["check-override-flags", "--", "--accept-missing-deps-risk"])
    assert rc == 93


# ---------------------------------------------------------------------------
# check-hooks
# ---------------------------------------------------------------------------

def _make_plugin_root_with_hooks(tmp_path: Path, hook_rel_paths: list[str], write_files: list[str]) -> Path:
    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir(parents=True)
    hooks_json = {
        "hooks": {
            "PreToolUse": [
                {"matcher": "Bash", "hooks": [
                    {"type": "command", "command": f"${{CLAUDE_PLUGIN_ROOT}}/hooks/{p}"}
                    for p in hook_rel_paths
                ]}
            ]
        }
    }
    (hooks_dir / "hooks.json").write_text(json.dumps(hooks_json))
    for f in write_files:
        (hooks_dir / f).write_text("#!/usr/bin/env bash\n")
    return tmp_path


def test_check_hooks_all_present_passes(tmp_path: Path, capsys) -> None:
    _make_plugin_root_with_hooks(tmp_path, ["a.sh", "b.sh"], ["a.sh", "b.sh"])
    ns = _mod.build_parser().parse_args(["check-hooks", "--plugin-root", str(tmp_path)])
    rc = ns.func(ns)
    out = capsys.readouterr().out
    assert rc == 0
    assert "PASS" in out


def _make_plugin_root_with_bootstrap_exec_hooks(
    tmp_path: Path, hook_rel_paths: list[str], write_files: list[str]
) -> Path:
    """hooks.json in the BOOTSTRAP-EXEC shape: `command` is the bare interpreter
    and the real script path rides in `args[]`.

    This is the shape coordinator-content-repo's hooks.json actually carries. Scanning
    `command` alone matched zero of its 27 entries on machine-b 2026-08-17 and
    the probe reported "verified nothing" — a second forever-blind pass, arriving
    through a different door than the extension-alternation one the module's
    negative-spec already guards.
    """
    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir(parents=True)
    hooks_json = {
        "hooks": {
            "PreToolUse": [
                {"matcher": "Bash", "hooks": [
                    {
                        "type": "command",
                        "command": "python3",
                        "args": [
                            "-c",
                            "import os,sys;b=sys.argv.pop();exec(open(b).read())",
                            f"${{CLAUDE_PLUGIN_ROOT}}/hooks/{p}",
                        ],
                    }
                    for p in hook_rel_paths
                ]}
            ]
        }
    }
    (hooks_dir / "hooks.json").write_text(json.dumps(hooks_json))
    for f in write_files:
        (hooks_dir / f).write_text("# hook\n")
    return tmp_path


def test_check_hooks_sees_paths_carried_in_args_not_command(tmp_path: Path, capsys) -> None:
    """Regression: the probe must not go blind when the script path lives in
    `args[]` and `command` is the bare interpreter."""
    _make_plugin_root_with_bootstrap_exec_hooks(
        tmp_path, ["scripts/a.py", "scripts/b.py"], []
    )
    (tmp_path / "hooks" / "scripts").mkdir(parents=True)
    (tmp_path / "hooks" / "scripts" / "a.py").write_text("# hook\n")
    (tmp_path / "hooks" / "scripts" / "b.py").write_text("# hook\n")
    ns = _mod.build_parser().parse_args(["check-hooks", "--plugin-root", str(tmp_path)])
    rc = ns.func(ns)
    out = capsys.readouterr().out
    assert rc == 0
    assert "2 coordinator-owned hook file(s)" in out


def test_check_hooks_args_shape_still_detects_missing_file(tmp_path: Path, capsys) -> None:
    """The args[]-scanning path must still FAIL on a registered-but-absent hook —
    seeing the paths is only useful if the existence check still bites."""
    _make_plugin_root_with_bootstrap_exec_hooks(tmp_path, ["scripts/gone.py"], [])
    (tmp_path / "hooks" / "scripts").mkdir(parents=True)
    ns = _mod.build_parser().parse_args(["check-hooks", "--plugin-root", str(tmp_path)])
    rc = ns.func(ns)
    err = capsys.readouterr().err
    assert rc == 1
    assert "gone.py" in err


def test_settings_membership_passes_on_launcher_delivery(tmp_path: Path, capsys, monkeypatch) -> None:
    """DoE-tree evidence (launcher delivery) counts as enabled without --plugin-dir."""
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"enabledPlugins": {"other@thing": True}}))
    monkeypatch.setattr(_mod, "_doe_tree_from_evidence", lambda: tmp_path)
    ns = _mod.build_parser().parse_args(["check-settings-membership", "--settings", str(settings)])
    rc = ns.func(ns)
    cap = capsys.readouterr()
    assert rc == 0
    assert cap.out.startswith("PASS")
    assert "WARN" not in cap.err


def test_settings_membership_passes_when_live_resolved(tmp_path: Path, capsys) -> None:
    """Probe 1 passes an install Probe 0 passes as live-resolved."""
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"enabledPlugins": {"other@thing": True}}))
    source = _make_live_resolved_source(
        tmp_path / "src", with_manifest=True, with_commands=True, with_hooks=False
    )
    ns = _mod.build_parser().parse_args(
        ["check-settings-membership", "--settings", str(settings),
         "--plugin-dir", str(source)]
    )
    rc = ns.func(ns)
    cap = capsys.readouterr()
    assert rc == 0
    assert cap.out.startswith("PASS")
    assert "live-resolved" in cap.out
    assert "WARN" not in cap.err


def test_settings_membership_still_fails_without_live_resolved_evidence(
    tmp_path: Path, capsys
) -> None:
    """The degrade is evidence-gated, not a blanket softening: a --plugin-dir
    with no manifest must still FAIL."""
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"enabledPlugins": {"other@thing": True}}))
    source = _make_live_resolved_source(
        tmp_path / "src", with_manifest=False, with_commands=True, with_hooks=False
    )
    ns = _mod.build_parser().parse_args(
        ["check-settings-membership", "--settings", str(settings),
         "--plugin-dir", str(source)]
    )
    rc = ns.func(ns)
    assert rc == 1


def test_check_hooks_missing_fails(tmp_path: Path, capsys) -> None:
    _make_plugin_root_with_hooks(tmp_path, ["a.sh", "missing.sh"], ["a.sh"])
    ns = _mod.build_parser().parse_args(["check-hooks", "--plugin-root", str(tmp_path)])
    rc = ns.func(ns)
    err = capsys.readouterr().err
    assert rc == 1
    assert "FAIL" in err
    assert "missing.sh" in err


def test_check_hooks_no_hooks_json_warns(tmp_path: Path, capsys) -> None:
    ns = _mod.build_parser().parse_args(["check-hooks", "--plugin-root", str(tmp_path)])
    rc = ns.func(ns)
    err = capsys.readouterr().err
    assert rc == 0
    assert "WARN" in err


# ---------------------------------------------------------------------------
# check-skill-description
# ---------------------------------------------------------------------------

def test_skill_description_pass(tmp_path: Path, capsys) -> None:
    skill = tmp_path / "SKILL.md"
    skill.write_text('---\nname: setup\ndescription: "some trigger phrases here"\n---\n\nbody')
    ns = _mod.build_parser().parse_args(["check-skill-description", "--skill-file", str(skill)])
    rc = ns.func(ns)
    out = capsys.readouterr().out
    assert rc == 0
    assert "PASS" in out


def test_skill_description_missing_field_fails(tmp_path: Path, capsys) -> None:
    skill = tmp_path / "SKILL.md"
    skill.write_text("---\nname: setup\n---\n\nbody")
    ns = _mod.build_parser().parse_args(["check-skill-description", "--skill-file", str(skill)])
    rc = ns.func(ns)
    out = capsys.readouterr().out
    assert rc == 1
    assert "FAIL" in out


def test_skill_description_missing_file_fails(tmp_path: Path, capsys) -> None:
    skill = tmp_path / "does-not-exist.md"
    ns = _mod.build_parser().parse_args(["check-skill-description", "--skill-file", str(skill)])
    rc = ns.func(ns)
    err = capsys.readouterr().err
    assert rc == 1
    assert "FAIL" in err


# ---------------------------------------------------------------------------
# check-settings-membership
# ---------------------------------------------------------------------------

def test_settings_membership_pass(tmp_path: Path, capsys) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"enabledPlugins": ["coordinator-claude@1.0.0"]}))
    ns = _mod.build_parser().parse_args(["check-settings-membership", "--settings", str(settings)])
    rc = ns.func(ns)
    out = capsys.readouterr().out
    assert rc == 0
    assert "PASS" in out


def test_settings_membership_fail(tmp_path: Path, capsys) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"enabledPlugins": ["some-other-plugin@1.0.0"]}))
    ns = _mod.build_parser().parse_args(["check-settings-membership", "--settings", str(settings)])
    rc = ns.func(ns)
    out = capsys.readouterr().out
    assert rc == 1
    assert "FAIL" in out


def test_settings_membership_missing_file_warns(tmp_path: Path, capsys) -> None:
    settings = tmp_path / "does-not-exist.json"
    ns = _mod.build_parser().parse_args(["check-settings-membership", "--settings", str(settings)])
    rc = ns.func(ns)
    err = capsys.readouterr().err
    assert rc == 0
    assert "WARN" in err


# ---------------------------------------------------------------------------
# check-plugin-registered
# ---------------------------------------------------------------------------

def _write_installed_plugins(path: Path, keys: list[str]) -> None:
    path.write_text(json.dumps({
        "version": 2,
        "plugins": {k: [{"scope": "user"}] for k in keys},
    }))


def _write_known_marketplaces(path: Path, names: list[str]) -> None:
    path.write_text(json.dumps({
        n: {"source": {"source": "directory", "path": "/tmp/x"}, "installLocation": "/tmp/x"}
        for n in names
    }))


def test_plugin_registered_pass_when_in_both(tmp_path: Path, capsys) -> None:
    installed = tmp_path / "installed_plugins.json"
    known = tmp_path / "known_marketplaces.json"
    _write_installed_plugins(installed, ["project-rag@project-rag"])
    _write_known_marketplaces(known, ["project-rag"])

    ns = _mod.build_parser().parse_args([
        "check-plugin-registered",
        "--plugin", "project-rag",
        "--marketplace", "project-rag",
        "--installed-plugins", str(installed),
        "--known-marketplaces", str(known),
    ])
    rc = ns.func(ns)
    out = capsys.readouterr().out
    assert rc == 0
    assert "PASS" in out


def test_plugin_registered_fails_when_missing_from_installed_plugins(tmp_path: Path, capsys) -> None:
    installed = tmp_path / "installed_plugins.json"
    known = tmp_path / "known_marketplaces.json"
    _write_installed_plugins(installed, ["some-other@example-retrieval-repo"])
    _write_known_marketplaces(known, ["project-rag"])

    ns = _mod.build_parser().parse_args([
        "check-plugin-registered",
        "--plugin", "project-rag",
        "--marketplace", "project-rag",
        "--installed-plugins", str(installed),
        "--known-marketplaces", str(known),
    ])
    rc = ns.func(ns)
    err = capsys.readouterr().err
    assert rc == 1
    assert "FAIL" in err
    assert "claude plugin marketplace add example-retrieval-repo" in err
    assert "claude plugin install project-rag@project-rag" in err


def test_plugin_registered_fails_when_missing_from_known_marketplaces(tmp_path: Path, capsys) -> None:
    installed = tmp_path / "installed_plugins.json"
    known = tmp_path / "known_marketplaces.json"
    _write_installed_plugins(installed, ["project-rag@project-rag"])
    _write_known_marketplaces(known, ["some-other-marketplace"])

    ns = _mod.build_parser().parse_args([
        "check-plugin-registered",
        "--plugin", "project-rag",
        "--marketplace", "project-rag",
        "--installed-plugins", str(installed),
        "--known-marketplaces", str(known),
    ])
    rc = ns.func(ns)
    err = capsys.readouterr().err
    assert rc == 1
    assert "FAIL" in err
    assert "known_marketplaces.json" in err


def test_plugin_registered_fails_when_directory_exists_but_not_registered(tmp_path: Path, capsys, monkeypatch) -> None:
    """Headline regression: a `~/.claude/plugins/<name>/` runtime-data
    directory reads as 'installed' to every eyeball check, but that
    directory alone must never pass this subcommand."""
    installed = tmp_path / "installed_plugins.json"
    known = tmp_path / "known_marketplaces.json"
    _write_installed_plugins(installed, [])
    _write_known_marketplaces(known, [])

    fake_home = tmp_path / "home"
    plugin_dir = fake_home / ".claude" / "plugins" / "project-rag"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "mcp-session-state").mkdir()

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    ns = _mod.build_parser().parse_args([
        "check-plugin-registered",
        "--plugin", "project-rag",
        "--marketplace", "project-rag",
        "--installed-plugins", str(installed),
        "--known-marketplaces", str(known),
    ])
    rc = ns.func(ns)
    err = capsys.readouterr().err

    assert rc == 1
    assert "FAIL" in err
    assert "NOT evidence of" in err


def test_plugin_registered_missing_installed_plugins_file_fails(tmp_path: Path, capsys) -> None:
    installed = tmp_path / "does-not-exist.json"
    known = tmp_path / "known_marketplaces.json"
    _write_known_marketplaces(known, ["project-rag"])

    ns = _mod.build_parser().parse_args([
        "check-plugin-registered",
        "--plugin", "project-rag",
        "--marketplace", "project-rag",
        "--installed-plugins", str(installed),
        "--known-marketplaces", str(known),
    ])
    rc = ns.func(ns)
    err = capsys.readouterr().err
    assert rc == 1
    assert "FAIL" in err
    assert "installed_plugins.json not found" in err


def test_plugin_registered_missing_known_marketplaces_file_fails(tmp_path: Path, capsys) -> None:
    installed = tmp_path / "installed_plugins.json"
    known = tmp_path / "does-not-exist.json"
    _write_installed_plugins(installed, ["project-rag@project-rag"])

    ns = _mod.build_parser().parse_args([
        "check-plugin-registered",
        "--plugin", "project-rag",
        "--marketplace", "project-rag",
        "--installed-plugins", str(installed),
        "--known-marketplaces", str(known),
    ])
    rc = ns.func(ns)
    err = capsys.readouterr().err
    assert rc == 1
    assert "FAIL" in err
    assert "known_marketplaces.json not found" in err


def test_plugin_registered_malformed_installed_plugins_fails(tmp_path: Path, capsys) -> None:
    installed = tmp_path / "installed_plugins.json"
    installed.write_text("{not valid json")
    known = tmp_path / "known_marketplaces.json"
    _write_known_marketplaces(known, ["project-rag"])

    ns = _mod.build_parser().parse_args([
        "check-plugin-registered",
        "--plugin", "project-rag",
        "--marketplace", "project-rag",
        "--installed-plugins", str(installed),
        "--known-marketplaces", str(known),
    ])
    rc = ns.func(ns)
    err = capsys.readouterr().err
    assert rc == 1
    assert "FAIL" in err
    assert "failed to parse" in err


def test_plugin_registered_weaker_enabledplugins_signal_reported(tmp_path: Path, capsys) -> None:
    installed = tmp_path / "installed_plugins.json"
    known = tmp_path / "known_marketplaces.json"
    _write_installed_plugins(installed, ["project-rag@project-rag"])
    _write_known_marketplaces(known, ["project-rag"])
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"enabledPlugins": {"project-rag@project-rag": True}}))

    ns = _mod.build_parser().parse_args([
        "check-plugin-registered",
        "--plugin", "project-rag",
        "--marketplace", "project-rag",
        "--installed-plugins", str(installed),
        "--known-marketplaces", str(known),
        "--settings", str(settings),
    ])
    rc = ns.func(ns)
    err = capsys.readouterr().err
    assert rc == 0
    assert "weaker signal" in err


def _make_live_resolved_source(tmp_path: Path, *, with_manifest: bool, with_commands: bool, with_hooks: bool) -> Path:
    source_dir = tmp_path / "dev-checkout" / "coordinator"
    source_dir.mkdir(parents=True)
    if with_manifest:
        manifest_dir = source_dir / ".claude-plugin"
        manifest_dir.mkdir()
        (manifest_dir / "plugin.json").write_text(json.dumps({"name": "coordinator"}))
    if with_commands:
        commands_dir = source_dir / "commands"
        commands_dir.mkdir()
        (commands_dir / "setup.md").write_text("---\nname: setup\n---\nbody")
    if with_hooks:
        hooks_dir = source_dir / "hooks"
        hooks_dir.mkdir()
        hooks_json = {
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Bash", "hooks": [
                        {"type": "command", "command": "${CLAUDE_PLUGIN_ROOT}/hooks/guard.sh"}
                    ]}
                ]
            }
        }
        (hooks_dir / "hooks.json").write_text(json.dumps(hooks_json))
    return source_dir


def test_plugin_registered_state2_pass_live_resolved_via_plugin_dir(tmp_path: Path, capsys) -> None:
    """State 2: unregistered in both registry files, but --plugin-dir points
    at a dev checkout with a manifest and real commands -- must PASS by the
    second legitimate reachability route, not FAIL like a naked directory."""
    installed = tmp_path / "installed_plugins.json"
    known = tmp_path / "known_marketplaces.json"
    _write_installed_plugins(installed, [])
    _write_known_marketplaces(known, [])
    source_dir = _make_live_resolved_source(tmp_path, with_manifest=True, with_commands=True, with_hooks=False)

    ns = _mod.build_parser().parse_args([
        "check-plugin-registered",
        "--plugin", "coordinator",
        "--marketplace", "coordinator-claude",
        "--installed-plugins", str(installed),
        "--known-marketplaces", str(known),
        "--plugin-dir", str(source_dir),
    ])
    rc = ns.func(ns)
    cap = capsys.readouterr()
    out = cap.out
    assert rc == 0
    assert "PASS" in out
    assert "live-resolved" in out
    assert "FAIL" not in cap.err
    assert "FAIL" not in out


def test_plugin_registered_state2_pass_via_hooks_only(tmp_path: Path, capsys) -> None:
    installed = tmp_path / "installed_plugins.json"
    known = tmp_path / "known_marketplaces.json"
    _write_installed_plugins(installed, [])
    _write_known_marketplaces(known, [])
    source_dir = _make_live_resolved_source(tmp_path, with_manifest=True, with_commands=False, with_hooks=True)

    ns = _mod.build_parser().parse_args([
        "check-plugin-registered",
        "--plugin", "coordinator",
        "--marketplace", "coordinator-claude",
        "--installed-plugins", str(installed),
        "--known-marketplaces", str(known),
        "--plugin-dir", str(source_dir),
    ])
    rc = ns.func(ns)
    out = capsys.readouterr().out
    assert rc == 0
    assert "PASS" in out


def test_plugin_registered_state3_plugin_dir_without_manifest_still_fails(tmp_path: Path, capsys) -> None:
    """State 3: --plugin-dir given but no manifest present at the resolved
    source is NOT positive evidence -- this stays a hard FAIL (AC-3)."""
    installed = tmp_path / "installed_plugins.json"
    known = tmp_path / "known_marketplaces.json"
    _write_installed_plugins(installed, [])
    _write_known_marketplaces(known, [])
    source_dir = _make_live_resolved_source(tmp_path, with_manifest=False, with_commands=True, with_hooks=True)

    ns = _mod.build_parser().parse_args([
        "check-plugin-registered",
        "--plugin", "coordinator",
        "--marketplace", "coordinator-claude",
        "--installed-plugins", str(installed),
        "--known-marketplaces", str(known),
        "--plugin-dir", str(source_dir),
    ])
    rc = ns.func(ns)
    err = capsys.readouterr().err
    assert rc == 1
    assert "FAIL" in err


def test_plugin_registered_state3_manifest_but_no_commands_or_hooks_still_fails(tmp_path: Path, capsys) -> None:
    installed = tmp_path / "installed_plugins.json"
    known = tmp_path / "known_marketplaces.json"
    _write_installed_plugins(installed, [])
    _write_known_marketplaces(known, [])
    source_dir = _make_live_resolved_source(tmp_path, with_manifest=True, with_commands=False, with_hooks=False)

    ns = _mod.build_parser().parse_args([
        "check-plugin-registered",
        "--plugin", "coordinator",
        "--marketplace", "coordinator-claude",
        "--installed-plugins", str(installed),
        "--known-marketplaces", str(known),
        "--plugin-dir", str(source_dir),
    ])
    rc = ns.func(ns)
    err = capsys.readouterr().err
    assert rc == 1
    assert "FAIL" in err


def test_plugin_registered_sentinel_alone_never_sufficient(tmp_path: Path, capsys) -> None:
    """AC-2: a dev-repo sentinel file alone (no manifest, no commands, no
    hooks) at --plugin-dir must never become a blanket skip/pass."""
    installed = tmp_path / "installed_plugins.json"
    known = tmp_path / "known_marketplaces.json"
    _write_installed_plugins(installed, [])
    _write_known_marketplaces(known, [])
    source_dir = tmp_path / "dev-checkout"
    source_dir.mkdir()
    (source_dir / ".coordinator-dev-repo").write_text("sentinel only, no manifest, no commands")

    ns = _mod.build_parser().parse_args([
        "check-plugin-registered",
        "--plugin", "coordinator",
        "--marketplace", "coordinator-claude",
        "--installed-plugins", str(installed),
        "--known-marketplaces", str(known),
        "--plugin-dir", str(source_dir),
    ])
    rc = ns.func(ns)
    err = capsys.readouterr().err
    assert rc == 1
    assert "FAIL" in err


def test_plugin_registered_state3_no_plugin_dir_given_unregistered_fails(tmp_path: Path, capsys) -> None:
    """No --plugin-dir at all (the plain state-3 case, no route-2 attempt)."""
    installed = tmp_path / "installed_plugins.json"
    known = tmp_path / "known_marketplaces.json"
    _write_installed_plugins(installed, [])
    _write_known_marketplaces(known, [])

    ns = _mod.build_parser().parse_args([
        "check-plugin-registered",
        "--plugin", "coordinator",
        "--marketplace", "coordinator-claude",
        "--installed-plugins", str(installed),
        "--known-marketplaces", str(known),
    ])
    rc = ns.func(ns)
    err = capsys.readouterr().err
    assert rc == 1
    assert "FAIL" in err


# ---------------------------------------------------------------------------
# check-settings-membership — retired coordinator-claude plugins
# ---------------------------------------------------------------------------

def _retired_settings(tmp_path: Path) -> Path:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({
        "model": "opus",
        "enabledPlugins": {
            "coordinator@coordinator-claude": True,
            "web-dev@coordinator-claude": True,
            "notebooklm@coordinator-claude": False,
            "other@elsewhere": True,
        },
    }))
    return settings


def _manifest(tmp_path: Path, names: list[str]) -> Path:
    m = tmp_path / "marketplace.json"
    m.write_text(json.dumps({"plugins": [{"name": n} for n in names]}))
    return m


def test_retired_plugins_warn_without_writing(tmp_path: Path, capsys) -> None:
    settings = _retired_settings(tmp_path)
    before = settings.read_text()
    ns = _mod.build_parser().parse_args([
        "check-settings-membership", "--settings", str(settings),
        "--marketplace-manifest", str(_manifest(tmp_path, ["coordinator"])),
    ])
    assert ns.func(ns) == 0
    err = capsys.readouterr().err
    assert "web-dev@coordinator-claude" in err and "notebooklm@coordinator-claude" in err
    assert "--prune-retired" in err
    assert "other@elsewhere" not in err
    assert settings.read_text() == before


def test_retired_plugins_pruned_preserving_rest(tmp_path: Path, capsys) -> None:
    settings = _retired_settings(tmp_path)
    ns = _mod.build_parser().parse_args([
        "check-settings-membership", "--settings", str(settings), "--prune-retired",
        "--marketplace-manifest", str(_manifest(tmp_path, ["coordinator"])),
    ])
    assert ns.func(ns) == 0
    data = json.loads(settings.read_text())
    assert data["model"] == "opus"
    assert data["enabledPlugins"] == {
        "coordinator@coordinator-claude": True, "other@elsewhere": True,
    }
    assert not list(tmp_path.glob(".settings.json.*.tmp"))


def test_retired_plugins_manifest_names_are_shipped(tmp_path: Path, capsys) -> None:
    settings = _retired_settings(tmp_path)
    ns = _mod.build_parser().parse_args([
        "check-settings-membership", "--settings", str(settings),
        "--marketplace-manifest",
        str(_manifest(tmp_path, ["coordinator", "web-dev", "notebooklm"])),
    ])
    assert ns.func(ns) == 0
    assert "retired" not in capsys.readouterr().err


def test_retired_plugins_unreachable_manifest_falls_back_to_coordinator(
    tmp_path: Path, capsys
) -> None:
    settings = _retired_settings(tmp_path)
    ns = _mod.build_parser().parse_args([
        "check-settings-membership", "--settings", str(settings),
        "--marketplace-manifest", str(tmp_path / "missing.json"),
    ])
    assert ns.func(ns) == 0
    err = capsys.readouterr().err
    assert "web-dev@coordinator-claude" in err


def test_retired_plugins_of_the_registered_marketplace_are_pruned(tmp_path: Path, monkeypatch, capsys) -> None:
    home = tmp_path / "home"
    clone = tmp_path / "clone"
    (clone / ".claude-plugin").mkdir(parents=True)
    (clone / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"name": "agent-coordinator", "plugins": [{"name": "coordinator"}]}), encoding="utf-8"
    )
    plugins = home / ".claude" / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    (plugins / "known_marketplaces.json").write_text(
        json.dumps({"agent-coordinator": {"installLocation": str(clone)}}), encoding="utf-8"
    )
    monkeypatch.setattr(_mod, "_default_claude_plugins_dir", lambda: plugins)
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"enabledPlugins": {
        "coordinator@agent-coordinator": True, "web-dev@agent-coordinator": True,
        "notebooklm@coordinator-claude": True, "other@elsewhere": True,
    }}), encoding="utf-8")
    ns = _mod.build_parser().parse_args([
        "check-settings-membership", "--settings", str(settings), "--prune-retired",
    ])
    assert ns.func(ns) == 0
    assert json.loads(settings.read_text(encoding="utf-8"))["enabledPlugins"] == {
        "coordinator@agent-coordinator": True, "other@elsewhere": True,
    }


# ---------------------------------------------------------------------------
# check-project-type
# ---------------------------------------------------------------------------

def _ptype_root(tmp_path: Path, declaration: str | None, uproject: bool) -> Path:
    if declaration is not None:
        (tmp_path / "coordinator.local.md").write_text(declaration, encoding="utf-8")
    if uproject:
        (tmp_path / "Game.uproject").write_text("{}", encoding="utf-8")
    return tmp_path


def _ptype(root: Path, capsys) -> tuple[int, str]:
    ns = _mod.build_parser().parse_args(["check-project-type", "--root", str(root)])
    rc = ns.func(ns)
    return rc, capsys.readouterr().out


def test_project_type_conflict_is_reported_and_fails(tmp_path: Path, capsys) -> None:
    root = _ptype_root(tmp_path, "---\nproject_type: meta\n---\n", uproject=True)
    rc, out = _ptype(root, capsys)
    assert rc == 1
    assert "project_type: conflict" in out
    assert "hint:" in out


def test_project_type_seedable_is_reported_with_repair_and_passes(tmp_path: Path, capsys) -> None:
    root = _ptype_root(tmp_path, None, uproject=True)
    rc, out = _ptype(root, capsys)
    assert rc == 0
    assert "project_type: seedable" in out
    assert "check-project-type" in out and "--apply" in out
    assert not (root / "coordinator.local.md").exists()


def test_project_type_ok_and_missing(tmp_path: Path, capsys) -> None:
    ok = tmp_path / "ok"
    ok.mkdir()
    _ptype_root(ok, "---\nproject_type: general\n---\n", uproject=False)
    missing = tmp_path / "missing"
    missing.mkdir()
    assert _ptype(ok, capsys) == (0, f"project_type: ok  {ok}: consistent\n")
    rc, out = _ptype(missing, capsys)
    assert rc == 0 and "project_type: missing" in out


def test_project_type_defaults_to_cwd(tmp_path: Path, capsys, monkeypatch) -> None:
    _ptype_root(tmp_path, "---\nproject_type: meta\n---\n", uproject=False)
    monkeypatch.chdir(tmp_path)
    ns = _mod.build_parser().parse_args(["check-project-type"])
    assert ns.func(ns) == 1
    assert "project_type: conflict" in capsys.readouterr().out


def test_project_type_non_directory_fails(tmp_path: Path, capsys) -> None:
    ns = _mod.build_parser().parse_args(["check-project-type", "--root", str(tmp_path / "nope")])
    assert ns.func(ns) == 1
    assert "not a directory" in capsys.readouterr().err


def _bridge_fixture(tmp_path: Path, *, installed: bytes, provenance_stamp: "str | None" = None):
    from coordinator_core.install import door_install

    engine = tmp_path / "engine"
    (engine / "coordinator_core").mkdir(parents=True)
    (engine / "coordinator_core" / "_engine_stamp").write_text("stamp-new\n", encoding="utf-8")
    (engine / "coordinator_core" / "_engine_source_head").write_bytes(b"sha:abc\n")
    (engine / "coordinator" / "bin").mkdir(parents=True)
    (engine / "coordinator" / "bin" / "coordinator-external-session.py").write_bytes(b"#!/usr/bin/env python3\nnew bridge\n")
    home = tmp_path / "home"
    bin_dst = home / "bin"
    bin_dst.mkdir(parents=True)
    (bin_dst / "coordinator-external-session").write_bytes(installed)
    if provenance_stamp is not None:
        door_install.installed_provenance_path(bin_dst).write_text(
            json.dumps({"engine_stamp": provenance_stamp}), encoding="utf-8")
    return engine, home


def _run_bridge_check(engine: Path, home: Path) -> int:
    ns = _mod.build_parser().parse_args(
        ["check-bridge-token", "--settings-home", str(home), "--engine-root", str(engine)])
    return ns.func(ns)


def test_bridge_token_door_image_with_drifted_stamp_exits_1_naming_both(tmp_path: Path, capsys) -> None:
    from coordinator_core.warm import skew

    engine, home = _bridge_fixture(tmp_path, installed=b"\xcf\xfa\xed\xfe door", provenance_stamp="stamp-old-0000000")
    assert _run_bridge_check(engine, home) == 1
    err = capsys.readouterr().err
    assert "bridge/server token mismatch:" in err
    assert "stamp-old-00," in err and "stamp-new" in err
    assert f"({skew.TOKEN_DERIVATION_SOURCE_HEAD})" in err
    assert f"remedy: {skew.TOKEN_SKEW_REMEDY}" in err


def test_bridge_token_door_image_with_matching_stamp_is_ok(tmp_path: Path, capsys) -> None:
    engine, home = _bridge_fixture(tmp_path, installed=b"\xcf\xfa\xed\xfe door", provenance_stamp="stamp-new")
    assert _run_bridge_check(engine, home) == 0
    assert capsys.readouterr().out.startswith("ok")


def test_bridge_token_python_copy_differing_from_engine_exits_1(tmp_path: Path, capsys) -> None:
    engine, home = _bridge_fixture(tmp_path, installed=b"#!/usr/bin/env python3\nold bridge\n")
    assert _run_bridge_check(engine, home) == 1
    err = capsys.readouterr().err
    assert "bridge/server token mismatch:" in err and "differs from the engine's" in err


def test_bridge_token_python_copy_identical_to_engine_is_ok(tmp_path: Path, capsys) -> None:
    engine, home = _bridge_fixture(tmp_path, installed=b"#!/usr/bin/env python3\nnew bridge\n")
    assert _run_bridge_check(engine, home) == 0
    assert capsys.readouterr().out.startswith("ok")


def test_bridge_token_unstamped_engine_fails(tmp_path: Path, capsys) -> None:
    engine, home = _bridge_fixture(tmp_path, installed=b"#!/usr/bin/env python3\nnew bridge\n")
    (engine / "coordinator_core" / "_engine_source_head").unlink()
    assert _run_bridge_check(engine, home) == 1
    assert "cannot derive the server token" in capsys.readouterr().err
