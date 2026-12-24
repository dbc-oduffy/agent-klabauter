"""Tests for `coordinator_core.warm.election` -- Windows named-pipe
first-instance election.

Purpose: C14 of docs/plans/2026-08-16-one-engine-for-the-whole-box.md.
Covers `pipe_name`'s shape and its sensitivity to each of its three
load-bearing components (SID, clone hash, engine token), `current_user_sid`'s
SDDL-string shape, and `elect`'s actual win/lose semantics against a live
pipe name -- the kernel's `FILE_FLAG_FIRST_PIPE_INSTANCE` atomicity is the
thing under test, not a mock of it.

Spec backlink: docs/plans/2026-08-16-one-engine-for-the-whole-box.md § C14
"""

from __future__ import annotations

import re
import sys
import uuid

import pytest

from coordinator_core.warm import election

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="election.elect is Windows-only")


def _unique_pipe_name() -> str:
    return election.pipe_name(uuid.uuid4().hex, user_sid="S-1-5-21-1-2-3-1001")


def test_pipe_name_shape() -> None:
    name = election.pipe_name("tok1", engine_clone=".", user_sid="S-1-5-21-1-2-3-1001")
    assert name.startswith(r"\\.\pipe\coordinator-core.")
    parts = name[len(r"\\.\pipe\coordinator-core."):].split(".")
    assert parts[0] == "S-1-5-21-1-2-3-1001"
    assert re.fullmatch(r"[0-9a-f]{16}", parts[1])
    assert parts[2] == "tok1"


def test_pipe_name_changes_with_engine_token() -> None:
    a = election.pipe_name("tok1", engine_clone=".", user_sid="S-1-5-21-1-2-3-1001")
    b = election.pipe_name("tok2", engine_clone=".", user_sid="S-1-5-21-1-2-3-1001")
    assert a != b


def test_pipe_name_changes_with_clone_path() -> None:
    a = election.pipe_name("tok1", engine_clone=".", user_sid="S-1-5-21-1-2-3-1001")
    b = election.pipe_name("tok1", engine_clone="..", user_sid="S-1-5-21-1-2-3-1001")
    assert a != b


def test_pipe_name_changes_with_sid() -> None:
    a = election.pipe_name("tok1", engine_clone=".", user_sid="S-1-5-21-1-2-3-1001")
    b = election.pipe_name("tok1", engine_clone=".", user_sid="S-1-5-21-1-2-3-1002")
    assert a != b


def test_pipe_name_deterministic_for_same_inputs() -> None:
    a = election.pipe_name("tok1", engine_clone=".", user_sid="S-1-5-21-1-2-3-1001")
    b = election.pipe_name("tok1", engine_clone=".", user_sid="S-1-5-21-1-2-3-1001")
    assert a == b


_MADE_UP_OWNER = "S-1-5-21-7-8-9-1009"


