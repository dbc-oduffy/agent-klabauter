"""door.c names the warm pipe by the engine OWNER's SID, read in `election.engine_owner_sid`'s order
(settings-home `bin/` record, then the engine checkout's, else the caller), so a client running as
another user -- the codex sandbox SID -- dials the owner's pipe. A caller that is not that user
starts nothing, and neither does its cold child.

Each leg runs the real image against a stub pipe server named for a given SID.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path

import pytest

from coordinator_core.warm import election, skew
from coordinator_core.warm.door import build as door_build
from coordinator_core.warm.tests.door_test_support import (
    FALLBACK_EXIT,
    FALLBACK_MARKER,
    WINDOWS_ONLY,
    ReplyingServer,
    door_under_default_name,
    make_stub_engine_root,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.warm_tier]

_FOREIGN_SID = "S-1-5-21-111111111-222222222-333333333-1006"
_PONG = (
    '{"jsonrpc":"2.0","id":1,"result":'
    '{"stdout":"pong\\n","stderr":"","exit_code":0}}\n'
).encode("utf-8")
_OTHER_SID = "S-1-5-21-9-9-9-1001"
_HOME_NAME = ".agent-coordinator-settings"
_SWITCHES = ("COORDINATOR_WARM_SERVER_AUTOSTART", "COORDINATOR_WARM_LISTENER_AUTOSTART")


@pytest.fixture(autouse=True)
def _private_settings_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", str(tmp_path / "runtime"))
    for name in _SWITCHES:
        monkeypatch.delenv(name, raising=False)


def _pipe_for(root: Path, sid: str) -> str:
    return election.pipe_name(skew.compute_client_token(root), engine_clone=root, user_sid=sid)


def _write_checkout_record(root: Path, record: str) -> None:
    path = election.owner_sid_record_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(record, encoding="utf-8")


def _write_record_in(directory: Path, record: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / door_build.OWNER_SID_SIDECAR_FILENAME).write_text(record, encoding="utf-8")


def _door(
    root: Path, record: str | None, exe_dir: Path | None = None, args: tuple = ("ping",),
    env_extra: dict | None = None,
) -> subprocess.CompletedProcess:
    """Run the door over `root`, `record` written as that checkout's owner-SID record."""
    exe_dir = exe_dir or root
    exe_dir.mkdir(parents=True, exist_ok=True)
    exe = door_under_default_name(exe_dir)
    if record is not None:
        _write_checkout_record(root, record)
    env = dict(os.environ)
    env["COORDINATOR_DOOR_ENGINE_ROOT"] = str(root)
    env.update(env_extra or {})
    return subprocess.run(
        [str(exe), *args], input="{}", capture_output=True, text=True, env=env, timeout=60,
        cwd=str(root), **no_console_creationflags(),
    )


def _release(pipe: str) -> None:
    """Connect and disconnect, so a server thread blocked in ConnectNamedPipe returns."""
    import _winapi

    access = _winapi.GENERIC_READ | _winapi.GENERIC_WRITE
    _winapi.CloseHandle(
        _winapi.CreateFile(pipe, access, 0, _winapi.NULL, _winapi.OPEN_EXISTING, 0, _winapi.NULL)
    )


def _run_against(pipe: str, root: Path, record: str | None, **kwargs) -> tuple:
    server = ReplyingServer(pipe, _PONG)
    try:
        proc = _door(root, record, **kwargs)
    finally:
        # A handle close alone would not release a server thread the door never dialled.
        if not server.request:
            _release(pipe)
        server.close()
    return proc, server.request


@WINDOWS_ONLY
def test_door_dials_the_pipe_named_by_the_owner_sid_record(tmp_path: Path) -> None:
    root = make_stub_engine_root(tmp_path)
    proc, request = _run_against(_pipe_for(root, _FOREIGN_SID), root, _FOREIGN_SID + "\n")

    assert json.loads(request.decode("utf-8").strip())["method"] == "invoke.from_argv"
    assert proc.returncode == 0
    assert proc.stdout == "pong\n"


