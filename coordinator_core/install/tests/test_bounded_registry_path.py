"""Tests for bounded_registry_path: per-mount bound, mount derivation, repo-key filter."""

from __future__ import annotations

import threading
import time

import pytest

from coordinator_core import bounded_io
from coordinator_core.install import bounded_registry_path as brp


@pytest.fixture(autouse=True)
def _clean():
    brp._reset_for_tests()
    yield
    brp._reset_for_tests()


@pytest.fixture
def release():
    event = threading.Event()
    yield event
    event.set()
    deadline = time.monotonic() + 2
    while bounded_io._stalled and time.monotonic() < deadline:
        time.sleep(0.01)


PLATFORMS = [
    ("linux", "/mnt/hung-linux/repo-a", "/mnt/hung-linux/repo-b"),
    ("darwin", "/Volumes/hung-mac/repo-a", "/Volumes/hung-mac/repo-b"),
    ("win32", "Q:\\repos\\a", "Q:\\repos\\b"),
]


@pytest.mark.deliberate_wall_clock(reason="the mount hangs; the deadline must end each read")
@pytest.mark.parametrize("platform,path_a,path_b", PLATFORMS)
def test_hung_mount_warns_once_inside_bound(platform, path_a, path_b, monkeypatch, capsys, release):
    monkeypatch.setattr(brp.sys, "platform", platform)
    monkeypatch.setattr(brp, "_load_mount_table", lambda: None)
    calls = []

    def blocking_stat():
        calls.append(1)
        release.wait(10)
        return True

    t0 = time.monotonic()
    first = brp.touch_registry_path("repos.a", path_a, blocking_stat, default=False)
    second = brp.touch_registry_path("repos.b", path_b, blocking_stat, default=False)
    elapsed = time.monotonic() - t0

    assert first is False and second is False
    assert elapsed < 2 * bounded_io.READ_DEADLINE_SECS + 0.25
    assert len(calls) == 1
    out = capsys.readouterr().out
    warns = [line for line in out.splitlines() if line.startswith("[WARN]")]
    assert len(warns) == 1
    assert "repos.a" in warns[0] and brp.mount_of(path_a) in warns[0]


def test_responsive_mount_returns_fn_value_and_propagates_errors(monkeypatch):
    monkeypatch.setattr(brp, "_load_mount_table", lambda: None)
    assert brp.touch_registry_path("repos.x", "/srv/ok/repo", lambda: 7, default=0) == 7

    def boom():
        raise FileNotFoundError("gone")

    with pytest.raises(FileNotFoundError):
        brp.touch_registry_path("repos.x", "/srv/ok/repo", boom, default=0)


def test_mount_of_longest_prefix_from_table(monkeypatch):
    monkeypatch.setattr(brp.sys, "platform", "linux")
    monkeypatch.setattr(brp, "_load_mount_table", lambda: ["/", "/mnt", "/mnt/yancy"])
    assert brp.mount_of("/mnt/yancy/deep/repo") == "/mnt/yancy"
    assert brp.mount_of("/mnt/yancyx/repo") == "/mnt"
    assert brp.mount_of("/home/u/repo") == "/"


def test_mount_of_fallback_first_three_parts_without_table(monkeypatch):
    monkeypatch.setattr(brp.sys, "platform", "darwin")
    monkeypatch.setattr(brp, "_load_mount_table", lambda: None)
    assert brp.mount_of("/Volumes/Ext/repos/a") == "/Volumes/Ext"


def test_mount_of_windows_drive_and_unc(monkeypatch):
    monkeypatch.setattr(brp.sys, "platform", "win32")
    assert brp.mount_of("D:\\work\\repo") == brp.mount_of("d:\\other")
    assert brp.mount_of("\\\\srv\\share\\x\\y") == brp.mount_of("\\\\srv\\share\\z")
    assert brp.mount_of("D:\\a") != brp.mount_of("E:\\a")


def test_mount_of_does_not_touch_filesystem(monkeypatch):
    monkeypatch.setattr(brp.sys, "platform", "linux")
    monkeypatch.setattr(brp, "_load_mount_table", lambda: ["/"])
    import os

    def fail(*a, **k):
        raise AssertionError("filesystem touched")

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "stat", fail)
        assert brp.mount_of("/nonexistent/x") == "/"


@pytest.mark.parametrize(
    "key,expected",
    [
        ("repos.agent_klabauter", True),
        ("repos.delphi_store", True),
        ("repos.fleet_root", False),
        ("repos.store", False),
        ("repos.data_store_root", False),
        ("repos.stores.main", False),
        ("store.root", False),
        ("paths.cache", False),
        ("", False),
    ],
)
def test_is_repo_key(key, expected):
    assert brp.is_repo_key(key) is expected


def test_is_repo_key_reuses_container_keys_from_git_hook_install():
    keys = brp._container_registry_keys()
    assert "repos.fleet_root" in keys
    for key in keys:
        assert brp.is_repo_key(key) is False
