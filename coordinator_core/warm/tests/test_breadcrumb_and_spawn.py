"""Tests for `coordinator_core.warm.breadcrumb` and the helpers of
`coordinator_core.warm.pair_stop` (imported here as `stop_mod`).

Spec backlink: docs/plans/2026-08-16-one-engine-for-the-whole-box.md § C18

Never kills a real process: `pair_stop._terminate_pid` takes
an injectable `psutil_module` seam exactly so this file can exercise the
terminate/escalate-to-kill logic against a fake process object instead.
Nothing here opens a real Windows named pipe either -- `_ask_server_to_stop`
is exercised through its own injectable `_open_pipe` seam, mirroring
`coordinator_core.warm.tests.test_client_fallback`'s own convention for the
sibling `warm.client` module.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.warm import breadcrumb
from coordinator_core.warm import pair_stop as stop_mod


# ---------------------------------------------------------------------------
# breadcrumb.py
# ---------------------------------------------------------------------------


def test_svc_dir_lives_outside_the_engine_clone(tmp_path: Path) -> None:
    """PM ruling 2026-08-19: `state/` is for active repos and must not exist
    in a publish mirror. The warm engine runs from the klabauter publish
    clone, so its runtime state moved OUT of `<clone>/state/warm/` — which
    had also made the mirror unpublishable, the end-of-run
    unscanned-published check walking the filesystem rather than git."""
    resolved = breadcrumb.svc_dir(tmp_path)
    assert tmp_path not in resolved.parents and resolved != tmp_path, (
        f"warm runtime state resolved inside the engine clone: {resolved}"
    )
    assert "state" not in resolved.parts[len(resolved.parts) - 3 :], (
        f"warm runtime state must not land under a `state/` segment: {resolved}"
    )
    assert breadcrumb.breadcrumb_path(tmp_path) == resolved / "warm.json"


def test_runtime_base_honours_the_test_only_override(tmp_path: Path, monkeypatch) -> None:
    """The seam that keeps a suite run out of the operator's real
    `%LOCALAPPDATA%`. Passing `tmp_path` as `engine_root` varies only the
    clone-hash component -- without this override the BASE stays real, so
    every run minted a fresh real directory that nothing removed."""
    override = tmp_path / "runtime-base"
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(override))
    assert breadcrumb._runtime_base() == override
    assert override in breadcrumb.svc_dir(tmp_path).parents


def test_runtime_base_default_is_unchanged_when_the_override_is_unset(
    tmp_path: Path, monkeypatch
) -> None:
    """The operator's real resolution, untouched: `%LOCALAPPDATA%` first,
    `~/.cache` when it is absent (the non-Windows importability fallback)."""
    monkeypatch.delenv(breadcrumb.RUNTIME_BASE_ENV, raising=False)

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-app-data"))
    assert breadcrumb._runtime_base() == tmp_path / "local-app-data"

    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert breadcrumb._runtime_base() == Path.home() / ".cache"


def test_an_empty_override_falls_through_rather_than_resolving_to_cwd(
    tmp_path: Path, monkeypatch
) -> None:
    """`Path("")` is the current directory -- an override set to empty or
    whitespace must read as UNSET, not as "write beside wherever the
    engine happens to be running from"."""
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, "   ")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-app-data"))
    assert breadcrumb._runtime_base() == tmp_path / "local-app-data"


def test_a_breadcrumb_write_lands_under_the_quarantined_base(tmp_path: Path) -> None:
    """The suite-wide quarantine (`coordinator_core/conftest.py`'s
    `_quarantine_real_home`) is what makes this hold for every warm test
    rather than only the ones that remember to set the env themselves."""
    import os as _os

    quarantined = _os.environ.get(breadcrumb.RUNTIME_BASE_ENV, "")
    assert quarantined, "the suite-wide warm runtime-base quarantine is not applied"

    breadcrumb.write_breadcrumb(
        pipe="p",
        pid=1,
        stable_pid_start_epoch=1,
        engine_sha=None,
        engine_root=tmp_path,
    )
    written = breadcrumb.breadcrumb_path(tmp_path)
    assert written.exists()
    assert Path(quarantined) in written.parents


def test_svc_dir_is_deterministic_and_per_clone(tmp_path: Path) -> None:
    """Per-clone keying is the property the old in-clone path actually
    bought, and `warm-engine-stop.py` depends on it: it passes its OWN
    containing clone's root and must resolve exactly the directory that
    clone's server writes."""
    a, b = tmp_path / "clone-a", tmp_path / "clone-b"
    a.mkdir()
    b.mkdir()
    assert breadcrumb.svc_dir(a) == breadcrumb.svc_dir(a)
    assert breadcrumb.svc_dir(a) != breadcrumb.svc_dir(b)


def test_read_breadcrumb_missing_returns_none(tmp_path: Path) -> None:
    assert breadcrumb.read_breadcrumb(tmp_path) is None


