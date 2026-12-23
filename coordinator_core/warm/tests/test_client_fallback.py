"""Tests for `coordinator_core.warm.client` -- the client-side warm-pipe
preamble and its anti-storm fallback table.

Purpose: C15 of docs/plans/2026-08-16-one-engine-for-the-whole-box.md.
Exercises every row of the anti-storm table directly against
`try_warm_dispatch`, stubbing the transport (`_open_pipe`), the warmth
switch (`is_warm_enabled`), the pipe-name resolver (`election.pipe_name`),
and the spawn call (`spawn_detached`) rather than touching a real named
pipe or process -- this module's own contract is the fallback DECISION
table, not the named-pipe transport mechanics (`election`'s own tests) or
`spawn_detached`'s own never-raise contract (`detached_spawn`'s own
tests).

Runs on any platform: nothing here opens a real Windows named pipe: every
test drives `try_warm_dispatch` through a fake file-like object returned
by a monkeypatched `_open_pipe`.

Spec backlink: docs/plans/2026-08-16-one-engine-for-the-whole-box.md § C15
"""

from __future__ import annotations

import errno
import io
import json
import os
import tempfile
from pathlib import Path

import pytest

from coordinator_core.warm import client
from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise

pytestmark = pytest.mark.complete

_REAL_ENGINE_TOKEN = client.engine_token


@pytest.fixture(autouse=True)
def _short_warm_runtime_base(monkeypatch: pytest.MonkeyPatch):
    """Overrides the suite-wide HOME quarantine's `warm-runtime-base`
    (`coordinator_core/conftest.py::_quarantine_real_home`) with a short,
    real on-disk root under `/tmp` on POSIX.

    The quarantine's own path (`.../pytest-of-<user>/pytest-N/home-
    quarantineNN/warm-runtime-base`) is already 90+ bytes deep on macOS
    before `election.socket_path` appends `coordinator/warm/<16-hex-
    hash>/<token>.sock`, tripping `election.SUN_PATH_MAX_BYTES` (100)
    before any of this module's own preamble/spawn assertions run --
    most of them indirectly, since the real preamble dies before the
    test's monkeypatched `_open_pipe` is ever reached.

    Same fix as `test_election_posix.py::short_runtime_base` (committed
    b4e300c8f1); duplicated here rather than lifted into a shared
    `conftest.py` because this dispatch's scope is this file only.

    `/tmp` does not exist as a drive-relative root on Windows, and named
    pipes have no `sun_path` equivalent to protect against there -- so on
    `os.name == "nt"` this falls back to the platform default temp root
    (the quarantine's own `warm-runtime-base` is already short enough),
    same guard as `conftest.py::_quarantine_real_home` uses for the
    suite-wide base.
    """
    from coordinator_core.warm import breadcrumb

    base = Path(tempfile.mkdtemp(prefix="wrb-", dir=None if os.name == "nt" else "/tmp"))
    try:
        monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(base))
        yield base
    finally:
        rmtree_or_raise(base, label="warm runtime base")


@pytest.fixture(autouse=True)
def _warm_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "is_warm_enabled", lambda: True)
    monkeypatch.setattr(client, "engine_token", lambda: "faketoken")
    monkeypatch.setattr(client.election, "pipe_name", lambda token: r"\\.\pipe\fake")
    monkeypatch.setattr(client, "_spawned_this_process", False)
    monkeypatch.setattr(client, "_live_tree_cold", False)
    monkeypatch.setattr(client, "_cold_reason", None)
    monkeypatch.setattr(client, "_spawn_epoch", None)
    monkeypatch.delenv("COORDINATOR_WARM_BOOT_WAIT_SECS", raising=False)
    from coordinator_core.warm import breadcrumb

    monkeypatch.setattr(breadcrumb, "should_spawn", lambda engine_root=None, **kw: True)


class _FakePipe:

    def __init__(self, read_result=b'{"jsonrpc":"2.0","id":1,"result":{}}\n', raise_on_write=None):
        self.written = []
        self.closed = False
        self._read_result = read_result
        self._raise_on_write = raise_on_write

    def write(self, data: bytes) -> None:
        if self._raise_on_write is not None:
            raise self._raise_on_write
        self.written.append(data)

    def flush(self) -> None:
        pass

    def readline(self):
        if isinstance(self._read_result, BaseException):
            raise self._read_result
        return self._read_result

    def close(self) -> None:
        self.closed = True


_MSG = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}


def test_warmth_disabled_skips_straight_to_cold(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "is_warm_enabled", lambda: False)
    opened = []
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: opened.append(pipe) or _FakePipe())
    assert client.try_warm_dispatch(_MSG) is None
    assert opened == []


