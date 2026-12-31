"""Tests for coordinator_core.ops.verify_ue_overrides.

Port of: verify-ue-overrides.sh (DoE b5a4192c, 2026-07-20), DOE-PORT R1.

Converted 2026-08-16 (C7b): `_ml_get` now reads the machine-local registry
in-process (`machine_resolver.registry_get`), so scenarios that previously
drove a fake `machine-local` CLI stub (resolved via a monkeypatched
`vuo.shutil.which`) now seed a scratch registry FILE instead
(`MACHINE_LOCAL_REGISTRY_DIR` pointed at an empty `tmp_path` subdirectory,
per
`state/lessons/2026-07-17-redirect-state-home-env-to-tmp-in-unit-t-*.yaml`).
The `_resolve_ml_bin`-specific characterization tests (settings-home vs
legacy `~/.claude/bin` CLI-binary resolution ladder, and the "machine-local
not found" gate) are removed along with that now-deleted resolution ladder
-- registry_get needs no CLI binary at all.
"""
from __future__ import annotations

import json
import os

import pytest

from coordinator_core.ops import verify_ue_overrides as vuo
from pathlib import Path


def _seed_registry(tmp_path, **pairs: str):
    """Write a scratch `registry.toml` under `tmp_path` and point
    `MACHINE_LOCAL_REGISTRY_DIR` at it -- replaces the old PATH-injected
    fake-CLI shape. Values are TOML-escaped via `json.dumps` (a superset of
    JSON's escaping) so a Windows path value's backslashes survive intact."""
    reg_dir = tmp_path / "ml-registry"
    reg_dir.mkdir(exist_ok=True)
    lines = "".join(f"{json.dumps(k)} = {json.dumps(v)}\n" for k, v in pairs.items())
    (reg_dir / "registry.toml").write_text(lines)
    return reg_dir


def _write_settings(path, enabled: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"enabledPlugins": enabled}, fh)


_FULLY_ENABLED = {
    "holodeck-control@claude-unreal-holodeck": True,
    "holodeck@claude-unreal-holodeck": True,
    "game-dev@claude-unreal-holodeck": True,
}


_GLOBAL_UE_OFF = {
    "holodeck-control@claude-unreal-holodeck": False,
    "holodeck@claude-unreal-holodeck": False,
    "game-dev@claude-unreal-holodeck": False,
}


def _setup_success_tree(tmp_path):
    example_game_repo_dir = tmp_path / "example-game-repo-repo"
    example_retrieval_repo = tmp_path / "example-retrieval-repo-repo"
    home = tmp_path / "home"
    for d in (example_game_repo_dir, example_retrieval_repo, home):
        d.mkdir(parents=True, exist_ok=True)
    _write_settings(str(example_game_repo_dir / ".claude" / "settings.json"), _FULLY_ENABLED)
    _write_settings(str(example_retrieval_repo / ".claude" / "settings.json"), _FULLY_ENABLED)
    # The GLOBAL file is UE-OFF, and that is the passing shape. It used to be
    # seeded `_FULLY_ENABLED` here because the verifier demanded `true` in it --
    # the exact state per-project gating forbids, which is why a correct machine
    # reported three WRONG lines on every close ceremony.
    _write_settings(str(home / ".claude" / "settings.json"), _GLOBAL_UE_OFF)
    return example_game_repo_dir, example_retrieval_repo, home


@pytest.fixture(autouse=True)
def _isolated_registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    empty_registry = tmp_path / "ml-registry"
    empty_registry.mkdir(exist_ok=True)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(empty_registry))


def test_no_ue_repo_registered_is_not_applicable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """An empty registry means no UE repo lives here — a clean skip, not drift.

    These keys were REQUIRED until 2026-09-02, so this check failed by
    construction on every machine without the source author's UE layout (most
    of the fleet) and on the published engine, whose depersonalized copy asks
    for a placeholder key no registry can hold. Doctor probe P-9 turned that
    into a permanent amber. The global-settings assertion still runs — it is
    machine-independent — which is why this passes rather than skipping wholesale.
    """
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    rc = vuo.main([])
    assert rc == 0
    out = capsys.readouterr().out
    assert "not applicable" in out
    assert "repos.claude_unreal_holodeck" in out