def test_write_then_read_roundtrips(tmp_path: Path) -> None:
    breadcrumb.write_breadcrumb(
        pipe=r"\\.\pipe\fake",
        pid=4242,
        stable_pid_start_epoch=1234567890,
        engine_sha="deadbeef",
        engine_root=tmp_path,
    )
    record = breadcrumb.read_breadcrumb(tmp_path)
    assert record is not None
    assert record["pipe"] == r"\\.\pipe\fake"
    assert record["pid"] == 4242
    assert record["stable_pid_start_epoch"] == 1234567890
    assert record["engine_sha"] == "deadbeef"
    assert isinstance(record["started_at"], str)

    path = breadcrumb.breadcrumb_path(tmp_path)
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk == record


def test_read_breadcrumb_corrupt_json_returns_none(tmp_path: Path) -> None:
    path = breadcrumb.breadcrumb_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not json{{{", encoding="utf-8")
    assert breadcrumb.read_breadcrumb(tmp_path) is None


def test_read_breadcrumb_non_object_json_returns_none(tmp_path: Path) -> None:
    path = breadcrumb.breadcrumb_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[1, 2, 3]", encoding="utf-8")
    assert breadcrumb.read_breadcrumb(tmp_path) is None


def test_unlink_breadcrumb_removes_file(tmp_path: Path) -> None:
    breadcrumb.write_breadcrumb(
        pipe="p", pid=1, stable_pid_start_epoch=1, engine_sha=None, engine_root=tmp_path
    )
    assert breadcrumb.breadcrumb_path(tmp_path).exists()
    breadcrumb.unlink_breadcrumb(tmp_path)
    assert not breadcrumb.breadcrumb_path(tmp_path).exists()


def test_unlink_breadcrumb_missing_is_a_noop(tmp_path: Path) -> None:
    breadcrumb.unlink_breadcrumb(tmp_path)  # must not raise


def test_should_spawn_true_when_no_breadcrumb(tmp_path: Path) -> None:
    assert breadcrumb.should_spawn(tmp_path) is True


def _write_started_at(tmp_path: Path, *, pid: int, stable_epoch: int, started_at: str) -> None:
    path = breadcrumb.breadcrumb_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "pipe": "p",
        "pid": pid,
        "stable_pid_start_epoch": stable_epoch,
        "engine_sha": "x",
        "started_at": started_at,
    }
    path.write_text(json.dumps(record), encoding="utf-8")


def test_should_spawn_false_when_young_and_alive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 2_000_000_000.0
    started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 0.5))
    _write_started_at(tmp_path, pid=999, stable_epoch=111, started_at=started_at)
    monkeypatch.setattr(breadcrumb, "stable_pid_alive", lambda pid, stored_start_epoch="": True)
    monkeypatch.setattr(breadcrumb, "_pipe_is_alive", lambda pipe, timeout_ms=5: True)
    assert breadcrumb.should_spawn(tmp_path, now=now) is False


def test_should_spawn_true_when_pid_alive_but_pipe_is_dead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """THE FIX this pins: a young, alive-by-PID breadcrumb must NOT
    debounce a respawn when the pipe itself proves dead -- a process can
    be alive and wedged (accepting no new connections) while its
    breadcrumb still reads as young and alive by pid alone. Proving the
    PIPE, not the PROCESS, is what should_spawn's own docstring now
    describes."""
    now = 2_000_000_000.0
    started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 0.5))
    _write_started_at(tmp_path, pid=999, stable_epoch=111, started_at=started_at)
    monkeypatch.setattr(breadcrumb, "stable_pid_alive", lambda pid, stored_start_epoch="": True)
    monkeypatch.setattr(breadcrumb, "_pipe_is_alive", lambda pipe, timeout_ms=5: False)
    assert breadcrumb.should_spawn(tmp_path, now=now) is True


def test_should_spawn_false_when_pipe_field_missing_falls_back_to_pid_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No recorded pipe to prove -- the debounce falls back to the
    pid-only answer that predates this check, rather than crashing or
    treating absence as "dead"."""
    path = breadcrumb.breadcrumb_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    now = 2_000_000_000.0
    started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 0.5))
    record = {
        "pid": 999,
        "stable_pid_start_epoch": 111,
        "engine_sha": "x",
        "started_at": started_at,
    }
    path.write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setattr(breadcrumb, "stable_pid_alive", lambda pid, stored_start_epoch="": True)
    assert breadcrumb.should_spawn(tmp_path, now=now) is False


@pytest.mark.skipif(
    __import__("os").name != "nt", reason="WinDLL is only reachable on the Windows arm"
)
def test_pipe_is_alive_fails_open_on_error_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """On an unanticipated `ctypes` failure, the Windows arm must fail OPEN
    (True) -- a caller that cannot evaluate liveness gets the pid-only
    answer that predates this check, never a wrongly-triggered respawn or a
    propagated exception."""
    import ctypes as _ctypes

    def _raise(*args, **kwargs):
        raise OSError("no such DLL on this platform")

    monkeypatch.setattr(_ctypes, "WinDLL", _raise, raising=False)
    assert breadcrumb._pipe_is_alive(r"\\.\pipe\fake") is True


@pytest.mark.skipif(
    __import__("os").name == "nt",
    reason="the os.name dispatch reaches the POSIX arm only off Windows; "
    "the arm itself is covered portably by test_unix_socket_is_alive_fails_open_on_error",
)
def test_pipe_is_alive_fails_open_on_error_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    """`_pipe_is_alive` now branches on `os.name != "nt"` straight to
    `_unix_socket_is_alive` -- on THIS platform, a Windows-side `WinDLL`
    patch is dead code and proves nothing about it. The same fail-open
    property must hold on the POSIX arm's own error path: an unanticipated
    error building/using the probe socket (never `ConnectionRefusedError`/
    `FileNotFoundError`/`NotADirectoryError`, which read DEAD by design)
    degrades to True, not a propagated exception."""
    import socket as _socket

    def _raise(*args, **kwargs):
        raise OSError("no sockets for you")

    monkeypatch.setattr(_socket, "socket", _raise)
    assert breadcrumb._pipe_is_alive(r"\\.\pipe\fake") is True


def test_unix_socket_is_alive_fails_open_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """The POSIX arm called directly (portable: reachable on win32 too, where
    `_pipe_is_alive` never dispatches to it). An unanticipated error building
    the probe socket must degrade to True, not propagate. `AF_UNIX` is
    patched in with `raising=False` because win32's `socket` module lacks it."""
    import socket as _socket

    def _raise(*args, **kwargs):
        raise OSError("no sockets for you")

    monkeypatch.setattr(_socket, "AF_UNIX", 1, raising=False)
    monkeypatch.setattr(_socket, "socket", _raise)
    assert breadcrumb._unix_socket_is_alive("/nonexistent.sock") is True