def test_file_not_found_spawns_once_and_goes_cold(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise_enoent(pipe):
        raise FileNotFoundError(2, "no such pipe")

    monkeypatch.setattr(client, "_open_pipe", _raise_enoent)
    spawns = []
    monkeypatch.setattr(
        client, "spawn_detached", lambda repo_root, script, args=None, **kwargs: spawns.append((repo_root, script)) or True
    )
    assert client.try_warm_dispatch(_MSG) is None
    assert len(spawns) == 1
    assert spawns[0][1] == client.SERVER_ENTRY_SCRIPT


def test_spawn_once_consults_should_spawn_and_skips_when_debounced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.warm import breadcrumb

    calls = []
    monkeypatch.setattr(
        breadcrumb, "should_spawn", lambda engine_root=None, **kw: calls.append(engine_root) or False
    )

    def _raise_enoent(pipe):
        raise FileNotFoundError(2, "no such pipe")

    monkeypatch.setattr(client, "_open_pipe", _raise_enoent)
    spawns = []
    monkeypatch.setattr(
        client, "spawn_detached", lambda repo_root, script, args=None, **kwargs: spawns.append((repo_root, script)) or True
    )
    assert client.try_warm_dispatch(_MSG) is None
    assert spawns == [], "should_spawn=False must suppress the spawn"
    assert len(calls) == 1


def _boot_death_paths():
    from coordinator_core.warm import boot_death, breadcrumb

    svc = breadcrumb.svc_dir(client._engine_clone_root())
    return boot_death, boot_death.boot_death_path(svc), boot_death.boot_stderr_path(svc)


def _enoent_pipe(monkeypatch: pytest.MonkeyPatch) -> list:
    def _raise_enoent(pipe):
        raise FileNotFoundError(2, "no such pipe")

    monkeypatch.setattr(client, "_open_pipe", _raise_enoent)
    spawns: list = []
    monkeypatch.setattr(
        client,
        "spawn_detached",
        lambda repo_root, script, args=None, **kwargs: spawns.append(kwargs) or True,
    )
    return spawns


def test_spawn_names_the_record_and_stderr_paths_to_the_child(monkeypatch: pytest.MonkeyPatch) -> None:
    spawns = _enoent_pipe(monkeypatch)
    boot_death, death_path, stderr_path = _boot_death_paths()
    assert client.try_warm_dispatch(_MSG) is None
    assert len(spawns) == 1
    assert spawns[0]["env_extra"][boot_death.BOOT_DEATH_PATH_ENV] == str(death_path)
    assert spawns[0]["env_extra"][boot_death.BOOT_STDERR_PATH_ENV] == str(stderr_path)
    assert spawns[0]["stderr_path"] == str(stderr_path)
    assert client.last_cold_reason() is None


def test_two_consecutive_boot_deaths_suppress_spawn_and_name_the_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawns = _enoent_pipe(monkeypatch)
    boot_death, death_path, stderr_path = _boot_death_paths()
    for _ in range(2):
        boot_death.record_boot_death(
            death_path, stage="engine-root", reason="engine root resolution failed", exit_code=2, pid=7
        )
    assert client.try_warm_dispatch(_MSG) is None
    assert spawns == []
    reason = client.last_cold_reason()
    assert reason is not None
    assert "warm server died at boot (engine-root: engine root resolution failed, exit 2)" in reason
    assert f"record {death_path}" in reason
    assert f"stderr {stderr_path}" in reason
    assert "next respawn in" in reason


def test_boot_death_backoff_expires_and_spawns_again(monkeypatch: pytest.MonkeyPatch) -> None:
    spawns = _enoent_pipe(monkeypatch)
    boot_death, death_path, _stderr = _boot_death_paths()
    import json
    import time as _time

    old = _time.time() - boot_death.RESPAWN_BACKOFF_CAP_SECS - 1
    death_path.parent.mkdir(parents=True, exist_ok=True)
    death_path.write_text(
        json.dumps({"kind": "death", "ts": old, "stage": "import", "reason": "x", "exit_code": 1, "pid": 7}) + "\n",
        encoding="utf-8",
    )
    assert client.try_warm_dispatch(_MSG) is None
    assert len(spawns) == 1
    assert client.last_cold_reason() is None


def test_served_row_clears_the_streak_and_spawn_proceeds(monkeypatch: pytest.MonkeyPatch) -> None:
    spawns = _enoent_pipe(monkeypatch)
    boot_death, death_path, _stderr = _boot_death_paths()
    for _ in range(3):
        boot_death.record_boot_death(death_path, stage="import", reason="x", exit_code=1, pid=7)
    boot_death.record_served(death_path)
    assert client.try_warm_dispatch(_MSG) is None
    assert len(spawns) == 1
    assert client.last_cold_reason() is None


def test_death_row_with_young_breadcrumb_names_the_record_on_a_no_spawn_miss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.warm import breadcrumb

    monkeypatch.setattr(breadcrumb, "should_spawn", lambda engine_root=None, **kw: False)
    spawns = _enoent_pipe(monkeypatch)
    boot_death, death_path, _stderr = _boot_death_paths()
    boot_death.record_boot_death(death_path, stage="import", reason="boom", exit_code=1, pid=7)
    monkeypatch.setattr(boot_death, "respawn_wait_secs", lambda path, now: 0.0)
    assert client.try_warm_dispatch(_MSG) is None
    assert spawns == []
    assert "warm server died at boot (import: boom, exit 1)" in client.last_cold_reason()


def test_death_after_this_process_spawned_is_named_but_an_older_one_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time as _time

    spawns = _enoent_pipe(monkeypatch)
    boot_death, death_path, _stderr = _boot_death_paths()
    monkeypatch.setattr(client, "_spawned_this_process", True)
    monkeypatch.setattr(client, "_spawn_epoch", _time.time())
    boot_death.record_boot_death(death_path, stage="old", reason="stale", exit_code=1, pid=7)
    row = boot_death.latest(death_path)
    monkeypatch.setattr(client, "_spawn_epoch", row["ts"] + 10)
    client._spawn_once()
    assert client.last_cold_reason() is None
    monkeypatch.setattr(client, "_spawn_epoch", row["ts"] - 10)
    client._spawn_once()
    assert "warm server died at boot (old: stale, exit 1)" in client.last_cold_reason()
    assert spawns == []


def test_backstop_one_spawn_attempt_per_process(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise_enoent(pipe):
        raise FileNotFoundError(2, "no such pipe")

    monkeypatch.setattr(client, "_open_pipe", _raise_enoent)
    spawns = []
    monkeypatch.setattr(
        client, "spawn_detached", lambda repo_root, script, args=None, **kwargs: spawns.append(1) or True
    )
    client.try_warm_dispatch(_MSG)
    client.try_warm_dispatch(_MSG)
    client.try_warm_dispatch(_MSG)
    assert len(spawns) == 1


def test_error_pipe_busy_231_as_plain_oserror_never_spawns(monkeypatch: pytest.MonkeyPatch) -> None:
    """The load-bearing case: ERROR_PIPE_BUSY (231) surfaces as a plain
    `OSError` with `winerror=231, errno=22` on live Windows (verified
    2026-08-15) -- NOT a named subclass. Branching on class alone would
    misclassify this as "no pipe" and spawn; branching on `winerror`
    (this module's actual implementation) must not."""
    exc = OSError("pipe busy")
    exc.winerror = 231
    exc.errno = 22

    def _raise_busy(pipe):
        raise exc

    monkeypatch.setattr(client, "_open_pipe", _raise_busy)
    spawns = []
    monkeypatch.setattr(
        client, "spawn_detached", lambda repo_root, script, args=None, **kwargs: spawns.append(1) or True
    )
    assert client.try_warm_dispatch(_MSG) is None
    assert spawns == []


def test_live_tree_cold_names_the_ruling_once_and_never_spawns(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from coordinator_core.warm import skew

    def _raise_unstamped(repo_root=None):
        raise skew.UnstampedEngineRootError("no stamp")

    monkeypatch.setattr(skew, "compute_client_token", _raise_unstamped)

    def _raise_enoent(pipe):
        raise FileNotFoundError(2, "no such pipe")

    monkeypatch.setattr(client, "_open_pipe", _raise_enoent)
    spawns = []
    monkeypatch.setattr(
        client, "spawn_detached", lambda repo_root, script, args=None, **kwargs: spawns.append(1) or True
    )
    monkeypatch.setattr(client, "engine_token", _REAL_ENGINE_TOKEN)

    assert client.try_warm_dispatch(_MSG) is None
    assert client.try_warm_dispatch(_MSG) is None
    assert client.try_warm_dispatch(_MSG) is None

    assert spawns == [], "an unstamped clone must never spawn a server it cannot host"

    err = capsys.readouterr().err
    assert err.count("DR-315") == 1, "the ruling must be named exactly once, not per dispatch"
    assert "DR-326" in err and "DR-331" in err


def test_no_pipe_under_held_marker_spawns_nothing_when_the_swap_wait_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.warm import breadcrumb

    def _raise_enoent(pipe):
        raise FileNotFoundError(2, "no such pipe")

    monkeypatch.setattr(client, "_open_pipe", _raise_enoent)
    spawns = []
    monkeypatch.setattr(
        client, "spawn_detached", lambda repo_root, script, args=None, **kwargs: spawns.append(1) or True
    )
    monkeypatch.setattr(breadcrumb, "should_spawn", lambda engine_root=None, **kw: True)
    waits = []
    monkeypatch.setattr(breadcrumb, "wait_for_publish_swap", lambda root=None, **kw: waits.append(1) or False)
    with breadcrumb.hold_publish_marker(client._engine_clone_root(), holder="t"):
        assert client.try_warm_dispatch(_MSG) is None
    assert waits == [1], "the op path must wait out the whole swap window, not the hook-path drain"
    assert spawns == [], "a held publish marker must suppress the spawn even if should_spawn says yes"


@pytest.mark.parametrize("via_env", [False, True])
def test_hook_path_under_held_marker_answers_inside_drain_wait_and_spawns_nothing(
    monkeypatch: pytest.MonkeyPatch, via_env: bool
) -> None:
    import time

    from coordinator_core.warm import breadcrumb

    def _raise_enoent(pipe):
        raise FileNotFoundError(2, "no such pipe")

    monkeypatch.setattr(client, "_open_pipe", _raise_enoent)
    spawns = []
    monkeypatch.setattr(
        client, "spawn_detached", lambda repo_root, script, args=None, **kwargs: spawns.append(1) or True
    )
    monkeypatch.setattr(breadcrumb, "should_spawn", lambda engine_root=None, **kw: True)
    swaps = []
    monkeypatch.setattr(breadcrumb, "wait_for_publish_swap", lambda root=None, **kw: swaps.append(1) or True)
    if via_env:
        monkeypatch.setenv("COORDINATOR_WARM_BOOT_WAIT_SECS", "0")
    with breadcrumb.hold_publish_marker(client._engine_clone_root(), holder="t"):
        started = time.monotonic()
        if via_env:
            result = client.try_warm_dispatch(_MSG)
        else:
            result = client.try_warm_dispatch(_MSG, hook_path=True)
        elapsed = time.monotonic() - started
    assert result is None
    assert elapsed < breadcrumb.DRAIN_WAIT_SECS + 0.4
    assert swaps == [], "a hook never parks on the op-path swap backstop"
    assert spawns == []


def test_hook_path_with_no_marker_still_spawns(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise_enoent(pipe):
        raise FileNotFoundError(2, "no such pipe")

    monkeypatch.setattr(client, "_open_pipe", _raise_enoent)
    spawns = []
    monkeypatch.setattr(
        client, "spawn_detached", lambda repo_root, script, args=None, **kwargs: spawns.append(1) or True
    )
    assert client.try_warm_dispatch(_MSG, hook_path=True) is None
    assert len(spawns) == 1


def test_no_pipe_waits_out_a_marker_released_inside_the_drain_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from coordinator_core.warm import breadcrumb

    opens = []

    def _enoent_then_serve(pipe):
        opens.append(pipe)
        if len(opens) == 1:
            raise FileNotFoundError(2, "no such pipe")
        return _FakePipe()

    monkeypatch.setattr(client, "_open_pipe", _enoent_then_serve)
    spawns = []
    monkeypatch.setattr(
        client, "spawn_detached", lambda repo_root, script, args=None, **kwargs: spawns.append(1) or True
    )
    with breadcrumb.hold_publish_marker(client._engine_clone_root(), holder="t") as path:
        timer = threading.Timer(0.1, path.unlink)
        timer.start()
        try:
            response = client.try_warm_dispatch(_MSG)
        finally:
            timer.join()
    assert response is not None, "a caller queued behind the copy is served, not failed"
    assert len(opens) == 2
    assert spawns == []


def test_no_pipe_with_no_marker_still_spawns_after_the_drain_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise_enoent(pipe):
        raise FileNotFoundError(2, "no such pipe")

    monkeypatch.setattr(client, "_open_pipe", _raise_enoent)
    spawns = []
    monkeypatch.setattr(
        client, "spawn_detached", lambda repo_root, script, args=None, **kwargs: spawns.append(1) or True
    )
    assert client.try_warm_dispatch(_MSG) is None
    assert len(spawns) == 1


def _drive_one_cold_dispatch(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> None:
    from coordinator_core.warm import skew

    def _raise(repo_root=None):
        raise exc

    monkeypatch.setattr(skew, "compute_client_token", _raise)
    monkeypatch.setattr(client, "engine_token", _REAL_ENGINE_TOKEN)
    monkeypatch.setattr(client, "_try_warm_dispatch_inner", lambda msg, *a: client.engine_token() and None)
    assert client.try_warm_dispatch(_MSG) is None


def test_absent_engine_root_names_the_path_and_cites_no_ruling(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, tmp_path
) -> None:
    """THE 2026-08-22 INSTALL-DOGFOOD CASE. A root-resolution channel (a
    pointer file carried in from another machine) named a path that does not
    exist here, and the operator was told their clone carries no build stamp
    -- a ruling, citing DR-315, for a condition DR-315 does not cover, with
    no path anywhere in it. The message must name the path that failed to
    resolve, and must NOT send the reader to a decision record."""
    from coordinator_core.warm import skew

    absent = tmp_path / "not-here"
    _drive_one_cold_dispatch(
        monkeypatch,
        skew.UnstampedEngineRootError("no stamp", root=absent, root_exists=False),
    )

    err = capsys.readouterr().err
    assert str(absent) in err, "the path that failed to resolve must be named"
    assert "does not exist" in err
    assert "DR-315" not in err, "no ruling covers a root that is not on disk"
    assert "root_channel_reconcile" in err, "must route to the reader that shows which channel produced it"

    assert client.last_cold_reason() is not None
    assert str(absent) in client.last_cold_reason()


def test_unstamped_but_present_root_keeps_the_ruling_and_gains_the_path(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, tmp_path
) -> None:
    from coordinator_core.warm import skew

    present = tmp_path / "live-tree"
    present.mkdir()
    _drive_one_cold_dispatch(
        monkeypatch,
        skew.UnstampedEngineRootError("no stamp", root=present, root_exists=True),
    )

    err = capsys.readouterr().err
    assert "DR-315" in err
    assert str(present) in err


def test_root_exists_unknown_keeps_the_ruling_not_the_absent_path_message(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, tmp_path
) -> None:
    """THE LANDMINE THIS PINS. `root_exists` defaults to `None` (unknown), not
    `True` (present) -- a future call site passing `root=` without
    `root_exists=` must not have presence fabricated on its behalf, but it
    also must not be told the path is absent on no evidence. Unknown falls
    through to the same ruling-shaped message as an explicit `True`."""
    from coordinator_core.warm import skew

    present = tmp_path / "live-tree"
    present.mkdir()
    exc = skew.UnstampedEngineRootError("no stamp", root=present)
    assert exc.root_exists is None

    _drive_one_cold_dispatch(monkeypatch, exc)

    err = capsys.readouterr().err
    assert "DR-315" in err
    assert str(present) in err
    assert "does not exist" not in err


def test_cold_reason_survives_past_the_one_shot_print(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from coordinator_core.warm import skew

    absent = tmp_path / "not-here"
    exc = skew.UnstampedEngineRootError("no stamp", root=absent, root_exists=False)
    _drive_one_cold_dispatch(monkeypatch, exc)
    monkeypatch.setattr(client, "_cold_reason", None)
    assert client.try_warm_dispatch(_MSG) is None

    assert client.last_cold_reason() is not None
    assert str(absent) in client.last_cold_reason()


def test_transient_warm_miss_records_no_cold_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "_try_warm_dispatch_inner", lambda msg, *a: None)

    assert client.try_warm_dispatch(_MSG) is None
    assert client.last_cold_reason() is None


def test_einval_without_231_never_spawns_and_never_prints(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Problem 4: `OSError(errno=EINVAL)` with a winerror OTHER than 231
    (the distinct contended-pipe outcome measured at ~8% of failed opens
    under 16-way concurrency, docs/research/warm-engine-premise/warm-
    under-concurrency.md) must be classified the same as ERROR_PIPE_BUSY --
    go cold, never spawn -- and must NOT reach Backstop 2's generic
    stderr write, since it is now a named table row rather than an
    unanticipated exception."""
    exc = OSError("invalid argument")
    exc.errno = 22
    exc.winerror = 1

    def _raise_einval(pipe):
        raise exc

    monkeypatch.setattr(client, "_open_pipe", _raise_einval)
    spawns = []
    monkeypatch.setattr(
        client, "spawn_detached", lambda repo_root, script, args=None, **kwargs: spawns.append(1) or True
    )
    assert client.try_warm_dispatch(_MSG) is None
    assert spawns == []
    assert capsys.readouterr().err == ""


def test_permission_error_someone_elses_pipe_never_spawns(monkeypatch: pytest.MonkeyPatch) -> None:
    exc = PermissionError(5, "access denied")

    def _raise_denied(pipe):
        raise exc

    monkeypatch.setattr(client, "_open_pipe", _raise_denied)
    spawns = []
    monkeypatch.setattr(
        client, "spawn_detached", lambda repo_root, script, args=None, **kwargs: spawns.append(1) or True
    )
    assert client.try_warm_dispatch(_MSG) is None
    assert spawns == []


def _denied_winerror_5() -> PermissionError:
    exc = PermissionError(13, "Access is denied")
    exc.winerror = 5
    return exc


def test_restricted_token_pipe_denial_names_the_cause_and_never_spawns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise_denied(pipe):
        raise _denied_winerror_5()

    monkeypatch.setattr(client, "_open_pipe", _raise_denied)
    monkeypatch.setattr(client, "_process_token_is_restricted", lambda: True)
    spawns = []
    monkeypatch.setattr(
        client, "spawn_detached", lambda repo_root, script, args=None, **kwargs: spawns.append(1) or True
    )
    assert client.try_warm_dispatch(_MSG) is None
    assert spawns == []
    reason = client.last_cold_reason()
    assert reason is not None
    assert "restricted" in reason and "token" in reason
    assert "winerror 5" in reason


def test_darwin_unix_socket_eperm_survives_warm_only_dispatch(monkeypatch):
    def denied(endpoint):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(client.sys, "platform", "darwin")
    monkeypatch.setattr(client.election, "socket_path", lambda *args, **kwargs: "/tmp/warm.sock")
    monkeypatch.setattr(client, "_open_pipe", denied)
    assert client.try_warm_dispatch_no_spawn(_MSG) is None
    assert client.last_cold_reason() == "warm Unix socket connect denied (EPERM)"
    assert not client.spawn_wanted()


def test_unrestricted_winerror_5_denial_records_no_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise_denied(pipe):
        raise _denied_winerror_5()

    monkeypatch.setattr(client, "_open_pipe", _raise_denied)
    monkeypatch.setattr(client, "_process_token_is_restricted", lambda: False)
    assert client.try_warm_dispatch(_MSG) is None
    assert client.last_cold_reason() is None


def test_restricted_token_denial_never_overwrites_an_established_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client, "_cold_reason", "earlier permanent reason")
    monkeypatch.setattr(client, "_process_token_is_restricted", lambda: True)
    client._record_restricted_token_denial(_denied_winerror_5())
    assert client.last_cold_reason() == "earlier permanent reason"


def test_process_token_probe_is_false_off_windows_and_a_bool_on_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert isinstance(client._process_token_is_restricted(), bool)
    monkeypatch.setattr(client.sys, "platform", "linux")
    assert client._process_token_is_restricted() is False


def test_broken_pipe_mid_request_reopens_once_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    pipes = [
        _FakePipe(raise_on_write=BrokenPipeError()),
        _FakePipe(read_result=b'{"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n'),
    ]

    def _open(pipe):
        return pipes.pop(0)

    monkeypatch.setattr(client, "_open_pipe", _open)
    response = client.try_warm_dispatch(_MSG)
    assert response == {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}


def test_broken_pipe_on_both_attempts_goes_cold(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _FakePipe(raise_on_write=BrokenPipeError()))
    spawns = []
    monkeypatch.setattr(
        client, "spawn_detached", lambda repo_root, script, args=None, **kwargs: spawns.append(1) or True
    )
    assert client.try_warm_dispatch(_MSG) is None
    assert spawns == []


def test_well_formed_success_response_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        client,
        "_open_pipe",
        lambda pipe: _FakePipe(read_result=b'{"jsonrpc":"2.0","id":1,"result":{"pong":true}}\n'),
    )
    response = client.try_warm_dispatch(_MSG)
    assert response == {"jsonrpc": "2.0", "id": 1, "result": {"pong": True}}


def test_well_formed_error_envelope_is_used_not_treated_as_cold(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        client,
        "_open_pipe",
        lambda pipe: _FakePipe(
            read_result=b'{"jsonrpc":"2.0","id":1,"error":{"code":-32603,"message":"boom"}}\n'
        ),
    )
    response = client.try_warm_dispatch(_MSG)
    assert response == {"jsonrpc": "2.0", "id": 1, "error": {"code": -32603, "message": "boom"}}


def test_engine_skew_error_goes_cold(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "error": {"code": client.ENGINE_SKEW, "message": "stale"}}
    ).encode("utf-8") + b"\n"
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _FakePipe(read_result=payload))
    assert client.try_warm_dispatch(_MSG) is None


@pytest.mark.parametrize("msg_name", ["_MSG", "_MUTATING_MSG"])
def test_a_call_the_server_wants_run_cold_goes_cold_and_starts_no_server(
    monkeypatch: pytest.MonkeyPatch, msg_name: str
) -> None:
    from coordinator_core import ipc

    payload = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "error": {"code": ipc.ENTRYPOINT_NOT_WARM_LOADABLE_ERROR, "message": "runs cold"}}
    ).encode("utf-8") + b"\n"
    opened, spawns = [], []
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: opened.append(pipe) or _FakePipe(read_result=payload))
    monkeypatch.setattr(client, "spawn_detached", lambda *args, **kwargs: spawns.append(args) or True)

    assert client.try_warm_dispatch(globals()[msg_name]) is None
    assert len(opened) == 1
    assert spawns == []
    assert not client.spawn_wanted()
    assert client._last_cold_bucket == client.COLD_BUCKET_SERVER_ASKED


def test_read_deadline_expiry_goes_cold(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    class _StuckPipe(_FakePipe):
        def readline(self):
            threading.Event().wait(client.READ_DEADLINE_SECS + 5)
            return b'{"jsonrpc":"2.0","id":1,"result":{}}\n'

    monkeypatch.setattr(client, "READ_DEADLINE_SECS", 0.05)
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _StuckPipe())
    assert client.try_warm_dispatch(_MSG) is None


def test_caller_read_deadline_bounds_a_compute_only_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    import time

    class _StuckPipe(_FakePipe):
        def readline(self):
            threading.Event().wait(30)
            return b'{"jsonrpc":"2.0","id":1,"result":{}}\n'

    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _StuckPipe())
    t0 = time.monotonic()
    assert client.try_warm_dispatch(_MSG, read_deadline_secs=0.05) is None
    assert time.monotonic() - t0 < client.READ_DEADLINE_SECS


# --- delivered mutations never go cold and never re-send -------------------
# The 2026-08-19 defect: a `git commit` outran the 2s liveness deadline, the
# client went cold, and the cold engine re-ran the op -- committing nothing,
# because the warm server (still finishing) had already committed the paths.
# The operator was told "no commit landed" about a commit that existed under a
# token the second execution had never minted. Evidence: peer session
# 30008a4b, commits e527554b8 / b330d767d. These pin the invariant that closes
# it: once a MUTATING request is DELIVERED, no re-send and no cold fallback.

_MUTATING_MSG = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "ceremony.scoped_git_commit",
    "params": {},
}


def _assert_indeterminate(response) -> None:
    assert response is not None, "a delivered mutation must never go cold"
    assert response["error"]["code"] == client.WARM_DISPATCH_INDETERMINATE
    assert "may have COMPLETED" in response["error"]["message"]


def test_delivered_mutation_waits_past_the_liveness_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """THE FIX, happy half. `READ_DEADLINE_SECS` asks "is the server wedged";
    a mutation that merely takes longer than that is not wedged, it is working.
    The client keeps waiting on the SAME read and returns the real answer, so
    the false "no commit landed" never happens in the first place."""
    import threading

    started = threading.Event()

    class _SlowPipe(_FakePipe):
        def readline(self):
            started.set()
            threading.Event().wait(0.20)
            return b'{"jsonrpc":"2.0","id":1,"result":{"committed":true}}\n'

    monkeypatch.setattr(client, "READ_DEADLINE_SECS", 0.02)
    monkeypatch.setattr(client, "MUTATION_READ_DEADLINE_SECS", 5.0)
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _SlowPipe())

    response = client.try_warm_dispatch(_MUTATING_MSG)
    assert started.is_set()
    assert response == {"jsonrpc": "2.0", "id": 1, "result": {"committed": True}}


def test_delivered_mutation_that_never_answers_is_indeterminate_not_cold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    class _StuckPipe(_FakePipe):
        def readline(self):
            threading.Event().wait(30)
            return b'{"jsonrpc":"2.0","id":1,"result":{}}\n'

    monkeypatch.setattr(client, "READ_DEADLINE_SECS", 0.02)
    monkeypatch.setattr(client, "MUTATION_READ_DEADLINE_SECS", 0.5)
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _StuckPipe())

    _assert_indeterminate(client.try_warm_dispatch(_MUTATING_MSG))


def test_caller_read_deadline_never_cuts_a_delivered_mutation_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    class _SlowPipe(_FakePipe):
        def readline(self):
            threading.Event().wait(0.20)
            return b'{"jsonrpc":"2.0","id":1,"result":{"committed":true}}\n'

    monkeypatch.setattr(client, "MUTATION_READ_DEADLINE_SECS", 5.0)
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _SlowPipe())

    response = client.try_warm_dispatch(_MUTATING_MSG, read_deadline_secs=0.02)
    assert response == {"jsonrpc": "2.0", "id": 1, "result": {"committed": True}}


def test_broken_pipe_after_delivery_is_not_resent_for_a_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opens = []

    def _open(pipe):
        fake = _FakePipe(read_result=BrokenPipeError("mid-response"))
        opens.append(fake)
        return fake

    monkeypatch.setattr(client, "_open_pipe", _open)
    _assert_indeterminate(client.try_warm_dispatch(_MUTATING_MSG))
    sent = [f for f in opens if any(_MUTATING_MSG["method"].encode() in w for w in f.written)]
    assert len(sent) == 1, "a delivered mutation must not be re-sent"


def test_broken_pipe_before_delivery_still_re_opens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opens = []

    def _open(pipe):
        fake = _FakePipe(raise_on_write=BrokenPipeError("before delivery"))
        opens.append(fake)
        return fake

    monkeypatch.setattr(client, "_open_pipe", _open)
    assert client.try_warm_dispatch(_MUTATING_MSG) is None
    assert len(opens) == 2, "an undelivered request keeps the table's re-open"


def test_zero_byte_close_still_goes_cold_for_a_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _FakePipe(read_result=b""))
    assert client.try_warm_dispatch(_MUTATING_MSG) is None


def test_zero_byte_close_after_the_probe_is_indeterminate_for_a_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    class _LateClosePipe(_FakePipe):
        def readline(self):
            threading.Event().wait(0.10)
            return b""

    monkeypatch.setattr(client, "READ_DEADLINE_SECS", 0.02)
    monkeypatch.setattr(client, "MUTATION_READ_DEADLINE_SECS", 5.0)
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _LateClosePipe())

    _assert_indeterminate(client.try_warm_dispatch(_MUTATING_MSG))


def test_malformed_response_is_indeterminate_for_a_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _FakePipe(read_result=b"not json\n"))
    _assert_indeterminate(client.try_warm_dispatch(_MUTATING_MSG))


def test_engine_skew_still_goes_cold_for_a_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one post-delivery cold fallback that stays safe for a mutation, and
    it is safe by the server's own construction rather than by assumption:
    `server.py::_serve_one` answers ENGINE_SKEW and returns BEFORE it calls
    `dispatch(msg)`, so a skewed server has provably not executed the op."""
    payload = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "error": {"code": client.ENGINE_SKEW, "message": "stale"}}
    ).encode("utf-8") + b"\n"
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _FakePipe(read_result=payload))
    assert client.try_warm_dispatch(_MUTATING_MSG) is None


def test_mutation_deadline_tracks_ipc_timeout_for_not_a_flat_constant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reviewer finding (sidecar dcf219af, SLICE 1): a flat
    `MUTATION_READ_DEADLINE_SECS` outlives the CALLER's own kill ceiling for
    every mutating op except `ceremony.scoped_git_commit`, because the
    ceiling is `ipc`'s per-op resolution + MARGIN and every other op resolves
    to `ipc`'s ~30s default. `_mutation_deadline_for` must derive from that
    per-op resolution, not the flat constant, whenever the constant is at its
    untouched default.

    The derivation source is `ipc.mutation_read_deadline_for`, NOT
    `ipc._timeout_for`: the latter applies the `ceremony.*` performance clamp,
    which made this deadline equal to `READ_DEADLINE_SECS` and the mutation
    extension zero-length for every op that commits."""
    import coordinator_core.ipc as ipc

    monkeypatch.setattr(ipc, "mutation_read_deadline_for", lambda method, msg=None: 7.0)
    assert client._mutation_deadline_for("some.mutating.op") == 7.0

    monkeypatch.setattr(ipc, "mutation_read_deadline_for", lambda method, msg=None: 150.0)
    assert client._mutation_deadline_for("ceremony.scoped_git_commit") == 150.0


def test_a_ceremony_mutation_gets_a_nonzero_extension_past_the_liveness_probe():
    """THE DEFECT THIS GUARDS. The mutation extension at the call site waits
    `mutation_deadline - READ_DEADLINE_SECS`. While this deadline came from
    `ipc._timeout_for`, the `ceremony.*` clamp made it exactly
    `CEREMONY_BUDGET_SECS` -- the same 2.0 as `READ_DEADLINE_SECS` -- so the
    extension was `max(0.0, 0.0)` and waited ZERO seconds for every op that
    commits, while a non-ceremony mutation got the full intended extension.

    Asserted against the REAL derivation, not a monkeypatched one: the bug was
    that the real values coincided, so a test that stubs the source cannot see
    it. No specific number is pinned -- only that a committing op is given
    strictly more time to answer than the liveness probe allows, which is the
    property the whole mutation-extension mechanism exists to provide."""
    for op in ("ceremony.commit_v2", "ceremony.close", "ceremony.scoped_git_commit"):
        deadline = client._mutation_deadline_for(op)
        assert deadline > client.READ_DEADLINE_SECS, (
            f"{op}: mutation deadline {deadline}s does not exceed the "
            f"{client.READ_DEADLINE_SECS}s liveness probe, so the extension "
            "waits zero seconds and a delivered commit is abandoned"
        )


def test_mutation_deadline_derivation_does_not_outwait_the_ops_own_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    import coordinator_core.ipc as ipc

    class _StuckPipe(_FakePipe):
        def readline(self):
            threading.Event().wait(30)
            return b'{"jsonrpc":"2.0","id":1,"result":{}}\n'

    monkeypatch.setattr(ipc, "mutation_read_deadline_for", lambda method, msg=None: 0.1)
    monkeypatch.setattr(client, "READ_DEADLINE_SECS", 0.02)
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _StuckPipe())

    _assert_indeterminate(client.try_warm_dispatch(_MUTATING_MSG))


def test_mutation_deadline_override_wins_over_derivation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit `MUTATION_READ_DEADLINE_SECS` override (test or operator)
    must win verbatim over the per-op derivation -- otherwise a monkeypatch
    on the constant would be silently ignored, which is exactly what would
    have broken `test_delivered_mutation_waits_past_the_liveness_deadline`
    and `test_delivered_mutation_that_never_answers_is_indeterminate_not_cold`
    once derivation was introduced."""
    import coordinator_core.ipc as ipc

    monkeypatch.setattr(ipc, "_timeout_for", lambda method: 150.0)
    monkeypatch.setattr(client, "MUTATION_READ_DEADLINE_SECS", 9.0)
    assert client._mutation_deadline_for("ceremony.scoped_git_commit") == 9.0


def test_unclassified_op_is_treated_as_mutating(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        client, "_open_pipe", lambda pipe: _FakePipe(read_result=b"not json\n")
    )
    unknown = {"jsonrpc": "2.0", "id": 1, "method": "op.that.does.not.exist", "params": {}}
    _assert_indeterminate(client.try_warm_dispatch(unknown))


def test_malformed_response_goes_cold(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _FakePipe(read_result=b"not json\n"))
    assert client.try_warm_dispatch(_MSG) is None


def test_empty_response_goes_cold(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _FakePipe(read_result=b""))
    assert client.try_warm_dispatch(_MSG) is None


def test_unexpected_exception_never_propagates_backstop_two(monkeypatch: pytest.MonkeyPatch) -> None:

    def _explode(pipe):
        raise RuntimeError("unanticipated transport failure")

    monkeypatch.setattr(client, "_open_pipe", _explode)
    assert client.try_warm_dispatch(_MSG) is None


def test_request_payload_carries_engine_token(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakePipe()
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: fake)
    client.try_warm_dispatch(_MSG)
    assert len(fake.written) == 1
    sent = json.loads(fake.written[0].decode("utf-8"))
    assert sent["_engine_token"] == client.engine_token()
    assert sent["method"] == "ping"


def test_pipe_handle_always_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakePipe()
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: fake)
    client.try_warm_dispatch(_MSG)
    assert fake.closed is True


def test_request_payload_carries_the_callers_resolved_session_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "_caller_session_id", lambda: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    fake = _FakePipe()
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: fake)
    client.try_warm_dispatch(_MSG)
    sent = json.loads(fake.written[0].decode("utf-8"))
    assert sent["_caller"]["session_id"] == "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    assert "_session_id" not in sent


def test_request_payload_omits_session_id_when_unresolvable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "_caller_session_id", lambda: "")
    fake = _FakePipe()
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: fake)
    client.try_warm_dispatch(_MSG)
    sent = json.loads(fake.written[0].decode("utf-8"))
    assert sent["_caller"]["session_id"] is None
    assert "_session_id" not in sent