def _settings_home_with_owner(monkeypatch: pytest.MonkeyPatch, tmp_path, owner):
    """Point the settings home at ``tmp_path``, holding an owner record unless ``owner`` is None."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    if owner is not None:
        (tmp_path / "bin").mkdir()
        (tmp_path / "bin" / election.OWNER_SID_RECORD_NAME).write_bytes(owner.encode("ascii"))


def test_pipe_name_defaults_engine_clone_to_repo_root_and_names_the_recorded_owner(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _settings_home_with_owner(monkeypatch, tmp_path, _MADE_UP_OWNER)
    name = election.pipe_name("tok1")
    assert name == election.pipe_name("tok1", engine_clone=election._default_engine_clone())
    assert name.startswith(r"\\.\pipe\coordinator-core.")
    parts = name[len(r"\\.\pipe\coordinator-core."):].split(".")
    assert parts[0] == _MADE_UP_OWNER


def test_require_engine_owner_refuses_a_user_who_is_not_the_recorded_owner(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _settings_home_with_owner(monkeypatch, tmp_path, _MADE_UP_OWNER)
    with pytest.raises(election.NotEngineOwner) as excinfo:
        election.require_engine_owner(tmp_path)
    assert excinfo.value.owner_sid == _MADE_UP_OWNER
    assert not isinstance(excinfo.value, election.ElectionError)


@pytest.mark.parametrize("recorded", [True, False], ids=["own-record", "no-record"])
def test_require_engine_owner_admits_the_owner(
    monkeypatch: pytest.MonkeyPatch, tmp_path, recorded: bool
) -> None:
    own = election.current_user_sid()
    _settings_home_with_owner(monkeypatch, tmp_path, own if recorded else None)
    assert election.require_engine_owner(tmp_path) == own


def test_current_user_sid_shape() -> None:
    sid = election.current_user_sid()
    assert re.fullmatch(r"S-1-5-21-\d+-\d+-\d+-\d+", sid)


def test_elect_wins_first_instance() -> None:
    name = _unique_pipe_name()
    handle = election.elect(name)
    try:
        assert isinstance(handle, int)
    finally:
        import _winapi

        _winapi.CloseHandle(handle)


def test_elect_loses_to_a_live_first_instance() -> None:
    import _winapi

    name = _unique_pipe_name()
    winner = election.elect(name)
    try:
        with pytest.raises(election.ElectionLost) as excinfo:
            election.elect(name)
        assert excinfo.value.pipe_name == name
    finally:
        _winapi.CloseHandle(winner)


@pytest.mark.spawns_process
@pytest.mark.parametrize("is_server", [True, False])
def test_elect_retires_the_breadcrumb_predecessor_only_inside_the_warm_server(
    monkeypatch: pytest.MonkeyPatch, is_server: bool
) -> None:
    import _winapi
    import subprocess

    from coordinator_core.session.core import _win_create_time_epoch
    from coordinator_core.warm import breadcrumb, lifecycle

    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    handle = None
    try:
        breadcrumb.write_breadcrumb(
            pipe="p", pid=child.pid, stable_pid_start_epoch=_win_create_time_epoch(child.pid), engine_sha=None
        )
        monkeypatch.setattr(lifecycle, "_drain_ceiling_secs", lambda: 0.0)
        monkeypatch.setattr(election, "RETIRE_GRACE_MARGIN_SECS", 0.0)
        monkeypatch.setattr(election, "_running_as_warm_server", lambda: is_server)
        threads = []
        real = election.retire_superseded_server
        monkeypatch.setattr(
            election, "retire_superseded_server", lambda *a, **k: threads.append(real(*a, **k))
        )
        handle = election.elect(_unique_pipe_name())
        if is_server:
            threads[0].join(15)
            assert child.wait(timeout=10) is not None
        else:
            assert threads == []
            assert child.poll() is None
    finally:
        child.kill()
        if handle is not None:
            _winapi.CloseHandle(handle)


def test_elect_reelectable_after_winner_closes_handle() -> None:
    import _winapi

    name = _unique_pipe_name()
    first = election.elect(name)
    _winapi.CloseHandle(first)

    second = election.elect(name)
    try:
        assert isinstance(second, int)
    finally:
        _winapi.CloseHandle(second)


def test_elect_and_current_user_sid_are_windows_gated() -> None:
    real_is_windows = election._is_windows
    election._is_windows = lambda: False
    try:
        with pytest.raises(RuntimeError):
            election.current_user_sid()
        with pytest.raises(RuntimeError):
            election.elect(r"\\.\pipe\does-not-matter")
    finally:
        election._is_windows = real_is_windows


def test_pipe_sddl_grants_only_the_server_logon_sid_read_write() -> None:
    sddl = election._pipe_sddl("S-1-5-21-1-2-3-1001", "S-1-5-5-0-342518")
    assert sddl == (
        "D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;S-1-5-21-1-2-3-1001)"
        "(A;;0x12019b;;;S-1-5-5-0-342518)"
    )
    assert not re.search(r";(WD|AU|BU|IU|RC|WR);|S-1-1-0", sddl)


def test_pipe_sddl_without_a_logon_sid_adds_no_extra_ace() -> None:
    assert election._pipe_sddl("S-1-5-21-1-2-3-1001", None) == (
        "D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;S-1-5-21-1-2-3-1001)"
    )


def test_the_pipe_dacl_holds_the_logon_sid_and_no_sandbox_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    logon = election.current_logon_sid()
    assert logon is not None and re.fullmatch(r"S-1-5-5-\d+-\d+", logon)
    made_up = "S-1-5-21-1-2-3-1006"
    monkeypatch.setattr(election, "sandbox_principal_sids", lambda: (made_up,))
    built = []
    real = election._pipe_sddl

    def _spy(*args, **kwargs):
        built.append(real(*args, **kwargs))
        return built[-1]

    monkeypatch.setattr(election, "_pipe_sddl", _spy)
    own = election.current_user_sid()
    election._build_security_attributes(own)
    assert built == [f"D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;{own})(A;;0x12019b;;;{logon})"]


def test_require_engine_owner_refuses_the_owner_under_a_restricted_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    own = election.current_user_sid()
    _settings_home_with_owner(monkeypatch, tmp_path, own)
    monkeypatch.setattr(election, "process_token_is_restricted", lambda: True)
    with pytest.raises(election.RestrictedEngineToken) as excinfo:
        election.require_engine_owner(tmp_path)
    assert isinstance(excinfo.value, election.NotEngineOwner)
    assert "restricted" in str(excinfo.value) and own in str(excinfo.value)


def test_a_program_installed_in_another_settings_home_reads_that_homes_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import sys

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "callers-own"))
    home = tmp_path / ".agent-coordinator-settings"
    for folder in ("bin", "unimatrix"):
        (home / folder).mkdir(parents=True)
    record = home / "bin" / election.OWNER_SID_RECORD_NAME
    record.write_text(_MADE_UP_OWNER + "\n", encoding="ascii")
    for program, want in (
        (home / "bin" / "tool.py", _MADE_UP_OWNER),
        (home / "unimatrix" / "tool.py", _MADE_UP_OWNER),
        (tmp_path / "elsewhere" / "bin" / "tool.py", election.current_user_sid()),
    ):
        monkeypatch.setattr(sys.modules["__main__"], "__file__", str(program), raising=False)
        assert election.engine_owner_sid(tmp_path / "clone") == want
        from coordinator_core.warm import client

        assert client._cli_owner_sid(tmp_path / "clone") == want


def test_sandbox_principal_sids_resolves_names_and_skips_unresolvable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(election, "_configured_sandbox_principals", lambda: ("Alpha", "Missing", "Alpha", "Missing"))
    monkeypatch.setattr(
        election, "_lookup_account_sid", lambda name: "S-1-5-21-1-2-3-1006" if name == "Alpha" else None
    )
    election.sandbox_principal_sids.cache_clear()
    try:
        assert election.sandbox_principal_sids() == ("S-1-5-21-1-2-3-1006",)
    finally:
        election.sandbox_principal_sids.cache_clear()


def test_sandbox_principal_default_is_codex_sandbox_users_and_resolves_for_real(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import machine_resolver

    monkeypatch.setattr(machine_resolver, "registry_get", lambda key: None)
    assert election._configured_sandbox_principals() == ("CodexSandboxUsers",)
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key: "A, B;C")
    assert election._configured_sandbox_principals() == ("A", "B", "C")
    # a real LookupAccountNameW: a SID for a built-in, nothing for a nonexistent name
    assert re.fullmatch(r"S-1-5-32-545", election._lookup_account_sid("BUILTIN\\Users") or "")
    assert election._lookup_account_sid("no-such-account-" + uuid.uuid4().hex) is None


def _open_pipe_as_restricted_token(name: str, restricting_sids: list) -> bool:
    """Open pipe `name` read/write from this thread under a token restricted to
    `restricting_sids` (the codex workspace-write shape). True when the open
    succeeds, False on access denied."""
    import ctypes
    from ctypes import wintypes

    import _winapi

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)
    ]
    advapi32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.CreateRestrictedToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.DuplicateTokenEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.SetThreadToken.argtypes = [ctypes.c_void_p, wintypes.HANDLE]

    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        # Trap: never name this field `the Game Dev Reviewer` -- the publish persona substitute rewrites
        # that token to prose and the klabauter copy stops parsing (71b3d8).
        _fields_ = [("psid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    base = wintypes.HANDLE()
    assert advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x2 | 0x8 | 0x1, ctypes.byref(base))
    entries = (_SID_AND_ATTRIBUTES * len(restricting_sids))()
    for i, text in enumerate(restricting_sids):
        psid = ctypes.c_void_p()
        assert advapi32.ConvertStringSidToSidW(text, ctypes.byref(psid))
        entries[i].psid = psid
    restricted = wintypes.HANDLE()
    assert advapi32.CreateRestrictedToken(
        base, 0, 0, None, 0, None, len(entries), entries, ctypes.byref(restricted)
    )
    impersonation = wintypes.HANDLE()
    assert advapi32.DuplicateTokenEx(
        restricted, 0x02000000, None, 2, 2, ctypes.byref(impersonation)
    )
    assert advapi32.SetThreadToken(None, impersonation)
    try:
        handle = _winapi.CreateFile(
            name, _winapi.GENERIC_READ | _winapi.GENERIC_WRITE, 0, 0, _winapi.OPEN_EXISTING, 0, 0
        )
    except PermissionError:
        return False
    else:
        _winapi.CloseHandle(handle)
        return True
    finally:
        advapi32.SetThreadToken(None, None)
        for h in (impersonation, restricted, base):
            kernel32.CloseHandle(h)


def test_restricted_token_with_logon_sid_reaches_the_elected_pipe(monkeypatch: pytest.MonkeyPatch) -> None:
    import _winapi

    logon = election.current_logon_sid()
    assert logon is not None
    name = _unique_pipe_name()
    handle = election.elect(name)
    try:
        assert _open_pipe_as_restricted_token(name, [logon, "S-1-1-0"]) is True
    finally:
        _winapi.CloseHandle(handle)


def test_restricted_token_is_refused_when_the_pipe_has_no_logon_sid_ace(monkeypatch: pytest.MonkeyPatch) -> None:
    import _winapi

    logon = election.current_logon_sid()
    assert logon is not None
    monkeypatch.setattr(election, "current_logon_sid", lambda: None)
    name = _unique_pipe_name()
    handle = election.elect(name)
    try:
        assert _open_pipe_as_restricted_token(name, [logon, "S-1-1-0"]) is False
    finally:
        _winapi.CloseHandle(handle)


def test_pipe_client_path_reads_no_credential_file() -> None:
    """The restricted-token client reaches the engine over the pipe alone: the
    cookie and door-key files (whose directory ACL names no logon SID) are
    server-side and hook-env concerns, never read by the dispatch client, so
    the codex child keeps its hooks (door key arrives by env) without them."""
    import ast
    from pathlib import Path

    from coordinator_core.warm import client, sandboxed_spawn

    for module in (client, sandboxed_spawn):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                imported.update(alias.name for alias in node.names)
                imported.add(node.module or "")
            elif isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
        assert not {n.rsplit(".", 1)[-1] for n in imported} & {"cookie", "door_credential"}, module.__name__


def test_election_lost_is_an_election_error() -> None:
    assert issubclass(election.ElectionLost, election.ElectionError)