def test_should_spawn_true_when_young_but_dead(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 2_000_000_000.0
    started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 0.5))
    _write_started_at(tmp_path, pid=999, stable_epoch=111, started_at=started_at)
    monkeypatch.setattr(breadcrumb, "stable_pid_alive", lambda pid, stored_start_epoch="": False)
    assert breadcrumb.should_spawn(tmp_path, now=now) is True


def test_should_spawn_true_when_older_than_debounce_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 2_000_000_000.0
    started_at = time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - breadcrumb.SPAWN_DEBOUNCE_SECS - 1)
    )
    _write_started_at(tmp_path, pid=999, stable_epoch=111, started_at=started_at)
    # Even an alive pid does not suppress spawn once the window has elapsed.
    monkeypatch.setattr(breadcrumb, "stable_pid_alive", lambda pid, stored_start_epoch="": True)
    assert breadcrumb.should_spawn(tmp_path, now=now) is True


def test_should_spawn_true_on_malformed_started_at(tmp_path: Path) -> None:
    _write_started_at(tmp_path, pid=999, stable_epoch=111, started_at="not-a-timestamp")
    assert breadcrumb.should_spawn(tmp_path) is True


def test_should_spawn_true_on_missing_psutil(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 2_000_000_000.0
    started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 0.5))
    _write_started_at(tmp_path, pid=999, stable_epoch=111, started_at=started_at)

    def _raise(pid, stored_start_epoch=""):
        raise RuntimeError("psutil is not installed")

    monkeypatch.setattr(breadcrumb, "stable_pid_alive", _raise)
    assert breadcrumb.should_spawn(tmp_path, now=now) is True


# ---------------------------------------------------------------------------
# warm-engine-stop.py
# ---------------------------------------------------------------------------


def test_ask_server_to_stop_false_on_missing_pipe(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise(pipe):
        raise FileNotFoundError(2, "no such pipe")

    monkeypatch.setattr(stop_mod, "_open_pipe", _raise)
    assert stop_mod._ask_server_to_stop(r"\\.\pipe\fake") is False


def test_ask_server_to_stop_acknowledged_only_by_a_reply_not_a_dropped_connection() -> None:
    class _FakePipe:
        def __init__(self, reply: bytes = b"") -> None:
            self.written = []
            self.closed = False
            self.reply = reply

        def write(self, data: bytes) -> None:
            self.written.append(data)

        def flush(self) -> None:
            pass

        def readline(self):
            return self.reply

        def close(self) -> None:
            self.closed = True

    import pytest as _pytest

    mp = _pytest.MonkeyPatch()
    try:
        answered = _FakePipe(b'{"jsonrpc": "2.0", "id": "warm-engine-stop", "result": {}}\n')
        mp.setattr(stop_mod, "_open_pipe", lambda pipe: answered)
        assert stop_mod._ask_server_to_stop(r"\\.\pipe\fake") is True
        assert answered.closed is True
        sent = json.loads(answered.written[0].decode("utf-8"))
        assert sent["_engine_token"] == stop_mod._STOP_REQUEST_TOKEN

        dropped = _FakePipe(b"")  # EOF: no acknowledgement, caller signals directly
        mp.setattr(stop_mod, "_open_pipe", lambda pipe: dropped)
        assert stop_mod._ask_server_to_stop(r"\\.\pipe\fake") is False
        assert dropped.closed is True
    finally:
        mp.undo()


class _FakeProcess:
    def __init__(self, alive_after_terminate: bool = False, alive_after_kill: bool = False):
        self._alive_after_terminate = alive_after_terminate
        self._alive_after_kill = alive_after_kill
        self.terminated = False
        self.killed = False

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    def is_running(self) -> bool:
        if self.killed:
            return self._alive_after_kill
        if self.terminated:
            return self._alive_after_terminate
        return True


class _FakePsutilModule:
    class NoSuchProcess(Exception):
        pass

    class AccessDenied(Exception):
        pass

    def __init__(self, process):
        self._process = process

    def Process(self, pid):
        return self._process


def test_terminate_pid_succeeds_on_plain_terminate() -> None:
    proc = _FakeProcess(alive_after_terminate=False)
    fake_psutil = _FakePsutilModule(proc)
    assert stop_mod._terminate_pid(1234, psutil_module=fake_psutil) is True
    assert proc.terminated is True
    assert proc.killed is False


def test_terminate_pid_escalates_to_kill(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stop_mod, "_TERMINATE_GRACE_SECS", 0.01)
    monkeypatch.setattr(stop_mod, "_TERMINATE_POLL_INTERVAL_SECS", 0.005)
    proc = _FakeProcess(alive_after_terminate=True, alive_after_kill=False)
    fake_psutil = _FakePsutilModule(proc)
    assert stop_mod._terminate_pid(1234, psutil_module=fake_psutil) is True
    assert proc.terminated is True
    assert proc.killed is True


def test_terminate_pid_reports_failure_if_kill_does_not_stick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stop_mod, "_TERMINATE_GRACE_SECS", 0.01)
    monkeypatch.setattr(stop_mod, "_TERMINATE_POLL_INTERVAL_SECS", 0.005)
    proc = _FakeProcess(alive_after_terminate=True, alive_after_kill=True)
    fake_psutil = _FakePsutilModule(proc)
    assert stop_mod._terminate_pid(1234, psutil_module=fake_psutil) is False


