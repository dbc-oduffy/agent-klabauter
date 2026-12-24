"""Tests for `coordinator_core.env_locality`.

Every test here is host-independent by construction: the environment is
injected, never read ambiently, and the platform flags are monkeypatched.
A test that only passes on the box that wrote it would defeat the purpose of a
primitive whose whole job is to tell hosts apart.
"""

from __future__ import annotations

import ntpath
import os
import pathlib

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

from coordinator_core import env_locality as EL


# ------------------------------------------------------------ rung 0
def test_documented_contract_is_the_first_rung() -> None:
    """`CLAUDE_CODE_REMOTE` is the documented variable with an explicit
    negative guarantee; it must answer before any undocumented marker."""
    hit = EL.harness_rung({"CLAUDE_CODE_REMOTE": "true"})
    assert hit.call == "cloud"
    assert hit.confidence == "certain"
    assert hit.basis == "CLAUDE_CODE_REMOTE=true"


def test_documented_beats_undocumented_when_both_present() -> None:
    hit = EL.harness_rung({
        "CLAUDE_CODE_REMOTE": "true",
        "CLAUDE_CODE_CONTAINER_ID": "container_x--claude_code_remote--y",
    })
    assert hit.basis == "CLAUDE_CODE_REMOTE=true", (
        "an undocumented corroborator must never displace the documented "
        "contract as the stated basis"
    )


def test_undocumented_markers_are_high_not_certain() -> None:
    """They may raise confidence toward cloud; they may not claim certainty."""
    for env in ({"CLAUDE_CODE_CONTAINER_ID": "c--claude_code_remote--z"},
                {"CLAUDE_CODE_ENTRYPOINT": "remote_mobile"}):
        hit = EL.harness_rung(env)
        assert hit.call == "cloud"
        assert hit.confidence == "high"


def test_claudecode_without_remote_marker_reads_attended() -> None:
    hit = EL.harness_rung({"CLAUDECODE": "1"})
    assert hit.call == "attended"


def test_harness_rung_is_silent_when_harness_says_nothing() -> None:
    assert EL.harness_rung({}) is None
    assert EL.harness_rung({"PATH": "/usr/bin"}) is None


def test_remote_false_is_not_remote() -> None:
    """The documented guarantee is about the literal string `true`."""
    assert EL.harness_rung({"CLAUDE_CODE_REMOTE": "false"}) is None


def test_env_is_a_parameter_never_an_ambient_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Engine-side, the warm server's own `os.environ` belongs to its spawner.
    An explicitly-passed env must be the ONLY thing consulted."""
    monkeypatch.setenv("CLAUDE_CODE_REMOTE", "true")
    assert EL.harness_rung({}) is None, (
        "passing an explicit env must not fall back to os.environ"
    )


# ------------------------------------------------------------ silicon
@pytest.mark.parametrize("brand,expected", [
    ("Intel(R) Core(TM) Ultra 9 285K", "consumer"),
    ("AMD Ryzen 9 7950X 16-Core Processor", "consumer"),
    ("Apple M3 Pro", "consumer"),
    ("Intel(R) Xeon(R) Processor @ 2.80GHz", "server-masked"),
    ("Intel(R) Xeon(R) Gold 6248R CPU @ 3.00GHz", "server-real"),
    ("Intel(R) Xeon(R) Platinum 8175M CPU @ 2.50GHz", "server-real"),
    ("AMD EPYC 7763 64-Core Processor", "server-real"),
    ("QEMU Virtual CPU version 2.5+", "explicit-vm"),
    ("", "unknown"),
])
def test_silicon_classification(brand, expected) -> None:
    assert EL._silicon_class(brand) == expected


def test_masked_server_is_what_separates_cloud_from_a_rack() -> None:
    """A SKU designator is the difference between real server silicon (which a
    homelab may also have) and a hypervisor's generic model (which is the
    cloud tell)."""
    assert EL._silicon_class("Intel(R) Xeon(R) Processor @ 2.80GHz") == "server-masked"
    assert EL._silicon_class("Intel(R) Xeon(R) CPU E5-2680 v4 @ 2.40GHz") == "server-real"


def test_cpu_brand_read_is_bounded(tmp_path: Path) -> None:
    """The reader must not depend on the whole file: /proc/cpuinfo repeats a
    block per core, and both fields live in the first block."""
    f = tmp_path / "cpuinfo"
    f.write_text("processor\t: 0\nmodel name\t: Intel(R) Core(TM) Ultra 9 285K\n"
                 "microcode\t: 0x114\n" + ("filler\t: x\n" * 5000))
    brand, micro = EL._cpu_brand_linux(str(f))
    assert brand == "Intel(R) Core(TM) Ultra 9 285K"
    assert micro == "0x114"


def test_cpu_brand_read_survives_a_missing_file() -> None:
    assert EL._cpu_brand_linux("/nonexistent/cpuinfo") == ("", "")


# ------------------------------------------------------------ rung 1
def _force_linux(monkeypatch) -> None:
    monkeypatch.setattr(EL, "IS_WINDOWS", False)
    monkeypatch.setattr(EL, "IS_DARWIN", False)
    monkeypatch.setattr(EL, "IS_LINUX", True)


class _Uname:
    def __init__(self, release) -> None:
        self.release = release
        self.machine = "x86_64"
        self.nodename = "host"


def test_wsl_is_attended_and_says_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The highest-stakes case: WSL presents as Linux but needs the WINDOWS
    guards, so the basis must name the Windows host, not merely 'not cloud'."""
    _force_linux(monkeypatch)
    monkeypatch.setattr(EL.os, "uname",
                        lambda: _Uname("6.6.114.1-microsoft-standard-WSL2"), raising=False)
    got = EL._machine_rung_uncached({})
    assert got.call == "attended"
    assert got.confidence == "certain"
    assert "Windows host" in got.basis


