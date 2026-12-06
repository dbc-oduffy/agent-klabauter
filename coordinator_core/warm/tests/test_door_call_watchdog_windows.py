"""The Windows door bounds warm calls and short cold routes.

Twin of `test_door_call_watchdog_posix.py`. The behaviour tests drive a door
compiled from `door.c` + `door_core.c` with the deadline overrides
(`-DDOOR_TEST_BUILD`, seconds, read from the environment); the production build
has no overrides and `test_production_build_ignores_the_deadline_overrides`
pins that. The source-shape tests run on every platform.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.warm.tests.door_test_support import (
    DOOR_CORE_C,
    DOOR_CORE_H,
    DOOR_DIR,
    DOOR_WINDOWS_C,
    FALLBACK_MARKER,
    door_default_entrypoint,
    make_stub_engine_root,
    pipe_name_for,
)
from coordinator_core.win_portability import no_console_creationflags

_NT = pytest.mark.skipif(os.name != "nt", reason="door.exe is a Windows binary")
_CHILD_MARKER = "COLD-CHILD-RAN"


def _function_body(source: str, name: str) -> str:
    start = source.index(f"static int {name}(")
    end = source.index("\n}\n", start)
    return source[start:end]


def test_fall_through_bounds_only_short_running_children() -> None:
    body = _function_body(DOOR_WINDOWS_C.read_text(encoding="utf-8"), "fall_through")
    assert "int child_is_short = door_cold_route_is_short(own_basename_u8, argc, first_arg_u8);" in body
    assert re.search(
        r"DWORD child_wait_ms = INFINITE;\s*"
        r"if \(child_is_short\) \{\s*"
        r'child_budget_s = door_wd_seconds\("COORDINATOR_DOOR_TEST_CHILD_S", DOOR_COLD_CHILD_DEADLINE_S\);\s*'
        r"child_wait_ms = \(DWORD\)\(child_budget_s \* 1000u\);\s*"
        r"\}\s*if \(WaitForSingleObject\(pi.hProcess, child_wait_ms\) == WAIT_TIMEOUT\)",
        body,
    )
    assert re.search(
        r"^#define DOOR_COLD_CHILD_DEADLINE_S 600$",
        DOOR_CORE_H.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    assert body.index("door_wd_disarm();") < body.index("BOOL spawned = CreateProcessW(")
    assert body.index("== WAIT_TIMEOUT") < body.index("TerminateProcess")


def test_hook_fall_through_keeps_its_own_bound_and_disarms_before_spawning() -> None:
    body = _function_body(DOOR_WINDOWS_C.read_text(encoding="utf-8"), "hook_fall_through")
    assert body.index("door_wd_disarm()") < body.index("CreateProcessW")
    assert "WaitForSingleObject(pi.hProcess, budget_ms)" in body


def test_deadline_overrides_exist_only_in_test_builds() -> None:
    source = DOOR_WINDOWS_C.read_text(encoding="utf-8")
    start = source.index("static unsigned door_wd_seconds(")
    block = source[start:source.index("\n}\n", start)]
    assert re.search(r"#ifdef DOOR_TEST_BUILD.*getenv.*#else", block, re.DOTALL)


def _compile(out_dir: Path, *, test_build: bool) -> Path:
    from coordinator_core.warm.door import build

    try:
        kind, compiler = build._find_compiler(None)
    except SystemExit:
        pytest.skip("no Windows C compiler available")
    out = out_dir / "door-test.exe"
    include = f"/I{DOOR_DIR}" if kind != "clang" else f"-I{DOOR_DIR}"
    if kind == "clang":
        cmd = [compiler, "-O1", *(["-DDOOR_TEST_BUILD"] if test_build else []), include,
               "-o", str(out), str(DOOR_WINDOWS_C), str(DOOR_CORE_C), "-ladvapi32", "-lshell32"]
    else:
        cmd = [compiler, "/nologo", "/O2", *(["/DDOOR_TEST_BUILD"] if test_build else []), include,
               f"/Fe:{out}", str(DOOR_WINDOWS_C), str(DOOR_CORE_C),
               "/link", "Advapi32.lib", "Shell32.lib"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240, cwd=str(out_dir),
                          **no_console_creationflags())
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return out


@pytest.fixture(scope="module")
def override_door(tmp_path_factory) -> Path:
    return _compile(tmp_path_factory.mktemp("door-wd"), test_build=True)


@pytest.fixture(scope="module")
def prod_door(tmp_path_factory) -> Path:
    return _compile(tmp_path_factory.mktemp("door-wd-prod"), test_build=False)


def _sleeper(seconds: int) -> str:
    return f"import time\ntime.sleep({seconds})\nprint({_CHILD_MARKER!r})\nraise SystemExit(7)\n"


def _run(binary: Path, root: Path, name: str, env_extra: dict[str, str], timeout: float = 60,
         *, args: tuple[str, ...] = ("ping",)):
    installed = root / f"{name}.exe"
    shutil.copy2(binary, installed)
    env = dict(os.environ)
    env["COORDINATOR_DOOR_ENGINE_ROOT"] = str(root)
    env.update(env_extra)
    started = time.monotonic()
    proc = subprocess.run([str(installed), *args], capture_output=True, text=True, env=env,
                          timeout=timeout, cwd=str(root), **no_console_creationflags())
    return proc, time.monotonic() - started


@_NT
@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.warm_tier
def test_wedged_server_after_delivery_is_cut_at_the_call_bound_as_indeterminate(
    tmp_path: Path, override_door: Path
) -> None:
    from coordinator_core.warm.tests.test_door_read_deadline import _WedgedServer

    root = make_stub_engine_root(tmp_path)
    server = _WedgedServer(pipe_name_for(root))
    try:
        proc, elapsed = _run(override_door, root, door_default_entrypoint(),
                             {"COORDINATOR_DOOR_TEST_CALL_S": "2"})
    finally:
        server.close()
    assert proc.returncode == 1
    assert '"code":-32004' in proc.stdout
    assert "warm dispatch indeterminate" in proc.stdout
    assert "read leg" in proc.stdout
    assert FALLBACK_MARKER not in proc.stdout
    assert elapsed < 30


@_NT
@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.warm_tier
def test_a_sleeping_cold_child_is_terminated_at_the_child_bound(
    tmp_path: Path, override_door: Path
) -> None:
    root = make_stub_engine_root(tmp_path)
    (root / "coordinator" / "bin" / f"{door_default_entrypoint()}.py").write_text(
        _sleeper(60), encoding="utf-8")
    proc, elapsed = _run(override_door, root, door_default_entrypoint(),
                         {"COORDINATOR_DOOR_TEST_CHILD_S": "2"})
    assert proc.returncode == 124
    assert "did not exit within 2s" in proc.stderr
    assert _CHILD_MARKER not in proc.stdout
    assert elapsed < 40


@_NT
@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.warm_tier
def test_an_undeclared_launcher_outlives_the_short_bound_and_a_short_running_one_does_not(
    tmp_path: Path, override_door: Path
) -> None:
    env = {"COORDINATOR_DOOR_TEST_CHILD_S": "2"}
    root = make_stub_engine_root(tmp_path)
    (root / "coordinator" / "bin" / "new-launcher-coordinator.py").write_text(
        _sleeper(5), encoding="utf-8")
    (root / "coordinator" / "bin" / "coordinator-invoke.py").write_text(
        _sleeper(5), encoding="utf-8")
    undeclared, _ = _run(override_door, root, "new-launcher-coordinator", env)
    assert undeclared.returncode == 7
    assert _CHILD_MARKER in undeclared.stdout
    declared, _ = _run(override_door, root, "coordinator-invoke", env)
    assert declared.returncode == 124
    assert _CHILD_MARKER not in declared.stdout


@_NT
@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.warm_tier
def test_production_build_ignores_the_deadline_overrides(
    tmp_path: Path, prod_door: Path
) -> None:
    root = make_stub_engine_root(tmp_path)
    (root / "coordinator" / "bin" / f"{door_default_entrypoint()}.py").write_text(
        _sleeper(5), encoding="utf-8")
    proc, _ = _run(prod_door, root, door_default_entrypoint(),
                   {"COORDINATOR_DOOR_TEST_CHILD_S": "1",
                    "COORDINATOR_DOOR_TEST_CALL_S": "1"})
    assert proc.returncode == 7
    assert _CHILD_MARKER in proc.stdout


@_NT
@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.warm_tier
@pytest.mark.parametrize(("basename", "args", "times_out"), [
    ("coordinator-invoke", ("invoke.from_argv", '{"entrypoint":"coordinator-ceremony-hook"}'), False),
    ("coordinator-invoke", ("workflow.fire_wait",), False),
    ("coordinator-invoke", ("ping",), True),
    ("coordinator-ceremony-hook", ("workday-complete",), False),
    ("coordinator-ceremony-hook", ("--check", "workday-complete"), True),
])
def test_mixed_entrypoints_bound_only_the_short_route(
    tmp_path: Path, override_door: Path,
    basename: str, args: tuple[str, ...], times_out: bool,
) -> None:
    root = make_stub_engine_root(tmp_path)
    (root / "coordinator" / "bin" / f"{basename}.py").write_text(_sleeper(2), encoding="utf-8")
    proc, _ = _run(override_door, root, basename,
                   {"COORDINATOR_WARM": "0", "COORDINATOR_DOOR_TEST_CHILD_S": "1"}, args=args)
    assert proc.returncode == (124 if times_out else 7), proc.stderr
    assert (_CHILD_MARKER in proc.stdout) is (not times_out)
