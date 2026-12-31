"""
coordinator_core.ops.ceremony.tests.test_detached_spawn

Tests for detached_spawn.py -- the shared detached-CLI-spawn helper factored out of
`auto_push.spawn_detached_push` for C17's other housekeeping-spawn chunks to reuse.

Coverage:
  (a) posix_uses_start_new_session   -- on a POSIX-shaped platform (`os.fork` present),
                                         Popen is called with start_new_session=True and
                                         no `creationflags` kwarg.
  (b) windows_uses_detached_flags     -- with `os.fork` monkeypatched away (simulating
                                         Windows), Popen is called with `creationflags`
                                         carrying CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
                                         and NOT DETACHED_PROCESS, and no `start_new_session`
                                         kwarg.
                                         Runs unconditionally on darwin too -- the whole
                                         point is not skipping the Windows leg just because
                                         the test host isn't Windows.
  (c) both_platforms_disown_stdio     -- stdin/stdout/stderr are all DEVNULL and
                                         close_fds=True on both legs.
  (d) popen_exception_is_swallowed    -- Popen raising is caught, NOT propagated, and
                                         `spawn_detached` returns False.
  (e) failure_is_logged               -- a swallowed failure appends one record to
                                         state/housekeeping-failures.log under the given
                                         repo_root, in the documented format.
  (f) no_interpreter_resolvable       -- sys.executable/shutil.which all falsy is handled
                                         the same way: logged, returns False, no raise.

2026-08-21 additions (state/handoffs/2026-08-21_103635_reaching-the-warm-engine.md) --
  `script_path` resolved against the CALLER'S cwd rather than `repo_root`, and no
  `PYTHONPATH` carrying `repo_root`, meant a detached child could silently fail to find
  its own script (real fleet condition: caller cwd is whatever repo the session is in)
  or, having found it, still import the wrong `coordinator_core` (this box's ambient
  editable-install pin):
  (i)   resolves_script_against_repo_root_not_caller_cwd -- the path-anchor fix.
  (j)   child_env_carries_repo_root_on_pythonpath        -- the PYTHONPATH-injection fix.
  (k)   missing_script_is_logged_and_never_spawned       -- a script that still resolves
                                                             to nothing is now refused
                                                             BEFORE Popen, not spawned blind.

C17b additions (child-side record + read/clear halves of the surfacing mechanism):
  (g) record_child_failure_*          -- exit_code / exception both produce a "CHILD FAILED"
                                         record (distinct verb from "SPAWN FAILED"); a no-op
                                         call (no exit_code, no exc) writes nothing.
  (h) read_and_clear_failures_log     -- read_failures_log is non-destructive (log survives
                                         a peek); clear_failures_log truncates it to empty;
                                         both are never-raise on a missing log file.

Spec backlink: pln-wsc-tail-slim-down-op-scoped-c-e9a265 § C17a/C17b.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

from coordinator_core import machine_resolver, pyresolve
from coordinator_core.ops.ceremony import detached_spawn


pytestmark = pytest.mark.complete


@pytest.fixture
def repo_root(tmp_path: Path) -> str:
    return str(tmp_path)


@pytest.fixture
def existing_script(tmp_path: Path) -> str:
    """A REAL file under `repo_root`, relative-path form -- `spawn_detached`
    now stats the resolved path before ever calling `Popen` (this row's own
    fix; see `test_missing_script_is_logged_and_never_spawned` below), so a
    fabricated, non-existent path like the old suite's `"/some/script.py"`
    no longer reaches any of the Popen-shape assertions these tests exist
    to make -- it is refused one line earlier instead."""
    (tmp_path / "script.py").write_text("# placeholder\n", encoding="utf-8")
    return "script.py"


def test_posix_uses_start_new_session(repo_root: str, existing_script: str) -> None:
    with mock.patch.object(detached_spawn.os, "fork", create=True, new=lambda: 0), \
         mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        ok = detached_spawn.spawn_detached(repo_root, existing_script, ["--x", "1"])

    assert ok is True
    _, kwargs = mock_popen.call_args
    assert kwargs["start_new_session"] is True
    assert "creationflags" not in kwargs


def test_windows_uses_detached_flags(
    repo_root: str, existing_script: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(detached_spawn.os, "fork", raising=False)
    with mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        ok = detached_spawn.spawn_detached(repo_root, existing_script, ["--x", "1"])

    assert ok is True
    _, kwargs = mock_popen.call_args
    assert "start_new_session" not in kwargs
    expected = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    assert kwargs["creationflags"] == expected
    # Load-bearing: ORing DETACHED_PROCESS back in is a no-op suppression, not a
    # stronger one -- Win32 ignores CREATE_NO_WINDOW when DETACHED_PROCESS is set,
    # and the child's descendants then each allocate a WINDOWED console.
    assert not kwargs["creationflags"] & getattr(subprocess, "DETACHED_PROCESS", 0)


def test_low_priority_posix_prefixes_argv_with_nice_and_never_setpriority(
    repo_root: str, existing_script: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(detached_spawn, "_posix_nice_exe", lambda: "/usr/bin/nice")
    with mock.patch.object(detached_spawn.os, "fork", create=True, new=lambda: 0), \
         mock.patch.object(detached_spawn.os, "setpriority", create=True) as setprio, \
         mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        ok = detached_spawn.spawn_detached(repo_root, existing_script, ["--x"], low_priority=True)

    assert ok is True
    argv = mock_popen.call_args[0][0]
    assert argv[:3] == ["/usr/bin/nice", "-n", "10"]
    assert argv[3] == detached_spawn._resolve_python_exe()
    assert argv[4].endswith(existing_script) and argv[5:] == ["--x"]
    setprio.assert_not_called()
    assert "preexec_fn" not in mock_popen.call_args.kwargs


def test_default_priority_argv_has_no_nice_prefix(
    repo_root: str, existing_script: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(detached_spawn, "_posix_nice_exe", lambda: "/usr/bin/nice")
    with mock.patch.object(detached_spawn.os, "fork", create=True, new=lambda: 0), \
         mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        assert detached_spawn.spawn_detached(repo_root, existing_script) is True
    assert mock_popen.call_args[0][0][0] == detached_spawn._resolve_python_exe()


def test_low_priority_without_nice_binary_still_spawns_at_normal_priority(
    repo_root: str, existing_script: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(detached_spawn, "_posix_nice_exe", lambda: None)
    with mock.patch.object(detached_spawn.os, "fork", create=True, new=lambda: 0), \
         mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        assert detached_spawn.spawn_detached(repo_root, existing_script, low_priority=True) is True
    assert mock_popen.call_args[0][0][0] == detached_spawn._resolve_python_exe()


def test_low_priority_nice_wraps_the_target_inside_launchctl_asuser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    warm = tmp_path / "warm"
    warm.mkdir()
    script = warm / "server.py"
    script.write_text("# warm placeholder\n", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", str(tmp_path / "rt"))
    monkeypatch.setattr(detached_spawn, "_posix_nice_exe", lambda: "/usr/bin/nice")
    monkeypatch.setattr(detached_spawn, "_darwin_lacks_graphic_session", lambda: True)
    monkeypatch.setattr(detached_spawn, "_darwin_launchctl_exe", lambda: "/bin/launchctl")
    monkeypatch.setattr(detached_spawn.os, "getuid", lambda: 501, raising=False)
    with mock.patch.object(detached_spawn.os, "fork", create=True, new=lambda: 0), \
         mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        assert detached_spawn.spawn_detached(str(tmp_path), str(script), low_priority=True) is True
    argv = mock_popen.call_args[0][0]
    assert argv[:6] == ["/bin/launchctl", "asuser", "501", "/usr/bin/nice", "-n", "10"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX nice integration check")
def test_low_priority_child_runs_niced_without_stderr(tmp_path: Path) -> None:
    script = tmp_path / "probe.py"
    out = tmp_path / "nice.txt"
    script.write_text(
        "import os, sys\nopen(sys.argv[1], 'w').write(str(os.getpriority(os.PRIO_PROCESS, 0)))\n", encoding="utf-8"
    )
    err = tmp_path / "err.txt"
    base = os.nice(0)
    assert detached_spawn.spawn_detached(
        str(tmp_path), str(script), [str(out)], stderr_path=err, low_priority=True
    ) is True
    deadline = time.time() + 20
    # The child creates `out` before it fills it.
    while time.time() < deadline and not (out.exists() and out.read_text()):
        time.sleep(0.1)
    time.sleep(0.2)
    ceiling = 19 if sys.platform.startswith("linux") else 20
    assert int(out.read_text()) == min(base + 10, ceiling)
    assert err.read_text() == ""


def test_low_priority_windows_ors_below_normal_class(
    repo_root: str, existing_script: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(detached_spawn.os, "fork", raising=False)
    with mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        assert detached_spawn.spawn_detached(repo_root, existing_script, low_priority=True) is True
    flags = mock_popen.call_args.kwargs["creationflags"]
    assert flags & detached_spawn._BELOW_NORMAL_PRIORITY_CLASS
    assert flags & getattr(subprocess, "CREATE_NO_WINDOW", 0) == getattr(subprocess, "CREATE_NO_WINDOW", 0)


def test_default_windows_flags_omit_below_normal_class(
    repo_root: str, existing_script: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(detached_spawn.os, "fork", raising=False)
    with mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        detached_spawn.spawn_detached(repo_root, existing_script)
    assert not mock_popen.call_args.kwargs["creationflags"] & detached_spawn._BELOW_NORMAL_PRIORITY_CLASS


def test_spawn_recompose_asks_for_low_priority(tmp_path: Path) -> None:
    from coordinator_core.hooks import submit_engine_ask

    with mock.patch.object(detached_spawn, "spawn_detached", return_value=True) as spawn:
        assert submit_engine_ask._spawn_recompose(tmp_path, "run-1") is True
    assert spawn.call_args.kwargs["low_priority"] is True
    assert spawn.call_args.args[2] == [str(tmp_path), "run-1"]


def _argv_env_flags(repo_root: str, script: str, **kw):
    with mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        detached_spawn.spawn_detached(repo_root, script, ["a"], **kw)
    args, kwargs = mock_popen.call_args
    return args[0], kwargs["env"], kwargs.get("creationflags"), kwargs.get("start_new_session")


def test_site_free_off_keeps_argv_and_env(repo_root: str, existing_script: str) -> None:
    argv, env, _, _ = _argv_env_flags(repo_root, existing_script)
    assert argv == [detached_spawn._resolve_python_exe(), str(Path(repo_root) / existing_script), "a"]
    assert env["PYTHONPATH"].split(os.pathsep)[:2] == [detached_spawn._ENGINE_ROOT, repo_root]


def test_site_free_on_adds_S_and_purelib_but_not_I(repo_root: str, existing_script: str) -> None:
    import sysconfig

    off = _argv_env_flags(repo_root, existing_script)
    argv, env, flags, nss = _argv_env_flags(repo_root, existing_script, site_free=True)
    assert argv[1] == "-S" and "-I" not in argv
    assert (flags, nss) == (off[2], off[3])
    parts = env["PYTHONPATH"].split(os.pathsep)
    assert parts[:2] == [detached_spawn._ENGINE_ROOT, repo_root]
    assert sysconfig.get_paths()["purelib"] in parts


@pytest.mark.parametrize("enabled", [True, False, None])
def test_site_free_keeps_the_user_site_the_parent_reads(
    repo_root: str, existing_script: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, enabled: bool | None
) -> None:
    import site

    user_site = str(tmp_path / "user-site")
    monkeypatch.setattr(site, "ENABLE_USER_SITE", enabled)
    monkeypatch.setattr(site, "getusersitepackages", lambda: user_site)
    _argv, env, _, _ = _argv_env_flags(repo_root, existing_script, site_free=True)
    assert (user_site in env["PYTHONPATH"].split(os.pathsep)) is bool(enabled)


def test_site_free_real_spawn_resolves_imports(tmp_path: Path) -> None:
    import sys

    engine = Path(__file__).resolve().parents[4]
    script = tmp_path / "probe.py"
    script.write_text(
        "import sys, coordinator_core.ops.ceremony.close_background\n"
        "open(sys.argv[1], 'w').write('ok')\n",
        encoding="utf-8",
    )
    marker = tmp_path / "marker"
    real_popen = subprocess.Popen
    procs: list = []

    def capture(*a, **k):
        p = real_popen(*a, **k)
        procs.append(p)
        return p

    with mock.patch.object(detached_spawn.subprocess, "Popen", side_effect=capture):
        assert detached_spawn.spawn_detached(
            str(engine), str(script), [str(marker)], site_free=True
        )
    assert procs[0].wait(timeout=30) == 0
    assert marker.read_text() == "ok"


@pytest.mark.parametrize("has_fork", [True, False])
def test_both_platforms_disown_stdio(
    repo_root: str, existing_script: str, monkeypatch: pytest.MonkeyPatch, has_fork: bool
) -> None:
    if not has_fork:
        monkeypatch.delattr(detached_spawn.os, "fork", raising=False)
    else:
        monkeypatch.setattr(detached_spawn.os, "fork", lambda: 0, raising=False)

    with mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        detached_spawn.spawn_detached(repo_root, existing_script, [])

    _, kwargs = mock_popen.call_args
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.DEVNULL
    assert kwargs["close_fds"] is True


def test_resolves_script_against_repo_root_not_caller_cwd(
    repo_root: str, existing_script: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """THE FIX (state/handoffs/2026-08-21_103635_reaching-the-warm-engine.md):
    `script_path` must resolve against `repo_root`, never against
    `os.getcwd()`. Proven by pointing the process's OWN cwd at an unrelated
    directory that does NOT contain `existing_script` -- the prior
    `os.path.abspath(script_path)` form would have resolved to a path under
    THAT directory and (in production, with Popen unmocked) spawned a doomed
    interpreter that could never find its script."""
    unrelated = str(Path(repo_root).parent)  # a real dir, no `script.py` in it
    monkeypatch.chdir(unrelated)
    with mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        ok = detached_spawn.spawn_detached(repo_root, existing_script)

    assert ok is True
    args, kwargs = mock_popen.call_args
    argv = args[0]
    assert argv[1] == str(Path(repo_root) / existing_script)
    assert kwargs["cwd"] == repo_root


def test_child_env_carries_repo_root_on_pythonpath(repo_root: str, existing_script: str) -> None:
    """`PYTHONPATH` carries the engine root first, then `repo_root`, then whatever the
    parent already had set."""
    with mock.patch.dict(detached_spawn.os.environ, {"PYTHONPATH": "/pre-existing"}, clear=False), \
         mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        detached_spawn.spawn_detached(repo_root, existing_script)

    _, kwargs = mock_popen.call_args
    assert kwargs["env"]["PYTHONPATH"].split(os.pathsep) == [
        detached_spawn._ENGINE_ROOT, repo_root, "/pre-existing"
    ]
    assert kwargs["cwd"] == repo_root


def test_engine_root_as_repo_root_is_not_duplicated(existing_script: str) -> None:
    with mock.patch.dict(detached_spawn.os.environ, {"PYTHONPATH": ""}, clear=False), \
         mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        detached_spawn.spawn_detached(detached_spawn._ENGINE_ROOT, str(Path(__file__).resolve()))

    assert mock_popen.call_args[1]["env"]["PYTHONPATH"] == detached_spawn._ENGINE_ROOT


def test_served_repo_lacking_an_engine_symbol_cannot_shadow_the_engine(tmp_path: Path) -> None:
    """Guard: a served tree whose `coordinator_core` lacks a symbol the engine needs
    (the half-edited `stage_family_binding` witness) must not be what the child imports."""
    shadow = tmp_path / "coordinator_core" / "ops" / "ceremony"
    shadow.mkdir(parents=True)
    for pkg in (tmp_path / "coordinator_core", tmp_path / "coordinator_core" / "ops", shadow):
        (pkg / "__init__.py").write_text("", encoding="utf-8")
    (shadow / "detached_spawn.py").write_text("# lacks spawn_detached\n", encoding="utf-8")
    # Outside the served root: a script's own directory is sys.path[0] and would win by itself.
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "probe.py"
    script.write_text(
        "import sys\n"
        "from coordinator_core.ops.ceremony import detached_spawn as m\n"
        "open(sys.argv[1], 'w').write('ok' if hasattr(m, 'spawn_detached') else 'shadowed')\n",
        encoding="utf-8",
    )
    marker = tmp_path / "marker"
    real_popen = subprocess.Popen
    procs: list = []

    def capture(*a, **k):
        p = real_popen(*a, **k)
        procs.append(p)
        return p

    with mock.patch.object(detached_spawn.subprocess, "Popen", side_effect=capture):
        assert detached_spawn.spawn_detached(str(tmp_path), str(script), [str(marker)])
    assert procs[0].wait(timeout=60) == 0
    assert marker.read_text() == "ok"


def test_hook_scoped_boot_wait_is_scrubbed_from_the_child(
    repo_root: str, existing_script: str
) -> None:
    """A detached child outlives the hook that spawned it, so a hook-scoped env
    value must not cross this boundary -- see `detached_spawn._child_env`'s
    docstring (measured 2026-09-01, PID 17188) for the full incident."""
    with mock.patch.dict(
        detached_spawn.os.environ,
        {
            "COORDINATOR_WARM_BOOT_WAIT_SECS": "0",
            "COORDINATOR_SETTINGS_HOME": "/settings/home",
            "SOME_UNRELATED_VAR": "keep-me",
        },
        clear=False,
    ), mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        detached_spawn.spawn_detached(repo_root, existing_script)
        # Asserted INSIDE the patch: `mock.patch.dict` restores the environment
        # on exit, so a parent-env check outside this block would read the
        # fixture's teardown rather than the scrub's blast radius.
        parent_value = detached_spawn.os.environ["COORDINATOR_WARM_BOOT_WAIT_SECS"]

    _, kwargs = mock_popen.call_args
    env = kwargs["env"]
    assert "COORDINATOR_WARM_BOOT_WAIT_SECS" not in env, (
        "a hook-scoped boot wait must not reach a child that outlives the hook"
    )
    assert env["COORDINATOR_SETTINGS_HOME"] == "/settings/home"
    assert env["SOME_UNRELATED_VAR"] == "keep-me"
    # The parent's own environment is untouched -- the scrub is child-scoped,
    # exactly as `env_extra` is, and for the same reason.
    assert parent_value == "0"


def test_pytest_markers_are_scrubbed_from_the_child(
    repo_root: str, existing_script: str
) -> None:
    """A warm server spawned from inside a test inherited PYTEST_VERSION and the
    real-settings-home tripwire, then failed every live hook on the box (2026-10-29)."""
    with mock.patch.dict(
        detached_spawn.os.environ,
        {
            "PYTEST_VERSION": "9",
            "_COORDINATOR_TEST_FORBID_REAL_SETTINGS_HOME": "/real/home",
            "COORDINATOR_PYTEST_ALLOW_UNSTAMPED_DISPATCH": "1",
            "SOME_UNRELATED_VAR": "keep-me",
        },
        clear=False,
    ), mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        detached_spawn.spawn_detached(repo_root, existing_script)
        parent_value = detached_spawn.os.environ["PYTEST_VERSION"]

    env = mock_popen.call_args[1]["env"]
    assert not [k for k in env if k.startswith(("PYTEST_", "_COORDINATOR_TEST_", "COORDINATOR_PYTEST_"))]
    assert env["SOME_UNRELATED_VAR"] == "keep-me"
    assert parent_value == "9"

def test_divergent_live_tree_override_is_pinned_to_engine_root(
    repo_root: str, existing_script: str, tmp_path_factory: pytest.TempPathFactory
) -> None:
    other = str(tmp_path_factory.mktemp("other-tree"))
    with mock.patch.dict(
        detached_spawn.os.environ,
        {"COORDINATOR_ENGINE_ROOT": other},
        clear=False,
    ), mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        detached_spawn.spawn_detached(repo_root, existing_script)

    env = mock_popen.call_args.kwargs["env"]
    assert env["COORDINATOR_ENGINE_ROOT"] == detached_spawn._ENGINE_ROOT


def test_matching_or_unset_engine_root_is_left_alone(
    repo_root: str, existing_script: str
) -> None:
    with mock.patch.dict(
        detached_spawn.os.environ, {"COORDINATOR_ENGINE_ROOT": detached_spawn._ENGINE_ROOT}, clear=False
    ), mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        os_environ = detached_spawn.os.environ
        os_environ.pop("AGENT_KLABAUTER_ROOT", None)
        detached_spawn.spawn_detached(repo_root, existing_script)
    env = mock_popen.call_args.kwargs["env"]
    assert env["COORDINATOR_ENGINE_ROOT"] == detached_spawn._ENGINE_ROOT
    assert "AGENT_KLABAUTER_ROOT" not in env


def test_missing_script_is_logged_and_never_spawned(repo_root: str) -> None:
    """A `script_path` that resolves to nothing (repo_root-relative form,
    not the old cwd-relative one) must be caught BEFORE `Popen` -- the prior
    code had no way to distinguish "found the file, spawned it" from
    "resolved to nothing, spawned a doomed interpreter anyway"; both
    returned `True`. This is the check that turns the class of defect this
    whole row exists to close into a logged, attributable failure instead
    of a silent one."""
    with mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        ok = detached_spawn.spawn_detached(repo_root, "no-such-script.py")

    assert ok is False
    mock_popen.assert_not_called()
    log_path = detached_spawn.housekeeping_failures_log_path(repo_root)
    line = log_path.read_text(encoding="utf-8").splitlines()[0]
    assert "SPAWN FAILED" in line
    assert "FileNotFoundError" in line
    assert str(Path(repo_root) / "no-such-script.py") in line


def test_popen_exception_is_swallowed(repo_root: str, existing_script: str) -> None:
    with mock.patch.object(detached_spawn.subprocess, "Popen", side_effect=OSError("boom")):
        ok = detached_spawn.spawn_detached(repo_root, existing_script, ["--y"])

    assert ok is False


def test_failure_is_logged(repo_root: str, existing_script: str) -> None:
    with mock.patch.object(detached_spawn.subprocess, "Popen", side_effect=OSError("boom")):
        detached_spawn.spawn_detached(repo_root, existing_script, ["--y"])

    log_path = detached_spawn.housekeeping_failures_log_path(repo_root)
    assert log_path == Path(repo_root, "state", "housekeeping-failures.log")
    assert log_path.exists()
    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    line = lines[0]
    assert line.startswith("[")
    assert "SPAWN FAILED" in line
    # `script_path` is now resolved against `repo_root` (this row's own fix),
    # never against `os.path.abspath` / the caller's cwd.
    assert "script=%s" % (str(Path(repo_root) / existing_script),) in line
    assert "args=['--y']" in line
    assert "OSError: boom" in line


def _spawned_interpreter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sidecar: "str | None", *, warm: bool = True,
    pin: "str | None" = None, env_pin: "str | None" = None, **kwargs
) -> str:
    """argv[0] of a default spawn, with the settings home's `bin/door.python.txt` holding `sidecar`
    and machine-local `coordinator.python` holding `pin`."""
    monkeypatch.delenv("COORDINATOR_PYTHON", raising=False)
    if env_pin is not None:
        monkeypatch.setenv("COORDINATOR_PYTHON", env_pin)
    monkeypatch.setattr(
        machine_resolver, "registry_get", lambda key, **_kw: pin if key == "coordinator.python" else None
    )
    settings = tmp_path / "settings"
    (settings / "bin").mkdir(parents=True, exist_ok=True)
    if sidecar is not None:
        (settings / "bin" / "door.python.txt").write_text(sidecar + "\n", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", str(tmp_path / "rt"))
    monkeypatch.setattr(detached_spawn, "_darwin_lacks_graphic_session", lambda: False)
    script = tmp_path / "coordinator_core" / ("warm" if warm else "ops") / "server.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("# placeholder\n", encoding="utf-8")
    with mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        assert detached_spawn.spawn_detached(str(tmp_path), str(script), **kwargs) is True
    return mock_popen.call_args[0][0][0]


def _fake_interpreter(tmp_path: Path, name: str = "python.exe") -> str:
    path = tmp_path / "recorded" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def test_warm_script_starts_under_the_recorded_interpreter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _fake_interpreter(tmp_path)

    assert _spawned_interpreter(tmp_path, monkeypatch, recorded) == recorded


@pytest.mark.parametrize("sidecar", [None, "relative/python", "missing"])
def test_warm_script_falls_back_without_a_usable_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sidecar: "str | None"
) -> None:
    if sidecar == "missing":
        sidecar = str(tmp_path / "no-such-python")
    if sidecar == "relative/python":
        (tmp_path / "relative").mkdir()
        (tmp_path / "relative" / "python").write_text("", encoding="utf-8")
        monkeypatch.chdir(tmp_path)

    assert _spawned_interpreter(tmp_path, monkeypatch, sidecar) == detached_spawn.sys.executable


def test_non_warm_script_starts_under_this_interpreter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _fake_interpreter(tmp_path)

    assert _spawned_interpreter(tmp_path, monkeypatch, recorded, warm=False) == detached_spawn.sys.executable


def test_site_free_warm_spawn_keeps_this_interpreter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _fake_interpreter(tmp_path)

    assert _spawned_interpreter(tmp_path, monkeypatch, recorded, site_free=True) == detached_spawn.sys.executable


def test_pythonw_parent_uses_the_recorded_windowless_sibling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _fake_interpreter(tmp_path)
    windowless = _fake_interpreter(tmp_path, "pythonw.exe")
    monkeypatch.setattr(detached_spawn.sys, "executable", str(tmp_path / "parent" / "pythonw.exe"))

    assert _spawned_interpreter(tmp_path, monkeypatch, recorded) == windowless


def test_warm_script_starts_under_the_configured_pin_over_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = _fake_interpreter(tmp_path)
    pin = _fake_interpreter(tmp_path, "pinned-python")
    started: list = []
    monkeypatch.setattr(detached_spawn.subprocess, "run", lambda *a, **_k: started.append(a))

    assert _spawned_interpreter(tmp_path, monkeypatch, recorded, pin=pin) == pin
    assert started == []


def test_env_pin_beats_the_registry_pin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_pin = _fake_interpreter(tmp_path, "env-python")
    ml_pin = _fake_interpreter(tmp_path, "ml-python")

    assert _spawned_interpreter(tmp_path, monkeypatch, None, pin=ml_pin, env_pin=env_pin) == env_pin


@pytest.mark.parametrize("pin", ["python3", "missing"])
def test_warm_script_ignores_a_pin_that_names_no_absolute_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin: str
) -> None:
    recorded = _fake_interpreter(tmp_path)
    if pin == "missing":
        pin = str(tmp_path / "no-such-python")

    assert _spawned_interpreter(tmp_path, monkeypatch, recorded, pin=pin) == recorded


@pytest.mark.skipif(os.name == "nt", reason="Windows has no execute bit")
def test_warm_script_ignores_a_pin_that_is_not_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _fake_interpreter(tmp_path)
    pin = _fake_interpreter(tmp_path, "pinned-python")
    Path(pin).chmod(0o644)

    assert _spawned_interpreter(tmp_path, monkeypatch, recorded, pin=pin) == recorded


@pytest.mark.parametrize("base_exists", [True, False])
def test_warm_script_ignores_a_venv_pin_whose_base_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base_exists: bool
) -> None:
    recorded = _fake_interpreter(tmp_path)
    base = tmp_path / "base"
    if base_exists:
        base.mkdir()
    pin = tmp_path / "venv" / "bin" / "python"
    pin.parent.mkdir(parents=True)
    pin.write_text("", encoding="utf-8")
    pin.chmod(0o755)
    (tmp_path / "venv" / "pyvenv.cfg").write_text(f"home = {base}\nversion = 3.14\n", encoding="utf-8")

    expected = str(pin) if base_exists else recorded
    assert _spawned_interpreter(tmp_path, monkeypatch, recorded, pin=str(pin)) == expected


def test_unreadable_registry_falls_back_to_the_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _fake_interpreter(tmp_path)

    def _boom():
        raise ValueError("malformed registry")

    monkeypatch.setattr(detached_spawn, "_configured_python", _boom)

    assert _spawned_interpreter(tmp_path, monkeypatch, recorded) == recorded


@pytest.mark.parametrize("kwargs", [{"warm": False}, {"site_free": True}])
def test_non_warm_and_site_free_spawns_ignore_the_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kwargs: dict
) -> None:
    pin = _fake_interpreter(tmp_path, "pinned-python")

    assert _spawned_interpreter(tmp_path, monkeypatch, None, pin=pin, **kwargs) == detached_spawn.sys.executable


def test_pythonw_parent_uses_the_pinned_windowless_sibling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pin = _fake_interpreter(tmp_path)
    windowless = _fake_interpreter(tmp_path, "pythonw.exe")
    monkeypatch.setattr(detached_spawn.sys, "executable", str(tmp_path / "parent" / "pythonw.exe"))

    assert _spawned_interpreter(tmp_path, monkeypatch, None, pin=pin) == windowless


def test_windowless_pin_under_a_console_parent_uses_the_console_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    console = _fake_interpreter(tmp_path)
    windowless = _fake_interpreter(tmp_path, "pythonw.exe")
    monkeypatch.setattr(detached_spawn.sys, "platform", "win32")
    monkeypatch.setattr(pyresolve, "_console_sibling", lambda _path: console)

    assert _spawned_interpreter(tmp_path, monkeypatch, None, pin=windowless) == console


def test_no_interpreter_resolvable(repo_root: str) -> None:
    with mock.patch.object(detached_spawn.sys, "executable", ""), \
         mock.patch.object(detached_spawn.shutil, "which", return_value=None), \
         mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        ok = detached_spawn.spawn_detached(repo_root, "/some/script.py", [])

    assert ok is False
    mock_popen.assert_not_called()
    log_path = detached_spawn.housekeeping_failures_log_path(repo_root)
    assert log_path.exists()


# ---------------------------------------------------------------------------
# C17b: record_child_failure
# ---------------------------------------------------------------------------


@pytest.fixture
def children_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from coordinator_core.ops import engine_children

    home = tmp_path / "settings-home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.delenv(engine_children.OWNER_ENV, raising=False)
    return home


def _kill_pids(pids) -> None:
    import psutil

    for pid in pids:
        try:
            psutil.Process(pid).kill()
        except Exception:  # noqa: BLE001
            pass


def test_unkeyed_spawn_not_recorded_inside_builder(
    repo_root: str, existing_script: str, children_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops import engine_children

    monkeypatch.setenv(engine_children.OWNER_ENV, "builder-1:1.000")
    with mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        assert detached_spawn.spawn_detached(repo_root, existing_script, ["--x"]) is True
    assert not (children_home / engine_children.LEDGER_KEY).exists()
    assert engine_children.OWNER_ENV not in mock_popen.call_args.kwargs["env"]


def test_record_owner_records_the_child_and_reap_owner_terminates_it(
    tmp_path: Path, children_home: Path
) -> None:
    from coordinator_core.ops import engine_children

    (tmp_path / "sleeper.py").write_text("import time\ntime.sleep(120)\n", encoding="utf-8")
    assert detached_spawn.spawn_detached(str(tmp_path), "sleeper.py", record_owner="own-1") is True
    entries = engine_children._read_entries(engine_children.ledger_path("own-1"))
    pids = [e["pid"] for e in entries]
    try:
        assert len(pids) == 1 and engine_children._alive(pids[0])
        result = engine_children.reap_owner("own-1")
        assert [r["pid"] for r in result["reaped"]] == pids
        deadline = time.time() + 10
        while engine_children._alive(pids[0]) and time.time() < deadline:
            time.sleep(0.05)
        assert not engine_children._alive(pids[0])
    finally:
        _kill_pids(pids)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group reap")
def test_reap_reports_a_live_child_it_may_not_signal_as_skipped(
    children_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops import engine_children

    def refuse(pgid, sig):
        if sig == engine_children.signal.SIGKILL:
            raise PermissionError(1, "Operation not permitted")

    pid = os.getpid()
    monkeypatch.setattr(engine_children.os, "killpg", refuse)
    engine_children._append_line(
        engine_children.ledger_path("own-eperm"),
        {"pid": pid, "birth": engine_children.process_birth(pid), "pgid": pid},
    )

    result = engine_children.reap_owner("own-eperm")

    assert result["reaped"] == []
    assert [s["pid"] for s in result["skipped"]] == [pid]


def test_a_ledger_refusal_still_spawns_and_logs_the_unrecorded_child(
    repo_root: str, existing_script: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops import engine_children

    def refuse(owner):
        raise engine_children.EngineChildrenUnavailable("settings-home key 'engine-children' unresolvable")

    monkeypatch.setattr(engine_children, "ledger_path", refuse)
    with mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
        assert detached_spawn.spawn_detached(repo_root, existing_script, record_owner="own-2") is True
    assert mock_popen.call_count == 1
    log = detached_spawn.housekeeping_failures_log_path(repo_root).read_text(encoding="utf-8")
    assert "spawned but not recorded" in log and "engine-children" in log


def test_a_failing_recorded_spawn_never_raises(repo_root: str, existing_script: str, children_home: Path) -> None:
    with mock.patch.object(detached_spawn.subprocess, "Popen", side_effect=OSError("boom")):
        assert detached_spawn.spawn_detached(repo_root, existing_script, record_owner="own-3") is False


def test_record_child_failure_exit_code(repo_root: str) -> None:
    detached_spawn.record_child_failure(repo_root, "/some/child.py", exit_code=2)

    log_path = detached_spawn.housekeeping_failures_log_path(repo_root)
    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert "CHILD FAILED" in lines[0]
    assert "SPAWN FAILED" not in lines[0]
    assert "script=%s" % (os.path.abspath("/some/child.py"),) in lines[0]
    assert "non-zero exit 2" in lines[0]


def test_record_child_failure_exception(repo_root: str) -> None:
    detached_spawn.record_child_failure(
        repo_root, "/some/child.py", exc=RuntimeError("kaboom")
    )

    log_path = detached_spawn.housekeeping_failures_log_path(repo_root)
    line = log_path.read_text(encoding="utf-8").splitlines()[0]
    assert "CHILD FAILED" in line
    assert "RuntimeError: kaboom" in line


def test_record_child_failure_noop_when_clean(repo_root: str) -> None:
    detached_spawn.record_child_failure(repo_root, "/some/child.py")
    detached_spawn.record_child_failure(repo_root, "/some/child.py", exit_code=0)

    log_path = detached_spawn.housekeeping_failures_log_path(repo_root)
    assert not log_path.exists()


def test_record_child_failure_never_raises_on_unwritable_log(
    repo_root: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom_mkdir(*a, **k):
        raise OSError("no space left on device")

    monkeypatch.setattr(detached_spawn.Path, "mkdir", _boom_mkdir)
    detached_spawn.record_child_failure(repo_root, "/some/child.py", exit_code=1)  # must not raise


# ---------------------------------------------------------------------------
# C17b: read_failures_log / clear_failures_log
# ---------------------------------------------------------------------------


def test_read_failures_log_is_non_destructive(repo_root: str) -> None:
    detached_spawn.record_child_failure(repo_root, "/x.py", exit_code=1)

    content = detached_spawn.read_failures_log(repo_root)
    assert "CHILD FAILED" in content

    # A second peek sees the identical content -- the log was not consumed.
    assert detached_spawn.read_failures_log(repo_root) == content


def test_read_failures_log_missing_file_returns_empty(repo_root: str) -> None:
    assert detached_spawn.read_failures_log(repo_root) == ""


def test_clear_failures_log_truncates(repo_root: str) -> None:
    detached_spawn.record_child_failure(repo_root, "/x.py", exit_code=1)
    assert detached_spawn.read_failures_log(repo_root) != ""

    detached_spawn.clear_failures_log(repo_root)

    assert detached_spawn.read_failures_log(repo_root) == ""


def test_clear_failures_log_missing_file_never_raises(repo_root: str) -> None:
    detached_spawn.clear_failures_log(repo_root)  # must not raise on an absent log


# ---------------------------------------------------------------------------
# drain-then-retain: clear_failures_log appends to the archive before truncating
# ---------------------------------------------------------------------------


def test_clear_appends_content_to_archive_and_empties_live_log(repo_root: str) -> None:
    detached_spawn.record_child_failure(repo_root, "/x.py", exit_code=1)
    live_content = detached_spawn.read_failures_log(repo_root)

    detached_spawn.clear_failures_log(repo_root)

    assert detached_spawn.read_failures_log(repo_root) == ""
    archive_path = detached_spawn.housekeeping_failures_archive_path(repo_root)
    assert archive_path == Path(repo_root, "state", "housekeeping-failures.archive.log")
    archive_content = archive_path.read_text(encoding="utf-8")
    assert live_content.strip() in archive_content


def test_clear_archive_block_has_drained_header(repo_root: str) -> None:
    detached_spawn.record_child_failure(repo_root, "/x.py", exit_code=1)

    detached_spawn.clear_failures_log(repo_root)

    archive_path = detached_spawn.housekeeping_failures_archive_path(repo_root)
    archive_content = archive_path.read_text(encoding="utf-8")
    assert "--- drained " in archive_content
    assert archive_content.startswith("--- drained ")


def test_clear_twice_accumulates_both_records_in_archive(repo_root: str) -> None:
    detached_spawn.record_child_failure(repo_root, "/first.py", exit_code=1)
    detached_spawn.clear_failures_log(repo_root)

    detached_spawn.record_child_failure(repo_root, "/second.py", exit_code=2)
    detached_spawn.clear_failures_log(repo_root)

    archive_path = detached_spawn.housekeeping_failures_archive_path(repo_root)
    archive_content = archive_path.read_text(encoding="utf-8")
    assert archive_content.count("--- drained ") == 2
    assert "first.py" in archive_content
    assert "second.py" in archive_content


def test_clear_empty_or_whitespace_log_writes_nothing_to_archive(repo_root: str) -> None:
    log_path = detached_spawn.housekeeping_failures_log_path(repo_root)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("   \n\n  ", encoding="utf-8")

    detached_spawn.clear_failures_log(repo_root)

    archive_path = detached_spawn.housekeeping_failures_archive_path(repo_root)
    assert not archive_path.exists()
    assert detached_spawn.read_failures_log(repo_root) == ""


def test_clear_missing_live_log_does_not_raise_and_no_archive_written(repo_root: str) -> None:
    detached_spawn.clear_failures_log(repo_root)  # must not raise

    archive_path = detached_spawn.housekeeping_failures_archive_path(repo_root)
    assert not archive_path.exists()


def test_archive_cap_trims_and_always_starts_on_a_drained_header(
    repo_root: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(detached_spawn, "_FAILURES_ARCHIVE_MAX_BYTES", 200)

    for i in range(10):
        detached_spawn.record_child_failure(repo_root, f"/script{i}.py", exit_code=1)
        detached_spawn.clear_failures_log(repo_root)

    archive_path = detached_spawn.housekeeping_failures_archive_path(repo_root)
    archive_content = archive_path.read_text(encoding="utf-8")
    assert len(archive_content.encode("utf-8")) <= 200 + len("--- drained YYYY-MM-DDTHH:MM:SSZ ---\n") + 200
    assert archive_content.startswith("--- drained ")
    # No mid-record fragment: the content up to the first header boundary is
    # itself a complete header line.
    first_line = archive_content.splitlines()[0]
    assert first_line.startswith("--- drained ") and first_line.endswith("---")


def test_clear_never_raises_when_archive_path_is_a_directory(repo_root: str) -> None:
    detached_spawn.record_child_failure(repo_root, "/x.py", exit_code=1)
    assert detached_spawn.read_failures_log(repo_root) != ""

    archive_path = detached_spawn.housekeeping_failures_archive_path(repo_root)
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    archive_path.mkdir()  # archive path itself is a directory -> unwritable as a file

    detached_spawn.clear_failures_log(repo_root)  # must not raise

    assert detached_spawn.read_failures_log(repo_root) == ""


# ---------------------------------------------------------------------------
# Per-reader delivery: the shared log is not a lottery
# ---------------------------------------------------------------------------


class TestPerReaderDelivery:
    """~50 sessions read one shared failures log. Clearing it on delivery meant
    the first session to regenerate its orientation cache consumed every record
    and the other ~49 never saw them -- surfacing was a lottery, and a record was
    almost always cleared by a session other than the one that would display it.
    """

    def _log(self, root, text):
        path = detached_spawn.housekeeping_failures_log_path(str(root))
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(text)

    def test_every_reader_sees_every_record(self, tmp_path):
        self._log(tmp_path, "[t] SPAWN FAILED one\n")
        for reader in ("sid-a", "sid-b", "sid-c"):
            seen = detached_spawn.read_failures_log(str(tmp_path), cursor_key=reader)
            assert "one" in seen, (
                f"{reader} never saw a record another reader had already consumed"
            )
            detached_spawn.advance_failures_cursor(str(tmp_path), reader)

    def test_delivery_is_once_per_reader(self, tmp_path):
        self._log(tmp_path, "[t] SPAWN FAILED one\n")
        assert "one" in detached_spawn.read_failures_log(str(tmp_path), cursor_key="sid-a")
        detached_spawn.advance_failures_cursor(str(tmp_path), "sid-a")
        assert detached_spawn.read_failures_log(str(tmp_path), cursor_key="sid-a") == ""

        self._log(tmp_path, "[t] SPAWN FAILED two\n")
        fresh = detached_spawn.read_failures_log(str(tmp_path), cursor_key="sid-a")
        assert "two" in fresh
        assert "one" not in fresh

    def test_reading_never_mutates_the_shared_log(self, tmp_path):
        self._log(tmp_path, "[t] SPAWN FAILED one\n")
        log = detached_spawn.housekeeping_failures_log_path(str(tmp_path))
        before = log.read_text(encoding="utf-8")
        detached_spawn.read_failures_log(str(tmp_path), cursor_key="sid-a")
        detached_spawn.advance_failures_cursor(str(tmp_path), "sid-a")
        assert log.read_text(encoding="utf-8") == before

    def test_a_trimmed_log_restarts_rather_than_delivering_nothing(self, tmp_path):
        """Over-delivering a record is arguable to a reader; a vanished one is
        arguable to no one."""
        self._log(tmp_path, "[t] SPAWN FAILED one\n" * 40)
        detached_spawn.read_failures_log(str(tmp_path), cursor_key="sid-a")
        detached_spawn.advance_failures_cursor(str(tmp_path), "sid-a")

        detached_spawn.clear_failures_log(str(tmp_path))
        self._log(tmp_path, "[t] SPAWN FAILED post-trim\n")
        assert "post-trim" in detached_spawn.read_failures_log(
            str(tmp_path), cursor_key="sid-a"
        )

    def test_uncursored_read_still_returns_everything(self, tmp_path):
        """The --check dry-run path passes no cursor and must stay unchanged."""
        self._log(tmp_path, "[t] SPAWN FAILED one\n")
        assert "one" in detached_spawn.read_failures_log(str(tmp_path))
        assert "one" in detached_spawn.read_failures_log(str(tmp_path))

    def test_trim_is_a_noop_under_the_cap(self, tmp_path):
        self._log(tmp_path, "[t] SPAWN FAILED one\n")
        detached_spawn.trim_failures_log(str(tmp_path))
        log = detached_spawn.housekeeping_failures_log_path(str(tmp_path))
        assert "one" in log.read_text(encoding="utf-8")

    def test_trim_empties_the_log_past_the_cap(self, tmp_path):
        bulk = "[t] SPAWN FAILED bulk\n" * (detached_spawn._FAILURES_LOG_MAX_BYTES // 20 + 100)
        self._log(tmp_path, bulk)
        detached_spawn.trim_failures_log(str(tmp_path))

        log = detached_spawn.housekeeping_failures_log_path(str(tmp_path))
        assert log.read_text(encoding="utf-8") == ""
        archive = detached_spawn.housekeeping_failures_archive_path(str(tmp_path))
        assert "bulk" in archive.read_text(encoding="utf-8", errors="replace"), (
            "retention must survive the trim -- a drain without history answers "
            "no failure-rate question"
        )


class TestDarwinBackgroundWarmBootstrap:
    def _warm_script(self, tmp_path: Path) -> Path:
        warm = tmp_path / "coordinator_core" / "warm"
        warm.mkdir(parents=True, exist_ok=True)
        script = warm / "server.py"
        script.write_text("# warm placeholder\n", encoding="utf-8")
        return script

    def test_warm_spawn_in_non_graphic_darwin_session_wraps_launchctl_asuser(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        script = self._warm_script(tmp_path)
        monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", str(tmp_path / "rt"))
        monkeypatch.setattr(detached_spawn, "_darwin_lacks_graphic_session", lambda: True)
        monkeypatch.setattr(detached_spawn, "_darwin_launchctl_exe", lambda: "/bin/launchctl")
        monkeypatch.setattr(detached_spawn.os, "getuid", lambda: 501, raising=False)

        with mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
            ok = detached_spawn.spawn_detached(str(tmp_path), str(script), ["--flag"], site_free=True)

        assert ok is True
        argv = mock_popen.call_args[0][0]
        assert argv[:3] == ["/bin/launchctl", "asuser", "501"]
        assert argv[3:] == [detached_spawn._resolve_python_exe(), "-S", str(script), "--flag"]

    def test_aqua_or_non_warm_spawn_never_wraps_launchctl(
        self, tmp_path: Path, existing_script: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        script = self._warm_script(tmp_path)
        monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", str(tmp_path / "rt"))
        monkeypatch.setattr(detached_spawn, "_darwin_launchctl_exe", lambda: "/bin/launchctl")
        monkeypatch.setattr(detached_spawn, "_darwin_lacks_graphic_session", lambda: False)
        with mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
            assert detached_spawn.spawn_detached(str(tmp_path), str(script))
            assert mock_popen.call_args[0][0][0] == detached_spawn._resolve_python_exe()

        monkeypatch.setattr(detached_spawn, "_darwin_lacks_graphic_session", lambda: True)
        with mock.patch.object(detached_spawn.subprocess, "Popen") as mock_popen:
            assert detached_spawn.spawn_detached(str(tmp_path), existing_script)
            assert mock_popen.call_args[0][0][0] == detached_spawn._resolve_python_exe()

    @pytest.mark.skipif(os.sys.platform != "darwin", reason="macOS launchctl asuser integration check")
    def test_darwin_launchctl_asuser_executes_warm_child_preserving_cwd_and_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        warm = tmp_path / "coordinator_core" / "warm"
        warm.mkdir(parents=True, exist_ok=True)
        marker = tmp_path / "asuser-marker.txt"
        probe = warm / "probe.py"
        probe.write_text(
            "import os, sys\n"
            "open(sys.argv[1], 'w').write(f\"{os.getcwd()}|{os.environ.get('WARM_PROBE_TOKEN')}\")\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", str(tmp_path / "rt"))
        monkeypatch.setattr(detached_spawn, "_darwin_lacks_graphic_session", lambda: True)
        real_popen = subprocess.Popen
        procs: list = []
        with mock.patch.object(
            detached_spawn.subprocess, "Popen", side_effect=lambda *a, **k: procs.append(real_popen(*a, **k)) or procs[-1]
        ):
            assert detached_spawn.spawn_detached(
                str(tmp_path), str(probe), [str(marker)], env_extra={"WARM_PROBE_TOKEN": "aqua-ok"}
            )
        assert procs[0].wait(timeout=15) == 0
        assert marker.read_text(encoding="utf-8") == f"{os.path.realpath(tmp_path)}|aqua-ok" or (
            marker.read_text(encoding="utf-8") == f"{tmp_path}|aqua-ok"
        )
