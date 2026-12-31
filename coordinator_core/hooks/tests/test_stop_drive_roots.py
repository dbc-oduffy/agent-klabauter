"""Stop-leg drive-root scan: every fixed drive is scanned and every stray is named until it is gone."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest

from coordinator_core.hooks import drive_root_strays as strays
from coordinator_core.hooks import stop_dispatch as sd


@pytest.fixture(autouse=True)
def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COORDINATOR_DRIVE_ROOTS", raising=False)
    monkeypatch.delenv("COORDINATOR_ALLOW_DRIVE_ROOT_NEW_DIR", raising=False)
    monkeypatch.setenv("COORDINATOR_DRIVE_ROOT_BASELINE", str(tmp_path / "baseline.json"))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path / "registry"))


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "drive"
    (root / "old").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_DRIVE_ROOTS", str(root))
    monkeypatch.setattr(sd, "show_toplevel", lambda _c: None)
    return root


def _leg(tmp_path: Path, **extra) -> str:
    """The text the leg shows, "" when silent; asserts it never blocks."""
    result = sd._guard_drive_root_new_dir_handler({"payload": {"cwd": str(tmp_path), **extra}})
    blocked, text = sd._extract_advisory(result)
    assert not blocked
    return text or ""


def _baseline(tmp_path: Path, root: Path) -> list:
    return json.loads((tmp_path / "baseline.json").read_text(encoding="utf-8"))[str(root)]


def test_drive_roots_include_every_fixed_drive(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    other = tmp_path / "other-drive"
    monkeypatch.setattr(sd, "_fixed_drive_roots", lambda: [str(other)])
    assert str(other) in sd._drive_roots(str(tmp_path), None)


def test_override_env_still_wins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    only = tmp_path / "only"
    monkeypatch.setenv("COORDINATOR_DRIVE_ROOTS", str(only))
    monkeypatch.setattr(sd, "_fixed_drive_roots", lambda: ["Z:\\"])
    assert sd._drive_roots(str(tmp_path), None) == [str(only)]


def test_new_dir_on_a_non_cwd_drive_is_named(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    other = tmp_path / "other-drive"
    (other / "old").mkdir(parents=True)
    monkeypatch.setattr(sd, "_fixed_drive_roots", lambda: [str(other)])
    monkeypatch.setattr(sd, "show_toplevel", lambda _c: None)
    assert str(other / "e-new") not in _leg(tmp_path)
    (other / "e-new").mkdir()
    assert str(other / "e-new") in _leg(tmp_path)


def test_named_every_turn_and_chained_until_gone_and_again_on_return(tmp_path: Path, root: Path) -> None:
    assert _leg(tmp_path) == ""
    (root / "stray").mkdir()
    for extra in ({}, {}, {}, {"stop_hook_active": True}):
        assert str(root / "stray") in _leg(tmp_path, **extra)
    assert _baseline(tmp_path, root) == ["old"]
    shutil.rmtree(root / "stray")
    assert _leg(tmp_path) == ""
    (root / "stray").mkdir()
    assert str(root / "stray") in _leg(tmp_path)


def test_baselined_name_that_left_is_a_new_stray_on_return(tmp_path: Path, root: Path) -> None:
    (root / "keeper").mkdir()
    _leg(tmp_path)
    shutil.rmtree(root / "old")
    assert _leg(tmp_path) == ""
    (root / "old").mkdir()
    assert str(root / "old") in _leg(tmp_path)


def test_all_strays_and_homes_are_named(tmp_path: Path, root: Path) -> None:
    _leg(tmp_path)
    names = ["s1", "s2", "s3", "s4", "s5"]
    for name in names:
        (root / name).mkdir()
    text = _leg(tmp_path)
    for name in names:
        assert str(root / name) in text
    for home in ("<repo>/scratch/", "paths.scratch_root", "paths.build_root", "paths.durable_root"):
        assert home in text
    assert "\n" not in text


def test_friction_row_only_when_first_listed(tmp_path: Path, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows: list = []
    monkeypatch.setattr(sd, "record_friction", lambda _g, text, *_a: rows.append(text))
    _leg(tmp_path)
    (root / "stray").mkdir()
    _leg(tmp_path)
    _leg(tmp_path)
    assert len(rows) == 1 and str(root / "stray") in rows[0]


def test_enrolled_baselined_name_is_named_and_accept_silences_it(tmp_path: Path, root: Path, capsys) -> None:
    assert _leg(tmp_path) == ""
    assert strays.main(["enrol", str(root / "old")]) == 0
    assert str(root / "old") in _leg(tmp_path)
    assert str(root / "old") in _leg(tmp_path)
    assert strays.main(["accept", str(root / "old")]) == 0
    assert _leg(tmp_path) == ""


def test_enrolled_before_the_seed_survives_it(tmp_path: Path, root: Path, capsys) -> None:
    (root / "listed").mkdir()
    assert strays.main(["enrol", str(root / "listed")]) == 0
    text = _leg(tmp_path)
    assert str(root / "listed") in text and str(root / "old") not in text
    assert _baseline(tmp_path, root) == ["old"]


def test_accept_on_an_unseeded_root_keeps_the_others_silent(tmp_path: Path, root: Path, capsys) -> None:
    (root / "named").mkdir()
    assert strays.main(["accept", str(root / "named")]) == 0
    assert _leg(tmp_path) == ""


@pytest.mark.parametrize("target", ["missing", "old/deeper", "placed"])
def test_enrol_refuses(tmp_path: Path, root: Path, capsys, target: str) -> None:
    (root / "old" / "deeper").mkdir()
    (root / "placed" / ".git").mkdir(parents=True)
    path = str(root / target)
    assert strays.main(["enrol", str(root / "old"), path]) == 2
    assert Path(path).name in capsys.readouterr().err
    assert not (tmp_path / "drive-root-strays.json").exists()


def test_checkout_is_not_a_stray_and_a_listed_one_leaves(tmp_path: Path, root: Path) -> None:
    _leg(tmp_path)
    (root / "placed" / ".git").mkdir(parents=True)
    (root / "clone").mkdir()
    assert str(root / "clone") in _leg(tmp_path)
    assert str(root / "placed") not in _leg(tmp_path)
    (root / "clone" / ".git").mkdir()
    assert _leg(tmp_path) == ""


def test_documented_home_is_not_a_stray(tmp_path: Path, root: Path) -> None:
    (tmp_path / "registry").mkdir()
    (tmp_path / "registry" / "registry.toml").write_text(
        f'"paths.scratch_root" = "{(root / "documented").as_posix()}"\n', encoding="utf-8"
    )
    _leg(tmp_path)
    (root / "documented").mkdir()
    assert _leg(tmp_path) == ""


def test_override_absorbs_new_but_still_names_listed(tmp_path: Path, root: Path) -> None:
    _leg(tmp_path)
    (root / "listed").mkdir()
    _leg(tmp_path)
    (root / "allowed").mkdir()
    text = _leg(tmp_path, env={"COORDINATOR_ALLOW_DRIVE_ROOT_NEW_DIR": "1"})
    assert str(root / "listed") in text and str(root / "allowed") not in text
    assert str(root / "allowed") not in _leg(tmp_path, env={"PATH": "x"})


def test_override_is_caller_keyed_not_ambient(tmp_path: Path, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _leg(tmp_path)
    (root / "stray").mkdir()
    monkeypatch.setenv("COORDINATOR_ALLOW_DRIVE_ROOT_NEW_DIR", "1")
    assert str(root / "stray") in _leg(tmp_path, env={"PATH": "x"})


def test_unreadable_root_keeps_the_list(tmp_path: Path, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _leg(tmp_path)
    (root / "stray").mkdir()
    _leg(tmp_path)
    real = strays._top_level_dir_names
    monkeypatch.setattr(strays, "_top_level_dir_names", lambda _r: set())
    assert _leg(tmp_path) == ""
    monkeypatch.setattr(strays, "_top_level_dir_names", real)
    assert str(root / "stray") in _leg(tmp_path)


def test_three_aggregate_stops_name_the_stray_and_none_blocks(tmp_path: Path, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sd, "_FOLDED_LEGS", tuple(leg for leg in sd._FOLDED_LEGS if leg[0] == "guard_drive_root_new_dir")
    )
    for name in ("_receiver_state_sensor_handler", "_group_em_park_spool_handler"):
        monkeypatch.setattr(sd, name, lambda *_a, **_k: {})
    payload = {"payload": {"cwd": str(tmp_path), "session_id": "s", "transcript_path": ""}}
    asyncio.run(sd._handler(payload))
    (root / "stray").mkdir()
    for _ in range(3):
        result = asyncio.run(sd._handler(payload))
        assert "decision" not in result
        assert str(root / "stray") in result["systemMessage"]