@WINDOWS_ONLY
def test_door_without_a_record_does_not_reach_a_foreign_sid_pipe(tmp_path: Path) -> None:
    root = make_stub_engine_root(tmp_path)
    proc, request = _run_against(_pipe_for(root, _FOREIGN_SID), root, None)

    assert request == b""
    assert FALLBACK_MARKER in proc.stdout
    assert proc.returncode == FALLBACK_EXIT


@WINDOWS_ONLY
def test_a_record_beside_an_exe_outside_a_settings_home_is_ignored(tmp_path: Path) -> None:
    root = make_stub_engine_root(tmp_path)
    _write_record_in(root, _FOREIGN_SID + "\n")
    proc, _ = _run_against(_pipe_for(root, election.current_user_sid()), root, None)

    assert proc.stdout == "pong\n"


@WINDOWS_ONLY
@pytest.mark.parametrize("record", ["not-a-sid\n", "S-1-5-21-1;calc\n", "S-1-\n", "   \n"])
def test_malformed_record_falls_back_to_the_callers_own_sid(tmp_path: Path, record: str) -> None:
    root = make_stub_engine_root(tmp_path)
    proc, _ = _run_against(_pipe_for(root, election.current_user_sid()), root, record)

    assert proc.returncode == 0
    assert proc.stdout == "pong\n"


@WINDOWS_ONLY
@pytest.mark.parametrize("checkout", [None, _FOREIGN_SID, _OTHER_SID, "S-1-"],
                         ids=["checkout-absent", "checkout-foreign", "checkout-other", "checkout-malformed"])
@pytest.mark.parametrize("installed", [None, _FOREIGN_SID, "S-1-"],
                         ids=["installed-absent", "installed-foreign", "installed-malformed"])
def test_installed_door_dials_the_pipe_the_engine_names(
    tmp_path: Path, installed: str | None, checkout: str | None
) -> None:
    root = make_stub_engine_root(tmp_path)
    if checkout is not None:
        _write_checkout_record(root, checkout + "\n")
    beside = election.installed_owner_sid_record_path().parent
    if installed is not None:
        _write_record_in(beside, installed + "\n")

    pipe = election.pipe_name(skew.compute_client_token(root), engine_clone=root)
    proc, request = _run_against(pipe, root, None, exe_dir=beside)

    assert request
    assert proc.stdout == "pong\n"


@WINDOWS_ONLY
@pytest.mark.parametrize("environment", ["another-home", "refused-home"])
def test_the_owners_installed_door_still_dials_the_owners_pipe(tmp_path: Path, environment: str) -> None:
    root = make_stub_engine_root(tmp_path)
    beside = tmp_path / "owner" / _HOME_NAME / "bin"
    _write_record_in(beside, _FOREIGN_SID + "\n")
    home = str(tmp_path / "someone-elses") if environment == "another-home" else "relative-home"

    proc, _ = _run_against(
        _pipe_for(root, _FOREIGN_SID), root, None, exe_dir=beside,
        env_extra={"COORDINATOR_SETTINGS_HOME": home},
    )

    assert proc.stdout == "pong\n"


@WINDOWS_ONLY
@pytest.mark.parametrize(
    "override, claude_home, holds",
    [
        ("relative-home", None, "relative-home"),
        ("   ", "{root}/base", "base/" + _HOME_NAME),
        ("", "{root}/x/.claude", "x/.claude/" + _HOME_NAME),
        ("", "rel", "rel/" + _HOME_NAME),
    ],
    ids=["relative-override", "blank-override", "dot-claude", "relative-claude-home"],
)
def test_a_home_the_engine_refuses_supplies_no_record(
    tmp_path: Path, override: str, claude_home: str | None, holds: str
) -> None:
    root = make_stub_engine_root(tmp_path)
    _write_record_in(root / holds / "bin", _FOREIGN_SID + "\n")
    env = {"COORDINATOR_SETTINGS_HOME": override}
    if claude_home is not None:
        env["CLAUDE_HOME"] = claude_home.replace("{root}", str(root))

    proc, _ = _run_against(_pipe_for(root, election.current_user_sid()), root, None, env_extra=env)

    assert proc.stdout == "pong\n"


