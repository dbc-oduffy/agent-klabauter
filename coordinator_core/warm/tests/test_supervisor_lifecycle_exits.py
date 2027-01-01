"""Lifecycle exits of the real warm supervisor process: SIGTERM, root loss, orphan-with-no-clients, and eviction.

Every case spawns the real `supervisor.main` out of a temp copy of the engine, so the pid it asserts
on is a genuine supervisor, not an in-process double. Only the two watchdog timings are shortened,
through the module seams, in a launcher that runs before `main`.
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.testing import baseline_cache as bc
from coordinator_core.trusted_root_guard import PUBLISHED_ENGINE_KEY
from coordinator_core.warm import cookie, skew, supervisor
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals and flock election"),
]

_REPO_ROOT = Path(__file__).resolve().parents[3]
POLL_SECS = 0.3
ORPHAN_SECS = 1.5
EXIT_DEADLINE_SECS = 10.0
BOOT_DEADLINE_SECS = 30.0

_LAUNCHER = """\
import sys
sys.path.insert(0, sys.argv[1])
from coordinator_core.warm import supervisor
supervisor._SKEW_WATCHDOG_POLL_SECS = float(sys.argv[2])
supervisor._ORPHAN_NO_CLIENT_SECS = float(sys.argv[3])
raise SystemExit(supervisor.main())
"""


def _ignore(_directory: str, names: list[str]) -> set[str]:
    return {n for n in names if n in {"tests", "__pycache__", "door"} or n.endswith((".pyc", ".c", ".h"))}


@pytest.fixture(scope="module")
def engine_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    template = tmp_path_factory.mktemp("engine-template")
    shutil.copytree(
        _REPO_ROOT / "coordinator_core", template / "coordinator_core", ignore=_ignore, copy_function=_link_or_copy
    )
    resolver = Path("coordinator", "lib", "resolve-agent-klabauter")
    shutil.copytree(_REPO_ROOT / resolver, template / resolver, ignore=_ignore, copy_function=_link_or_copy)
    return template


def _link_or_copy(src: str, dst: str) -> None:
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def make_engine_clone(template: Path, dest: Path, stamp: str = "sha-lifecycle-exits") -> Path:
    """A stamped engine tree at `dest` (hardlinks of the template, so each case owns its own root)."""
    shutil.copytree(template, dest, copy_function=_link_or_copy)
    skew.write_engine_stamp(dest, stamp)
    return dest


def spawn_supervisor(
    root: Path, runtime_base: Path, *, ignore_sigterm: bool = False, poll: float = POLL_SECS, orphan: float = ORPHAN_SECS
) -> subprocess.Popen:
    """The real `supervisor.main` run from `root`, detached into its own session."""
    launcher = runtime_base / "launcher.py"
    runtime_base.mkdir(parents=True, exist_ok=True)
    launcher.write_text(_LAUNCHER, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "COORDINATOR_ENGINE_ROOT"}
    env[supervisor.breadcrumb.RUNTIME_BASE_ENV] = str(runtime_base / "rt")

    def _pre() -> None:
        if ignore_sigterm:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)

    return subprocess.Popen(
        [sys.executable, str(launcher), str(root), str(poll), str(orphan)],
        cwd=str(root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
        preexec_fn=_pre,
        **no_console_creationflags(),
    )


def wait_for_record(proc: subprocess.Popen, root: Path) -> dict:
    deadline = time.monotonic() + BOOT_DEADLINE_SECS
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"supervisor exited rc={proc.returncode} before booting: {_stderr(proc)}")
        record = supervisor.read_discovery(root)
        if record and record.get("pid") == proc.pid:
            return record
        time.sleep(0.1)
    raise AssertionError("supervisor never published a discovery record")


def _stderr(proc: subprocess.Popen) -> str:
    try:
        return (proc.stderr.read() or b"").decode("utf-8", "replace")[-1500:] if proc.stderr else ""
    except Exception:  # noqa: BLE001
        return ""


def wait_exit(proc: subprocess.Popen, deadline_secs: float = EXIT_DEADLINE_SECS) -> bool:
    try:
        proc.wait(timeout=deadline_secs)
        return True
    except subprocess.TimeoutExpired:
        return False


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def post_hook(root: Path, port: int) -> int:
    """One admitted request: with the cookie, an unserved event still passes the in-flight gate."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        headers = {"Content-Type": "application/json", cookie.COOKIE_HEADER: cookie.read(root) or ""}
        body = json.dumps({"hook_event_name": "NoSuchEventForLifecycleTest"})
        conn.request("POST", supervisor.HOOK_PATH, body=body, headers=headers)
        return conn.getresponse().status
    finally:
        conn.close()


