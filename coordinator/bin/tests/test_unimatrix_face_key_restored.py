"""A live face whose key file vanished gets a working key back on the next refresh; a retired or displaced one does not."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

BIN = Path(__file__).resolve().parents[1]


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, BIN / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("face_key_restored_router", "unimatrix-peer-router.py")
relay = _load("face_key_restored_relay", "unimatrix-relay.py")


@pytest.fixture
def router(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    return pr.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path / "eps")


def _reg(router, name):
    reg = pr.Registration(name, str(Path(router.sessions_dir) / f"{name}.sock"), router.sessions_dir)
    reg.entry = os.path.join(router.sessions_dir, f"{name}.json")
    reg.write()
    return reg


def _logged(router):
    lines = []
    router.log = lambda *a: lines.append(" ".join(str(x) for x in a))
    return lines


def _kinds(router):
    face_reg = _reg(router, "face-a")
    router.faces["face-a"] = pr.HostedFace(face_reg)
    transport_reg = _reg(router, "transport-a")
    router.transport_servers["transport-a"] = (None, transport_reg)
    mirror_reg = _reg(router, "mirror-a")
    router.mirror_routes[("farbox", "/far/a.sock")] = SimpleNamespace(reg=mirror_reg)
    return {"face-a": face_reg, "transport-a": transport_reg, "mirror-a": mirror_reg}


def test_deleted_key_of_each_router_registration_kind_is_back_and_accepts_old_and_new_token(router):
    regs = _kinds(router)
    lines = _logged(router)
    old = {name: reg.token for name, reg in regs.items()}
    for reg in regs.values():
        os.unlink(reg.key)
    asyncio.run(router._restore_face_keys())
    for name, reg in regs.items():
        assert os.path.exists(reg.key)
        assert json.loads(Path(reg.key).read_text())["peerToken"] == reg.token
        assert reg.accepts(reg.token) and reg.accepts(old[name])
        assert f"FACE-REKEYED {name}" in lines


def test_present_key_is_left_alone(router):
    regs = _kinds(router)
    lines = _logged(router)
    before = {name: reg.token for name, reg in regs.items()}
    asyncio.run(router._restore_face_keys())
    assert {name: reg.token for name, reg in regs.items()} == before
    assert not any("FACE-REKEYED" in line for line in lines)


def test_retired_registration_stays_keyless(router):
    regs = _kinds(router)
    regs["face-a"].retire()
    asyncio.run(router._restore_face_keys())
    assert not os.path.exists(regs["face-a"].key)


def test_registration_whose_entry_file_is_gone_stays_keyless(router):
    regs = _kinds(router)
    for reg in regs.values():
        os.unlink(reg.key)
        os.unlink(reg.entry)
    asyncio.run(router._restore_face_keys())
    assert not any(os.path.exists(reg.key) for reg in regs.values())


def test_draining_router_restores_nothing(router):
    regs = _kinds(router)
    os.unlink(regs["face-a"].key)
    router.draining = True
    asyncio.run(router._restore_face_keys())
    assert not os.path.exists(regs["face-a"].key)


def test_one_failed_restore_does_not_stop_the_others(router):
    regs = _kinds(router)
    lines = _logged(router)
    for reg in regs.values():
        os.unlink(reg.key)

    def boom(grace):
        raise OSError("disk full")

    regs["face-a"].rotate = boom
    asyncio.run(router._restore_face_keys())
    assert not os.path.exists(regs["face-a"].key)
    assert os.path.exists(regs["transport-a"].key) and os.path.exists(regs["mirror-a"].key)
    assert any(line.startswith("FACE-REKEY-FAILED face-a") for line in lines)


def test_scan_cycle_restores_keys_even_when_the_cycle_is_skipped(router, monkeypatch):
    regs = _kinds(router)
    os.unlink(regs["face-a"].key)
    monkeypatch.setattr(pr, "LEG_SCAN_SECONDS", 0.01)
    monkeypatch.setattr(pr, "DISCOVERY_FLOOR_SECONDS", 3600)

    async def run():
        task = asyncio.create_task(router._scan_discovered())
        try:
            async with asyncio.timeout(5):
                while not os.path.exists(regs["face-a"].key):
                    await asyncio.sleep(0.01)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    assert os.path.exists(regs["face-a"].key)


def _mirror(tmp_path):
    roster = relay.load_roster()
    entry_path, key_path = tmp_path / "7.json", tmp_path / "7.key"
    entry = {"name": "far-a", "pid": 7}
    entry_path.write_text(json.dumps(entry))
    payload = {"peerToken": "tok", "procStart": "1", "pidDomain": "posix"}
    roster.write_peer_key(str(key_path), payload)
    mirror = relay.Mirror(None, str(tmp_path / "x.sock"), None, str(entry_path), str(key_path), entry, payload,
                          roster.write_peer_key)
    return mirror, key_path, entry_path, payload


def test_relay_mirror_rewrites_a_deleted_key_on_refresh(tmp_path, capsys):
    mirror, key_path, _, payload = _mirror(tmp_path)
    os.unlink(key_path)
    mirror.refresh_far_liveness(1.0)
    assert json.loads(key_path.read_text()) == payload
    assert "FACE-REKEYED far-a" in capsys.readouterr().err


def test_released_relay_mirror_never_gets_its_key_back(tmp_path):
    mirror, key_path, _, _ = _mirror(tmp_path)
    mirror.release()
    mirror.refresh_far_liveness(1.0)
    assert not key_path.exists()


def test_relay_mirror_without_its_entry_file_stays_keyless(tmp_path):
    mirror, key_path, entry_path, _ = _mirror(tmp_path)
    os.unlink(key_path)
    os.unlink(entry_path)
    assert mirror.restore_key() is False
    assert not key_path.exists()