def _report_switches(root: Path) -> None:
    (root / "coordinator" / "bin" / "coordinator-invoke.py").write_text(
        "import os\n"
        f"print({FALLBACK_MARKER!r})\n"
        f"print('switches', *[os.environ.get(n) for n in {_SWITCHES!r}])\n"
        f"raise SystemExit({FALLBACK_EXIT})\n",
        encoding="utf-8",
    )


def _boot_stamps(tmp_path: Path) -> list:
    return list((tmp_path / "runtime").rglob("warm.json.boot.lock"))


@WINDOWS_ONLY
@pytest.mark.parametrize("args", [("ping",), ("ping", "--params-file", "-")], ids=["connect-miss", "params-on-stdin"])
def test_a_non_owner_starts_nothing_and_neither_does_its_cold_child(tmp_path: Path, args: tuple) -> None:
    root = make_stub_engine_root(tmp_path)
    _report_switches(root)

    proc = _door(root, _FOREIGN_SID + "\n", args=args)

    assert "switches 0 0" in proc.stdout, proc.stdout + proc.stderr
    assert proc.returncode == FALLBACK_EXIT
    assert _boot_stamps(tmp_path) == []


def _degrade_rows(tmp_path: Path) -> list:
    return [
        json.loads(line)
        for path in (tmp_path / "runtime").rglob("degrade.jsonl")
        for line in path.read_text(encoding="utf-8").splitlines()
    ]


@WINDOWS_ONLY
def test_a_refused_door_says_why_on_stderr_and_logs_it_once(tmp_path: Path) -> None:
    root = make_stub_engine_root(tmp_path)
    record = str(election.owner_sid_record_path(root))

    for _ in range(2):
        proc = _door(root, _FOREIGN_SID + "\n")
        said = [line for line in proc.stderr.splitlines() if "warm engine not started" in line]
        assert len(said) == 1 and _FOREIGN_SID in said[0] and record in said[0]

    rows = _degrade_rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["kind"] == "cold_run" and record in rows[0]["cause"]


@WINDOWS_ONLY
def test_a_refused_hook_door_stays_quiet_and_logs_it_once(tmp_path: Path) -> None:
    root = make_stub_engine_root(tmp_path)
    for _ in range(2):
        proc = _door(root, _FOREIGN_SID + "\n", env_extra={"COORDINATOR_DOOR_STDIN_MODE": "hook"})
        assert "warm engine not started" not in proc.stderr
    assert len([r for r in _degrade_rows(tmp_path) if r["cause"].startswith("not_engine_owner")]) == 1


def _door_reading_a_foreign_owner(tmp_path: Path) -> Path:
    """door.c compiled so that the pipe's owner reads as `_OTHER_SID`: this account
    cannot make a pipe another account owns. The comparison itself is unchanged."""
    try:
        kind, compiler = door_build._find_compiler(None)
    except SystemExit as exc:
        pytest.skip(str(exc))
    source = door_build._render(door_build._SOURCE.read_text(encoding="utf-8"))
    seam = "!ConvertSidToStringSidW(owner, &text)) {"
    assert source.count(seam) == 1
    source = source.replace(seam, f'!ConvertStringSidToSidW(L"{_OTHER_SID}", &owner) || {seam}')
    generated = tmp_path / "door_foreign.c"
    generated.write_text(source, encoding="utf-8", newline="\n")
    exe = tmp_path / "door_foreign.exe"
    door_build._compile(kind, compiler, generated, exe)
    return exe


@WINDOWS_ONLY
def test_a_door_starts_nothing_while_another_account_holds_the_pipe_name(tmp_path: Path) -> None:
    root = make_stub_engine_root(tmp_path)
    own = election.current_user_sid()
    (root / "coordinator-invoke.exe").write_bytes(_door_reading_a_foreign_owner(tmp_path).read_bytes())

    for _ in range(2):
        server = ReplyingServer(_pipe_for(root, own), _PONG)
        try:
            proc = _door(root, own + "\n")
            server._thread.join(5)  # ends once the door has connected and hung up
            assert not server._thread.is_alive()
        finally:
            server.close()
        assert server.request == b""
        assert FALLBACK_MARKER in proc.stdout
        assert _OTHER_SID in proc.stderr and own in proc.stderr
    assert _boot_stamps(tmp_path) == []

    rows = _degrade_rows(tmp_path)
    assert len(rows) == 1 and rows[0]["cause"].startswith("foreign_pipe_owner: ")
    assert _OTHER_SID in rows[0]["cause"] and str(election.owner_sid_record_path(root)) in rows[0]["cause"]