def test_caller_session_id_resolves_via_session_core(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    assert client._caller_session_id() == "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


def test_engine_skew_distinct_from_structural_pin_error() -> None:
    """`client.ENGINE_SKEW` and `ipc.STRUCTURAL_PIN_ERROR` collided at
    -32001 (both are `-32001` by hand-coincidence, never a shared
    definition) -- the client's skew-first check masked it, at the cost of
    a wasted cold spawn per structural-pin op and `diagnostics_probes`'s
    `always_structural_pin` silently measuring the cold path instead of the
    warm one. `ENGINE_SKEW` is the one that moves: it crosses only this
    repo's own pipe, while `STRUCTURAL_PIN_ERROR` is a cross-repo surface
    (cc_invoke pins it; DoE reads rc=2 off it) that must never renumber.
    """
    from coordinator_core import ipc

    assert client.ENGINE_SKEW != ipc.STRUCTURAL_PIN_ERROR
    assert ipc.STRUCTURAL_PIN_ERROR == -32001


def test_socket_path_too_long_is_a_permanent_reason_not_a_transient_miss(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from coordinator_core.warm.election import SocketPathTooLongError

    exc = SocketPathTooLongError(
        "socket path is 168 bytes, over the 100-byte sun_path budget: '/very/long/faketoken.sock'"
    )
    monkeypatch.setattr(
        client, "_try_warm_dispatch_inner", lambda msg, *a: (_ for _ in ()).throw(exc)
    )

    assert client.try_warm_dispatch(_MSG) is None

    reason = client.last_cold_reason()
    assert reason is not None
    assert "168 bytes" in reason and "sun_path" in reason
    assert "/very/long/faketoken.sock" in reason
    assert "COORDINATOR_WARM_RUNTIME_BASE" in reason


def test_other_preamble_failures_stay_transient(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        client,
        "_try_warm_dispatch_inner",
        lambda msg, *a: (_ for _ in ()).throw(RuntimeError("something unforeseen")),
    )

    assert client.try_warm_dispatch(_MSG) is None
    assert client.last_cold_reason() is None


def test_warmth_disabled_tags_spawn_triggering_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "is_warm_enabled", lambda: False)
    assert client.try_warm_dispatch(_MSG) is None
    assert client._cold_bucket_for_row() == client.COLD_BUCKET_SPAWN_TRIGGERING_MISS


def test_file_not_found_tags_spawn_triggering_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise_enoent(pipe):
        raise FileNotFoundError(2, "no such pipe")

    monkeypatch.setattr(client, "_open_pipe", _raise_enoent)
    monkeypatch.setattr(
        client,
        "spawn_detached",
        lambda repo_root, script, args=None, **kwargs: True,
    )
    assert client.try_warm_dispatch(_MSG) is None
    assert client._cold_bucket_for_row() == client.COLD_BUCKET_SPAWN_TRIGGERING_MISS


def test_permission_error_tags_spawn_triggering_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise_permission(pipe):
        raise PermissionError("someone else's pipe")

    monkeypatch.setattr(client, "_open_pipe", _raise_permission)
    assert client.try_warm_dispatch(_MSG) is None
    assert client._cold_bucket_for_row() == client.COLD_BUCKET_SPAWN_TRIGGERING_MISS


def test_error_pipe_busy_tags_spawn_triggering_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise_busy(pipe):
        exc = OSError("pipe busy")
        exc.winerror = client.ERROR_PIPE_BUSY
        raise exc

    monkeypatch.setattr(client, "_open_pipe", _raise_busy)
    assert client.try_warm_dispatch(_MSG) is None
    assert client._cold_bucket_for_row() == client.COLD_BUCKET_SPAWN_TRIGGERING_MISS


def test_engine_skew_tags_spawn_triggering_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    skew_line = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "error": {"code": client.ENGINE_SKEW, "message": "skew"}}
    ).encode("utf-8") + b"\n"
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _FakePipe(read_result=skew_line))
    assert client.try_warm_dispatch(_MSG) is None
    assert client._cold_bucket_for_row() == client.COLD_BUCKET_SPAWN_TRIGGERING_MISS