def test_partial_registration_walks_only_what_is_registered(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    example_game_repo_dir, _example_retrieval_repo, home = _setup_success_tree(tmp_path)
    _seed_registry(tmp_path, **{"repos.claude_unreal_holodeck": str(example_game_repo_dir)})
    monkeypatch.setenv("HOME", str(home))
    rc = vuo.main([])
    assert rc == 0
    assert "all known UE-context dirs" in capsys.readouterr().out


def test_missing_directory_fails_loud(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _seed_registry(
        tmp_path,
        **{
            "repos.claude_unreal_holodeck": str(tmp_path / "does-not-exist"),
            "repos.project_rag": str(tmp_path / "also-missing"),
        },
    )
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    rc = vuo.main([])
    assert rc == 1
    err = capsys.readouterr().err
    assert "does not exist on this machine" in err


def test_missing_settings_json(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    example_game_repo_dir = tmp_path / "example-game-repo-repo"
    example_retrieval_repo = tmp_path / "example-retrieval-repo-repo"
    home = tmp_path / "home"
    for d in (example_game_repo_dir, example_retrieval_repo, home):
        d.mkdir(parents=True, exist_ok=True)
    _seed_registry(
        tmp_path,
        **{"repos.claude_unreal_holodeck": str(example_game_repo_dir), "repos.project_rag": str(example_retrieval_repo)},
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # home_dir() is USERPROFILE-aware on Windows; HOME alone is ignored there
    rc = vuo.main([])
    assert rc == 1
    err = capsys.readouterr().err
    assert "MISSING:" in err
    assert "claude-ue-bootstrap" in err


def test_wrong_key_value(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    example_game_repo_dir, example_retrieval_repo, home = _setup_success_tree(tmp_path)
    _write_settings(
        str(example_game_repo_dir / ".claude" / "settings.json"),
        {"holodeck-control@claude-unreal-holodeck": False, "holodeck@claude-unreal-holodeck": True,
         "game-dev@claude-unreal-holodeck": True},
    )
    _seed_registry(
        tmp_path,
        **{"repos.claude_unreal_holodeck": str(example_game_repo_dir), "repos.project_rag": str(example_retrieval_repo)},
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # home_dir() is USERPROFILE-aware on Windows; HOME alone is ignored there
    rc = vuo.main([])
    assert rc == 1
    err = capsys.readouterr().err
    assert "WRONG:" in err
    assert f"{vuo._EXPECTED_KEYS[0]}] = false" in err


def test_no_game_dev_vendor_enabled(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    example_game_repo_dir, example_retrieval_repo, home = _setup_success_tree(tmp_path)
    _write_settings(
        str(example_game_repo_dir / ".claude" / "settings.json"),
        {"holodeck-control@claude-unreal-holodeck": True, "holodeck@claude-unreal-holodeck": True},
    )
    _seed_registry(
        tmp_path,
        **{"repos.claude_unreal_holodeck": str(example_game_repo_dir), "repos.project_rag": str(example_retrieval_repo)},
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # home_dir() is USERPROFILE-aware on Windows; HOME alone is ignored there
    rc = vuo.main([])
    assert rc == 1
    err = capsys.readouterr().err
    assert "no game-dev vendor enabled" in err


def test_example_sim_repo_optional_when_unset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    example_game_repo_dir, example_retrieval_repo, home = _setup_success_tree(tmp_path)
    _seed_registry(
        tmp_path,
        **{"repos.claude_unreal_holodeck": str(example_game_repo_dir), "repos.project_rag": str(example_retrieval_repo)},
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # home_dir() is USERPROFILE-aware on Windows; HOME alone is ignored there
    rc = vuo.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert "all known UE-context dirs carry the expected override" in out


def test_success_all_expected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    example_game_repo_dir, example_retrieval_repo, home = _setup_success_tree(tmp_path)
    example_sim_repo_dir = tmp_path / "example-sim-repo-repo"
    example_sim_repo_dir.mkdir()
    _write_settings(str(example_sim_repo_dir / ".claude" / "settings.json"), _FULLY_ENABLED)
    _seed_registry(
        tmp_path,
        **{
            "repos.claude_unreal_holodeck": str(example_game_repo_dir),
            "repos.project_rag": str(example_retrieval_repo),
            "repos.dronesim": str(example_sim_repo_dir),
        },
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # home_dir() is USERPROFILE-aware on Windows; HOME alone is ignored there
    rc = vuo.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert "all known UE-context dirs carry the expected override" in out


def test_a_ue_enabled_global_settings_file_is_the_drift(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    example_game_repo_dir, example_retrieval_repo, home = _setup_success_tree(tmp_path)
    _write_settings(str(home / ".claude" / "settings.json"), _FULLY_ENABLED)
    _seed_registry(
        tmp_path,
        **{
            "repos.claude_unreal_holodeck": str(example_game_repo_dir),
            "repos.project_rag": str(example_retrieval_repo),
        },
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    rc = vuo.main([])

    err = capsys.readouterr().err
    assert rc == 1
    assert "expected off" in err


def test_a_global_settings_file_with_no_ue_keys_passes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    example_game_repo_dir, example_retrieval_repo, home = _setup_success_tree(tmp_path)
    _write_settings(str(home / ".claude" / "settings.json"), {})
    _seed_registry(
        tmp_path,
        **{
            "repos.claude_unreal_holodeck": str(example_game_repo_dir),
            "repos.project_rag": str(example_retrieval_repo),
        },
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    assert vuo.main([]) == 0


def _register_marketplace(home, name: str, *plugins: str) -> None:
    location = home / ".claude" / "plugins" / "marketplaces" / name
    (location / ".claude-plugin").mkdir(parents=True)
    (location / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"name": name, "plugins": [{"name": p} for p in plugins]}), encoding="utf-8"
    )
    (home / ".claude" / "plugins" / "known_marketplaces.json").write_text(
        json.dumps({name: {"installLocation": str(location)}}), encoding="utf-8"
    )


_EXAMPLE_GAME_REPO_ONLY = {"holodeck-control@claude-unreal-holodeck": True, "holodeck@claude-unreal-holodeck": True}


def _one_ue_repo(monkeypatch, tmp_path, enabled: dict):
    example_game_repo_dir, _example_retrieval_repo, home = _setup_success_tree(tmp_path)
    _write_settings(str(example_game_repo_dir / ".claude" / "settings.json"), enabled)
    _seed_registry(tmp_path, **{"repos.claude_unreal_holodeck": str(example_game_repo_dir)})
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


def test_a_game_dev_key_the_coordinator_marketplace_does_not_ship_is_no_vendor(monkeypatch, tmp_path, capsys) -> None:
    home = _one_ue_repo(monkeypatch, tmp_path, {**_EXAMPLE_GAME_REPO_ONLY, "game-dev@coordinator-claude": True})
    _register_marketplace(home, "agent-coordinator", "coordinator")

    rc = vuo.main([])

    err = capsys.readouterr().err
    assert rc == 1
    assert f"no game-dev vendor enabled (expected at least one of: {vuo._EITHER_VENDOR_GAME_DEV[0]})" in err
    assert "coordinator-claude" not in err


def test_the_registered_coordinator_marketplace_game_dev_is_a_vendor(monkeypatch, tmp_path, capsys) -> None:
    home = _one_ue_repo(monkeypatch, tmp_path, {**_EXAMPLE_GAME_REPO_ONLY, "game-dev@my-coordinator": True})
    _register_marketplace(home, "my-coordinator", "coordinator", "game-dev")

    assert vuo.main([]) == 0


def test_the_registered_coordinator_game_dev_key_on_globally_is_the_drift(monkeypatch, tmp_path, capsys) -> None:
    home = _one_ue_repo(monkeypatch, tmp_path, _FULLY_ENABLED)
    _register_marketplace(home, "my-coordinator", "coordinator", "game-dev")
    _write_settings(str(home / ".claude" / "settings.json"), {**_GLOBAL_UE_OFF, "game-dev@my-coordinator": True})

    rc = vuo.main([])

    assert rc == 1
    assert "[game-dev@my-coordinator] = true (expected off" in capsys.readouterr().err
