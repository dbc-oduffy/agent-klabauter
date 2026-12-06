"""A door whose sidecar-landed engine root differs from the server's goes cold,
and the endpoint is keyed on that root (no settings root, no env root)."""

from __future__ import annotations

import socket
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from coordinator_core.warm import breadcrumb, client, election

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="AF_UNIX stub")

_MSG = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch):
    base = Path(tempfile.mkdtemp(prefix="wsc-", dir="/tmp"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(base / "settings"))
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(base))
    monkeypatch.delenv(client.CONFIGURED_ROOT_ENV, raising=False)
    monkeypatch.setattr(client, "is_warm_enabled", lambda: True)
    monkeypatch.setattr(client, "engine_token", lambda: "faketoken")
    monkeypatch.setattr(client, "_spawned_this_process", False)
    monkeypatch.setattr(client, "_live_tree_cold", False)
    monkeypatch.setattr(client, "_stale_root_warned", set())
    monkeypatch.setattr(breadcrumb, "should_spawn", lambda engine_root=None, **kw: False)
    path = election.socket_path("faketoken")
    path.parent.mkdir(parents=True, exist_ok=True)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    srv.listen(4)
    srv.settimeout(0.05)
    lines: list = []
    stop = threading.Event()

    def _serve() -> None:
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except (socket.timeout, OSError):
                continue
            conn.settimeout(0.3)
            try:
                data = conn.recv(65536)
                if data:
                    lines.append(data)
                    conn.sendall(b'{"jsonrpc":"2.0","id":1,"result":"foreign"}\n')
            except OSError:
                pass
            finally:
                conn.close()

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    try:
        yield lines
    finally:
        stop.set()
        t.join(1)
        srv.close()
        for p in sorted(base.rglob("*"), reverse=True):
            try:
                p.unlink() if not p.is_dir() else p.rmdir()
            except OSError:
                pass
        try:
            base.rmdir()
        except OSError:
            pass


def _land_sidecar(value: str) -> None:
    import os

    d = Path(os.environ["COORDINATOR_SETTINGS_HOME"]) / "bin"
    d.mkdir(parents=True)
    (d / "door.engine-root.txt").write_text(value + "\n")


@posix_only
def test_foreign_sidecar_root_is_foreign_and_goes_cold(
    stub: list, tmp_path: Path
) -> None:
    _land_sidecar(str(tmp_path))
    assert client._configured_root_is_foreign() is True
    assert client.try_warm_dispatch(_MSG) is None
    assert stub == []


@posix_only
@pytest.mark.parametrize("exists", [False, True])
def test_stale_pointer_is_named_and_never_waits_on_a_respawn(
    stub: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, exists: bool
) -> None:
    import os

    from coordinator_core.invoke.warm_miss import settle_warm_miss

    sidecar_root = client._engine_clone_root() if exists else tmp_path / "gone-sidecar"
    _land_sidecar(str(sidecar_root))
    pointer = Path(os.environ["COORDINATOR_SETTINGS_HOME"]) / "machine-local" / ".agent-klabauter-root"
    pointer.parent.mkdir(parents=True)
    stale = tmp_path / "other-checkout"
    if exists:
        stale.mkdir()
    pointer.write_text(f"{stale}\n")
    monkeypatch.setattr("coordinator_core.ipc.is_unstamped_dispatch_allowed", lambda: False)
    monkeypatch.setattr(client, "_cold_reason", None)

    assert client.try_warm_dispatch(_MSG) is None
    assert client._cold_bucket_for_row() == client.COLD_BUCKET_FOREIGN_ROOT
    monkeypatch.setattr(client, "try_warm_dispatch", lambda *a, **k: pytest.fail("must not poll"))
    assert settle_warm_miss(_MSG) is None

    err = capsys.readouterr().err
    assert err.count("engine route:") == 1
    assert "names another engine" in err
    assert "respawn" not in err and "ENGINE UNREACHABLE" not in err
    detail = (Path(os.environ["COORDINATOR_SETTINGS_HOME"]) / "state" / "engine-unreachable.log").read_text(
        encoding="utf-8"
    )
    assert str(pointer) in detail and str(stale) in detail
    assert ("does not exist" in detail) is not exists
    if not exists:
        assert str(sidecar_root) in detail
    assert stub == []


def _land_pointer(value: str) -> Path:
    import os

    pointer = Path(os.environ["COORDINATOR_SETTINGS_HOME"]) / "machine-local" / ".agent-klabauter-root"
    pointer.parent.mkdir(parents=True)
    pointer.write_text(value + "\n")
    return pointer


