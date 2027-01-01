"""Every party that names a warm pipe resolves the owner-SID records the same way (installed door's
first, then the checkout's), and no record reaches a pipe's DACL.

Records live in a throwaway settings home and checkout; no test touches a real record.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Optional

import pytest

from coordinator_core.warm import client, election, server, skew, supervisor

pytestmark = pytest.mark.skipif(
    election.sys.platform != "win32", reason="the owner-SID record is a Windows pipe-name input"
)

_OWNER = "S-1-5-21-111111111-222222222-333333333-1006"
_BIN = Path(__file__).resolve().parents[3] / "coordinator" / "bin"
_BRIDGES = ("coordinator-host-session.py", "coordinator-external-session.py")
_FAKE_HANDLE = 0x1234

#: record bytes (None = no record) -> the SID that must name the pipe (None = the caller's own)
_RECORDS = {
    "well-formed": (f"{_OWNER}\n".encode(), _OWNER),
    "crlf-and-blanks": (f"{_OWNER} \t\r\n".encode(), _OWNER),
    "no-record": (None, None),
    "bare-prefix": (b"S-1-\n", None),
    "text-after-sid": (b"S-1-5-21-1;calc\n", None),
    "letter-in-sid": (b"S-1-5S5\n", None),
    "leading-blank": (f" {_OWNER}\n".encode(), None),
    "blank": (b"   \n", None),
    "undecodable": (b"\xff\xfe\x00S", None),
    "longest-accepted": (b"S-1-" + b"1" * 251, "S-1-" + "1" * 251),
    "over-long": (b"S-1-" + b"1" * 252, None),
    "oversized-file": (_OWNER.encode() + b" " * 4096, None),
}


_OTHER = "S-1-5-21-9-9-9-1001"


@pytest.fixture(autouse=True)
def _private_settings_home(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _install_record(record: Optional[bytes]) -> None:
    path = election.installed_owner_sid_record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if record is not None:
        path.write_bytes(record)


def _checkout(tmp_path: Path, record: Optional[bytes]) -> Path:
    root = tmp_path / "engine"
    (root / "coordinator_core" / "warm" / "door").mkdir(parents=True)
    (root / "coordinator_core" / "_engine_stamp").write_bytes(b"test-stamp\n")
    (root / "coordinator_core" / "_engine_source_head").write_bytes(b"sha:feedface\n")
    if record is not None:
        election.owner_sid_record_path(root).write_bytes(record)
    return root.resolve()


def _sid_in(name: str) -> str:
    return name[len("\\\\.\\pipe\\coordinator-core."):].split(".")[0]


def _bridge(filename: str):
    spec = importlib.util.spec_from_file_location(filename.replace("-", "_")[:-3] + "_sid", _BIN / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _PipeSpy:
    """Records each pipe name created and each SID a descriptor was built from."""

    def __init__(self, monkeypatch) -> None:
        import _winapi

        self.names: list[str] = []
        self.dacl_sids: list[str] = []
        self.refuse = True
        build = election._build_security_attributes

        def _create(name, *_args):
            self.names.append(name)
            if self.refuse:
                raise OSError("stub: no pipe is created")
            return _FAKE_HANDLE

        real_sid = election.current_user_sid()

        def _spy_build(sid):
            self.dacl_sids.append(sid)
            return build(real_sid)  # a made-up SID need not form a descriptor; no pipe is created

        monkeypatch.setattr(_winapi, "CreateNamedPipe", _create)
        monkeypatch.setattr(election, "_build_security_attributes", _spy_build)


def test_record_name_and_path(tmp_path: Path) -> None:
    assert election.OWNER_SID_RECORD_NAME == "door.owner-sid.txt"
    assert election.owner_sid_record_path(tmp_path) == (
        tmp_path / "coordinator_core" / "warm" / "door" / "door.owner-sid.txt"
    )


def test_installed_record_path_is_in_the_settings_home_bin(tmp_path: Path) -> None:
    assert election.installed_owner_sid_record_path() == (
        tmp_path / "settings-home" / "bin" / "door.owner-sid.txt"
    )


def _assert_every_endpoint(root: Path, monkeypatch, want: str) -> None:
    token = skew.compute_client_token(root)
    monkeypatch.setattr(election, "_default_engine_clone", lambda: root)

    assert election.engine_owner_sid(root) == want
    named = {
        "pipe_name": election.pipe_name(token, engine_clone=root),
        "pipe_name-default-clone": election.pipe_name(token),
        "client": client._cli_pipe_name(root),
    }
    for filename in _BRIDGES:
        named[filename] = _bridge(filename)._endpoint(root, token)

    spy = _PipeSpy(monkeypatch)
    # Only the owner elects, so this process stands in for the owner from here on.
    monkeypatch.setattr(election, "current_user_sid", lambda: want)
    spy.refuse = False
    elected = server._elect_windows_pipe(root, token)
    named["server"] = elected.endpoint
    assert elected.identity == want
    spy.refuse = True
    assert server._bind_token_skew_alias_pipe(root, "legacy", token, elected.identity) is None
    named["alias"] = spy.names[-1]
    with pytest.raises(OSError, match="stub"):
        supervisor._elect_supervisor_slot(root)
    named["supervisor"] = spy.names[-1]

    assert {key: _sid_in(name) for key, name in named.items()} == dict.fromkeys(named, want)
    assert spy.dacl_sids == [want, want, want]


@pytest.mark.parametrize("where", ["checkout", "installed"])
@pytest.mark.parametrize("record, expected", _RECORDS.values(), ids=_RECORDS.keys())
def test_every_endpoint_gives_one_answer_for_the_sid(
    tmp_path: Path, monkeypatch, where: str, record: Optional[bytes], expected: Optional[str]
) -> None:
    root = _checkout(tmp_path, record if where == "checkout" else None)
    if where == "installed":
        _install_record(record)
    _assert_every_endpoint(root, monkeypatch, expected or election.current_user_sid())


@pytest.mark.parametrize(
    "installed, want",
    [(f"{_OWNER}\n".encode(), _OWNER), (b"S-1-\n", _OTHER), (b"not-a-sid\n", _OTHER)],
    ids=["records-differ-installed-wins", "bare-prefix-installed", "malformed-installed"],
)
def test_the_installed_record_outranks_the_checkouts(
    tmp_path: Path, monkeypatch, installed: bytes, want: str
) -> None:
    root = _checkout(tmp_path, f"{_OTHER}\n".encode())
    _install_record(installed)
    _assert_every_endpoint(root, monkeypatch, want)


@pytest.mark.parametrize("filename", _BRIDGES)
def test_a_bridge_installed_as_a_lone_file_reads_the_installed_record(tmp_path: Path, filename: str) -> None:
    alone = tmp_path / "unimatrix" / filename
    alone.parent.mkdir()
    alone.write_bytes((_BIN / filename).read_bytes())
    _install_record(f"{_OWNER}\n".encode())
    spec = importlib.util.spec_from_file_location("lone_" + filename.replace("-", "_")[:-3], alone)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module._installed_record() == election.installed_owner_sid_record_path()
    assert module._owner_sid(_checkout(tmp_path, None)) == _OWNER


def test_a_relative_settings_home_is_read_by_no_party(tmp_path: Path, monkeypatch) -> None:
    root = _checkout(tmp_path, None)
    record = tmp_path / "relative-home" / "bin" / election.OWNER_SID_RECORD_NAME
    record.parent.mkdir(parents=True)
    record.write_text(_OWNER + "\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", "relative-home")

    read = _every_reader(root)

    assert read == dict.fromkeys(read, election.current_user_sid())


def _every_reader(root: Path) -> dict:
    read = {"engine": election.engine_owner_sid(root), "client": client._cli_owner_sid(root)}
    for filename in _BRIDGES:
        read[filename] = _bridge(filename)._owner_sid(root)
    return read


#: (COORDINATOR_SETTINGS_HOME or None, CLAUDE_HOME or None, directory under tmp holding the record a
#: lenient reader would pick up); "{tmp}" expands to tmp_path.
_REFUSED_HOMES = {
    "override-only-spaces": ("   ", "{tmp}/base", "base/.agent-coordinator-settings"),
    "claude-home-relative": (None, "rel", "rel/.agent-coordinator-settings"),
    "claude-home-relative-override-empty": ("", "rel", "rel/.agent-coordinator-settings"),
    "claude-home-only-spaces": (None, "   ", "user/.agent-coordinator-settings"),
    "claude-home-dot-claude": (None, "{tmp}/x/.claude", "x/.claude/.agent-coordinator-settings"),
}


def _set_homes(tmp_path: Path, monkeypatch, override: Optional[str], claude_home: Optional[str]) -> None:
    for name, value in (("COORDINATOR_SETTINGS_HOME", override), ("CLAUDE_HOME", claude_home)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value.replace("{tmp}", str(tmp_path)))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "user"))
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.chdir(tmp_path)


def _write_record(home: Path) -> None:
    (home / "bin").mkdir(parents=True)
    (home / "bin" / election.OWNER_SID_RECORD_NAME).write_text(_OWNER + "\n", encoding="utf-8")


@pytest.mark.parametrize("override, claude_home, holds", _REFUSED_HOMES.values(), ids=_REFUSED_HOMES.keys())
def test_a_home_the_engine_refuses_supplies_no_installed_record(
    tmp_path: Path, monkeypatch, override: Optional[str], claude_home: Optional[str], holds: str
) -> None:
    root = _checkout(tmp_path, None)
    _write_record(tmp_path / holds)
    _set_homes(tmp_path, monkeypatch, override, claude_home)

    read = _every_reader(root)

    assert read == dict.fromkeys(read, election.current_user_sid())


@pytest.mark.parametrize("claude_home", ["rel", "   ", "{tmp}/x/.claude"], ids=["relative", "spaces", "dot-claude"])
def test_a_valid_override_is_read_whatever_claude_home_holds(tmp_path: Path, monkeypatch, claude_home: str) -> None:
    root = _checkout(tmp_path, None)
    _write_record(tmp_path / "override-home")
    _set_homes(tmp_path, monkeypatch, "{tmp}/override-home", claude_home)

    read = _every_reader(root)

    assert read == dict.fromkeys(read, _OWNER)


def test_a_record_changed_between_two_calls_is_seen(tmp_path: Path) -> None:
    root = _checkout(tmp_path, f"{_OWNER}\n".encode())
    assert _sid_in(election.pipe_name("tok", engine_clone=root)) == _OWNER

    election.owner_sid_record_path(root).write_bytes(b"S-1-5-21-9-9-9-1001\n")

    assert _sid_in(election.pipe_name("tok", engine_clone=root)) == "S-1-5-21-9-9-9-1001"


def test_an_unreadable_record_falls_back_to_the_callers_own_sid(tmp_path: Path) -> None:
    root = _checkout(tmp_path, None)
    election.owner_sid_record_path(root).mkdir()

    assert election.engine_owner_sid(root) == election.current_user_sid()


_ELEVATED = "S-1-5-32-544"
_CALLER = "S-1-5-21-7-7-7-1007"


def _dialers() -> dict:
    return {"client": client, **{filename: _bridge(filename) for filename in _BRIDGES}}


@pytest.mark.parametrize(
    "owner, trusted",
    [(_OWNER, True), (_ELEVATED, True), (_CALLER, True), (_OTHER, False), ("S-1-5-32-545", False), (None, False)],
    ids=["engine-owner", "elevated-engine", "caller", "another-user", "users-group", "unreadable"],
)
def test_every_dialer_trusts_the_same_pipe_owners(owner: Optional[str], trusted: bool) -> None:
    said = {name: m._pipe_owner_trusted(owner, _OWNER, lambda: _CALLER) for name, m in _dialers().items()}
    assert said == dict.fromkeys(said, trusted)


def test_a_pipe_of_another_account_is_no_engine_and_is_sent_nothing(monkeypatch) -> None:
    import _winapi

    name = election.pipe_name("foreign-owner-test", user_sid=_OWNER)
    for dialer, module in _dialers().items():
        handle = election.elect(name)
        try:
            monkeypatch.setattr(module, "_pipe_owner_sid", lambda _handle: _OTHER)
            with pytest.raises(FileNotFoundError, match=_OTHER):
                module._open_owned_pipe(name)
            # The dialer's end is closed, and closed empty.
            with pytest.raises(OSError):
                _winapi.ReadFile(handle, 1)
        finally:
            _winapi.CloseHandle(handle)


@pytest.mark.parametrize("foreign", [True, False], ids=["another-account", "own"])
def test_the_diagnostic_tools_use_the_checked_open(monkeypatch, foreign: bool) -> None:
    import _winapi

    root = _BIN.parents[1]
    tools = {}
    for key, path in (("doctor", root / "bin" / "agent-klabauter-doctor-probe.py"),
                      ("listener", _BIN / "measure-listener-availability.py")):
        spec = importlib.util.spec_from_file_location(f"checked_open_{key}", path)
        tools[key] = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(importlib.util.sys.modules, spec.name, tools[key])
        spec.loader.exec_module(tools[key])
    if foreign:
        monkeypatch.setattr(client, "_pipe_owner_sid", lambda _handle: _OTHER)
    name = election.pipe_name("diagnostic-tools-test", user_sid=_OWNER)

    handle = election.elect(name)
    try:
        assert tools["doctor"]._warm_check_pipe_reachable(name) == (not foreign, False)
    finally:
        _winapi.CloseHandle(handle)

    from coordinator_core.warm.tests.door_test_support import ReplyingServer

    server = ReplyingServer(name, b'{"jsonrpc":"2.0","id":1,"result":{}}\n')
    try:
        said = tools["listener"]._probe_windows(name, b"payload\n", 5.0, client._open_pipe)[:2]
        server._thread.join(5)
    finally:
        server.close()
    assert said == (("down", "no_listener") if foreign else ("up", "answered"))
    assert server.request == (b"" if foreign else b"payload\n")


def test_every_dialer_reads_the_real_owner_and_connects() -> None:
    import _winapi

    name = election.pipe_name("own-pipe-test", user_sid=_OWNER)
    for module in _dialers().values():
        handle = election.elect(name)
        try:
            with module._open_owned_pipe(name) as fh:
                import msvcrt

                owner = module._pipe_owner_sid(msvcrt.get_osfhandle(fh.fileno()))
                assert owner in (election.current_user_sid(), _ELEVATED)
                fh.write(b"x\n")
                fh.flush()
                assert _winapi.ReadFile(handle, 2)[0] == b"x\n"
        finally:
            _winapi.CloseHandle(handle)


@pytest.mark.parametrize("filename", _BRIDGES)
def test_a_bridge_installed_in_the_owners_home_reads_that_record(tmp_path: Path, filename: str) -> None:
    home = tmp_path / ".agent-coordinator-settings"
    (home / "unimatrix").mkdir(parents=True)
    _write_record(home)
    alone = home / "unimatrix" / filename
    alone.write_bytes((_BIN / filename).read_bytes())
    spec = importlib.util.spec_from_file_location("beside_" + filename.replace("-", "_")[:-3], alone)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module._owner_sid(_checkout(tmp_path, f"{_OTHER}\n".encode())) == _OWNER
