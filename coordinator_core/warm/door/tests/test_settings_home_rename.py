"""The native door's settings-home resolvers agree with `_settings_home.settings_home()` in every directory state.

Compiles `door_posix.c::settings_home_path` and `door_core.c::pc_settings_home`
into tiny harnesses and compares each against the Python resolver; the
Windows `door.c::settings_home_w` is pinned at source level (not compilable here).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core import _settings_home

_DOOR_DIR = Path(__file__).resolve().parents[1]
_NEW = ".agent-coordinator-settings"
_LEGACY = ".coordinator-claude-settings"

_POSIX_HARNESS = r"""
#define main door_posix_main
#include "door_posix.c"
#undef main
int main(void) {
    char out[4096];
    if (!settings_home_path(out, sizeof out)) { puts("<none>"); return 0; }
    puts(out);
    return 0;
}
"""

_CORE_HARNESS = r"""
#include "door_core.c"
int main(void) {
    char out[1024];
    if (!pc_settings_home(out, sizeof out)) { puts("<none>"); return 0; }
    puts(out);
    return 0;
}
"""

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("cc") is None, reason="needs a POSIX C compiler"
)


@pytest.fixture(scope="module")
def binaries(tmp_path_factory):
    work = tmp_path_factory.mktemp("door_settings_home")
    out = {}
    for name, text, extra in (
        ("posix", _POSIX_HARNESS, [str(_DOOR_DIR / "door_core.c")]),
        ("core", _CORE_HARNESS, []),
    ):
        src = work / f"{name}_harness.c"
        src.write_text(text, encoding="utf-8")
        exe = work / name
        proc = subprocess.run(
            ["cc", "-I", str(_DOOR_DIR), "-o", str(exe), str(src), *extra],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert proc.returncode == 0, proc.stderr
        out[name] = exe
    return out


def _run_door(exe: Path, env: dict) -> str:
    proc = subprocess.run([str(exe)], env=env, capture_output=True, text=True, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return proc.stdout.strip()


def _state(base: Path, *, new: bool, legacy: bool) -> None:
    if new:
        (base / _NEW).mkdir()
    if legacy:
        (base / _LEGACY).mkdir()


_STATES = [
    ("neither", False, False, _NEW),
    ("legacy_only", False, True, _LEGACY),
    ("new_only", True, False, _NEW),
    ("both", True, True, _NEW),
]


@pytest.mark.parametrize("which", ["posix", "core"])
@pytest.mark.parametrize("label,new,legacy,expected", _STATES)
def test_default_resolution_matches_python(binaries, tmp_path, monkeypatch, which, label, new, legacy, expected):
    base = tmp_path / "home"
    base.mkdir()
    _state(base, new=new, legacy=legacy)
    env = {"PATH": os.environ.get("PATH", ""), "CLAUDE_HOME": str(base)}
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(base))
    py = _settings_home.settings_home()
    assert py == base / expected
    assert Path(_run_door(binaries[which], env)) == py


@pytest.mark.parametrize("which", ["posix", "core"])
@pytest.mark.parametrize("with_new", [True, False])
def test_override_equal_to_legacy_default(binaries, tmp_path, monkeypatch, which, with_new):
    base = tmp_path / "home"
    base.mkdir()
    _state(base, new=with_new, legacy=True)
    override = str(base / _LEGACY) + "/"
    env = {"PATH": os.environ.get("PATH", ""), "CLAUDE_HOME": str(base), "COORDINATOR_SETTINGS_HOME": override}
    monkeypatch.setenv("CLAUDE_HOME", str(base))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", override)
    py = _settings_home.settings_home()
    door = Path(_run_door(binaries[which], env))
    assert door == py
    assert door == (base / _NEW if with_new else base / _LEGACY)


@pytest.mark.parametrize("which", ["posix", "core"])
def test_arbitrary_override_is_verbatim(binaries, tmp_path, monkeypatch, which):
    base = tmp_path / "home"
    base.mkdir()
    _state(base, new=True, legacy=True)
    other = tmp_path / "elsewhere"
    other.mkdir()
    env = {"PATH": os.environ.get("PATH", ""), "CLAUDE_HOME": str(base), "COORDINATOR_SETTINGS_HOME": str(other)}
    monkeypatch.setenv("CLAUDE_HOME", str(base))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(other))
    assert Path(_run_door(binaries[which], env)) == other == _settings_home.settings_home()


def test_windows_door_source_carries_the_rule():
    src = (_DOOR_DIR / "door.c").read_text(encoding="utf-8")
    assert ".agent-coordinator-settings" in src
    assert "claude-klabauter-root" not in src
    assert ".agent-klabauter-root" in src
    body = src[src.index("static int settings_home_w("):]
    body = body[: body.index("\n}\n")]
    assert "SETTINGS_DIR_NAME_W" in body and "LEGACY_SETTINGS_DIR_NAME_W" in body