@pytest.fixture
def procs():
    spawned: list[subprocess.Popen] = []
    yield spawned
    for proc in spawned:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)


@pytest.fixture
def runtime_base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base = tmp_path / "runtime"
    monkeypatch.setenv(supervisor.breadcrumb.RUNTIME_BASE_ENV, str(base / "rt"))
    for var in ("COORDINATOR_ENGINE_ROOT", "MACHINE_LOCAL_REGISTRY_DIR", "COORDINATOR_WARM_LISTENER_AUTOSTART"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    return base


def install(tmp_path: Path, root: Path) -> None:
    """Make `root` the engine that this test's settings home names."""
    registry = tmp_path / "settings-home" / "machine-local" / "registry.local.toml"
    registry.parent.mkdir(parents=True, exist_ok=True)
    table, _, key = PUBLISHED_ENGINE_KEY.partition(".")
    registry.write_text(f'[{table}]\n{key} = "{root.as_posix()}"\n', encoding="utf-8")


def test_sigterm_stops_a_supervisor_that_inherited_sig_ign(
    engine_template: Path, tmp_path: Path, runtime_base: Path, procs: list
) -> None:
    root = make_engine_clone(engine_template, tmp_path / "clone")
    proc = spawn_supervisor(root, runtime_base, ignore_sigterm=True)
    procs.append(proc)
    wait_for_record(proc, root)

    proc.send_signal(signal.SIGTERM)

    assert wait_exit(proc), "a SIGTERM'd supervisor must exit within 10s even when SIGTERM was inherited as SIG_IGN"
    assert not pid_alive(proc.pid)
    assert supervisor.read_discovery(root) is None, "the exiting supervisor must unlink its discovery record"


@pytest.mark.parametrize("how", ["removed", "renamed"])
def test_a_supervisor_exits_when_its_root_is_removed_or_renamed_away(
    how: str, engine_template: Path, tmp_path: Path, runtime_base: Path, procs: list
) -> None:
    root = make_engine_clone(engine_template, tmp_path / "clone")
    proc = spawn_supervisor(root, runtime_base)
    procs.append(proc)
    wait_for_record(proc, root)

    if how == "removed":
        shutil.rmtree(root)
    else:
        root.rename(tmp_path / "clone.evicting-1")

    assert wait_exit(proc), f"a supervisor whose root was {how} must exit by itself"
    assert not pid_alive(proc.pid)


def test_a_cache_entry_supervisor_with_no_clients_exits_after_the_orphan_window(
    engine_template: Path, tmp_path: Path, runtime_base: Path, procs: list
) -> None:
    top = tmp_path / "top"
    root = make_engine_clone(engine_template, bc.entry_path(top, f"{1:040x}"))
    proc = spawn_supervisor(root, runtime_base)
    procs.append(proc)
    wait_for_record(proc, root)

    assert wait_exit(proc), "an unused baseline-cache supervisor must retire after _ORPHAN_NO_CLIENT_SECS"
    assert not pid_alive(proc.pid)
    assert supervisor.read_discovery(root) is None


def test_evict_at_default_arguments_stops_a_live_supervisor_rooted_in_the_entry(
    engine_template: Path, tmp_path: Path, runtime_base: Path, procs: list
) -> None:
    top = tmp_path / "top"
    top.mkdir()
    gone, kept = f"{1:040x}", f"{2:040x}"
    root = make_engine_clone(engine_template, bc.entry_path(top, gone))
    proc = spawn_supervisor(root, runtime_base, poll=60.0, orphan=3600.0)
    procs.append(proc)
    wait_for_record(proc, root)

    assert bc.evict(top, kept) == [gone]

    assert wait_exit(proc, deadline_secs=2.0), "evict must have stopped the supervisor before returning"
    assert not pid_alive(proc.pid)
    assert not root.exists()


def test_a_cache_entry_supervisor_that_keeps_admitting_requests_is_not_retired(
    engine_template: Path, tmp_path: Path, runtime_base: Path, procs: list
) -> None:
    top = tmp_path / "top"
    root = make_engine_clone(engine_template, bc.entry_path(top, f"{2:040x}"))
    proc = spawn_supervisor(root, runtime_base)
    procs.append(proc)
    record = wait_for_record(proc, root)

    end = time.monotonic() + ORPHAN_SECS * 3
    while time.monotonic() < end:
        assert proc.poll() is None, f"a supervisor with live clients exited: {_stderr(proc)}"
        assert post_hook(root, record["port"]) == 200
        time.sleep(0.2)

    assert wait_exit(proc), "once the clients stop, the same supervisor retires"


@pytest.mark.parametrize("pointer", ["none", "another engine"])
def test_a_copy_with_no_clients_ends_and_the_next_call_brings_a_listener_up_again(
    pointer: str, engine_template: Path, tmp_path: Path, runtime_base: Path, procs: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seen on 25 December: nine listeners of an engine copy left in 13 minutes, and six of test copies a day old."""
    root = make_engine_clone(engine_template, tmp_path / "clone")
    if pointer == "none":
        monkeypatch.setenv("TMPDIR", str(tmp_path))
    else:
        install(tmp_path, make_engine_clone(engine_template, tmp_path / "installed"))
    proc = spawn_supervisor(root, runtime_base)
    procs.append(proc)
    wait_for_record(proc, root)

    assert wait_exit(proc), "an unused listener of a copy must end by itself"
    assert supervisor.read_discovery(root) is None

    pid = None
    try:
        deadline = time.monotonic() + BOOT_DEADLINE_SECS
        url = None
        while time.monotonic() < deadline and url is None:
            url = supervisor.ensure_listener(root)
            time.sleep(0.2)
        record = supervisor.read_discovery(root)
        assert url is not None and record is not None, "no listener came up again"
        pid = record["pid"]
        assert pid != proc.pid and post_hook(root, record["port"]) == 200
    finally:
        shutil.rmtree(root, ignore_errors=True)
        deadline = time.monotonic() + EXIT_DEADLINE_SECS
        while pid is not None and pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.1)


def test_a_copy_that_became_the_installed_engine_stays(
    engine_template: Path, tmp_path: Path, runtime_base: Path, procs: list
) -> None:
    root = make_engine_clone(engine_template, tmp_path / "clone")
    install(tmp_path, make_engine_clone(engine_template, tmp_path / "installed"))
    proc = spawn_supervisor(root, runtime_base, orphan=ORPHAN_SECS * 2)
    procs.append(proc)
    wait_for_record(proc, root)
    install(tmp_path, root)

    time.sleep(ORPHAN_SECS * 4 + POLL_SECS * 3)

    assert proc.poll() is None, "the pointer is read when the listener would end, not at boot"


def test_without_a_pointer_only_a_disposable_folder_makes_a_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    assert supervisor._in_disposable_folder(tmp_path / "clone")
    assert supervisor._in_disposable_folder(Path("/srv") / bc.CACHE_DIRNAME / f"{3:040x}")
    assert not supervisor._in_disposable_folder(Path("/opt/engine"))


def test_the_installed_engine_outlives_its_spawner_and_keeps_serving_without_clients(
    engine_template: Path, tmp_path: Path, runtime_base: Path, procs: list
) -> None:
    root = make_engine_clone(engine_template, tmp_path / "clone")
    install(tmp_path, root)
    spawner = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]);"
            "from coordinator_core.warm.tests import test_supervisor_lifecycle_exits as t;"
            "from pathlib import Path;"
            "p = t.spawn_supervisor(Path(sys.argv[2]), Path(sys.argv[3]));"
            "print(p.pid, flush=True)",
            str(_REPO_ROOT),
            str(root),
            str(runtime_base),
        ],
        stdout=subprocess.PIPE,
        env={**os.environ, supervisor.breadcrumb.RUNTIME_BASE_ENV: str(runtime_base / "rt")},
        **no_console_creationflags(),
    )
    out, _ = spawner.communicate(timeout=60)
    pid = int(out.split()[0])
    try:
        deadline = time.monotonic() + BOOT_DEADLINE_SECS
        record = None
        while time.monotonic() < deadline and record is None:
            record = supervisor.read_discovery(root)
            time.sleep(0.1)
        assert record is not None and record["pid"] == pid, "the detached supervisor never booted"
        assert spawner.poll() is not None, "the spawner must be gone for this to be the detached case"

        time.sleep(ORPHAN_SECS * 3 + POLL_SECS * 3)

        assert pid_alive(pid), "the listener of the installed engine must not end on a dead spawner or without clients"
        assert post_hook(root, record["port"]) == 200, "and it keeps answering requests"
    finally:
        shutil.rmtree(root, ignore_errors=True)
        deadline = time.monotonic() + EXIT_DEADLINE_SECS
        while pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.1)