def test_zero_byte_close_tags_drain_window_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _FakePipe(read_result=b""))
    assert client.try_warm_dispatch(_MSG) is None
    assert client._cold_bucket_for_row() == client.COLD_BUCKET_DRAIN_WINDOW_ZERO_BYTE_CLOSE


def test_malformed_response_tags_drain_window_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        client, "_open_pipe", lambda pipe: _FakePipe(read_result=b"not json\n")
    )
    assert client.try_warm_dispatch(_MSG) is None
    assert client._cold_bucket_for_row() == client.COLD_BUCKET_DRAIN_WINDOW_ZERO_BYTE_CLOSE


def test_broken_pipe_on_both_attempts_tags_drain_window_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        client,
        "_open_pipe",
        lambda pipe: _FakePipe(raise_on_write=BrokenPipeError()),
    )
    assert client.try_warm_dispatch(_MSG) is None
    assert client._cold_bucket_for_row() == client.COLD_BUCKET_DRAIN_WINDOW_ZERO_BYTE_CLOSE


def test_permanent_reason_folds_into_spawn_triggering_miss_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client, "_cold_reason", "some permanent reason")
    assert client._cold_bucket_for_row() == client.COLD_BUCKET_SPAWN_TRIGGERING_MISS


def test_wedged_live_holder_returns_fast_with_runnable_remedy(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    import os
    import time

    from coordinator_core.warm import breadcrumb

    with breadcrumb.hold_publish_marker(client._engine_clone_root(), holder="t") as path:
        old = time.time() - (breadcrumb.PUBLISH_HEARTBEAT_STALE_SECS + 5)
        os.utime(path, (old, old))
        started = time.monotonic()
        outcome = client._drain_publish_hold()
        elapsed = time.monotonic() - started
    assert outcome is False
    assert elapsed < 1.0
    err = capsys.readouterr().err
    assert f"kill -9 {os.getpid()}" in err or f"taskkill /F /PID {os.getpid()}" in err


def test_spawn_detached_carries_the_holder_token_only_for_the_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.ops.ceremony import detached_spawn
    from coordinator_core.warm import breadcrumb

    seen: list = []
    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda r, s, a, e: seen.append(e) or True)
    root = client._engine_clone_root()
    client.spawn_detached(str(root), "x.py")
    with breadcrumb.hold_publish_marker(root, holder="t"):
        client.spawn_detached(str(root), "x.py", env_extra={"K": "v"})
        with breadcrumb.holder_successor_spawn():
            client.spawn_detached(str(root), "x.py", env_extra={"K": "v"})
    assert seen[0] is None
    assert seen[1] == {"K": "v"}
    assert seen[2]["K"] == "v" and seen[2][breadcrumb.PUBLISH_HOLDER_TOKEN_ENV]


