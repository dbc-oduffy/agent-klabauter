"""The compiled POSIX door run as `coordinator-invoke ping` with no engine root says what did not run.

Pins the four parts (what did not run, why, the effect, what to do), the settings-home-relative log
pointer, the base exit code, and that rung notes and paths stay in `door-fail-open.log`. Hook mode
keeps its own text.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.skipif(os.name == "nt", reason="door_posix is a macOS/Linux binary"),
]

_DOOR_POSIX_C = Path(__file__).resolve().parents[1] / "door_posix.c"


def _stub_engine_root(tmp_path: Path) -> Path:
    root = tmp_path / "stub-engine"
    (root / "coordinator_core").mkdir(parents=True)
    (root / "coordinator_core" / "_engine_stamp").write_text("non-hook-failure-text\n", encoding="utf-8")
    (root / "coordinator" / "bin").mkdir(parents=True)
    return root.resolve()


@pytest.fixture
def door(tmp_path: Path) -> Path:
    from coordinator_core.warm.door import build_posix

    built = build_posix.build(_stub_engine_root(tmp_path), output=tmp_path / "door-build" / "coordinator-invoke")
    (built.parent / "door.engine-root.txt").unlink(missing_ok=True)
    return built


def _run(door: Path, tmp_path: Path, *args: str, hook: bool = False) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("COORDINATOR")}
    env["COORDINATOR_SETTINGS_HOME"] = str(tmp_path / "settings-home")
    env["COORDINATOR_WARM"] = "0"
    if hook:
        env["COORDINATOR_DOOR_STDIN_MODE"] = "hook"
    (tmp_path / "settings-home").mkdir(exist_ok=True)
    return subprocess.run(
        [str(door), *args],
        input=b"{}",
        capture_output=True,
        env=env,
        cwd=str(tmp_path),
        timeout=60,
        **no_console_creationflags(),
    )


def test_no_engine_root_prints_the_four_parts_and_keeps_the_exit_code(door: Path, tmp_path: Path) -> None:
    proc = _run(door, tmp_path, "ping")
    err = proc.stderr.decode()

    assert proc.returncode == 1, err
    assert err.startswith("door: coordinator-invoke did not run because the coordinator engine was not found")
    assert "The work did not run." in err
    assert "scripts/setup.py" in err
    assert "COORDINATOR_DOOR_ENGINE_ROOT" in err
    assert "Detail: <settings-home>/state/door-fail-open.log" in err
    for rung_note in ("override", "sidecar", "pointer", "not consulted", "unset", "absent"):
        assert rung_note not in err.split("(looked at:")[0]
    assert "no stamped engine root" not in err

    log = (tmp_path / "settings-home" / "state" / "door-fail-open.log").read_text(encoding="utf-8")
    assert "no stamped engine root" in log


def test_hook_mode_keeps_the_rung_note_text(door: Path, tmp_path: Path) -> None:
    proc = _run(door, tmp_path, "ping", hook=True)

    assert b"The work did not run." not in proc.stderr
    assert b"no stamped engine root" in proc.stderr


def test_the_three_non_hook_messages_are_reworded_in_both_doors() -> None:
    posix = _DOOR_POSIX_C.read_text(encoding="utf-8")
    windows = (_DOOR_POSIX_C.parent / "door.c").read_text(encoding="utf-8")
    for source in (posix, windows):
        assert "did not run because the coordinator engine was not found" in source
        assert "did not run because the engine has no CLI of that name" in source
        assert "did not run because the Python interpreter could not be started" in source
        assert "Detail: <settings-home>/state/door-fail-open.log" in source
