"""`machine-local set`, `array-append` and `array-set` refuse an absolute path under a
`repos.*` root (or a bare drive root) in favor of a `${repos.<slug>}/tail` key reference.
Drives the reader as a subprocess."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_IMPL = Path(__file__).resolve().parents[2] / "templates" / "bin" / "_machine_local.py"
_NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@pytest.fixture
def box(tmp_path):
    reg = tmp_path / "reg"
    reg.mkdir()
    demo = tmp_path / "demo"
    demo.mkdir()
    env = dict(os.environ, MACHINE_LOCAL_REGISTRY_DIR=str(reg))

    def run(*argv):
        return subprocess.run(
            [sys.executable, str(_IMPL), *argv],
            env=env, capture_output=True, text=True, timeout=60, creationflags=_NO_CONSOLE,
        )

    assert run("set", "repos.demo", str(demo)).returncode == 0
    return run, reg, demo, tmp_path


def _snapshot(reg: Path) -> dict:
    return {p.name: p.read_bytes() for p in reg.glob("*.toml")}


@pytest.mark.parametrize(
    "argv",
    [
        ["set", "demo.dir", "{root}/sub"],
        ["set", "--concern", "demo", "demo.dir", "{root}/sub"],
        ["array-append", "demo.dirs", "{root}/sub"],
        ["array-set", "demo.dirs", "/elsewhere/ok", "{root}/sub"],
    ],
)
def test_path_under_a_repo_root_is_refused_and_writes_nothing(box, argv):
    run, reg, demo, _ = box
    before = _snapshot(reg)
    proc = run(*[a.format(root=demo) for a in argv])
    assert proc.returncode != 0
    assert "${repos.demo}/sub" in proc.stderr
    assert _snapshot(reg) == before


def test_the_repo_root_itself_is_refused(box):
    run, reg, demo, _ = box
    proc = run("set", "demo.dir", str(demo))
    assert proc.returncode != 0
    assert "${repos.demo}" in proc.stderr


@pytest.mark.parametrize("value", ["C:\\", "d:/", "/"])
def test_bare_drive_root_is_refused(box, value):
    run, reg, _, _ = box
    before = _snapshot(reg)
    proc = run("set", "demo.dir", value)
    assert proc.returncode != 0
    assert "bare drive root" in proc.stderr
    assert _snapshot(reg) == before


def test_drive_lettered_root_matches_case_and_separator_insensitively(box):
    run, _, _, _ = box
    assert run("set", "repos.win", "C:\\Work\\Win").returncode == 0
    proc = run("set", "demo.dir", "x:/work/win/Sub")
    assert proc.returncode != 0
    assert "${repos.win}/Sub" in proc.stderr


@pytest.mark.parametrize(
    "key,value",
    [
        ("repos.other", "{root}/nested"),
        ("external_workspaces.ws.path", "{tmp}/ws"),
        ("engine.working_repos.demo", "{root}"),
        ("demo.dir", "${{repos.demo}}/sub"),
        ("demo.dir", "{tmp}/unregistered/sub"),
        ("demo.dir", "{root}-sibling"),
        ("demo.dir", ""),
    ],
)
def test_allowed_values_still_set(box, key, value):
    run, _, demo, tmp = box
    proc = run("set", key, value.format(root=demo, tmp=tmp))
    assert proc.returncode == 0, proc.stderr
