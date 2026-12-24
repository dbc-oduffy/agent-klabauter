"""The POSIX door bounds the transport and explicitly short cold routes.

Each test drives a door compiled from `door_posix.c` + `door_core.c` with the
deadline overrides (`-DDOOR_TEST_BUILD`, seconds, read from the environment)
and asserts on the real binary's exit code and output. The production build
has no overrides; `test_production_build_ignores_the_deadline_overrides` pins
that.
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.warm.tests.test_door_read_deadline_posix import (  # noqa: F401
    _WedgedServer,
    _make_socket_dir,
    _socket_path_for,
    runtime_base,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
    pytest.mark.warm_tier,
    pytest.mark.skipif(os.name == "nt", reason="door_posix is a macOS/Linux binary"),
]

_DOOR_DIR = Path(__file__).resolve().parents[1] / "door"
_REPO_ROOT = Path(__file__).resolve().parents[3]
_CHILD_MARKER = "COLD-CHILD-RAN"


def _compile(out: Path, *, test_build: bool) -> Path:
    cc = shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")
    if not cc:
        pytest.skip("no C compiler on PATH")
    posix = [] if sys.platform == "darwin" else ["-D_POSIX_C_SOURCE=200809L"]
    cmd = [
        cc, "-O1", "-std=c11", *posix,
        *(["-DDOOR_TEST_BUILD"] if test_build else []),
        '-DPYTHON_BIN="python3"',
        "-o", str(out), str(_DOOR_DIR / "door_posix.c"), str(_DOOR_DIR / "door_core.c"),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, **no_console_creationflags())
    assert proc.returncode == 0, proc.stderr
    return out


@pytest.fixture(scope="module")
def override_door(tmp_path_factory) -> Path:
    return _compile(tmp_path_factory.mktemp("door-wd") / "door-test", test_build=True)


@pytest.fixture(scope="module")
def prod_door(tmp_path_factory) -> Path:
    return _compile(tmp_path_factory.mktemp("door-wd-prod") / "door-prod", test_build=False)


def _stub_root(tmp_path: Path, scripts: dict[str, str]) -> Path:
    root = tmp_path / "stub-engine"
    (root / "coordinator_core").mkdir(parents=True)
    (root / "coordinator_core" / "_engine_stamp").write_text(
        f"door-watchdog-test-{os.getpid()}-{time.time_ns()}\n", encoding="utf-8"
    )
    (root / "coordinator_core" / "_engine_source_head").write_text("0" * 40 + "\n", encoding="utf-8")
    bin_dir = root / "coordinator" / "bin"
    bin_dir.mkdir(parents=True)
    for name, body in scripts.items():
        (bin_dir / f"{name}.py").write_text(body, encoding="utf-8")
    return root.resolve()


def _install(binary: Path, tmp_path: Path, name: str) -> Path:
    dest = tmp_path / "bin" / name
    dest.parent.mkdir(exist_ok=True)
    shutil.copy2(binary, dest)
    return dest


def _run(binary: Path, root: Path | None, runtime_base: Path, env_extra: dict[str, str],
         args: list[str] | None = None, timeout: float = 40):
    env = dict(os.environ)
    env["COORDINATOR_WARM_RUNTIME_BASE"] = str(runtime_base)
    if root is not None:
        env["COORDINATOR_DOOR_ENGINE_ROOT"] = str(root)
    env.update(env_extra)
    started = time.monotonic()
    proc = subprocess.run(
        [str(binary), *(args or ["ping"])], capture_output=True, text=True, env=env,
        timeout=timeout, cwd=str(root or binary.parent), **no_console_creationflags(),
    )
    return proc, time.monotonic() - started


def _sleeper(seconds: int) -> str:
    return f"import time\ntime.sleep({seconds})\nprint({_CHILD_MARKER!r})\nraise SystemExit(7)\n"


def test_wedged_server_after_delivery_is_cut_at_the_call_bound_as_indeterminate(
    tmp_path: Path, runtime_base: Path, override_door: Path
) -> None:
    root = _stub_root(tmp_path, {"door-test": _sleeper(0), "coordinator-invoke": _sleeper(0)})
    sock_path = _socket_path_for(runtime_base, root)
    _make_socket_dir(sock_path)
    server = _WedgedServer(sock_path)
    try:
        proc, elapsed = _run(_install(override_door, tmp_path, "door-test"), root, runtime_base,
                             {"COORDINATOR_DOOR_TEST_CALL_S": "2"})
    finally:
        server.close()
    assert proc.returncode == 1
    assert '"code":-32004' in proc.stdout
    assert "warm dispatch indeterminate" in proc.stdout
    assert "read leg" in proc.stdout
    assert _CHILD_MARKER not in proc.stdout
    assert elapsed < 20


def test_a_file_open_that_never_returns_is_cut_before_delivery_as_did_not_run(
    tmp_path: Path, runtime_base: Path, override_door: Path
) -> None:
    binary = _install(override_door, tmp_path, "door-test")
    os.mkfifo(binary.parent / "door.engine-root.txt")
    empty_home = tmp_path / "home"
    empty_home.mkdir()
    proc, elapsed = _run(binary, None, runtime_base,
                         {"COORDINATOR_DOOR_TEST_CALL_S": "2",
                          "COORDINATOR_SETTINGS_HOME": str(empty_home)})
    assert proc.returncode == 124
    assert "root-resolve leg" in proc.stderr
    assert "did not run" in proc.stderr
    assert proc.stdout == ""
    assert elapsed < 20


def test_a_sleeping_cold_child_is_stopped_at_its_bound_and_reaped(
    tmp_path: Path, runtime_base: Path, override_door: Path
) -> None:
    root = _stub_root(tmp_path, {"coordinator-invoke": _sleeper(60)})
    proc, elapsed = _run(_install(override_door, tmp_path, "coordinator-invoke"), root, runtime_base,
                         {"COORDINATOR_WARM": "0", "COORDINATOR_DOOR_TEST_CHILD_S": "2"})
    assert proc.returncode == 124
    match = re.search(r"cold child pid (\d+) did not exit within 2s", proc.stderr)
    assert match, proc.stderr
    with pytest.raises(ProcessLookupError):
        os.kill(int(match.group(1)), 0)
    assert elapsed < 30


def test_a_stopped_cold_child_takes_its_own_descendants_with_it(
    tmp_path: Path, runtime_base: Path, override_door: Path
) -> None:
    pid_file = tmp_path / "grandchild.pid"
    body = (
        "import subprocess, sys, time\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(g.pid))\n"
        "time.sleep(60)\n"
    )
    root = _stub_root(tmp_path, {"coordinator-invoke": body})
    env = dict(os.environ, COORDINATOR_WARM_RUNTIME_BASE=str(runtime_base),
               COORDINATOR_DOOR_ENGINE_ROOT=str(root), COORDINATOR_WARM="0",
               COORDINATOR_DOOR_TEST_CHILD_S="3")
    proc = subprocess.run(
        [str(_install(override_door, tmp_path, "coordinator-invoke")), "ping"], capture_output=True, text=True,
        env=env, timeout=40, cwd=str(root), stdin=subprocess.DEVNULL, **no_console_creationflags(),
    )
    assert proc.returncode == 124, proc.stderr
    grandchild = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    os.kill(grandchild, 9)
    pytest.fail("grandchild of the stopped cold child survived the door")


def test_an_undeclared_launcher_outlives_the_short_bound_and_a_short_running_one_does_not(
    tmp_path: Path, runtime_base: Path, override_door: Path
) -> None:
    env = {"COORDINATOR_WARM": "0", "COORDINATOR_DOOR_TEST_CHILD_S": "1"}
    undeclared_root = _stub_root(tmp_path / "undeclared", {"new-launcher-coordinator": _sleeper(3)})
    undeclared, _ = _run(_install(override_door, tmp_path / "undeclared", "new-launcher-coordinator"),
                         undeclared_root, runtime_base, env)
    assert undeclared.returncode == 7
    assert _CHILD_MARKER in undeclared.stdout

    declared_root = _stub_root(tmp_path / "declared", {"coordinator-invoke": _sleeper(3)})
    declared, _ = _run(_install(override_door, tmp_path / "declared", "coordinator-invoke"),
                       declared_root, runtime_base, env)
    assert declared.returncode == 124
    assert _CHILD_MARKER not in declared.stdout


def test_production_build_ignores_the_deadline_overrides(
    tmp_path: Path, runtime_base: Path, prod_door: Path
) -> None:
    root = _stub_root(tmp_path, {"coordinator-invoke": _sleeper(3)})
    proc, _ = _run(_install(prod_door, tmp_path, "coordinator-invoke"), root, runtime_base,
                   {"COORDINATOR_WARM": "0", "COORDINATOR_DOOR_TEST_CHILD_S": "1",
                    "COORDINATOR_DOOR_TEST_CALL_S": "1"})
    assert proc.returncode == 7
    assert _CHILD_MARKER in proc.stdout


@pytest.mark.parametrize(("basename", "args", "times_out"), [
    ("coordinator-invoke", [
        "invoke.from_argv",
        '{"entrypoint":"coordinator-ceremony-hook","argv":["workday-complete"],"cwd":"."}',
    ], False),
    ("coordinator-invoke", ["workflow.fire_wait"], False),
    ("coordinator-invoke", ["ping"], True),
    ("coordinator-ceremony-hook", ["workday-complete"], False),
    ("coordinator-ceremony-hook", ["--check", "workday-complete"], True),
])
def test_mixed_entrypoints_bound_only_the_short_route(
    tmp_path: Path, runtime_base: Path, override_door: Path,
    basename: str, args: list[str], times_out: bool,
) -> None:
    root = _stub_root(tmp_path, {basename: _sleeper(2)})
    proc, _ = _run(
        _install(override_door, tmp_path, basename), root, runtime_base,
        {"COORDINATOR_WARM": "0", "COORDINATOR_DOOR_TEST_CHILD_S": "1"}, args=args,
    )
    assert proc.returncode == (124 if times_out else 7), proc.stderr
    assert (_CHILD_MARKER in proc.stdout) is (not times_out)


_TABLE_RE = re.compile(r"door_short_running_basenames\[\]\s*=\s*\{(?P<body>.*?)\};", re.DOTALL)
_EXE = {"pytest", "claude", "codex", "gemini", "agy"}
_SPAWN = {"run", "Popen", "call", "check_call", "check_output", "execv", "execvp", "execvpe",
          "execve", "posix_spawn", "posix_spawnp", "spawnv", "spawnvp"}
_BUILD = {"RunUAT", "UnrealBuildTool", "msbuild", "xcodebuild"}


def _const(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _call_name(call: ast.Call) -> str:
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _waits_by_design(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
            heads = [_const(e) for e in node.elts[:3]]
            if heads[0] in _EXE or (heads[0] or "").endswith("suite-mutex"):
                return True
            if "-m" in heads and "pytest" in heads:
                return True
            if any(h in _BUILD for h in heads if h):
                return True
        if isinstance(node, ast.Call) and _call_name(node) in _SPAWN:
            for inner in ast.walk(node):
                text = _const(inner)
                if text and (text in _EXE or "suite-mutex" in text):
                    return True
        if isinstance(node, ast.While):
            if any(isinstance(n, ast.Call) and _call_name(n) == "sleep" for n in ast.walk(node)):
                return True
    return False


def _tracked_names(bin_dir: Path) -> set[str] | None:
    """Names of the git-tracked files in `bin_dir`; None when git cannot say."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(bin_dir), "ls-files", "--cached", "--", "."],
            capture_output=True, text=True, timeout=20,
            **no_console_creationflags())
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return {Path(line).name for line in proc.stdout.splitlines() if line.strip()}


