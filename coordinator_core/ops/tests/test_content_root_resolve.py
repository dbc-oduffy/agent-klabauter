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
    assert out == {
        "path": str(tmp_path),
        "rung": "content-ladder",
        "settings_home": str(tmp_path / "sh"),
        "argv": [str(tmp_path / "sh" / "bin" / "resolve-coordinator-clone"), "--content-root"],
        "advisory": "",
    }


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
