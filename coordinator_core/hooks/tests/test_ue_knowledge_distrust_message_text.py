"""
Message-text regression for chunk C5b of
docs/plans/2026-08-12-message-text-stops-naming-an-unreachable-repo.md.

`ue_knowledge_distrust.run`'s UE PROJECT DETECTED banner is injected into agent
context on every session in a UE project. This pins that the rendered banner
never names a private repo codename (or its OSS-scrub placeholder) as a place
to go — the `example-game-repo` codename in particular, since the banner used to read
"...via example-game-repo-docs MCP.", a substring whose scrub-token adjacency
(`example-game-repo` immediately followed by `-docs`) was measured (see run-report
sidecar) to rewrite to the mangled compound "example-game-repo-docs" under
the real `setup/percolate-hooks/percolate-store.yaml` transform for target
`agent-klabauter`. `_BOOTSTRAP_KEYS` plugin-key strings (e.g.
"holodeck-control@claude-unreal-holodeck") are functional identifiers the
reader writes into settings.json verbatim and are deliberately NOT covered by
this banner-only check.

Spec backlink: pln-message-text-stops-naming-a-re-5c92dd, chunk C5b.
"""

from __future__ import annotations

import json

import pytest

from coordinator_core.hooks import ue_knowledge_distrust as mod
from pathlib import Path

_FORBIDDEN_SUBSTRINGS = (
    "DoE-claude",
    "coordinator-content-repo",
    "cockpit",
    "example-fleet",
    "machine-b",
    "example-game-repo",
    "example-doctrine-repo",
    "example-retrieval-repo",
    "example-fleet",
    "example-game-repo",
    "machine-b",
    "cockpit",
)


@pytest.fixture(autouse=True)
def _isolated_config_dir(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    config = tmp_path_factory.mktemp("claude-config")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    return config


def _install(config: Path, *keys: str, scope: str = "user", project_path: str | None = None) -> None:
    plugins = config / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    record: dict = {"scope": scope, "installPath": "/x", "version": "1"}
    if project_path is not None:
        record["projectPath"] = project_path
    (plugins / "installed_plugins.json").write_text(
        json.dumps({"version": 2, "plugins": {key: [record] for key in keys}}), encoding="utf-8"
    )


def _ue_repo(tmp_path: Path) -> Path:
    (tmp_path / "MyGame.uproject").write_text("{}")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text("{}")
    return tmp_path


_BOTH = ("example-retrieval-repo@example-retrieval-repo", "example-retrieval-repo-ue-addon@example-retrieval-repo-ue-addon")


def test_banner_names_rag_lookup_tools_when_both_installed(tmp_path: Path, _isolated_config_dir: Path) -> None:
    _install(_isolated_config_dir, *_BOTH)

    banner = mod.run(str(_ue_repo(tmp_path)), "unused").banner

    assert "UE PROJECT DETECTED" in banner
    assert "project_symbol_source" in banner
    assert "validate_ue_api" in banner
    assert "example_retrieval_repo_instructions" in banner
    _assert_clean(banner)


@pytest.mark.parametrize("present", [("example-retrieval-repo@example-retrieval-repo",), ("example-retrieval-repo-ue-addon@example-retrieval-repo-ue-addon",), ()])
def test_banner_omits_rag_tools_when_either_missing(tmp_path: Path, _isolated_config_dir: Path, present: tuple) -> None:
    _install(_isolated_config_dir, *present)

    banner = mod.run(str(_ue_repo(tmp_path)), "unused").banner

    assert "UE PROJECT DETECTED" in banner
    assert "project_symbol_source" not in banner
    assert "validate_ue_api" not in banner
    assert len(banner.encode("utf-8")) <= 220


def test_no_installed_plugins_manifest_reads_as_missing(tmp_path: Path) -> None:
    assert "project_symbol_source" not in mod.run(str(_ue_repo(tmp_path)), "unused").banner


def test_malformed_manifest_reads_as_missing(tmp_path: Path, _isolated_config_dir: Path) -> None:
    (_isolated_config_dir / "plugins").mkdir()
    (_isolated_config_dir / "plugins" / "installed_plugins.json").write_text("{nope", encoding="utf-8")

    assert "project_symbol_source" not in mod.run(str(_ue_repo(tmp_path)), "unused").banner


def test_project_scoped_install_for_another_project_does_not_count(tmp_path: Path, _isolated_config_dir: Path) -> None:
    _install(_isolated_config_dir, *_BOTH, scope="project", project_path=str(tmp_path / "elsewhere"))

    assert "project_symbol_source" not in mod.run(str(_ue_repo(tmp_path)), "unused").banner


def test_project_scoped_install_for_this_project_counts(tmp_path: Path, _isolated_config_dir: Path) -> None:
    repo = _ue_repo(tmp_path)
    _install(_isolated_config_dir, *_BOTH, scope="project", project_path=str(repo))

    assert "project_symbol_source" in mod.run(str(repo), "unused").banner


def test_project_settings_disabling_addon_drops_rag_tools(tmp_path: Path, _isolated_config_dir: Path) -> None:
    repo = _ue_repo(tmp_path)
    _install(_isolated_config_dir, *_BOTH)
    (repo / ".claude" / "settings.json").write_text(
        json.dumps(
            {
                "enabledPlugins": {
                    "holodeck-control@claude-unreal-holodeck": False,
                    "example-retrieval-repo-ue-addon@example-retrieval-repo-ue-addon": False,
                }
            }
        ),
        encoding="utf-8",
    )

    assert "project_symbol_source" not in mod.run(str(repo), "unused").banner


def test_non_ue_repo_stays_silent_even_with_both_installed(tmp_path: Path, _isolated_config_dir: Path) -> None:
    _install(_isolated_config_dir, *_BOTH)

    result = mod.run(str(tmp_path), "unused")

    assert result.banner == ""


def _assert_clean(banner: str) -> None:
    lowered = banner.lower()
    for hit in _FORBIDDEN_SUBSTRINGS:
        assert hit.lower() not in lowered, f"banner names a repo codename/placeholder: {hit!r} in {banner!r}"


def test_banner_names_no_repo(tmp_path: Path) -> None:
    (tmp_path / "MyGame.uproject").write_text("{}")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text("{}")

    result = mod.run(str(tmp_path), "unused-plugin-root")

    assert result.banner
    assert "UE PROJECT DETECTED" in result.banner
    _assert_clean(result.banner)


def test_banner_drops_named_adjacency_hazard_string(tmp_path: Path) -> None:
    (tmp_path / "MyGame.uproject").write_text("{}")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text("{}")

    result = mod.run(str(tmp_path), "unused-plugin-root")

    assert "via example-game-repo-docs MCP" not in result.banner
    assert "example-game-repo-docs" not in result.banner


def test_banner_fits_prose_cap_and_names_live_alternative(tmp_path: Path) -> None:
    (tmp_path / "MyGame.uproject").write_text("{}")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text("{}")

    result = mod.run(str(tmp_path), "unused-plugin-root")

    assert len(result.banner.encode("utf-8")) <= 220
    assert "quick_ue_lookup" in result.banner