# ---------------------------------------------------------------------------
# Ownership-checked unlink
#
# There is ONE breadcrumb per clone and every winning server overwrites it at
# boot, so a departing server is not necessarily the one the current breadcrumb
# describes. `warm.idle`'s superseded-generation arm retires a predecessor
# within one watchdog poll of its successor binding -- i.e. exactly when the
# successor's breadcrumb is freshest -- so this is the ordinary case, not a
# corner one.
# ---------------------------------------------------------------------------


def test_unlink_does_not_delete_a_successors_breadcrumb(tmp_path: Path) -> None:
    """THE DEFECT: generation A exits after generation B has already bound and
    written its own breadcrumb. A must not delete B's entry."""
    breadcrumb.write_breadcrumb(
        pipe="pipe-T1", pid=1111, stable_pid_start_epoch=1, engine_sha="aaa",
        engine_root=tmp_path,
    )
    # Publish rotates the token; B wins the new pipe and overwrites the file.
    breadcrumb.write_breadcrumb(
        pipe="pipe-T2", pid=2222, stable_pid_start_epoch=2, engine_sha="bbb",
        engine_root=tmp_path,
    )

    breadcrumb.unlink_breadcrumb(tmp_path, owner_pid=1111)

    current = breadcrumb.read_breadcrumb(tmp_path)
    assert current is not None, "A deleted the live successor's breadcrumb"
    assert current["pid"] == 2222


def test_successors_debounce_survives_a_predecessor_exit(tmp_path: Path, monkeypatch) -> None:
    """The consequence that makes it more than cosmetic: a deleted breadcrumb
    reads as 'no spawn in flight', so the debounce silently stops debouncing
    while a server is in fact running.

    `stable_pid_alive` is stubbed True because the successor's liveness is a
    SEPARATE precondition of `should_spawn` and not what this test pins -- the
    fixture pids are synthetic, so without the stub the debounce would read
    True for the honest reason "that pid is not running", masking whether the
    breadcrumb survived at all.
    """
    monkeypatch.setattr(breadcrumb, "stable_pid_alive", lambda pid, **kw: True)
    monkeypatch.setattr(breadcrumb, "_pipe_is_alive", lambda pipe, timeout_ms=5: True)

    breadcrumb.write_breadcrumb(
        pipe="pipe-T1", pid=1111, stable_pid_start_epoch=1, engine_sha="aaa",
        engine_root=tmp_path,
    )
    breadcrumb.write_breadcrumb(
        pipe="pipe-T2", pid=2222, stable_pid_start_epoch=2, engine_sha="bbb",
        engine_root=tmp_path,
    )
    assert breadcrumb.should_spawn(tmp_path) is False  # debounce armed by B

    breadcrumb.unlink_breadcrumb(tmp_path, owner_pid=1111)

    assert breadcrumb.should_spawn(tmp_path) is False, (
        "A's exit disarmed the debounce while B is still serving"
    )


def test_unlink_removes_the_file_when_the_owner_matches(tmp_path: Path) -> None:
    """The ownership check must not become a leak: the server that DOES own the
    breadcrumb still clears it on the way out."""
    breadcrumb.write_breadcrumb(
        pipe="p", pid=4242, stable_pid_start_epoch=1, engine_sha=None,
        engine_root=tmp_path,
    )
    breadcrumb.unlink_breadcrumb(tmp_path, owner_pid=4242)
    assert not breadcrumb.breadcrumb_path(tmp_path).exists()


