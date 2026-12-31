"""The Popen default that hides child consoles must not strand a console spawner's TUI child."""
import subprocess
import sys

import pytest

import coordinator_core

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows console semantics")


@pytest.mark.skipif(sys.platform == "win32", reason="off-Windows no-op")
def test_off_windows_popen_is_left_alone():
    before = subprocess.Popen.__init__
    coordinator_core._hide_child_consoles()
    assert subprocess.Popen.__init__ is before


def _spawn_kwargs(monkeypatch, has_console, argv=("agy",), **popen_kwargs):
    seen = {}

    def recorder(self, *args, **kwargs):
        seen.update(kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", recorder)
    monkeypatch.setattr(coordinator_core, "_get_console_window", lambda: 1 if has_console else 0)
    coordinator_core._hide_child_consoles()
    subprocess.Popen(list(argv), **popen_kwargs)
    return seen


_CAPTURED = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}


@windows_only
def test_a_console_spawner_lets_the_child_inherit_its_console(monkeypatch):
    kw = _spawn_kwargs(monkeypatch, has_console=True)
    assert not kw.get("creationflags", 0) & subprocess.CREATE_NO_WINDOW
    info = kw["startupinfo"]
    assert not info.dwFlags & subprocess.STARTF_USESHOWWINDOW
    assert info.dwFlags & 0x80  # STARTF_FORCEOFFFEEDBACK stays: no AppStarting cursor


@windows_only
def test_a_windowless_spawner_still_hides_the_child_console(monkeypatch):
    kw = _spawn_kwargs(monkeypatch, has_console=False)
    assert kw["creationflags"] & subprocess.CREATE_NO_WINDOW
    info = kw["startupinfo"]
    assert info.dwFlags & subprocess.STARTF_USESHOWWINDOW and info.wShowWindow == 0


@windows_only
@pytest.mark.parametrize("verb", [["rev-parse", "HEAD"], ["ls-files"], ["-C", "x", "cat-file", "-p", "HEAD"],
                                  ["config", "--get", "user.name"], ["-c", "core.quotepath=false", "ls-tree", "HEAD"]])
@pytest.mark.parametrize("caller_flags", [0, getattr(subprocess, "CREATE_NO_WINDOW", 0)])
def test_a_windowless_leaf_git_call_is_detached_not_no_window(monkeypatch, verb, caller_flags):
    kw = _spawn_kwargs(monkeypatch, False, ["git", *verb], creationflags=caller_flags, **_CAPTURED)
    assert kw["creationflags"] & subprocess.DETACHED_PROCESS
    assert not kw["creationflags"] & subprocess.CREATE_NO_WINDOW


@windows_only
def test_a_console_owning_spawner_gets_neither_flag_for_leaf_git(monkeypatch):
    kw = _spawn_kwargs(monkeypatch, True, ["git", "rev-parse", "HEAD"], **_CAPTURED)
    assert not kw.get("creationflags", 0) & (subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW)


@windows_only
@pytest.mark.parametrize("verb", [["commit", "-m", "x"], ["status"], ["diff"], ["config", "user.name", "x"],
                                  ["-c", "core.fsmonitor=foo", "rev-parse", "HEAD"],
                                  ["-c", "diff.external=foo", "rev-parse", "HEAD"], ["--exec-path=x", "rev-parse"]])
def test_non_leaf_git_keeps_no_window(monkeypatch, verb):
    kw = _spawn_kwargs(monkeypatch, False, ["git", *verb], **_CAPTURED)
    assert kw["creationflags"] & subprocess.CREATE_NO_WINDOW
    assert not kw["creationflags"] & subprocess.DETACHED_PROCESS


@windows_only
def test_leaf_git_with_an_inherited_std_handle_keeps_no_window(monkeypatch):
    kw = _spawn_kwargs(monkeypatch, False, ["git", "rev-parse", "HEAD"], stdout=subprocess.PIPE)
    assert kw["creationflags"] & subprocess.CREATE_NO_WINDOW
    assert not kw["creationflags"] & subprocess.DETACHED_PROCESS


@windows_only
def test_a_non_git_program_keeps_no_window(monkeypatch):
    kw = _spawn_kwargs(monkeypatch, False, ["python", "rev-parse"], **_CAPTURED)
    assert kw["creationflags"] & subprocess.CREATE_NO_WINDOW