def test_healthy_swap_still_drains(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from coordinator_core.warm import breadcrumb

    with breadcrumb.hold_publish_marker(client._engine_clone_root(), holder="t") as path:
        timer = threading.Timer(0.1, path.unlink)
        timer.start()
        try:
            assert client._drain_publish_hold() is True
        finally:
            timer.join()


def _argv_frame(op: str, params: dict) -> dict:
    return {
        "jsonrpc": "2.0", "id": 1, "method": "invoke.from_argv",
        "params": {"argv": [op, json.dumps(params), "--repo", "/r"]},
    }


def _direct_frame(op: str, params: dict) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": op, "params": params}


@pytest.fixture
def admission_calls(monkeypatch: pytest.MonkeyPatch) -> list:
    from coordinator_core.warm import breadcrumb

    calls: list = []
    monkeypatch.setattr(breadcrumb, "await_stage_admission", lambda root=None, **kw: calls.append(root) or True)
    return calls


@pytest.mark.parametrize("frame", [
    _direct_frame("dispatch.ask_stage", {"run_id": "r1", "sizing_path": "s.yaml"}),
    _argv_frame("dispatch.ask_stage", {"run_id": "r1", "sizing_path": "s.yaml"}),
    _argv_frame("dispatch.ask_gate", {"run_id": "r1", "sizing_path": "s.yaml"}),
    _argv_frame("dispatch.emit", {"ask": "do the thing"}),
    _direct_frame("dispatch.emit", {"sizing_path": "s.yaml"}),
])
def test_stage_leg_and_mint_frames_queue_on_the_pending_handover(
    monkeypatch: pytest.MonkeyPatch, admission_calls: list, frame: dict
) -> None:
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _FakePipe())
    assert client.try_warm_dispatch(frame) is not None
    assert admission_calls == [client._engine_clone_root()]