def test_owner_checked_unlink_on_a_corrupt_breadcrumb_is_a_noop(tmp_path: Path) -> None:
    """An unreadable breadcrumb names no owner, so no caller can establish
    ownership of it -- refuse to delete rather than force it. A check that
    falls back to deleting on doubt is not a check."""
    path = breadcrumb.breadcrumb_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[1, 2, 3]", encoding="utf-8")

    breadcrumb.unlink_breadcrumb(tmp_path, owner_pid=1111)

    assert path.exists()


def test_unlink_without_owner_pid_stays_unconditional(tmp_path: Path) -> None:
    """`warm-engine-stop.py` establishes ownership by stopping the pid this
    same file named, then clears it -- the default must stay unconditional so
    that caller is unchanged."""
    breadcrumb.write_breadcrumb(
        pipe="p", pid=9999, stable_pid_start_epoch=1, engine_sha=None,
        engine_root=tmp_path,
    )
    breadcrumb.unlink_breadcrumb(tmp_path)
    assert not breadcrumb.breadcrumb_path(tmp_path).exists()


def test_ctx_shutdown_passes_its_own_pid_as_the_owner() -> None:
    """Pins the wiring, not just the primitive: `_ctx_shutdown` must supply an
    owner so a superseded generation's exit cannot clear a live successor."""
    import inspect
    import os as _os

    from coordinator_core.warm import server as _server

    source = inspect.getsource(_server._ServerContext._ctx_shutdown)
    assert "owner_pid=os.getpid()" in source
    assert _os.getpid  # the symbol the wiring depends on exists


# ---------------------------------------------------------------------------
# wait_for_new_pair_ready
# ---------------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, secs: float) -> None:
        self.now += secs


def test_new_pair_ready_returns_true_on_the_first_answered_probe() -> None:
    clock = _Clock()
    assert breadcrumb.wait_for_new_pair_ready(None, 5.0, ping=lambda: True, sleep=clock.sleep, clock=clock)
    assert clock.now == 0.0


def test_new_pair_ready_polls_until_the_pair_answers() -> None:
    clock = _Clock()
    answers = iter([False, False, True])
    assert breadcrumb.wait_for_new_pair_ready(
        None, 5.0, ping=lambda: next(answers), sleep=clock.sleep, clock=clock
    )
    assert clock.now == 2 * breadcrumb.NEW_PAIR_POLL_SECS


def test_new_pair_ready_gives_up_at_the_deadline() -> None:
    clock = _Clock()
    assert not breadcrumb.wait_for_new_pair_ready(
        None, 0.2, ping=lambda: False, sleep=clock.sleep, clock=clock
    )
    assert clock.now == 0.2


def test_new_pair_ready_probes_once_even_with_a_zero_budget() -> None:
    calls = []
    clock = _Clock()
    assert not breadcrumb.wait_for_new_pair_ready(
        None, 0.0, ping=lambda: calls.append(1) or False, sleep=clock.sleep, clock=clock
    )
    assert calls == [1]


def test_new_pair_ready_reads_a_raising_probe_as_unanswered() -> None:
    clock = _Clock()

    def boom() -> bool:
        raise RuntimeError("probe failed")

    assert not breadcrumb.wait_for_new_pair_ready(None, 0.1, ping=boom, sleep=clock.sleep, clock=clock)


def test_new_pair_ready_default_probe_needs_a_live_breadcrumb_and_endpoint(
    tmp_path: Path, monkeypatch
) -> None:
    clock = _Clock()
    monkeypatch.setattr(breadcrumb, "stable_pid_alive", lambda pid, **kw: True)
    monkeypatch.setattr(breadcrumb, "_pipe_is_alive", lambda pipe, timeout_ms=5: True)

    assert not breadcrumb.wait_for_new_pair_ready(tmp_path, 0.1, sleep=clock.sleep, clock=clock)

    breadcrumb.write_breadcrumb(
        pipe="pipe-N", pid=1234, stable_pid_start_epoch=1, engine_sha=None, engine_root=tmp_path
    )
    assert breadcrumb.wait_for_new_pair_ready(tmp_path, 0.1, sleep=clock.sleep, clock=clock)

    monkeypatch.setattr(breadcrumb, "_pipe_is_alive", lambda pipe, timeout_ms=5: False)
    assert not breadcrumb.wait_for_new_pair_ready(tmp_path, 0.1, sleep=clock.sleep, clock=clock)

    monkeypatch.setattr(breadcrumb, "_pipe_is_alive", lambda pipe, timeout_ms=5: True)
    monkeypatch.setattr(breadcrumb, "stable_pid_alive", lambda pid, **kw: False)
    assert not breadcrumb.wait_for_new_pair_ready(tmp_path, 0.1, sleep=clock.sleep, clock=clock)


