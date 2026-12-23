"""The warm engine's path lookups give the same answer as the system's own, without the mount manager."""

from __future__ import annotations

import inspect
import ntpath
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.warm import final_path

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="ntpath's lookup exists on Windows only")


def test_nothing_is_replaced_off_windows(monkeypatch):
    monkeypatch.setattr(final_path.sys, "platform", "linux")
    before = getattr(ntpath, "_getfinalpathname", None)
    assert final_path.install() is False
    assert getattr(ntpath, "_getfinalpathname", None) is before


@pytest.fixture
def lookups():
    original = ntpath._getfinalpathname
    seen = []

    def counted(path):
        seen.append(path)
        return original(path)

    return original, final_path._build(counted), seen


@windows_only
def test_same_answer_and_no_call_to_the_systems_own_lookup(lookups, tmp_path):
    original, ours, seen = lookups
    long_dir = tmp_path / ("x" * 100) / ("y" * 100) / ("z" * 100)
    os.makedirs("\\\\?\\" + str(long_dir))
    (tmp_path / "Mixed Case ü.txt").write_text("x", encoding="utf-8")
    drive = ntpath.splitdrive(str(tmp_path))[0] + "\\"
    for path in (str(tmp_path), str(tmp_path / "mixed case Ü.TXT"), "\\\\?\\" + str(long_dir), drive, sys.executable, "."):
        assert ours(path) == original(path)
    assert seen == []


@windows_only
def test_a_junction_is_followed(lookups, tmp_path):
    original, ours, seen = lookups
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    assert ours(str(link)) == original(str(link))
    assert ours(str(link)).endswith("\\target")
    assert seen == []


@windows_only
@pytest.mark.parametrize("name", ["missing", "a\0b", "bad?name"])
def test_a_path_that_cannot_be_opened_fails_as_before(lookups, tmp_path, name):
    original, ours, _seen = lookups
    path = str(tmp_path / name)
    with pytest.raises((OSError, ValueError)) as expected:
        original(path)
    with pytest.raises(type(expected.value)) as got:
        ours(path)
    assert getattr(got.value, "winerror", None) == getattr(expected.value, "winerror", None)


@windows_only
@pytest.mark.parametrize("times", [0, 2])
def test_a_device_without_exactly_one_letter_goes_to_the_systems_own_lookup(tmp_path, monkeypatch, times):
    monkeypatch.setattr(final_path, "_LETTERS", ntpath.splitdrive(str(tmp_path))[0][0] * times)
    seen = []
    assert final_path._build(lambda path: seen.append(path) or "system")(str(tmp_path)) == "system"
    assert seen == [str(tmp_path)]


@pytest.mark.parametrize(
    "path, share",
    [
        (r"\\host\share\x", True), ("//host/share/x", True), (r"\\?\UNC\host\share", True), (r"\\?\unc\host\share", True),
        (r"\\?\C:\x", False), (r"\\.\C:\x", False), (r"C:\x", False), ("x", False),
    ],
)
def test_only_a_share_skips_the_first_open(path, share):
    assert final_path._is_share(path) is share


def test_the_server_and_its_workers_install_it():
    from coordinator_core.warm import server

    for entry in (server.main, server._worker_process_init):
        assert "final_path.install()" in inspect.getsource(entry)


@windows_only
def test_installed_once_and_used_by_resolve(tmp_path):
    code = (
        "import ntpath, sys; from pathlib import Path; from coordinator_core.warm import final_path as f\n"
        "want = Path(sys.argv[1]).resolve(); assert f.install() is True; assert f.install() is False\n"
        "assert ntpath._getfinalpathname.without_mount_manager; assert Path(sys.argv[1]).resolve() == want\n"
    )
    root = Path(__file__).resolve().parents[3]
    env = {**os.environ, "PYTHONPATH": str(root)}
    subprocess.run([sys.executable, "-c", code, str(tmp_path)], check=True, cwd=root, env=env)