def test_door_c_opens_and_trusts_like_the_python_client() -> None:
    from coordinator_core.warm import client

    source = (Path(door_build.__file__).parent / "door.c").read_text(encoding="utf-8")
    assert "#define DOOR_PIPE_ACCESS (FILE_GENERIC_READ | FILE_WRITE_DATA | FILE_WRITE_ATTRIBUTES)" in source
    assert client._PIPE_OPEN_ACCESS == 0x120089 | 0x2 | 0x100
    assert "SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION)" in source
    assert f'wcscmp(owner, L"{client._ADMINISTRATORS_SID}") == 0' in source
    assert "CreateFileW(pipe_name, GENERIC_READ" not in source


@WINDOWS_ONLY
@pytest.mark.parametrize("args", [("ping",), ("ping", "--params-file", "-")], ids=["connect-miss", "params-on-stdin"])
def test_an_owners_cold_child_keeps_both_autostarts(tmp_path: Path, args: tuple) -> None:
    root = make_stub_engine_root(tmp_path)
    _report_switches(root)

    proc = _door(root, None, args=args)

    assert "switches None None" in proc.stdout, proc.stdout + proc.stderr
    assert len(_boot_stamps(tmp_path)) == (1 if args == ("ping",) else 0)


class _ServingElectedPipe(ReplyingServer):
    """`ReplyingServer` over a pipe handle the engine's own election already holds."""

    def __init__(self, handle: int, reply: bytes) -> None:
        import _winapi

        self._winapi = _winapi
        self._handle = handle
        self._reply = reply
        self.request = b""
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()


@WINDOWS_ONLY
def test_door_gets_its_reply_over_the_pipe_the_server_elected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.warm import server as warm_server

    root = make_stub_engine_root(tmp_path)
    _write_checkout_record(root, _FOREIGN_SID + "\n")
    with monkeypatch.context() as owner:
        owner.setattr(election, "current_user_sid", lambda: _FOREIGN_SID)
        elected = warm_server._elect_windows_pipe(root, skew.compute_client_token(root))
    server = _ServingElectedPipe(elected.first_handle, _PONG)
    try:
        proc = _door(root, None)
    finally:
        if not server.request:
            _release(elected.endpoint)
        server.close()

    assert f".{_FOREIGN_SID}." in elected.endpoint
    assert proc.returncode == 0
    assert proc.stdout == "pong\n"


def test_door_c_reads_the_record_the_python_side_writes() -> None:
    source = (Path(door_build.__file__).parent / "door.c").read_text(encoding="utf-8")
    assert f'#define OWNER_SID_SIDECAR_FILENAME L"{election.OWNER_SID_RECORD_NAME}"' in source
    assert "wchar_t *sid_w = owner_sid_w(engine_root_w);" in source


@WINDOWS_ONLY
def test_door_reading_the_record_adds_no_child_process_and_stays_cheap(tmp_path: Path) -> None:
    import psutil

    root = make_stub_engine_root(tmp_path)
    _write_checkout_record(root, _FOREIGN_SID + "\n")
    server = ReplyingServer(_pipe_for(root, _FOREIGN_SID), _PONG)
    exe = door_under_default_name(root)
    env = dict(os.environ)
    env["COORDINATOR_DOOR_ENGINE_ROOT"] = str(root)
    try:
        proc = psutil.Popen(
            [str(exe), "ping"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
            cwd=str(root), **no_console_creationflags(),
        )
        children = []
        cpu_secs = 0.0
        while proc.poll() is None:
            try:
                children.extend(c.name() for c in proc.children(recursive=True))
                times = proc.cpu_times()
                cpu_secs = times.user + times.system
            except psutil.NoSuchProcess:
                break
        out, _ = proc.communicate(timeout=60)
    finally:
        server.close()

    assert out == b"pong\n"
    assert [c for c in children if c.lower() != "conhost.exe"] == []
    assert cpu_secs < 0.2
