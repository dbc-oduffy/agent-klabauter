"""test_with_tier_t_slot_win32_shim_resolution.py -- coverage for the win32
argv[0] resolution `with-tier-t-slot` added to fix
state/cross-repo/inbox/2026-09-23-example-cockpit-repo-em-with-tier-t-slot-cannot-launch-npm-bin-shims-on-win32.md.

`subprocess.Popen([shim_path, *args])` on win32 cannot launch an npm
`node_modules/.bin/<name>` shim in ANY of its three shapes (extensionless
POSIX shim: WinError 193; `.cmd`: cmd.exe parse error; a bare relative
`.cmd` path: WinError 2) -- only `node <script>` worked. The fix parses an
npm `cmd-shim`-format `.cmd` for its JS target and launches
`[node, <target>, *args]` directly -- a plain argv, never `cmd.exe`, never
`shell=True` (EM ruling 2026-09-23: no shell-out for this fix).

This suite pins:
  1. A cmd-shim-format `.cmd` (extensionless argv[0], PATHEXT-resolved) is
     parsed to its JS target and launched with the original args intact.
  2. A non-npm `.cmd` (arbitrary batch content) fails loudly with a
     one-line message naming the target and the `node <script>` workaround
     -- never silently, never via cmd.exe.
  3. The POSIX path (`sys.platform != "win32"`) is a no-op passthrough.

Loads `with-tier-t-slot` in-process (no `.py` suffix, not import-
discoverable), mirroring `test_with_suite_mutex.py::_load_wrapper_module`,
so the pure resolution functions are reachable without a subprocess
boundary.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import shutil
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = [pytest.mark.cadence]

_REPO_ROOT = Path(__file__).resolve().parents[3]
_WRAPPER = _REPO_ROOT / "coordinator" / "bin" / "with-tier-t-slot"


def _load_wrapper_module():
    loader = importlib.machinery.SourceFileLoader(
        "with_tier_t_slot_under_test", str(_WRAPPER)
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.fixture()
def wrapper():
    return _load_wrapper_module()


def _write_cmd_shim(bin_dir: Path, name: str, js_rel: str) -> Path:
    shim = bin_dir / f"{name}.cmd"
    shim.write_text(
        textwrap.dedent(
            f"""\
            @ECHO off
            SETLOCAL
            CALL :find_dp0

            IF EXIST "%dp0%\\node.exe" (
              SET "_prog=%dp0%\\node.exe"
            ) ELSE (
              SET "_prog=node"
              SET PATHEXT=%PATHEXT:;.JS;=;%
            )

            "%_prog%"  "%dp0%\\{js_rel}" %*
            """
        ),
        encoding="utf-8",
    )
    return shim


def test_win32_npm_shim_resolves_target_and_preserves_args(tmp_path, wrapper, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(wrapper, "is_executable", lambda p: os.path.isfile(p))
    monkeypatch.setattr(shutil, "which", lambda name: r"C:\fake\node.exe" if name == "node" else None)

    bin_dir = tmp_path / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    js_target = tmp_path / "node_modules" / "typescript" / "bin" / "tsc"
    js_target.parent.mkdir(parents=True)
    js_target.write_text("console.log(process.argv.slice(2).join(' '))\n", encoding="utf-8")
    _write_cmd_shim(bin_dir, "tsc", r"..\typescript\bin\tsc")

    argv0 = str(bin_dir / "tsc")
    result = wrapper._win32_resolve_command([argv0, "--version"], {})

    assert result is not None
    assert result[0] == r"C:\fake\node.exe"
    assert result[1] == os.path.normpath(str(js_target))
    assert result[2:] == ["--version"]


def test_win32_non_npm_cmd_fails_loudly(tmp_path, wrapper, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(wrapper, "is_executable", lambda p: os.path.isfile(p))

    shim = tmp_path / "some-tool.cmd"
    shim.write_text("@ECHO off\necho hello\n", encoding="utf-8")

    result = wrapper._win32_resolve_command([str(shim), "--flag"], {})

    assert result is None
    err = capsys.readouterr().err
    assert shim.name in err
    assert "node <script>" in err


@pytest.mark.parametrize("name", ["python3", "python3.exe", "python3.13"])
def test_win32_lookup_asks_the_assigned_path_before_the_current_folder(wrapper, monkeypatch, name):
    file = name if name.endswith(".exe") else name + ".EXE"
    present = {os.path.join("venv", file), name, name + ".exe"}
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.CMD")
    monkeypatch.setattr(wrapper, "is_executable", lambda p: p in present)
    monkeypatch.setattr(shutil, "which", lambda n: n if n in present else None)
    assert wrapper._win32_resolve_command([name, "x"], {"PATH": "venv"}) == [os.path.join("venv", file), "x"]
    assert wrapper._win32_resolve_command([name, "x"], {"PATH": "other"}) is None
    local = os.path.join(".", "tool.exe")
    present.add(local)
    assert wrapper._win32_resolve_command([local], {"PATH": "venv"}) == [local]


@pytest.mark.parametrize("name", ["python3.exe", "python3.13"])
def test_win32_bare_name_with_a_dot_is_found_on_the_own_path(wrapper, monkeypatch, name):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(wrapper, "is_executable", lambda p: False)
    monkeypatch.setattr(shutil, "which", lambda n: "parent/python.exe")
    assert wrapper._win32_resolve_command([name, "x"], {}) == ["parent/python.exe", "x"]


def test_win32_npm_shim_without_node_on_the_assigned_path_is_refused(tmp_path, wrapper, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(wrapper, "is_executable", lambda p: os.path.isfile(p))
    monkeypatch.setattr(shutil, "which", lambda name: "parent/node.exe" if name == "node" else None)
    target = tmp_path / "typescript" / "bin" / "tsc"
    target.parent.mkdir(parents=True)
    target.write_text("", encoding="utf-8")
    bin_dir = tmp_path / ".bin"
    bin_dir.mkdir()
    _write_cmd_shim(bin_dir, "tsc", r"..\typescript\bin\tsc")
    command = [str(bin_dir / "tsc")]
    assert wrapper._win32_resolve_command(command, {"PATH": "venv"}) is None
    assert "needs node" in capsys.readouterr().err
    assert wrapper._win32_resolve_command(command, {})[0] == "parent/node.exe"


def test_posix_path_is_a_passthrough(wrapper, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    command = ["./node_modules/.bin/tsc", "--version"]
    assert wrapper._win32_resolve_command(command, {}) == command