def test_new_pair_ready_never_spawns(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.warm import client

    spawned = []
    monkeypatch.setattr(client, "spawn_detached", lambda *a, **k: spawned.append(a) or True)
    clock = _Clock()
    assert not breadcrumb.wait_for_new_pair_ready(tmp_path, 0.1, sleep=clock.sleep, clock=clock)
    assert spawned == []


def test_should_spawn_refuses_under_a_foreign_marker_and_allows_the_holder(
    tmp_path: Path, monkeypatch
) -> None:
    import os

    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(tmp_path / "rt"))
    monkeypatch.delenv(breadcrumb.PUBLISH_HOLDER_TOKEN_ENV, raising=False)
    root = tmp_path / "engine"
    root.mkdir()
    with breadcrumb.hold_publish_marker(root, holder="t"):
        assert not breadcrumb.should_spawn(root)
        with breadcrumb.holder_successor_spawn():
            assert breadcrumb.should_spawn(root)
    path = breadcrumb.publish_marker_path(root)
    record = {
        "pid": os.getppid(),
        "stable_pid_start_epoch": 0,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "holder_token": "tok",
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setattr(breadcrumb, "stable_pid_alive", lambda pid, **kw: True)
    assert not breadcrumb.should_spawn(root)
    assert breadcrumb.publish_marker_blocks_boot(breadcrumb.svc_dir(root))
    monkeypatch.setenv(breadcrumb.PUBLISH_HOLDER_TOKEN_ENV, "tok")
    assert not breadcrumb.publish_marker_blocks_boot(breadcrumb.svc_dir(root))


@pytest.fixture
def admission_root(tmp_path, monkeypatch):
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(tmp_path / "rt"))
    eng = tmp_path / "engine"
    eng.mkdir()
    return eng


def test_stage_admission_bound_equals_the_hold_bound():
    from coordinator_core.warm import live_runs

    assert breadcrumb.STAGE_ADMISSION_BOUND_S == live_runs.HOLD_BOUND_S
    assert breadcrumb.STAGE_ADMISSION_BOUND_S < breadcrumb.HANDOVER_PENDING_TTL_SECS


def test_await_stage_admission_returns_at_once_with_no_handover_pending(admission_root):
    def no_sleep(_s):
        raise AssertionError("slept with nothing pending")

    assert breadcrumb.await_stage_admission(admission_root, sleep=no_sleep)


def test_await_stage_admission_waits_for_the_breadcrumb_to_clear(admission_root):
    clock = [0.0]
    sleeps: list = []
    with breadcrumb.hold_handover_pending(admission_root) as path:

        def fake_sleep(s):
            sleeps.append(s)
            clock[0] += s
            if len(sleeps) == 3:
                path.unlink()

        ok = breadcrumb.await_stage_admission(
            admission_root, bound_s=60.0, poll_s=2.0, sleep=fake_sleep, monotonic=lambda: clock[0]
        )

    assert ok is True and sleeps == [2.0, 2.0, 2.0]


def test_await_stage_admission_gives_up_at_the_bound_and_never_overshoots_it(admission_root):
    clock = [0.0]
    sleeps: list = []

    def fake_sleep(s):
        sleeps.append(s)
        clock[0] += s

    with breadcrumb.hold_handover_pending(admission_root):
        ok = breadcrumb.await_stage_admission(
            admission_root, bound_s=5.0, poll_s=2.0, sleep=fake_sleep, monotonic=lambda: clock[0]
        )

    assert ok is False and sleeps == [2.0, 2.0, 1.0]