def _derive_population(bin_dir: Path, tracked: set[str] | None = None) -> set[str]:
    found: set[str] = set()
    for path in sorted(bin_dir.iterdir()):
        if tracked is not None and path.name not in tracked:
            continue
        if not path.is_file() or not (path.suffix == ".py" or path.suffix == ""):
            continue
        stem = path.stem if path.suffix == ".py" else path.name
        if stem.startswith(("test_", "conftest", "_")):
            continue
        if stem.startswith(("publish", "percolate")) or stem.endswith("-coordinator"):
            found.add(stem)
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        if _waits_by_design(tree):
            found.add(stem)
    return found


def _table() -> set[str]:
    source = (_DOOR_DIR / "door_core.c").read_text(encoding="utf-8")
    match = _TABLE_RE.search(source)
    assert match, "door_short_running_basenames table not found in door_core.c"
    return set(re.findall(r'"([^"]+)"', match.group("body")))


def test_no_short_running_entry_waits_by_design() -> None:
    bin_dir = _REPO_ROOT / "coordinator" / "bin"
    if not bin_dir.is_dir():
        pytest.skip(f"no coordinator/bin at {bin_dir}")
    waiters = _derive_population(bin_dir, _tracked_names(bin_dir)) & _table()
    assert not waiters, (
        f"entrypoints that run a suite, a model CLI, a build, a publish or a wait loop but are "
        f"declared in door_short_running_basenames in door_core.c: {sorted(waiters)}"
    )


def test_the_short_running_table_declares_exactly_the_invoke_and_hook_entrypoints() -> None:
    assert _table() == {"coordinator-invoke", "coordinator-ceremony-hook"}


def test_every_short_running_table_entry_names_a_real_entrypoint() -> None:
    bin_dir = _REPO_ROOT / "coordinator" / "bin"
    if not bin_dir.is_dir():
        pytest.skip(f"no coordinator/bin at {bin_dir}")
    tracked = _tracked_names(bin_dir)
    present = tracked if tracked is not None else {p.name for p in bin_dir.iterdir()}
    stale = {name for name in _table() if f"{name}.py" not in present and name not in present}
    assert not stale, f"door_short_running_basenames names entrypoints with no bin file: {sorted(stale)}"


def test_the_derivation_flags_an_unlisted_waiter(tmp_path: Path) -> None:
    (tmp_path / "pytest-wrapper.py").write_text(
        "import subprocess\nsubprocess.run(['pytest', '-q'])\n", encoding="utf-8")
    (tmp_path / "quick.py").write_text("print('hi')\n", encoding="utf-8")
    assert _derive_population(tmp_path) == {"pytest-wrapper"}