@pytest.mark.parametrize("frame", [
    _direct_frame("dispatch.ask_stage", {"sizing_path": "s.yaml"}),
    _argv_frame("dispatch.ask_gate", {"sizing_path": "s.yaml"}),
    _argv_frame("dispatch.emit", {"name": "x"}),
    _argv_frame("dispatch.terminal_commit", {"run_id": "r1"}),
    _argv_frame("dispatch.ask_stage", {"run_id": "r1"})
    | {"params": {"argv": ["dispatch.ask_stage", "not-json"]}},
    _MSG,
])
def test_other_frames_never_read_the_breadcrumb(
    monkeypatch: pytest.MonkeyPatch, admission_calls: list, frame: dict
) -> None:
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _FakePipe())
    client.try_warm_dispatch(frame)
    assert admission_calls == []


def test_a_stage_start_waits_out_the_pending_handover_then_reaches_the_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.warm import breadcrumb

    events: list = []
    pending = [True]

    def fake_wait(root=None, **kw):
        events.append("wait")
        pending[0] = False
        return True

    monkeypatch.setattr(breadcrumb, "await_stage_admission", fake_wait)
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: events.append("open") or _FakePipe())
    client.try_warm_dispatch(_direct_frame("dispatch.ask_stage", {"run_id": "r1"}))
    assert events == ["wait", "open"] and pending == [False]