@posix_only
@pytest.mark.parametrize("channel", ["env", "pointer"])
def test_stale_root_over_a_live_sidecar_reaches_the_sidecar_server(
    stub: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, channel: str
) -> None:
    gone = tmp_path / "gone"
    _land_sidecar(str(client._engine_clone_root()))
    if channel == "env":
        monkeypatch.setenv(client.CONFIGURED_ROOT_ENV, str(gone))
        named = client.CONFIGURED_ROOT_ENV
    else:
        named = str(_land_pointer(str(gone)))

    assert client._configured_root_is_foreign() is False
    assert client.try_warm_dispatch(_MSG) is not None
    assert len(stub) == 1
    client.try_warm_dispatch(_MSG)
    assert len(stub) == 2

    err = capsys.readouterr().err
    assert err.count(f"{named} names an engine root that does not exist: {gone}") == 1
    assert client.last_foreign_root_reason() is None


@posix_only
def test_stale_pointer_over_a_foreign_sidecar_names_the_sidecar(
    stub: list, tmp_path: Path
) -> None:
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    _land_sidecar(str(foreign))
    _land_pointer(str(tmp_path / "gone"))

    assert client.try_warm_dispatch(_MSG) is None
    assert client._cold_bucket_for_row() == client.COLD_BUCKET_FOREIGN_ROOT
    reason = client.last_foreign_root_reason()
    assert "door.engine-root.txt" in reason and str(foreign) in reason
    assert stub == []


def test_selection_skips_a_stale_root_for_the_live_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.delenv(client.CONFIGURED_ROOT_ENV, raising=False)
    monkeypatch.setattr(client, "_stale_root_warned", set())
    live = client._engine_clone_root()
    (home / "bin").mkdir(parents=True)
    (home / "bin" / "door.engine-root.txt").write_text(f"{live}\n")
    monkeypatch.setenv(client.CONFIGURED_ROOT_ENV, str(tmp_path / "gone"))

    root, source = client._configured_root_and_source()
    assert Path(root) == live and source.endswith("door.engine-root.txt")
    assert client._configured_root_is_foreign() is False
    assert client._sidecar_keyed_clone() == live


@posix_only
def test_a_later_call_clears_the_foreign_reason(stub: list, tmp_path: Path) -> None:
    _land_sidecar(str(tmp_path / "gone"))
    assert client.try_warm_dispatch(_MSG) is None
    assert client.last_foreign_root_reason()
    sidecar = client._settings_home() / "bin" / "door.engine-root.txt"
    sidecar.write_text(str(client._engine_clone_root()))
    client.try_warm_dispatch(_MSG)
    assert client.last_foreign_root_reason() is None


@posix_only
def test_matching_sidecar_root_still_reaches_the_server(stub: list) -> None:
    _land_sidecar(str(client._engine_clone_root()))
    assert client._configured_root_is_foreign() is False
    client.try_warm_dispatch(_MSG)
    assert len(stub) == 1


@posix_only
def test_endpoint_is_keyed_on_the_sidecar_root(stub: list, tmp_path: Path) -> None:
    baseline = client._endpoint_name("faketoken")
    _land_sidecar(str(tmp_path))
    keyed = client._endpoint_name("faketoken")
    assert keyed != baseline
    assert keyed == str(election.socket_path("faketoken", engine_clone=tmp_path))


@pytest.fixture
def plain_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(client, "_scratch_sidecar_warned", False)
    monkeypatch.setattr(client, "_scratch_sidecar_checked", set())
    return home


def _land_in(home: Path, value: str) -> None:
    (home / "bin").mkdir(parents=True)
    (home / "bin" / "door.engine-root.txt").write_text(value + "\n")


def _scratch_tree(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    arm = tmp_path / "scratch" / "arm"
    arm.mkdir(parents=True)
    return arm


def test_scratch_sidecar_warns_once_and_still_returns_the_root(
    plain_settings: Path, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    arm = _scratch_tree(tmp_path)
    _land_in(plain_settings, str(arm))
    assert client._door_sidecar_root() == str(arm)
    assert client._door_sidecar_root() == str(arm)
    err = capsys.readouterr().err
    assert err.count("names a scratch tree") == 1


def test_non_scratch_sidecar_does_not_warn(
    plain_settings: Path, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    clone = tmp_path / "clone"
    clone.mkdir()
    _land_in(plain_settings, str(clone))
    assert client._door_sidecar_root() == str(clone)
    assert capsys.readouterr().err == ""
