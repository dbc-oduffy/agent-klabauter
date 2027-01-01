"""claude-coordinator injects the permission skip once and delegates to claude-author."""

import importlib.util
from pathlib import Path

import pytest

_BIN_DIR = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("claude_coordinator", _BIN_DIR / "claude-coordinator.py")
cc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cc)

SKIP = "--dangerously-skip-permissions"


@pytest.fixture(autouse=True)
def _handbrake(monkeypatch):
    """The cases here fix the handbrake answer; `test_launch_defaults.py` covers both answers."""
    monkeypatch.setattr(cc, "_handbrake_off", lambda: True)
    monkeypatch.setattr(cc, "_effort_flags", lambda opts: [])


def test_skip_permissions_is_added_when_absent():
    assert cc.coordinator_argv(["--dry-run"]) == ["--dry-run", SKIP]


def test_skip_permissions_is_not_duplicated():
    assert cc.coordinator_argv([SKIP, "--dry-run"]).count(SKIP) == 1


def test_permission_mode_plan_replaces_the_skip_flag():
    out = cc.coordinator_argv(["--permission-mode", "plan", "--dry-run"])
    assert SKIP not in out
    assert out == ["--permission-mode", "plan", "--dry-run"]


def test_permission_mode_equals_form_replaces_the_skip_flag():
    out = cc.coordinator_argv(["--permission-mode=plan"])
    assert out == ["--permission-mode=plan"]


def test_default_adds_skip_exactly_once():
    assert cc.coordinator_argv(["--model", "x"]).count(SKIP) == 1


def test_dry_run_with_permission_mode_has_no_skip_flag(tmp_path, monkeypatch, capsys):
    plugin = _plugin_payload(tmp_path)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path / "machine-local"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_AUTHOR_CONTENT_ROOT", str(plugin.parent))
    rc = cc.main(["--dry-run", "--permission-mode", "plan"])
    first = capsys.readouterr().out.splitlines()[0]
    assert rc == 0
    assert SKIP not in first
    assert "--permission-mode plan" in first


def test_strip_coordinator_is_not_forwarded():
    assert cc.coordinator_argv(["--coordinator", "--dry-run"]) == ["--dry-run", SKIP]


def _plugin_payload(tmp_path: Path) -> Path:
    plugin = tmp_path / "plugin" / "coordinator"
    (plugin / "templates" / "bin").mkdir(parents=True)
    (plugin / "templates" / "bin" / "_machine_local.py").write_text("", encoding="utf-8")
    ml = tmp_path / "machine-local"
    ml.mkdir()
    (ml / "registry.local.toml").write_text(
        f'"coordinator.plugin_root" = \'{plugin}\'\n"repos.content_root" = \'{plugin.parent}\'\n',
        encoding="utf-8",
    )
    return plugin


def test_dry_run_prints_plugin_dir_and_one_skip_flag(tmp_path, monkeypatch, capsys):
    plugin = _plugin_payload(tmp_path)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path / "machine-local"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_AUTHOR_CONTENT_ROOT", str(plugin.parent))
    rc = cc.main(["--coordinator", "--dry-run", SKIP])
    out = capsys.readouterr().out
    assert rc == 0
    first = out.splitlines()[0]
    assert f"--plugin-dir {plugin}" in first
    assert first.split().count(SKIP) == 1
    assert "--coordinator" not in first


def test_launcher_is_not_on_the_warm_entrypoint_allowlist():
    from coordinator_core.ops import invoke_from_argv

    allowed = invoke_from_argv._WARM_ENTRYPOINT_ALLOWLIST
    assert "claude-coordinator" not in allowed
    assert "grok-coordinator" not in allowed
    assert "claude-author" not in allowed


def test_publish_allowlist_lists_the_launcher():
    targets = _BIN_DIR.parents[1] / "setup" / "publish-targets.portable"
    if not targets.is_file():
        pytest.skip("publish targets absent (published mirror): nothing to cross-check")
    rows = [
        line for line in targets.read_text(encoding="utf-8").splitlines()
        if line.startswith("agent-klabauter-coordinator-bin|")
    ]
    assert len(rows) == 1
    assert "claude-coordinator.py" in rows[0].split(",")


@pytest.mark.parametrize("prompt", ["--permission-mode=plan", "--coordinator", "probe", SKIP])
def test_prompt_after_terminator_is_literal_and_default_precedes_it(prompt):
    assert cc.coordinator_argv(["--", prompt]) == [SKIP, "--", prompt]


def test_permission_mode_before_terminator_still_suppresses_default():
    assert cc.coordinator_argv(["--permission-mode", "plan", "--", "probe"]) == ["--permission-mode", "plan", "--", "probe"]