@pytest.mark.parametrize("hook_path, expected_bound", [(True, client.HOOK_STAGE_ADMISSION_BOUND_S), (False, None)])
def test_only_a_hook_shaped_mint_bounds_its_handover_wait_below_a_second(
    monkeypatch: pytest.MonkeyPatch, hook_path: bool, expected_bound: "float | None"
) -> None:
    from coordinator_core.warm import breadcrumb

    bounds: list = []
    monkeypatch.setattr(breadcrumb, "await_stage_admission", lambda root=None, **kw: bounds.append(kw.get("bound_s")) or True)
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _FakePipe())
    assert client.try_warm_dispatch(_argv_frame("dispatch.emit", {"ask": "x"}), hook_path=hook_path) is not None
    assert bounds == [expected_bound]
    assert client.HOOK_STAGE_ADMISSION_BOUND_S < 1.0 < breadcrumb.STAGE_ADMISSION_BOUND_S


def test_a_failing_admission_wait_never_fails_the_op(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm import breadcrumb

    def boom(root=None, **kw):
        raise RuntimeError("breadcrumb exploded")

    monkeypatch.setattr(breadcrumb, "await_stage_admission", boom)
    monkeypatch.setattr(client, "_open_pipe", lambda pipe: _FakePipe())
    assert client.try_warm_dispatch(_direct_frame("dispatch.ask_stage", {"run_id": "r1"})) is not None
