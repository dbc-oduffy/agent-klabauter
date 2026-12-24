"""`coordinator-invoke --wait`: one process for a whole wait, asked as a real program."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.warm.door import build, build_posix
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


_SUFFIX = ".exe" if os.name == "nt" else ""


@pytest.fixture(scope="module")
def image(tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = tmp_path_factory.mktemp("wait")
    root, exe = base / "engine", base / "built" / ("coordinator-invoke" + _SUFFIX)
    (root / "coordinator_core").mkdir(parents=True)
    (root / "coordinator_core" / "_engine_stamp").write_text("test", encoding="utf-8")
    if os.name != "nt":
        return Path(build_posix.build(root, output=exe))
    return Path(build.build(root, output=exe, windowless=False))


@pytest.fixture(scope="module")
def wait(image: Path):
    exe = image

    def run(*args: object, seconds: float = 20) -> subprocess.CompletedProcess:
        return subprocess.run([str(exe), "--wait", *map(str, args)], capture_output=True, text=True, encoding="utf-8",
                              timeout=seconds, **no_console_creationflags())

    return run


def _later(seconds: float, act) -> None:
    timer = threading.Timer(seconds, act)
    timer.daemon = True
    timer.start()


def test_a_file_that_appears_ends_the_wait(wait, tmp_path: Path) -> None:
    there = tmp_path / "dör.txt"
    _later(0.7, lambda: there.write_text("x", encoding="utf-8"))
    out = wait("--file", there, "--for", 15)
    assert (out.returncode, out.stderr) == (0, "") and out.stdout.startswith("wait: there: ")


def test_a_text_across_a_read_border_in_a_growing_large_file_is_found(wait, tmp_path: Path) -> None:
    log = tmp_path / "big.log"
    log.write_bytes(b"a" * (3 << 20))

    def grow() -> None:
        with log.open("ab") as f:
            f.write(b"b" * 65522 + b"all pas")
            f.flush()
            time.sleep(0.8)
            f.write(b"sed\n")

    _later(0.7, grow)
    assert wait("--file", log, "--contains", "all passed", "--for", 15).returncode == 0


def test_a_small_file_replaced_under_its_name_is_read_from_the_start(wait, tmp_path: Path) -> None:
    log, new = tmp_path / "a.log", tmp_path / "new"
    log.write_text("nothing here\n" * 3, encoding="utf-8")
    new.write_text("done\n" + "more\n" * 40, encoding="utf-8")
    _later(0.7, lambda: os.replace(new, log))
    assert wait("--file", log, "--contains", "done", "--for", 15).returncode == 0


def test_a_large_file_replaced_or_cut_and_written_anew_starts_the_count_again(wait, tmp_path: Path) -> None:
    log, new = tmp_path / "big.txt", tmp_path / "new"
    log.write_bytes(b"old old\n" * 200_000)
    new.write_bytes(b"new line\n" * 200_000)
    _later(0.9, lambda: os.replace(new, log))
    assert wait("--file", log, "--lines", 300_000, "--for", 3).returncode == 1

    log.write_bytes(b"old old\n" * 200_000)
    _later(0.9, lambda: log.write_bytes(b"passed\n" + b"again\n" * 400_000))
    assert wait("--file", log, "--contains", "passed", "--for", 15).returncode == 0


def test_a_path_that_cannot_be_looked_at_is_neither_there_nor_gone(wait, tmp_path: Path) -> None:
    unclear = "a*b" if os.name == "nt" else "n" * 300
    assert wait("--file", tmp_path / unclear, "--for", 0).returncode == 1
    assert wait("--gone", tmp_path / unclear, "--for", 0).returncode == 1
    never = wait("--gone", tmp_path / "never", "--for", 0)
    assert never.returncode == 0 and "was not there at the start" in never.stdout


@pytest.mark.skipif(os.name == "nt", reason="links need a right on Windows")
def test_a_link_without_a_target_is_neither_there_nor_gone(wait, tmp_path: Path) -> None:
    (tmp_path / "link").symlink_to(tmp_path / "nowhere")
    assert wait("--gone", tmp_path / "link", "--for", 0).returncode == 1
    assert wait("--file", tmp_path / "link", "--for", 0).returncode == 1
    (tmp_path / "nowhere").write_text("", encoding="utf-8")
    assert wait("--file", tmp_path / "link", "--for", 0).returncode == 0


@pytest.mark.skipif(os.name != "nt", reason="junctions")
def test_a_junction_without_its_folder_is_neither_there_nor_gone(wait, tmp_path: Path) -> None:
    import _winapi

    (tmp_path / "folder").mkdir()
    _winapi.CreateJunction(str(tmp_path / "folder"), str(tmp_path / "link"))
    assert wait("--file", tmp_path / "link", "--for", 0).returncode == 0
    (tmp_path / "folder").rmdir()
    assert wait("--file", tmp_path / "link", "--for", 0).returncode == 1
    assert wait("--gone", tmp_path / "link", "--for", 0).returncode == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows rounds process ids")
def test_an_id_next_to_a_real_one_is_not_that_process(wait) -> None:
    assert wait("--pid", os.getpid() + 1, "--for", 0).returncode == 3


@pytest.mark.skipif(os.name == "nt", reason="POSIX keeps an ended child until it is collected")
def test_an_ended_child_nobody_collected_has_ended(wait) -> None:
    child = subprocess.Popen(["sleep", "1"])
    assert wait("--pid", child.pid, "--for", 15).returncode == 0
    child.wait()


def test_lines_count_whole_lines_and_a_waiter_does_not_hold_the_file(wait, tmp_path: Path) -> None:
    log = tmp_path / "l.txt"
    log.write_text("1\n2\n3", encoding="utf-8")
    assert wait("--file", log, "--lines", 3, "--for", 0).returncode == 1
    assert wait("--file", log, "--lines", 2, "--for", 0).returncode == 0
    _later(0.7, log.unlink)
    assert wait("--gone", log, "--for", 15).returncode == 0


def test_the_first_of_several_conditions_ends_it_and_is_named(wait, tmp_path: Path) -> None:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.5)"], **no_console_creationflags())
    threading.Thread(target=child.wait, daemon=True).start()
    out = wait("--file", tmp_path / "never", "--pid", child.pid, "--for", 20)
    assert out.returncode == 0 and out.stdout == f"wait: ended: {child.pid}\n"


def test_a_process_that_is_not_there_at_the_start_is_no_success(wait) -> None:
    child = subprocess.Popen([sys.executable, "-c", ""], **no_console_creationflags())
    child.wait()
    pid = child.pid
    del child
    out = wait("--pid", pid, "--for", 5)
    assert out.returncode == 3 and "winpid" in out.stderr and out.stdout == ""


def test_time_over_is_one_and_costs_next_to_nothing(wait, tmp_path: Path) -> None:
    before = time.monotonic()
    out = wait("--file", tmp_path / "never", "--for", 2)
    assert out.returncode == 1 and "time over" in out.stderr and 1.9 < time.monotonic() - before < 15


@pytest.mark.parametrize("args", [
    [], ["--for", "5"], ["--file"], ["--file", ""], ["--contains", "x"], ["--file", "a", "--lines", "0"],
    ["--file", "a", "--lines", "2", "--contains", "x"], ["--gone", "a", "--contains", "x"], ["--pid", "12x"],
    ["--pid", "0"], ["--file", "a", "--for", "86401"], ["--file", "a", "--for", "-1"], ["--until", "a"],
])
def test_wrong_arguments_wait_for_nothing(wait, args: list) -> None:
    out = wait(*args)
    assert out.returncode == 2 and "usage:" in out.stderr


def test_only_coordinator_invoke_takes_the_word(image: Path, tmp_path: Path) -> None:
    """Another name can stand for a script with a `--wait` of its own."""
    exe = tmp_path / ("some-tool" + _SUFFIX)
    shutil.copy2(image, exe)
    env = {**os.environ, "COORDINATOR_WARM": "0", "COORDINATOR_SETTINGS_HOME": str(tmp_path / "none")}
    out = subprocess.run([str(exe), "--wait", "--file", str(tmp_path)], capture_output=True, text=True, encoding="utf-8",
                         timeout=60, env=env, **no_console_creationflags())
    assert "wait: there" not in out.stdout
