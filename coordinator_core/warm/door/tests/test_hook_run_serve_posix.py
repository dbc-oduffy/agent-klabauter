"""door_posix.c's per-request context, call wrappers and `--serve` loop. The source checks run on every OS;
the run tests build the door and need a POSIX host."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Callable

import pytest

from coordinator_core.benchmarks import hook_run_serve_compare as driver
from coordinator_core.warm.door.tests.test_door_call_context import _DOOR_DIR, _code, _mutable_statics

_SOURCE = (_DOOR_DIR / "door_posix.c").read_text(encoding="utf-8")
_WINDOWS_SOURCE = (_DOOR_DIR / "door.c").read_text(encoding="utf-8")

_ALLOWED_STATICS = {
    # The one-shot context, a thread's own pointers, and what the serve process itself keeps.
    "door_call_one_shot", "door_call_current", "door_turn", "door_thread_base",
    "door_spawn_lock", "door_serve_image", "door_serve",
}
_PROCESS_WIDE = set(
    "abort access alarm calloc chdir close connect creat dup dup2 dup3 execl execle execlp execv execve execvp "
    "execvpe exit _exit fchdir fopen fork fprintf fputc fputs free freopen fwrite getcwd getenv getline isatty kill "
    "killpg lstat malloc mkdir nanosleep open openat opendir perror pipe pipe2 poll popen posix_spawn "
    "posix_spawn_file_actions_adddup2 posix_spawn_file_actions_init posix_spawnp printf proc_pidpath pselect putchar "
    "putenv puts read readlink realloc realpath recv recvmsg remove rename rmdir select send sendmsg setenv setitimer "
    "sigaction signal sigprocmask sleep socket socketpair stat symlink system truncate unlink unsetenv usleep vfork "
    "vfprintf vprintf wait waitid waitpid write _NSGetExecutablePath".split())
_BEGIN, _END = "/* BEGIN door call wrappers", "/* END door call wrappers */"


def _unwrapped_calls(source: str) -> set[str]:
    begin, end = source.index(_BEGIN), source.index(_END)
    rerouted = set(re.findall(r"^#define (\w+)\([^)]*\) door_\w+\(", source[begin:end], re.M))
    called = set(re.findall(r"(?<![.>\w])(\w+)\s*\(", _code(source[:begin] + "\n" + source[end:])))
    return (called & _PROCESS_WIDE) - rerouted


def test_no_mutable_static_outside_the_call_context() -> None:
    assert _mutable_statics(_SOURCE) - _ALLOWED_STATICS == set()


@pytest.mark.parametrize("added", [
    "static int added;",
    "static char added[PATH_MAX];",
    "static volatile sig_atomic_t added = 0;",
    "static void f(void) { static buf_t added; }",
])
def test_an_added_mutable_static_is_caught(added: str) -> None:
    assert "added" in _mutable_statics(_SOURCE + "\n" + added + "\n")


def test_no_process_wide_call_outside_the_wrappers() -> None:
    assert _unwrapped_calls(_SOURCE) == set()


@pytest.mark.parametrize("call", ["execve(a, b, c)", "chdir(p)", "vfork()", "exit(1)", "printf(p)", "lstat(p, &st)"])
def test_an_added_process_wide_call_is_caught(call: str) -> None:
    assert _unwrapped_calls(_SOURCE + f"\nstatic void f(void) {{ {call}; }}\n") == {call.split("(")[0]}


def test_an_engine_start_in_serve_goes_through_the_go_between() -> None:
    body = _SOURCE[_SOURCE.index("static int door_spawnp("):]
    body = body[:body.index("\n}\n")]

    assert "door_find_program(detached ? door_serve_image : file," in body
    assert "{door_serve_image, (char *)(uintptr_t)DOOR_START_DETACHED_ARG, NULL, NULL}" in body
    assert '(argv[2] ? "restart" : "server")' in body
    assert len(re.findall(r"\bposix_spawn\(", _code(_SOURCE))) == 1
    assert body.index("if (!io) return posix_spawnp(") < body.index("posix_spawn(pid, program,")


def test_both_doors_serve_by_the_same_rules() -> None:
    def constant(source: str, name: str) -> str:
        return re.search(rf"^#define {name} L?(\S+)", source, re.M).group(1)

    for name in ("DOOR_SERVE_IN_FLIGHT_MAX", "DOOR_SERVE_END_WAIT_MS"):
        assert constant(_SOURCE, name) == constant(_WINDOWS_SOURCE, name)
    assert constant(_SOURCE, "DOOR_START_DETACHED_ARG") == constant(_WINDOWS_SOURCE, "DOOR_START_DETACHED_ARG_W")
    for reason in ("the request crashed", "32 requests are already in flight", "the input ended before it finished",
                   "the guard could not be started", "this launcher was replaced", "out of memory", "out of pipes or threads", "the line is over the size cap",
                   "the line has no end", "its cwd is not an absolute existing directory",
                   "takes only server or restart", "hook-run --serve: dropped %.200s: %.200s"):
        assert reason in _SOURCE and reason in _WINDOWS_SOURCE, reason


@pytest.fixture(scope="module")
def launcher(tmp_path_factory) -> Path:
    return driver.build_launcher(tmp_path_factory.mktemp("serve-posix"), test_build=False)


@pytest.mark.skipif(os.name == "nt", reason="door_posix.c is the POSIX door")
@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("case", [pytest.param(case, id=name) for name, case in driver.CASES + driver.SERVE_CASES])
def test_serve_on_this_host(case: Callable, launcher: Path, tmp_path: Path) -> None:
    assert case(launcher, tmp_path / "case") == []


def test_core_opens_every_file_close_on_exec() -> None:
    core = _code((_DOOR_DIR / "door_core.c").read_text(encoding="utf-8"))
    for call in re.findall(r"(?<!\w)open\([^;]*;", core):
        assert "O_CLOEXEC" in call, call
    assert len(re.findall(r"(?<!\w)fopen\(", core)) == 1


def test_the_build_links_threads() -> None:
    assert '"-pthread"' in (_DOOR_DIR / "build_posix.py").read_text(encoding="utf-8")
