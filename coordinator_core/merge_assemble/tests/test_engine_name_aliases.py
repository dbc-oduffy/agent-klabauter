"""merge_assemble's d0 plugin-root lookup treats every engine name as one engine."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.merge_assemble import ENGINE_NAME_ALIASES, apply as apply_mod
from coordinator_core.subagent_sandbox import provision_report

_ALIASED_NAMES = ("agent-klabauter", "claude-klabauter", "agent-klabauter")


def _stage_runner(content_root: Path) -> Path:
    runner = content_root / "tests" / "plugin-ecosystem" / "run.js"
    runner.parent.mkdir(parents=True)
    runner.write_text("// stub", encoding="utf-8")
    (content_root / "snippets").mkdir()
    return runner


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch) -> Path:
    cfg = tmp_path / "config"
    (cfg / "plugins").mkdir(parents=True)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    monkeypatch.setattr(provision_report, "claude_config_dir", lambda: cfg)
    monkeypatch.setattr(provision_report, "read_content_root", lambda: "")
    return cfg


def _run_d0(repo: Path, monkeypatch) -> tuple[dict, dict]:
    seen: dict = {}

    def _fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(apply_mod.subprocess, "run", _fake_run)
    return apply_mod._dispatch_node_ceremony_gate([], repo), seen


def test_alias_set_names_every_engine_name() -> None:
    assert set(_ALIASED_NAMES) <= set(ENGINE_NAME_ALIASES)


@pytest.mark.parametrize("name", _ALIASED_NAMES)
def test_d0_finds_the_runner_in_a_plugin_dir_under_either_engine_name(
    name: str, tmp_path: Path, config_dir: Path, monkeypatch
) -> None:
    runner = _stage_runner(config_dir / "plugins" / name / "coordinator")
    detail, seen = _run_d0(tmp_path, monkeypatch)
    assert "skipped" not in detail
    assert seen["cmd"] == ["node", "--test", str(runner)]


@pytest.mark.parametrize("name", _ALIASED_NAMES)
def test_d0_finds_the_runner_through_an_install_registry_key_under_either_engine_name(
    name: str, tmp_path: Path, config_dir: Path, monkeypatch
) -> None:
    install = tmp_path / "installs" / name
    runner = _stage_runner(install / "coordinator")
    (config_dir / "plugins" / "installed_plugins.json").write_text(
        json.dumps({"plugins": {f"{name}@market": [{"installPath": str(install)}]}}),
        encoding="utf-8",
    )
    detail, seen = _run_d0(tmp_path, monkeypatch)
    assert "skipped" not in detail
    assert seen["cmd"] == ["node", "--test", str(runner)]


def test_d0_still_refuses_a_plugin_dir_under_a_name_that_is_not_ours(
    tmp_path: Path, config_dir: Path, monkeypatch
) -> None:
    _stage_runner(config_dir / "plugins" / "some-other-plugin" / "coordinator")
    detail, seen = _run_d0(tmp_path, monkeypatch)
    assert detail["skipped"] == "plugin_root_unresolved"
    assert "cmd" not in seen


def test_d0_without_force_is_not_advisory_under_either_name() -> None:
    directives = [{"id": "d0", "cli": "node-ceremony-gate"}]
    assert apply_mod._apply_force_bypass(directives, False) == directives
    assert apply_mod._apply_force_bypass(directives, True)[0]["advisory"] is True
