"""Tests for ``coordinator_core.host_facts``."""

from __future__ import annotations

import platform
import sys

import pytest

from coordinator_core import host_facts

NAMES = ("system", "node", "machine", "release", "version")
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows host facts")


@pytest.mark.parametrize("name", NAMES)
def test_equals_platform_on_this_os(name):
    value = getattr(host_facts, name)()
    assert isinstance(value, str)
    assert value == getattr(platform, name)()


@windows_only
def test_windows_answers_without_wmi_or_ver(monkeypatch):
    expected = {name: getattr(platform, name)() for name in NAMES}

    def refuse(*args, **kwargs):
        raise AssertionError("WMI or ver was queried")

    monkeypatch.setattr(platform, "_wmi_query", refuse, raising=False)
    monkeypatch.setattr(platform, "_syscmd_ver", refuse)
    monkeypatch.setattr(platform, "_uname_cache", None)
    assert {name: getattr(host_facts, name)() for name in NAMES} == expected


@windows_only
def test_windows_does_not_import_platform(monkeypatch):
    monkeypatch.setitem(sys.modules, "platform", None)
    assert all(getattr(host_facts, name)() for name in NAMES)


@pytest.mark.parametrize("name", NAMES)
def test_off_windows_returns_the_platform_value(monkeypatch, name):
    monkeypatch.setattr(host_facts.sys, "platform", "linux")
    monkeypatch.setattr(platform, name, lambda: f"posix-{name}")
    assert getattr(host_facts, name)() == f"posix-{name}"


@pytest.mark.parametrize(
    ("version", "is_client", "expected"),
    [
        ((10, 0, 26100), True, "11"),
        ((10, 0, 22000), True, "11"),
        ((10, 0, 21999), True, "10"),
        ((10, 0, 19045), True, "10"),
        ((10, 1, 0), True, "post11"),
        ((6, 3, 9600), True, "8.1"),
        ((6, 1, 7601), True, "7"),
        ((10, 0, 26100), False, "2025Server"),
        ((10, 0, 26099), False, "2022Server"),
        ((10, 0, 20348), False, "2022Server"),
        ((10, 0, 17763), False, "2019Server"),
        ((10, 0, 14393), False, "2016Server"),
        ((4, 0, 0), True, ""),
    ],
)
def test_release_and_version_by_build(monkeypatch, version, is_client, expected):
    monkeypatch.setattr(host_facts.sys, "platform", "win32")
    monkeypatch.setattr(host_facts, "_rtl_version", lambda: (*version, 1 if is_client else 3))
    assert host_facts.release() == expected
    assert host_facts.version() == "%d.%d.%d" % version


def test_unreadable_windows_version_is_blank(monkeypatch):
    monkeypatch.setattr(host_facts.sys, "platform", "win32")
    monkeypatch.setattr(host_facts, "_rtl_version", lambda: None)
    assert (host_facts.release(), host_facts.version()) == ("", "")


@pytest.mark.parametrize(
    ("code", "expected"), [(0x8664, "AMD64"), (0xAA64, "ARM64"), (0x14C, "x86")]
)
def test_native_machine_outranks_the_environment(monkeypatch, code, expected):
    monkeypatch.setattr(host_facts.sys, "platform", "win32")
    monkeypatch.setattr(host_facts, "_native_machine_code", lambda: code)
    monkeypatch.setenv("PROCESSOR_ARCHITEW6432", "wrong")
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "wrong")
    assert host_facts.machine() == expected


@pytest.mark.parametrize("code", [None, 0x1C4])
@pytest.mark.parametrize(
    ("wow", "arch", "expected"),
    [("AMD64", "x86", "AMD64"), ("", "ARM64", "ARM64"), (None, None, "")],
)
def test_machine_falls_back_to_the_environment(monkeypatch, code, wow, arch, expected):
    monkeypatch.setattr(host_facts.sys, "platform", "win32")
    monkeypatch.setattr(host_facts, "_native_machine_code", lambda: code)
    for key, value in (("PROCESSOR_ARCHITEW6432", wow), ("PROCESSOR_ARCHITECTURE", arch)):
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    assert host_facts.machine() == expected


def test_windows_node_is_blank_when_the_hostname_fails(monkeypatch):
    import socket

    def fail():
        raise OSError("no hostname")

    monkeypatch.setattr(host_facts.sys, "platform", "win32")
    monkeypatch.setattr(socket, "gethostname", fail)
    assert host_facts.node() == ""
