
from __future__ import annotations

from pathlib import Path

from coordinator_core.plugin_health.drift import read_all_mirrors

_NESTED_AND_FLAT_TOML = """\
schema = 1
"plugin.mirrors.widget.propagation_mode" = "copy_install"
"plugin.mirrors.widget.source_path" = "/src/widget"
"plugin.mirrors.widget.live_path" = "/live/widget"
"plugin.mirrors.project-rag.track_ref" = "origin/dev"

[plugin.mirrors.coordinator-claude]
propagation_mode = "source_is_live"
source_path = "/src/coordinator"
live_path = "/live/coordinator"

[plugin.mirrors.project-rag]
propagation_mode = "editable_sibling_venv"
source_path = "/src/project-rag"
"""


def test_nested_table_form(tmp_path: Path) -> None:
    reg = tmp_path / "registry.local.toml"
    reg.write_text(_NESTED_AND_FLAT_TOML, encoding="utf-8")
    mirrors = read_all_mirrors(reg)
    assert mirrors["coordinator-claude"] == {
        "propagation_mode": "source_is_live",
        "source_path": "/src/coordinator",
        "live_path": "/live/coordinator",
        "track_ref": "origin/main",
        "dist_name": "coordinator_claude",
        "reverse_drift_cmd": "",
    }


def test_flat_dotted_key_form_only(tmp_path: Path) -> None:
    reg = tmp_path / "registry.local.toml"
    reg.write_text(_NESTED_AND_FLAT_TOML, encoding="utf-8")
    mirrors = read_all_mirrors(reg)
    assert mirrors["widget"] == {
        "propagation_mode": "copy_install",
        "source_path": "/src/widget",
        "live_path": "/live/widget",
        "track_ref": "origin/main",
        "dist_name": "widget",
        "reverse_drift_cmd": "",
    }


def test_nested_wins_over_flat_on_conflicting_field(tmp_path: Path) -> None:
    reg = tmp_path / "registry.local.toml"
    reg.write_text(_NESTED_AND_FLAT_TOML, encoding="utf-8")
    mirrors = read_all_mirrors(reg)
    assert mirrors["project-rag"]["track_ref"] == "origin/dev"
    assert mirrors["project-rag"]["live_path"] == ""
    assert mirrors["project-rag"]["dist_name"] == "project_rag"


def test_missing_registry_file_returns_empty_dict(tmp_path: Path) -> None:
    reg = tmp_path / "does-not-exist.toml"
    assert read_all_mirrors(reg) == {}


def test_registry_with_no_mirrors_section_returns_empty_dict(tmp_path: Path) -> None:
    reg = tmp_path / "registry.local.toml"
    reg.write_text("schema = 1\n", encoding="utf-8")
    assert read_all_mirrors(reg) == {}


def test_dist_name_defaults_to_hyphen_to_underscore_of_plugin_name(tmp_path: Path) -> None:
    reg = tmp_path / "registry.local.toml"
    reg.write_text(
        "[plugin.mirrors.my-cool-plugin]\n"
        'propagation_mode = "source_is_live"\n',
        encoding="utf-8",
    )
    mirrors = read_all_mirrors(reg)
    assert mirrors["my-cool-plugin"]["dist_name"] == "my_cool_plugin"
    assert mirrors["my-cool-plugin"]["track_ref"] == "origin/main"


def test_merged_per_key_precedence(tmp_path: Path) -> None:
    from coordinator_core.plugin_health.drift import read_merged_mirrors

    local = tmp_path / "registry.local.toml"
    tracked = tmp_path / "registry.toml"
    local.write_text(
        "[plugin.mirrors.widget]\n"
        'live_path = "/local/live"\n',
        encoding="utf-8",
    )
    tracked.write_text(
        "[plugin.mirrors.widget]\n"
        'propagation_mode = "copy_install"\n'
        'live_path = "/tracked/live"\n'
        'track_ref = "origin/dev"\n'
        "[plugin.mirrors.tracked-only]\n"
        'propagation_mode = "source_is_live"\n'
        'source_path = "/src/tracked-only"\n',
        encoding="utf-8",
    )
    merged = read_merged_mirrors([local, tracked])
    assert merged["widget"]["live_path"] == "/local/live"
    assert merged["widget"]["propagation_mode"] == "copy_install"
    assert merged["widget"]["track_ref"] == "origin/dev"
    assert merged["tracked-only"]["propagation_mode"] == "source_is_live"
    assert merged["tracked-only"]["dist_name"] == "tracked_only"
