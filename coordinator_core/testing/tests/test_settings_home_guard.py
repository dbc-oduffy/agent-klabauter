"""A test writes nothing below the real settings home: what is refused, what is seen of a program it started."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.engine_record_home import engine_record_key
from coordinator_core.testing import git_setup, settings_home_guard
from coordinator_core.testing.settings_home_guard import Guard, RealSettingsHomeWrite


@pytest.fixture
def guard(tmp_path) -> Guard:
    (tmp_path / "settings" / "machine-local" / "engine-records" / "0123456789abcdef").mkdir(parents=True)
    (tmp_path / "settings" / "seen").write_text("x", encoding="utf-8")
    made = Guard([tmp_path / "settings"])
    made.watching = True
    sys.addaudithook(made.audit)
    yield made
    made.watching = False


@pytest.mark.parametrize("write", [
    lambda home: (home / "a").write_text("x", encoding="utf-8"),
    lambda home: open(home / "seen", "r+"),
    lambda home: os.open(home / "a", os.O_WRONLY | os.O_CREAT, 0o600),
    lambda home: (home / "folder").mkdir(),
    lambda home: os.replace(home.parent / "elsewhere", home / "seen"),
    lambda home: os.replace(home / "seen", home.parent / "elsewhere"),
    lambda home: (home / "seen").unlink(),
    lambda home: (home / ".." / "settings" / "a").touch(),
])
def test_a_write_is_refused_and_remembered(guard, tmp_path, write) -> None:
    (tmp_path / "elsewhere").write_text("y", encoding="utf-8")
    with pytest.raises(RealSettingsHomeWrite):
        write(tmp_path / "settings")
    guard.watching = False
    assert len(guard.refused) == 1 and guard.refused[0].startswith(str(tmp_path / "settings"))
    assert f"written by {__file__}:" in guard.refused[0]
    assert sorted(os.listdir(tmp_path / "settings")) == ["machine-local", "seen"]


def test_what_changes_nothing_there_goes_on(guard, tmp_path) -> None:
    home = tmp_path / "settings"
    assert (home / "seen").read_text(encoding="utf-8") == "x"
    (home / "machine-local").mkdir(exist_ok=True)
    (tmp_path / "settings-of-another").mkdir()
    guard.watching = False
    (home / "session").touch()
    assert guard.refused == []


def test_a_thread_is_named(guard, tmp_path) -> None:
    def late() -> None:
        with contextlib.suppress(OSError):
            (tmp_path / "settings" / "a").touch()

    thread = threading.Thread(target=late, name="leg")
    thread.start()
    thread.join()
    assert "in the thread leg" in guard.refused[0]


def test_a_new_record_is_reported_only_for_a_repository_of_the_test(guard, tmp_path) -> None:
    guard.watching = False
    repo = tmp_path / "work" / "deep" / "repo"
    git_setup.run(["git", "init", "-q", str(repo)], check=True)
    records = tmp_path / "settings" / "machine-local" / "engine-records"
    assert guard.new_records([tmp_path / "work"]) == []
    (records / "fedcba9876543210").mkdir()
    assert guard.new_records([tmp_path / "work"]) == [], "another session's"
    (records / engine_record_key(repo / ".git")).mkdir()
    assert [line.rpartition(" for ")[2] for line in guard.new_records([tmp_path / "work"])] == [str(repo / ".git")]
    assert guard.new_records([tmp_path / "work"]) == [], "told once"


def test_a_session_that_a_test_started_was_given_that_test_s_home(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "given"))
    assert tmp_path / "given" not in settings_home_guard.real_homes()
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    assert tmp_path / "given" in settings_home_guard.real_homes()


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_the_session_names_the_test_that_wrote(tmp_path) -> None:
    """A module's fixture, a write the code under test swallowed, a program's record, and the mark that allows it."""
    home, repo = tmp_path / "home", tmp_path / "repo"
    home.mkdir()
    (home / "machine-local" / "engine-records").mkdir(parents=True)
    repo.mkdir()
    (repo / "test_it.py").write_text(f"""
import contextlib, os, subprocess, sys
from pathlib import Path
import pytest
from coordinator_core.ops.dispatch_emit.engine_record_home import engine_record_key
HOME = Path({str(home)!r})

@pytest.fixture(scope="module")
def early():
    with contextlib.suppress(OSError):
        (HOME / "early").touch()

def test_early(early): pass
def test_swallowed():
    with contextlib.suppress(OSError):
        (HOME / "swallowed").touch()
def test_program(tmp_path):
    (tmp_path / "r/.git/objects").mkdir(parents=True)
    (tmp_path / "r/.git/HEAD").touch()
    place = HOME / "machine-local/engine-records" / engine_record_key(tmp_path / "r/.git")
    subprocess.run([sys.executable, "-c", "import os,sys; os.mkdir(sys.argv[1])", str(place)], check=True)
@pytest.mark.real_machine_mutation
def test_allowed(): (HOME / "allowed").touch()
def test_clean(): pass
""", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "COORDINATOR_TEST_"))}
    env.update(COORDINATOR_SETTINGS_HOME=str(home), PYTHONPATH=str(Path(__file__).resolve().parents[3]))
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rA", "-p", "no:cacheprovider", "-p", "coordinator_core.testing.fs_containment",
         "--basetemp", str(tmp_path / "b"), "-c", os.devnull, "--rootdir", str(repo), str(repo)],
        cwd=repo, env=env, capture_output=True, text=True,
    )
    told = {line.split("::")[1].split()[0] for line in done.stdout.splitlines() if line.startswith("ERROR ")}
    assert told == {"test_early", "test_swallowed", "test_program"}, done.stdout + done.stderr
    assert sorted(p.name for p in home.iterdir()) == ["allowed", "machine-local"]