def test_consumer_silicon_rescues_a_nested_vm_on_a_laptop(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Docker-Desktop-class VM is a headless VM by shape, but the host CPU
    passes through -- consumer silicon means somebody's machine is underneath."""
    _force_linux(monkeypatch)
    monkeypatch.setattr(EL.os, "uname", lambda: _Uname("6.1.0-linuxkit"), raising=False)
    monkeypatch.setattr(EL, "_cpu_brand_linux",
                        lambda *a: ("AMD Ryzen 9 7950X 16-Core Processor", "0xa601206"))
    got = EL._machine_rung_uncached({})
    assert got.call == "attended"
    assert got.confidence == "high"


def test_masked_silicon_with_synthetic_microcode_is_cloud(monkeypatch: pytest.MonkeyPatch) -> None:
    _force_linux(monkeypatch)
    monkeypatch.setattr(EL.os, "uname", lambda: _Uname("6.18.44-fc-v24"), raising=False)
    monkeypatch.setattr(EL, "_cpu_brand_linux",
                        lambda *a: ("Intel(R) Xeon(R) Processor @ 2.80GHz", "0x1"))
    got = EL._machine_rung_uncached({})
    assert got.call == "cloud"
    assert got.confidence == "high"


def test_generic_hypervisor_brand_stays_suspect(monkeypatch: pytest.MonkeyPatch) -> None:
    """The one irreducible band. Rounding this to either answer is the defect
    the third state exists to prevent."""
    _force_linux(monkeypatch)
    monkeypatch.setattr(EL.os, "uname", lambda: _Uname("5.15.0-generic"), raising=False)
    monkeypatch.setattr(EL, "_cpu_brand_linux",
                        lambda *a: ("QEMU Virtual CPU version 2.5+", "0x1"))
    monkeypatch.setattr(EL.os.path, "exists", lambda p: False)
    got = EL._machine_rung_uncached({})
    assert got.call == "suspect"
    assert got.confidence == "low"


def test_windows_falls_back_to_env_when_registry_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(EL, "IS_WINDOWS", True)
    monkeypatch.setattr(EL, "IS_DARWIN", False)
    monkeypatch.setattr(EL, "IS_LINUX", False)
    got = EL._machine_rung_uncached({"PROCESSOR_IDENTIFIER": "Intel64 Family 6"})
    assert got.call == "attended"


def test_darwin_is_settled_without_touching_the_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(EL, "IS_WINDOWS", False)
    monkeypatch.setattr(EL, "IS_DARWIN", True)
    monkeypatch.setattr(EL, "IS_LINUX", False)

    def _explode(*a, **k):
        raise AssertionError("darwin must not read the filesystem")

    # Undone before teardown, whose fixtures open files themselves.
    with monkeypatch.context() as patched:
        patched.setattr(EL.os, "open", _explode)
        got = EL._machine_rung_uncached({})
    assert got.call == "attended"


# ------------------------------------------------------------ contract
def test_calls_and_confidences_come_from_the_closed_vocabularies() -> None:
    got = EL.locality()
    assert got.call in EL.CALLS
    assert got.confidence in EL.CONFIDENCES


def test_harness_rung_wins_over_machine_rung(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rung 0 is a contract, rung 1 an inference. Where they disagree, the
    contract wins."""
    _force_linux(monkeypatch)
    monkeypatch.setattr(EL, "_cpu_brand_linux",
                        lambda *a: ("Intel(R) Core(TM) Ultra 9 285K", "0x114"))
    monkeypatch.setattr(EL.os, "uname", lambda: _Uname("6.1.0"), raising=False)
    EL._MACHINE_CACHE.clear()
    got = EL.locality({"CLAUDE_CODE_REMOTE": "true"})
    assert got.call == "cloud" and got.rung == "harness"


def test_cross_check_surfaces_disagreement(monkeypatch: pytest.MonkeyPatch) -> None:
    _force_linux(monkeypatch)
    monkeypatch.setattr(EL, "_cpu_brand_linux",
                        lambda *a: ("Intel(R) Core(TM) Ultra 9 285K", "0x114"))
    monkeypatch.setattr(EL.os, "uname", lambda: _Uname("6.1.0"), raising=False)
    out = EL.cross_check({"CLAUDE_CODE_REMOTE": "true"})
    assert out["agree"] is False, "harness says cloud, silicon says attended"
    assert out["effective"].rung == "harness"


def test_cross_check_agree_is_none_when_harness_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    _force_linux(monkeypatch)
    monkeypatch.setattr(EL.os, "uname", lambda: _Uname("6.1.0"), raising=False)
    out = EL.cross_check({})
    assert out["agree"] is None


def test_machine_rung_is_memoized(monkeypatch: pytest.MonkeyPatch) -> None:
    EL._MACHINE_CACHE.clear()
    EL.machine_rung({})
    calls = []
    monkeypatch.setattr(EL, "_machine_rung_uncached",
                        lambda env: calls.append(1) or EL.Locality("x", "low", "m", "b"))
    EL.machine_rung({})
    assert calls == [], "rung 1 is machine-constant and must not recompute"
    EL._MACHINE_CACHE.clear()


def test_module_spawns_nothing() -> None:
    """The primitive exists because the shell-out alternative costs a spawn and
    a 127.8 ms tail. Checked over the parsed AST, not the source text: the
    module docstring names `platform.system()` and `systemd-detect-virt` in
    order to explain why it does NOT use them, and a grep cannot tell an
    explanation apart from a call site."""
    import ast

    tree = ast.parse(pathlib.Path(EL.__file__).read_text(encoding="utf-8"))
    banned_modules = {"subprocess", "platform", "commands", "pty"}
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not (imported & banned_modules), (
        f"env_locality must not import {sorted(imported & banned_modules)}"
    )

    banned_calls = {"system", "popen", "spawnv", "execv", "check_output", "run"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in banned_calls, (
                f"env_locality must not call {node.func.attr!r} "
                f"(line {node.lineno})"
            )


# ------------------------------------------------------------ accelerator
def _clear_accel(monkeypatch) -> None:
    EL._ACCEL_CACHE.clear()
    monkeypatch.setattr(EL, "IS_WINDOWS", False)
    monkeypatch.setattr(EL, "IS_DARWIN", False)
    monkeypatch.setattr(EL, "IS_LINUX", True)


def test_accel_calls_come_from_the_closed_vocabulary() -> None:
    got = EL.accelerator({})
    assert got.call in EL.ACCEL_CALLS
    assert got.confidence in EL.CONFIDENCES


def test_scan_path_for_finds_a_file_with_no_exec(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(EL, "IS_WINDOWS", False)
    target = tmp_path / "nvidia-smi"
    target.write_text("#!/bin/sh\n")
    assert EL._scan_path_for("nvidia-smi", {"PATH": str(tmp_path)}) is True
    assert EL._scan_path_for("nvidia-smi", {"PATH": str(tmp_path / "nope")}) is False


def test_scan_path_for_respects_pathext_on_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(EL, "IS_WINDOWS", True)
    monkeypatch.setattr(EL.os, "pathsep", ";")
    target = tmp_path / "nvidia-smi.EXE"
    target.write_text("")
    env = {"PATH": str(tmp_path), "PATHEXT": ".EXE;.BAT"}
    assert EL._scan_path_for("nvidia-smi", env) is True
    assert EL._scan_path_for("other-tool", env) is False


def test_scan_path_for_empty_path_is_false() -> None:
    assert EL._scan_path_for("nvidia-smi", {}) is False


def test_nvidia_via_path_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_accel(monkeypatch)
    monkeypatch.setattr(EL, "_scan_path_for", lambda name, env: True)
    got = EL._accelerator_uncached({})
    assert got.call == "nvidia"
    assert got.confidence == "high"
    assert "PATH" in got.basis


def test_nvidia_via_linux_proc_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_accel(monkeypatch)
    monkeypatch.setattr(EL, "_scan_path_for", lambda name, env: False)
    monkeypatch.setattr(EL.os.path, "exists", lambda p: p == "/proc/driver/nvidia")
    got = EL._accelerator_uncached({})
    assert got.call == "nvidia"
    assert "/proc/driver/nvidia" in got.basis


def test_nvidia_via_linux_dev_node(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_accel(monkeypatch)
    monkeypatch.setattr(EL, "_scan_path_for", lambda name, env: False)
    monkeypatch.setattr(EL.os.path, "exists", lambda p: p == "/dev/nvidia0")
    got = EL._accelerator_uncached({})
    assert got.call == "nvidia"
    assert "/dev/nvidia0" in got.basis


def test_nvidia_via_windows_system32(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(EL, "IS_WINDOWS", True)
    monkeypatch.setattr(EL, "IS_DARWIN", False)
    monkeypatch.setattr(EL, "IS_LINUX", False)
    monkeypatch.setattr(EL, "_scan_path_for", lambda name, env: False)
    monkeypatch.setattr(EL.os.path, "join", ntpath.join)
    monkeypatch.setattr(EL.os.path, "exists",
                        lambda p: p == r"C:\Windows\System32\nvidia-smi.exe")
    got = EL._accelerator_uncached({})
    assert got.call == "nvidia"
    assert "System32" in got.basis


def test_mps_on_apple_silicon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(EL, "IS_WINDOWS", False)
    monkeypatch.setattr(EL, "IS_DARWIN", True)
    monkeypatch.setattr(EL, "IS_LINUX", False)
    monkeypatch.setattr(EL, "_scan_path_for", lambda name, env: False)

    def _apple_uname() -> _Uname:
        u = _Uname("23.0.0")
        u.machine = "arm64"
        return u

    monkeypatch.setattr(EL.os, "uname", _apple_uname, raising=False)
    got = EL._accelerator_uncached({})
    assert got.call == "mps"
    assert got.confidence == "high"


def test_none_on_intel_mac(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(EL, "IS_WINDOWS", False)
    monkeypatch.setattr(EL, "IS_DARWIN", True)
    monkeypatch.setattr(EL, "IS_LINUX", False)
    monkeypatch.setattr(EL, "_scan_path_for", lambda name, env: False)
    monkeypatch.setattr(EL.os, "uname", lambda: _Uname("23.0.0"), raising=False)  # machine=x86_64
    got = EL._accelerator_uncached({})
    assert got.call == "none"
    assert "Intel" in got.basis


def test_none_high_confidence_on_masked_server_silicon(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_accel(monkeypatch)
    monkeypatch.setattr(EL, "_scan_path_for", lambda name, env: False)
    monkeypatch.setattr(EL.os.path, "exists", lambda p: False)
    monkeypatch.setattr(EL, "machine_rung",
                        lambda env, force=False: EL.Locality(
                            "cloud", "high", "machine",
                            "masked server silicon (Xeon), microcode=0x1"))
    got = EL._accelerator_uncached({})
    assert got.call == "none"
    assert got.confidence == "high"


def test_unknown_when_passthrough_device_with_no_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_accel(monkeypatch)
    monkeypatch.setattr(EL, "_scan_path_for", lambda name, env: False)
    monkeypatch.setattr(EL, "machine_rung",
                        lambda env, force=False: EL.Locality(
                            "attended", "medium", "machine", "peripherals present"))
    monkeypatch.setattr(EL.os.path, "exists", lambda p: p == "/dev/dri")
    got = EL._accelerator_uncached({})
    assert got.call == "unknown"
    assert got.confidence == "low"


def test_none_when_no_signal_at_all(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_accel(monkeypatch)
    monkeypatch.setattr(EL, "_scan_path_for", lambda name, env: False)
    monkeypatch.setattr(EL, "machine_rung",
                        lambda env, force=False: EL.Locality(
                            "attended", "medium", "machine", "peripherals present"))
    monkeypatch.setattr(EL.os.path, "exists", lambda p: False)
    got = EL._accelerator_uncached({})
    assert got.call == "none"
    assert got.confidence == "medium"


def test_accelerator_is_memoized(monkeypatch: pytest.MonkeyPatch) -> None:
    EL._ACCEL_CACHE.clear()
    EL.accelerator({})
    calls = []
    monkeypatch.setattr(EL, "_accelerator_uncached",
                        lambda env: calls.append(1) or EL.Accel("x", "low", "p", "b"))
    EL.accelerator({})
    assert calls == [], "accelerator is machine-constant and must not recompute"
    EL._ACCEL_CACHE.clear()


def test_accelerator_env_is_a_parameter(monkeypatch: pytest.MonkeyPatch) -> None:
    """Passing an explicit env must be the only thing consulted -- ambient
    os.environ must never be read, matching locality()'s own guarantee."""
    monkeypatch.setattr(EL, "IS_WINDOWS", True)
    monkeypatch.setattr(EL, "IS_DARWIN", False)
    monkeypatch.setattr(EL, "IS_LINUX", False)
    monkeypatch.setenv("PATH", r"C:\somewhere-nvidia-lives")  # abs-path-ok: fake test-only path, never resolved
    assert EL._scan_path_for("nvidia-smi", {}) is False


def test_winreg_key_path_has_single_separators() -> None:
    """A raw-string registry path resolves to DOUBLED separators and is not a
    valid key. It would raise on Windows, be swallowed by the fallback's broad
    except, and present as the env-var path working normally -- a silent
    fallback masking the bug it was written to cover. Not reproducible from a
    non-Windows host, so it is pinned here instead."""
    src = pathlib.Path(EL.__file__).read_text(encoding="utf-8")
    line = next(ln for ln in src.splitlines() if "CentralProcessor" in ln)
    literal = line[line.index('"'):line.rindex('"') + 1]
    assert eval(literal) == "HARDWARE\\DESCRIPTION\\System\\CentralProcessor\\0"


# ------------------------------------------------------------ box_hardware
def _set_os(monkeypatch: pytest.MonkeyPatch, which: str) -> None:
    monkeypatch.setattr(EL, "IS_WINDOWS", which == "windows")
    monkeypatch.setattr(EL, "IS_DARWIN", which == "darwin")
    monkeypatch.setattr(EL, "IS_LINUX", which == "linux")


def test_meminfo_parse_is_bytes() -> None:
    assert EL._parse_meminfo_bytes("MemFree: 1 kB\nMemTotal:       2048 kB\n") == 2048 * 1024
    assert EL._parse_meminfo_bytes("nothing") is None


def test_cpuinfo_physical_cores_counts_distinct_cores() -> None:
    text = ("processor : 0\nphysical id : 0\ncore id : 0\n\n"
            "processor : 1\nphysical id : 0\ncore id : 0\n\n"
            "processor : 2\nphysical id : 0\ncore id : 1\n\n"
            "processor : 3\nphysical id : 1\ncore id : 0\n")
    assert EL._physical_cores_from_cpuinfo(text) == 3
    assert EL._physical_cores_from_cpuinfo("processor : 0\nmodel name : x\n") is None


def test_core_record_count_skips_other_relations() -> None:
    def rec(rel: int, size: int = 16) -> bytes:
        return rel.to_bytes(4, "little") + size.to_bytes(4, "little") + b"\0" * (size - 8)
    assert EL._count_core_records(rec(0) + rec(0) + rec(2, 24) + rec(0)) == 3
    assert EL._count_core_records(b"") is None


def test_box_hardware_linux_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_os(monkeypatch, "linux")
    monkeypatch.setattr(EL, "_cpu_brand_linux", lambda: ("AMD Ryzen 9 9950X3D2", "0x1"))
    monkeypatch.setattr(EL, "_read_text", lambda p: (
        "MemTotal: 1024 kB\n" if p.endswith("meminfo")
        else "physical id : 0\ncore id : 0\n\nphysical id : 0\ncore id : 1\n"))
    monkeypatch.setattr(EL.os, "cpu_count", lambda: 8)
    hw = EL.box_hardware({}, force=True)
    assert hw == EL.BoxHardware("AMD Ryzen 9 9950X3D2", 2, 8, 1024 * 1024)


def test_box_hardware_windows_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_os(monkeypatch, "windows")
    monkeypatch.setattr(EL, "_cpu_brand_windows", lambda env: "Intel Brand")
    monkeypatch.setattr(EL, "_windows_physical_cores", lambda: 24)
    monkeypatch.setattr(EL, "_windows_ram_bytes", lambda: 96 << 30)
    monkeypatch.setattr(EL.os, "cpu_count", lambda: 24)
    assert EL.box_hardware({}, force=True) == EL.BoxHardware("Intel Brand", 24, 24, 96 << 30)


def test_box_hardware_darwin_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_os(monkeypatch, "darwin")
    vals = {"machdep.cpu.brand_string": "Apple M4 Pro", "hw.physicalcpu": 12,
            "hw.memsize": 24 << 30}
    monkeypatch.setattr(EL, "_darwin_sysctl", lambda name, as_str=False: vals[name])
    monkeypatch.setattr(EL.os, "cpu_count", lambda: 12)
    assert EL.box_hardware({}, force=True) == EL.BoxHardware("Apple M4 Pro", 12, 12, 24 << 30)


def test_box_hardware_unreadable_fields_degrade_to_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_os(monkeypatch, "linux")

    def boom(*a: object, **k: object) -> None:
        raise OSError("denied")
    monkeypatch.setattr(EL, "_cpu_brand_linux", boom)
    monkeypatch.setattr(EL, "_read_text", boom)
    monkeypatch.setattr(EL.os, "cpu_count", lambda: None)
    assert EL.box_hardware({}, force=True) == EL.BoxHardware(None, None, None, None)
    _set_os(monkeypatch, "windows")
    monkeypatch.setattr(EL, "_cpu_brand_windows", boom)
    monkeypatch.setattr(EL, "_windows_physical_cores", boom)
    monkeypatch.setattr(EL, "_windows_ram_bytes", boom)
    assert EL.box_hardware({}, force=True) == EL.BoxHardware(None, None, None, None)


def test_box_hardware_second_call_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    EL._HARDWARE_CACHE.clear()
    EL.box_hardware({})
    calls: list = []
    monkeypatch.setattr(EL, "_box_hardware_uncached",
                        lambda env: calls.append(1) or EL.BoxHardware(None, None, None, None))
    EL.box_hardware({})
    assert calls == []
    EL._HARDWARE_CACHE.clear()


def test_box_hardware_live_read_spawns_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    def no_spawn(*a: object, **k: object) -> None:
        raise AssertionError("box_hardware spawned a process")
    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    hw = EL.box_hardware(dict(os.environ), force=True)
    assert hw.logical_cores is None or hw.logical_cores >= 1
    EL._HARDWARE_CACHE.clear()
