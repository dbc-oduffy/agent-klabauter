"""A recursive delete of a registered storage root is refused, by the engine's judge and by the fallback."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable, Dict, Iterator

import pytest

from coordinator_core import machine_resolver, protected_rm_target
from coordinator_core.bash_guards import destructive_rm_support
from coordinator_core.warm.tests import storage_root_forms as forms

Judge = Callable[[str, str], bool]
World = Callable[[Dict[str, str]], str]


def _by_engine(cmd: str, cwd: str) -> bool:
    return bool(destructive_rm_support._protected_rm_target(cmd, cwd))


def _by_fallback(cmd: str, cwd: str) -> bool:
    return bool(protected_rm_target.refusal(cmd, cwd))


def _find_by_engine(cmd: str, cwd: str) -> bool:
    return bool(destructive_rm_support.protected_find_start(cmd, cwd))


def _find_by_fallback(cmd: str, cwd: str) -> bool:
    return bool(protected_rm_target.find_refusal(cmd, cwd))


both = pytest.mark.parametrize("judge", [_by_engine, _by_fallback])


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    with forms.open_ground(tmp_path, monkeypatch) as ground:
        yield _built(ground / "w", monkeypatch)


def _built(w: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    for folder in forms.FOLDERS:
        (w / folder).mkdir(parents=True, exist_ok=True)
    for file in forms.FILES:
        (w / file).write_text("x", encoding="utf-8")
    if os.name != "nt":
        for link, to in forms.LINKS:
            (w / link).symlink_to(w / to, target_is_directory=True)
    reg = w / "home" / "machine-local"
    reg.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    for name in ("HOME", "USERPROFILE", "CLAUDE_HOME"):
        monkeypatch.setenv(name, str(w / "home"))
    monkeypatch.setattr(machine_resolver, "registry_dir", lambda *_a, **_k: reg)

    def write(files: Dict[str, str]) -> str:
        for name, text in files.items():
            (reg / name).write_text(text.replace("{w}", w.as_posix()), encoding="utf-8")
        return w.as_posix()

    return write


def _asked(judge: Judge, w: str, command: str) -> str:
    return forms.REFUSED if judge(command.replace("{w}", w), w + "/elsewhere") else forms.FREE


@both
@pytest.mark.parametrize("files, command, expected", [
    pytest.param(files, *row, id=f"{name}: {row[0]}") for name, files, rows in forms.CASES for row in rows
    if os.name != "nt" or not name.startswith("links")
])
def test_the_delete_gets_its_answer(world: World, judge: Judge, files: Dict[str, str], command: str, expected: str) -> None:
    assert _asked(judge, world(files), command) == expected


@pytest.mark.parametrize("judge", [_find_by_engine, _find_by_fallback])
@pytest.mark.parametrize("command, expected", forms.FIND_ROWS, ids=[command for command, _ in forms.FIND_ROWS])
def test_the_find_gets_its_answer(world: World, judge: Judge, command: str, expected: str) -> None:
    assert _asked(judge, world(forms.CASES[0][1]), command) == expected


@both
@pytest.mark.skipif(os.name == "nt", reason="second mounts are followed on Linux only")
@pytest.mark.parametrize("case, row", forms.MOUNT_ROWS, ids=[f"{case}: {row[0]}" for case, row in forms.MOUNT_ROWS])
def test_a_second_mount_changes_no_answer(
    world: World, monkeypatch: pytest.MonkeyPatch, judge: Judge, case: str, row: forms.Row
) -> None:
    """The mount is made up: a test may not mount. Only the search for a folder's other names is replaced."""
    w = world(next(files for name, files, _rows in forms.CASES if name == case))
    first = lambda path: path.replace(w + "/second", w + "/disk")  # noqa: E731
    holds, real = protected_rm_target._holds_something, protected_rm_target.os.path.realpath
    monkeypatch.setattr(protected_rm_target.sys, "platform", "linux")
    monkeypatch.setattr(protected_rm_target, "_holds_something", lambda path: holds(first(real(path))))
    for module in (protected_rm_target, destructive_rm_support):
        monkeypatch.setattr(module, "_mount_aliases", lambda path, _m=None: [first(path)] if first(path) != path else [])
    assert _asked(judge, w, row[0]) == row[1]


@both
def test_an_unreadable_file_adds_nothing_and_a_readable_one_still_counts(world: World, judge: Judge) -> None:
    w = world({"registry.local.toml": forms.CASES[0][1]["registry.local.toml"]})
    too_long = b"#" * (protected_rm_target._REGISTRY_BYTES + 1)
    Path(w, "home/machine-local/registry.toml").write_bytes(too_long)
    assert _asked(judge, w, "rm -rf {w}/disk/builds") == forms.REFUSED
    Path(w, "home/machine-local/registry.local.toml").write_bytes(too_long)
    assert _asked(judge, w, "rm -rf {w}/disk/builds") == forms.FREE


@both
def test_a_root_on_a_network_drive_counts_without_a_look(
    world: World, monkeypatch: pytest.MonkeyPatch, judge: Judge
) -> None:
    w = world({"registry.local.toml": "\"paths.protected_roots\" = ['{w}/disk/free/gone']\n"})
    monkeypatch.setattr(protected_rm_target, "_drive", lambda _path, _mounts: None)
    assert _asked(judge, w, "rm -rf {w}/disk/free") == forms.REFUSED


@both
def test_a_first_level_folder_that_cannot_be_listed_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch, judge: Judge
) -> None:
    w = world({"registry.local.toml": forms.CASES[0][1]["registry.local.toml"]})

    def fails(_path: str) -> None:
        raise PermissionError

    with monkeypatch.context() as patched:
        patched.setattr(protected_rm_target.os, "scandir", fails)
        assert _asked(judge, w, "rm -rf {w}/disk/durable/empty") == forms.REFUSED
