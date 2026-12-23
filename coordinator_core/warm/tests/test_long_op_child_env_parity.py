"""A server booted from a stripped env seeds the HOME/TMPDIR its long-op children inherit."""

from __future__ import annotations

import os
import pwd

import pytest

from coordinator_core.warm import server

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX HOME/TMPDIR seeding")


def _boot(monkeypatch: pytest.MonkeyPatch, **env: str) -> dict:
    for key in ("HOME", "TMPDIR"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    server._seed_posix_home_and_tmpdir()
    return {"HOME": os.environ.get("HOME"), "TMPDIR": os.environ.get("TMPDIR")}


def test_stripped_boot_gets_the_login_home_and_a_writable_tmpdir(monkeypatch, tmp_path) -> None:
    passwd_home = pwd.getpwuid(os.getuid()).pw_dir
    if not os.path.isdir(passwd_home):
        pytest.skip("account has no home directory")
    stripped = _boot(monkeypatch)
    caller = _boot(monkeypatch, HOME=passwd_home, TMPDIR=str(tmp_path))

    assert stripped["HOME"] == caller["HOME"] == passwd_home
    assert stripped["TMPDIR"] and os.access(stripped["TMPDIR"], os.W_OK)
    assert caller["TMPDIR"] == str(tmp_path)


def test_set_but_unwritable_home_falls_back_to_the_passwd_home_and_a_usable_one_is_kept(monkeypatch, tmp_path) -> None:
    passwd_home = pwd.getpwuid(os.getuid()).pw_dir
    if not os.path.isdir(passwd_home):
        pytest.skip("account has no home directory")
    unusable = str(tmp_path / "no-such-home")
    replaced = _boot(monkeypatch, HOME=unusable)
    kept = _boot(monkeypatch, HOME=str(tmp_path))

    assert replaced["HOME"] == passwd_home
    assert kept["HOME"] == str(tmp_path)


def test_unusable_tmpdir_is_replaced_but_a_usable_one_is_kept(monkeypatch, tmp_path) -> None:
    gone = str(tmp_path / "deleted-session-tmp")
    replaced = _boot(monkeypatch, TMPDIR=gone)
    kept = _boot(monkeypatch, TMPDIR=str(tmp_path))

    assert replaced["TMPDIR"] != gone and os.access(replaced["TMPDIR"], os.W_OK)
    assert kept["TMPDIR"] == str(tmp_path)


def test_long_op_child_sees_the_seeded_env(monkeypatch) -> None:
    from coordinator_core.warm import server as srv

    _boot(monkeypatch)
    monkeypatch.setattr(srv, "_worker_pristine_environ", dict(os.environ))

    async def _report(msg, *, caller=None, corr_id=None) -> dict:
        return {
            "jsonrpc": "2.0",
            "id": msg["id"],
            "result": {"home": os.environ.get("HOME"), "tmpdir": os.environ.get("TMPDIR")},
        }

    monkeypatch.setattr("coordinator_core.ipc.dispatch_message", _report)
    out = srv._pool_dispatch_worker({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}, None)["result"]

    assert out["home"] == os.environ["HOME"]
    assert out["tmpdir"] == os.environ["TMPDIR"]
    assert os.access(out["tmpdir"], os.W_OK)
