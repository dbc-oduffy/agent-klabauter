"""Tests for coordinator_core.ops.content_root_resolve."""

from __future__ import annotations

from coordinator_core.ops import content_root_resolve as crr
from pathlib import Path
import pytest


def _patch_rungs(monkeypatch, *fns) -> None:
    names = ("content-ladder", "clone-root", "engine-checkout")
    monkeypatch.setattr(crr, "_RUNGS", tuple(zip(names, fns)))


def test_first_existing_rung_wins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_rungs(monkeypatch, lambda: str(tmp_path), lambda: "unused", lambda: "unused")
    assert crr.resolve_plugin_content_root() == (str(tmp_path), "content-ladder")


def test_falls_through_none_nonexistent_and_raising_rungs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def boom():
        raise RuntimeError("x")

    _patch_rungs(monkeypatch, boom, lambda: str(tmp_path / "missing"), lambda: str(tmp_path))
    assert crr.resolve_plugin_content_root() == (str(tmp_path), "engine-checkout")


def test_all_rungs_fail_is_unresolved(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_rungs(monkeypatch, lambda: None, lambda: "", lambda: None)
    assert crr.resolve_plugin_content_root() == (None, "unresolved")


def test_env_root_resolves_in_process(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path))
    assert crr.resolve_plugin_content_root() == (str(tmp_path), "content-ladder")


def test_main_prints_newline_terminated_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path))
    assert crr.main([]) == 0
    assert capsys.readouterr().out == str(tmp_path) + "\n"


def test_registered_warm_op_returns_path_and_rung(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import asyncio

    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    assert OP_MODULE_MAP["install.content_root_resolve"] == "coordinator_core.ops.content_root_resolve"
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path))
    monkeypatch.setattr(
        "coordinator_core.resolve_coordinator_clone.family_advisory", lambda: (str(tmp_path / "sh"), "")
    )
    out = asyncio.run(crr._content_root_resolve({}, None))
    assert out.items() >= {
        "path": str(tmp_path),
        "rung": "content-ladder",
        "inner_rung": "CLAUDE_PLUGIN_ROOT",
        "rejected": [],
        "settings_home": str(tmp_path / "sh"),
        "argv": [str(tmp_path / "sh" / "bin" / "resolve-coordinator-clone"), "--content-root"],
        "advisory": "",
    }.items()
    assert out["why"]


@pytest.mark.parametrize("registry_answers, expected", [
    (False, ["repos.content_root", "plugin.mirrors.coordinator-claude.live_path"]),
    (True, []),
])
def test_the_op_starts_machine_local_once_per_unresolved_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, registry_answers: bool, expected: list[str]
) -> None:
    import asyncio
    import subprocess

    from coordinator_core import _agent_klabauter_root

    impl = tmp_path / "_machine_local.py"
    impl.write_text("", encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_IMPL", str(impl))
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "home"))
    for name in (
        "CLAUDE_PLUGIN_ROOT", "COORDINATOR_ROOT", "COORDINATOR_SOURCE_MODE", "COORDINATOR_CLONE",
        _agent_klabauter_root.MACHINE_LOCAL_SEED_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(_agent_klabauter_root, "_machine_local_cache", {})
    monkeypatch.setattr(
        "coordinator_core.resolve_coordinator_clone.registry_get",
        lambda key: str(tmp_path) if registry_answers else None,
    )
    monkeypatch.setattr(
        "coordinator_core.resolve_coordinator_clone.family_advisory", lambda: (str(tmp_path / "sh"), "")
    )
    keys: list[str] = []

    def fake_run(argv, **kwargs):
        assert argv[1:3] == [str(impl), "get"]
        keys.append(argv[3])
        return subprocess.CompletedProcess(argv, 1, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)

    asyncio.run(crr._content_root_resolve({}, None))

    assert keys == expected


def _stale_cache_box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """A box whose registry installs 0.1.13 under the coordinator-claude market, with a 0.1.10 cache and a live_path checkout."""
    import json

    claude = tmp_path / "home" / ".claude"
    cache = claude / "plugins" / "cache" / "coordinator-claude" / "coordinator"
    roots = {"old": cache / "0.1.10", "new": cache / "0.1.13", "checkout": tmp_path / "checkout"}
    for root in roots.values():
        root.mkdir(parents=True)
    registry = {"plugins": {"coordinator@coordinator-claude": [{"version": "0.1.13", "installPath": str(roots["new"])}]}}
    (claude / "plugins" / "installed_plugins.json").write_text(json.dumps(registry), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "dev")
    for name in ("CLAUDE_PLUGIN_ROOT", "COORDINATOR_ROOT", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("coordinator_core.resolve_coordinator_clone._registry_live_path", lambda: None)
    monkeypatch.setattr("coordinator_core.resolve_coordinator_clone._registry_content_root", lambda: None)
    monkeypatch.setattr("coordinator_core.resolve_coordinator_clone._read_content_root", lambda: None)
    return roots


def test_stale_claude_plugin_root_is_skipped_with_its_reason_not_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    roots = _stale_cache_box(tmp_path, monkeypatch)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(roots["old"]))
    out = crr.resolve_plugin_content_root_explained()
    assert (out["path"], out["rung"], out["inner_rung"]) == (str(roots["new"]), "content-ladder", "registry_install")
    assert out["rejected"] and out["rejected"][0].startswith(f"CLAUDE_PLUGIN_ROOT|{roots['old']}|rejected:older-than-installed")


def test_a_configured_checkout_beats_a_trusted_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    roots = _stale_cache_box(tmp_path, monkeypatch)
    monkeypatch.setattr("coordinator_core.resolve_coordinator_clone._registry_live_path", lambda: str(roots["checkout"]))
    out = crr.resolve_plugin_content_root_explained()
    assert (out["path"], out["inner_rung"]) == (str(roots["checkout"]), "registry_live_path")


def test_a_configured_content_root_checkout_beats_a_trusted_cache_and_case_d_keeps_the_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    roots = _stale_cache_box(tmp_path, monkeypatch)
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    case_d = crr.resolve_plugin_content_root_explained()
    assert (case_d["path"], case_d["inner_rung"]) == (str(roots["new"]), "registry_install")
    (roots["checkout"] / "coordinator").mkdir()
    (roots["checkout"] / ".coordinator-dev-repo").write_text("", encoding="utf-8")
    monkeypatch.setattr("coordinator_core.resolve_coordinator_clone._registry_content_root", lambda: str(roots["checkout"]))
    out = crr.resolve_plugin_content_root_explained()
    assert (out["path"], out["rung"], out["inner_rung"]) == (str(roots["checkout"] / "coordinator"), "content-ladder", "registry_content_root")


def test_a_valid_non_cache_claude_plugin_root_still_wins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    roots = _stale_cache_box(tmp_path, monkeypatch)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(roots["checkout"]))
    out = crr.resolve_plugin_content_root_explained()
    assert (out["path"], out["inner_rung"], out["rejected"]) == (str(roots["checkout"]), "CLAUDE_PLUGIN_ROOT", [])


