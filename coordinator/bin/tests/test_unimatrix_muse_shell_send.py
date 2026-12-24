"""A Muse shell can send, and the `<muse-id>.<box>` from-address of a Muse's message resolves back to that Muse."""
import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BIN))
from _unimatrix import addressing  # noqa: E402

pytestmark = pytest.mark.complete

SID = "937387b3-0000-4000-8000-000000000001"


def _load(script, name):
    spec = importlib.util.spec_from_file_location(name, BIN / script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def send_cli():
    return _load("unimatrix-send.py", "unimatrix_send_muse_shell")


def _register(box, sid, pid, enroll_leg):
    native = box / "data" / "muse" / "runtime" / "muse" / "sessions"
    native.mkdir(parents=True, exist_ok=True)
    record = native / f"{sid}.json"
    record.write_text(json.dumps({"schema_version": 1, "session_id": sid,
                                  "target_eligibility": "message_capable",
                                  "process_generation_hint": f"pid={pid}"}))
    if enroll_leg:
        from _unimatrix import proc
        legs = box / "unimatrix" / "muse-legs"
        legs.mkdir(parents=True, exist_ok=True)
        (legs / f"{sid}.json").write_text(json.dumps({
            "session_id": sid, "pid": pid, "proc_start": proc.proc_start(pid), "native_record": str(record)}))


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    return tmp_path


@pytest.fixture
def stranger():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    yield proc.pid
    proc.kill()
    proc.wait()


def test_shell_under_a_registered_root_with_no_enrolled_leg_is_not_refused(box, send_cli):
    _register(box, SID, os.getpid(), enroll_leg=False)
    assert send_cli.own_target({"MUSE_SESSION_ID": SID, "MUSE_THREAD_ID": SID}) == SID


def test_shell_under_an_enrolled_root_is_not_refused(box, send_cli):
    _register(box, SID, os.getpid(), enroll_leg=True)
    assert send_cli.own_target({"MUSE_SESSION_ID": SID, "MUSE_THREAD_ID": SID}) == SID


@pytest.mark.parametrize("env_key", ["MUSE_SESSION_ID", "MUSE_THREAD_ID"])
def test_either_session_variable_alone_identifies_the_root(box, send_cli, env_key):
    _register(box, SID, os.getpid(), enroll_leg=False)
    assert send_cli.own_target({env_key: SID}) == SID


def test_shell_with_no_muse_ancestor_is_refused(box, send_cli, stranger):
    _register(box, SID, stranger, enroll_leg=False)
    with pytest.raises(ValueError, match="no verified Muse root owns this shell"):
        send_cli.own_target({"MUSE_SESSION_ID": SID, "MUSE_THREAD_ID": SID})


def test_enrolled_leg_of_a_non_ancestor_is_refused(box, send_cli, stranger):
    _register(box, SID, stranger, enroll_leg=True)
    with pytest.raises(ValueError, match="no verified Muse root owns this shell"):
        send_cli.own_target({"MUSE_SESSION_ID": SID, "MUSE_THREAD_ID": SID})


def test_unregistered_or_disagreeing_ids_are_refused(box, send_cli):
    _register(box, SID, os.getpid(), enroll_leg=False)
    other = "937387b3-0000-4000-8000-000000000002"
    for env in ({"MUSE_SESSION_ID": other}, {"MUSE_SESSION_ID": SID, "MUSE_THREAD_ID": other},
                {"MUSE_SESSION_ID": "unverified"}):
        with pytest.raises(ValueError, match="no verified Muse root owns this shell"):
            send_cli.own_target({**env, "CODEX_THREAD_ID": "neighbor"})


MUSE_OWNER = ("muse", "muse", SID)


def test_from_address_with_box_suffix_folds_to_the_muse_address():
    cands = [(f"muse-{SID}", MUSE_OWNER, f"muse-{SID}"), (SID, MUSE_OWNER, SID)]
    assert addressing.fold_unique(f"muse-{SID}.gipsy", cands) == (f"muse-{SID}", [f"muse-{SID}"])


def test_from_address_folds_a_registered_name_and_a_dotted_box():
    cands = [("repo-muse-box-7", MUSE_OWNER, "repo-muse-box-7")]
    assert addressing.fold_unique("repo-muse-box-7.gipsy.local", cands)[0] == "repo-muse-box-7"


def test_box_suffix_never_folds_to_a_non_muse_owner():
    cands = [("em", ("peer", "claude", "x"), "em"), ("em", "o1", "em")]
    assert addressing.fold_unique("em.gipsy", cands) == (None, [])


def test_box_suffix_over_two_muse_owners_resolves_to_none():
    cands = [("m", ("muse", "muse", "a"), "m"), ("m", ("muse", "muse", "b"), "m")]
    canonical, matches = addressing.fold_unique("m.gipsy", cands)
    assert canonical is None and matches == ["m"]


def test_router_delivers_a_send_addressed_to_a_muse_from_address(box, monkeypatch):
    eps = tempfile.mkdtemp(prefix="um-", dir=None if os.name == "nt" else "/tmp")
    _register(box, SID, os.getpid(), enroll_leg=True)
    router_mod = _load("unimatrix-peer-router.py", "unimatrix_peer_router_muse_shell")

    async def go():
        router = router_mod.Router([], sessions_dir=box / "sessions", state_dir=box / "state",
                                   endpoint_dir=eps)
        (box / "sessions").mkdir(exist_ok=True)
        await router.start()
        try:
            assert any(p.get("target") == SID for p in router.peers.values())
            address = f"muse-{SID}.{router_mod._contract().local_box()}"
            resp = await router._dispatch({"op": "send", "as": "cli", "to": address, "text": "reply-nonce"})
            assert resp["ok"] is True, resp
            assert router.peers[resp.get("resolved_to") or router.pick_peer(address)]["target"] == SID
            queues = [q.read_text(encoding="utf-8") for q in box.rglob(f"{SID}.queue")]
            assert len(queues) == 1 and "reply-nonce" in queues[0], queues
        finally:
            await router.stop()

    asyncio.run(go())
