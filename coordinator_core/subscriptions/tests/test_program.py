"""The shipped `subscription-allowance` programs: complete, built from the commit named beside them, installed whole."""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from coordinator_core.subscriptions import build, program
from coordinator_core.win_portability import no_console_creationflags


def test_every_platform_has_its_programs_and_they_are_the_recorded_ones():
    assert json.loads(build.PROVENANCE.read_text(encoding="utf-8"))["programs"] == build.programs()


def test_the_programs_were_built_from_the_last_commit_that_has_them():
    assert json.loads(build.PROVENANCE.read_text(encoding="utf-8"))["commit"] == build.SOURCE, (
        "the program has changed since it was built; run: python3 -m coordinator_core.subscriptions.build")


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    return tmp_path / "settings"


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.skipif(program.target_here() is None, reason="no program for this platform")
def test_install_puts_a_running_program_in_place_and_leaves_a_current_one_alone(settings):
    exe = program.install()
    placed = settings / "subscriptions" / "bin" / program.files(program.target_here())[0]
    assert program.find() == placed
    said = subprocess.run([str(placed), "--version"], capture_output=True, text=True, timeout=30,
                          **no_console_creationflags())
    assert said.stdout.startswith("subscription-allowance ")
    before = os.stat(exe).st_mtime_ns, os.stat(exe).st_ino
    assert program.install() == exe
    assert (os.stat(exe).st_mtime_ns, os.stat(exe).st_ino) == before
    placed.write_bytes(b"older")
    program.install()
    assert placed.read_bytes() == (program.PREBUILT / program.target_here() / placed.name).read_bytes()


def test_a_platform_without_a_program_installs_nothing(settings, monkeypatch):
    monkeypatch.setattr(program, "target_here", lambda: None)
    assert program.install() is None
    assert program.find() is None
    assert not settings.exists()