def test_a_missing_claude_plugin_root_still_fails_loud_into_the_next_content_rung(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    roots = _stale_cache_box(tmp_path, monkeypatch)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path / "gone"))
    out = crr.resolve_plugin_content_root_explained()
    assert out["rung"] != "content-ladder" and out["inner_rung"] == ""


def test_registered_warm_op_carries_the_advisory_when_the_family_is_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import asyncio

    sh = tmp_path / "sh"
    (sh / "bin").mkdir(parents=True)
    monkeypatch.setattr("coordinator_core._settings_home.settings_home", lambda: sh)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path))
    out = asyncio.run(crr._content_root_resolve({}, None))
    assert out["settings_home"] == str(sh)
    assert out["path"] == str(tmp_path)
    assert out["argv"] == [str(sh / "bin" / "resolve-coordinator-clone"), "--content-root"]
    assert not (sh / "bin" / "resolve-coordinator-clone").exists()
    assert out["advisory"].startswith("advisory: settings-home resolver family missing:")
    assert "resolve-coordinator-clone" in out["advisory"]


def test_content_root_fallback_resolves_without_the_binary_and_names_the_forms(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from coordinator_core import resolve_coordinator_clone as rcc

    sh = tmp_path / "sh"
    (sh / "bin").mkdir(parents=True)
    monkeypatch.setattr("coordinator_core._settings_home.settings_home", lambda: sh)
    _patch_rungs(monkeypatch, lambda: str(tmp_path), lambda: None, lambda: None)

    rc = rcc._content_root_fallback(["--content-root"], rcc.ResolveCoordinatorCloneError("no root"))

    captured = capsys.readouterr()
    assert rc == 0
    assert captured.out == str(tmp_path)
    assert f"settings_home={sh}" in captured.err
    assert "'--content-root'" in captured.err
    assert "advisory: settings-home resolver family missing:" in captured.err
    assert "resolve-coordinator-clone" in captured.err


def test_content_root_fallback_still_refuses_when_no_rung_resolves(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from coordinator_core import resolve_coordinator_clone as rcc

    monkeypatch.setattr("coordinator_core._settings_home.settings_home", lambda: tmp_path / "sh")
    _patch_rungs(monkeypatch, lambda: None, lambda: None, lambda: None)

    rc = rcc._content_root_fallback(["--content-root"], rcc.ResolveCoordinatorCloneError("no root"))

    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert "rungs tried: content-ladder, clone-root, engine-checkout" in captured.err


def test_registered_warm_op_reports_none_when_unresolved(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    _patch_rungs(monkeypatch, lambda: None, lambda: None, lambda: None)
    out = asyncio.run(crr._content_root_resolve({}, None))
    assert out["path"] is None
    assert out["rung"] == "unresolved"


def test_main_refuses_when_unresolved(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _patch_rungs(monkeypatch, lambda: None, lambda: None, lambda: None)
    assert crr.main([]) == 1
    assert capsys.readouterr().out == ""