def test_await_stage_admission_reads_an_unreadable_breadcrumb_as_clear(admission_root):
    path = breadcrumb.handover_pending_path(admission_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")

    assert breadcrumb.await_stage_admission(admission_root, sleep=lambda _s: pytest.fail("slept"))


def test_ask_gate_backstop_refuses_a_stage_start_at_once_while_a_handover_is_pending(admission_root, tmp_path):
    from coordinator_core.ops.dispatch_emit import ask_gate

    (tmp_path / ".git").mkdir()
    params = {"sizing_path": "state/sizings/x.yaml", "run_id": "run-x"}
    with breadcrumb.hold_handover_pending():
        refused = ask_gate._handler(params, tmp_path)
    assert refused["status"] == "handover_pending" and refused["retry_after"] >= 1
    assert not (tmp_path / "state").exists() and not (tmp_path / ".git" / "coordinator-warp-run-tokens").exists()

    after = ask_gate._handler(params, tmp_path)
    assert after.get("status") != "handover_pending"


# ---------------------------------------------------------------------------
# make-before-break: request-level successor probe + keep_pids stop
# ---------------------------------------------------------------------------


class _ReplyPipe:
    def __init__(self, reply: bytes) -> None:
        self.reply = reply
        self.written: list = []

    def write(self, data: bytes) -> None:
        self.written.append(data)

    def flush(self) -> None:
        pass

    def readline(self) -> bytes:
        return self.reply

    def close(self) -> None:
        pass


@pytest.mark.parametrize(
    "reply, answered",
    [
        (b'{"jsonrpc": "2.0", "id": "successor-probe", "result": "pong"}\n', True),
        (b'{"jsonrpc": "2.0", "id": "successor-probe", "error": {"code": -32002}}\n', False),
        (b"", False),
        (b"not json\n", False),
    ],
)
def test_endpoint_answers_request_needs_an_evaluated_result(monkeypatch, reply, answered) -> None:
    from coordinator_core.warm import client

    pipe = _ReplyPipe(reply)
    monkeypatch.setattr(client, "_open_pipe", lambda endpoint: pipe)

    assert breadcrumb.endpoint_answers_request("ep", "tok-new") is answered
    assert json.loads(pipe.written[0])["_engine_token"] == "tok-new"


def test_endpoint_answers_request_unreachable_endpoint_is_unanswered(monkeypatch) -> None:
    from coordinator_core.warm import client

    def _refuse(endpoint):
        raise FileNotFoundError(2, "no endpoint")

    monkeypatch.setattr(client, "_open_pipe", _refuse)
    assert breadcrumb.endpoint_answers_request("ep", "tok") is False


def test_wait_for_successor_answer_skips_the_superseded_pid_and_returns_the_answering_record(
    monkeypatch, tmp_path: Path
) -> None:
    records = iter(
        [
            {"pid": 10, "pipe": "old", "stable_pid_start_epoch": 1},  # still the superseded pair
            {"pid": 20, "pipe": "new", "stable_pid_start_epoch": 2},  # successor, not yet answering
            {"pid": 20, "pipe": "new", "stable_pid_start_epoch": 2},  # successor answers
        ]
    )
    monkeypatch.setattr(breadcrumb, "read_breadcrumb", lambda root=None: next(records))
    monkeypatch.setattr(breadcrumb, "stable_pid_alive", lambda pid, stored_start_epoch="": True)
    probes: list = []

    def _probe(endpoint: str, token: str) -> bool:
        probes.append((endpoint, token))
        return len(probes) > 1

    found = breadcrumb.wait_for_successor_answer(
        tmp_path, token="tok-new", superseded_pid=10, max_secs=5.0, request_probe=_probe, sleep=lambda _s: None
    )

    assert found is not None and found["pid"] == 20
    assert probes == [("new", "tok-new"), ("new", "tok-new")]


def test_wait_for_successor_answer_times_out_to_none_so_the_old_pair_stays(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        breadcrumb, "read_breadcrumb", lambda root=None: {"pid": 20, "pipe": "new", "stable_pid_start_epoch": 2}
    )
    monkeypatch.setattr(breadcrumb, "stable_pid_alive", lambda pid, stored_start_epoch="": True)
    clock = [0.0]

    def _sleep(secs: float) -> None:
        clock[0] += secs

    found = breadcrumb.wait_for_successor_answer(
        tmp_path,
        token="t",
        superseded_pid=10,
        max_secs=1.0,
        request_probe=lambda e, t: False,
        sleep=_sleep,
        clock=lambda: clock[0],
    )
    assert found is None


class _KeepWorld:
    class NoSuchProcess(Exception):
        pass

    class AccessDenied(Exception):
        pass

    class _P:
        def __init__(self, world, pid, argv):
            self.world, self.pid, self.info, self._argv, self.alive = world, pid, {"pid": pid, "name": "python.exe"}, argv, True

        def cmdline(self):
            return list(self._argv)

        def terminate(self):
            self.world.log.append(("terminate", self.pid))
            self.alive = False

        def kill(self):
            self.alive = False

        def is_running(self):
            return self.alive

        def create_time(self):
            return 1.0

        def children(self, recursive=False):
            return []

        def wait(self, timeout=None):
            return None

    def __init__(self):
        self.procs: list = []
        self.log: list = []

    def add(self, pid, argv):
        proc = self._P(self, pid, argv)
        self.procs.append(proc)
        return proc

    def process_iter(self, attrs=None):
        return [p for p in self.procs if p.alive]

    def Process(self, pid):
        for p in self.procs:
            if p.pid == pid and p.alive:
                return p
        raise self.NoSuchProcess(pid)


def test_stop_with_keep_pids_ends_the_old_server_and_never_touches_the_successor(
    tmp_path: Path, monkeypatch
) -> None:
    import sys

    root = tmp_path / "mirror"
    server_py = str(root / "coordinator_core" / "warm" / "server.py")
    world = _KeepWorld()
    old = world.add(10, [sys.executable, server_py])
    new = world.add(20, [sys.executable, server_py])
    unlinked: list = []
    monkeypatch.setattr(
        breadcrumb, "read_breadcrumb", lambda r=None: {"pid": 20, "pipe": "new-pipe", "stable_pid_start_epoch": 2}
    )
    monkeypatch.setattr(breadcrumb, "unlink_breadcrumb", lambda *a, **k: unlinked.append(1))
    monkeypatch.setattr(stop_mod, "stable_pid_alive", lambda pid, stored_start_epoch="": True)
    monkeypatch.setattr(stop_mod, "_TERMINATE_GRACE_SECS", 0.02)
    monkeypatch.setattr(stop_mod, "_confirm_grace_secs", lambda: 0.05)
    asked: list = []

    def _ask(pipe):
        asked.append(pipe)
        old.alive = False
        return True

    result = stop_mod.stop_warm_pair(
        root, psutil_module=world, ask_server=_ask, keep_pids=frozenset({20}), server_pipe="old-pipe"
    )

    assert asked == ["old-pipe"], "the superseded server is drained over its own pipe, never the successor's"
    assert new.alive and ("terminate", 20) not in world.log
    assert result.ok() and all(p.pid != 20 for p in result.stopped + result.survivors)
    assert unlinked == [], "the successor owns the breadcrumb"


def test_stop_without_keep_pids_still_takes_every_server(tmp_path: Path, monkeypatch) -> None:
    import sys

    root = tmp_path / "mirror"
    server_py = str(root / "coordinator_core" / "warm" / "server.py")
    world = _KeepWorld()
    world.add(10, [sys.executable, server_py])
    world.add(20, [sys.executable, server_py])
    monkeypatch.setattr(breadcrumb, "read_breadcrumb", lambda r=None: None)
    monkeypatch.setattr(stop_mod, "_TERMINATE_GRACE_SECS", 0.02)

    result = stop_mod.stop_warm_pair(root, psutil_module=world, ask_server=lambda p: True)

    assert result.ok() and sorted(pid for _a, pid in world.log) == [10, 20]


# ---------------------------------------------------------------------------
# wait_for_successor_answer: backoff and the rejected-breadcrumb skip
# ---------------------------------------------------------------------------


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list = []

    def clock(self) -> float:
        return self.now

    def sleep(self, secs: float) -> None:
        self.sleeps.append(secs)
        self.now += secs


def _crumb(monkeypatch, record: dict) -> None:
    monkeypatch.setattr(breadcrumb, "read_breadcrumb", lambda r=None: dict(record))


def test_successor_wait_against_a_never_answering_live_successor_stays_under_150_probes(monkeypatch) -> None:
    fake = _FakeClock()
    _crumb(monkeypatch, {"pid": 2, "pipe": "p2", "stable_pid_start_epoch": "e"})
    monkeypatch.setattr(breadcrumb, "stable_pid_alive", lambda pid, stored_start_epoch="": True)
    probes: list = []

    def request_probe(pipe: str, token: str) -> bool:
        probes.append(pipe)
        return False

    found = breadcrumb.wait_for_successor_answer(
        None, token="t", superseded_pid=1, max_secs=60.0,
        request_probe=request_probe, sleep=fake.sleep, clock=fake.clock,
    )

    assert found is None
    assert 30 <= len(probes) <= 150
    assert max(fake.sleeps) <= breadcrumb.SUCCESSOR_POLL_BACKOFF_CAP_SECS
    assert fake.sleeps[0] == breadcrumb.NEW_PAIR_POLL_SECS


def test_successor_that_fails_the_warm_op_for_its_first_ticks_then_answers_is_accepted(monkeypatch) -> None:
    fake = _FakeClock()
    record = {"pid": 2, "pipe": "p2", "stable_pid_start_epoch": "e"}
    _crumb(monkeypatch, record)
    monkeypatch.setattr(breadcrumb, "stable_pid_alive", lambda pid, stored_start_epoch="": True)
    calls = {"n": 0}

    def request_probe(pipe: str, token: str) -> bool:
        calls["n"] += 1
        return calls["n"] > 7

    found = breadcrumb.wait_for_successor_answer(
        None, token="t", superseded_pid=1, max_secs=60.0,
        request_probe=request_probe, sleep=fake.sleep, clock=fake.clock,
    )

    assert found == record
    assert calls["n"] == 8, "a live pid that failed the warm op is asked again every tick"


def test_unchanged_dead_breadcrumb_is_liveness_checked_once_and_a_new_one_is_rechecked(monkeypatch) -> None:
    fake = _FakeClock()
    current = {"rec": {"pid": 2, "pipe": "p2", "stable_pid_start_epoch": "e"}}
    monkeypatch.setattr(breadcrumb, "read_breadcrumb", lambda r=None: dict(current["rec"]))
    liveness: list = []

    def alive(pid, stored_start_epoch=""):
        liveness.append(pid)
        return pid == 3

    monkeypatch.setattr(breadcrumb, "stable_pid_alive", alive)
    requests: list = []

    def request_probe(pipe: str, token: str) -> bool:
        requests.append(pipe)
        return True

    def sleep(secs: float) -> None:
        fake.sleep(secs)
        if len(fake.sleeps) == 5:
            current["rec"] = {"pid": 3, "pipe": "p3", "stable_pid_start_epoch": "f"}

    found = breadcrumb.wait_for_successor_answer(
        None, token="t", superseded_pid=1, max_secs=60.0,
        request_probe=request_probe, sleep=sleep, clock=fake.clock,
    )

    assert found is not None and found["pid"] == 3
    assert liveness == [2, 3], "the rejected pid is not re-checked while its breadcrumb is unchanged"
    assert requests == ["p3"], "a pid rejected by the liveness check never reaches the warm op"


def test_new_pair_wait_default_keeps_the_fixed_poll_interval() -> None:
    fake = _FakeClock()
    assert breadcrumb.wait_for_new_pair_ready(
        None, 0.5, ping=lambda: False, sleep=fake.sleep, clock=fake.clock
    ) is False
    assert fake.sleeps[:9] == [breadcrumb.NEW_PAIR_POLL_SECS] * 9


def test_new_pair_wait_backoff_doubles_to_the_cap() -> None:
    fake = _FakeClock()
    breadcrumb.wait_for_new_pair_ready(
        None, 5.0, ping=lambda: False, sleep=fake.sleep, clock=fake.clock, backoff_cap_secs=0.4
    )
    assert fake.sleeps[:5] == [0.05, 0.1, 0.2, 0.4, 0.4]
