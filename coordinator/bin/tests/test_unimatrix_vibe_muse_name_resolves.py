"""Named router delivery and exact-session replies for Vibe and Muse."""
import asyncio
import importlib.util
import json
import os
import sys
from contextlib import ExitStack
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix import proc, protocol, transport  # noqa: E402
from _unimatrix.adapters import muse, vibe  # noqa: E402
from _unimatrix.adapters.base import HostAdapter  # noqa: E402

ROUTER_SPEC = importlib.util.spec_from_file_location("vibe_muse_router", BIN / "unimatrix-peer-router.py")
router_module = importlib.util.module_from_spec(ROUTER_SPEC)
ROUTER_SPEC.loader.exec_module(router_module)

TARGET = "5e55105a-0000-7000-8000-000000000001"
NEIGHBOR = "5e55105a-0000-7000-8000-000000000002"
ORIGIN = "claude-origin"


def _write_row(path, **row):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(row), encoding="utf-8")


@pytest.fixture(params=["mistral", "muse"])
def native_roster(request, tmp_path, monkeypatch):
    vendor = request.param
    home = tmp_path / "settings"
    vibe_home = tmp_path / "vibe"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    pid = os.getpid()
    names = {}
    queues = {}
    retire = {}
    with ExitStack() as locks:
        for sid, label in ((TARGET, "target"), (NEIGHBOR, "neighbor")):
            if vendor == "mistral":
                active = vibe_home / "logs" / "session" / "active"
                _write_row(active / f"{sid}.lock.json", session_id=sid, process_id=pid)
                lock = locks.enter_context((active / f"{sid}.lock").open("a+b"))
                assert transport.lock_file(lock)
                names[sid] = f"repo-mistral-{label}"
                _write_row(home / "host-sessions" / "mistral" / f"{sid}.json",
                           provider=vendor, session_id=sid, name=names[sid])
                queues[sid] = vibe.spool_path(sid)
                retire[sid] = lock.close
            else:
                record = tmp_path / "data" / "muse" / "runtime" / "muse" / "sessions" / f"{sid}.json"
                _write_row(record, schema_version=1, session_id=sid, target_eligibility="message_capable",
                           process_generation_hint=f"pid={pid}")
                legs = home / "unimatrix" / "muse-legs"
                _write_row(legs / f"{sid}.json", session_id=sid, pid=pid, proc_start=proc.proc_start(pid),
                           native_record=str(record))
                names[sid] = f"repo-muse-{label}"
                _write_row(home / "host-sessions" / "muse" / f"{sid}.json",
                           provider=vendor, session_id=sid, name=names[sid])
                queues[sid] = legs / f"{sid}.queue"
                retire[sid] = record.unlink

        sessions = tmp_path / "roster"
        endpoints = {}
        for name in (ORIGIN, "claude-neighbor"):
            endpoints[name] = str(tmp_path / f"{name}.sock")
            _write_row(sessions / f"{name}.json", name=name, pid=pid,
                       messagingSocketPath=endpoints[name], startedAt=1)
        monkeypatch.setattr(router_module._transport(), "endpoint_exists", lambda ep: ep in endpoints.values())
        router = router_module.Router([], sessions_dir=sessions, state_dir=tmp_path / "state",
                                      endpoint_dir=tmp_path / "eps", codex_locks_dir=tmp_path / "codex" / "locks")

        async def skip_listen(_name):
            pass

        monkeypatch.setattr(router, "_spawn_face", skip_listen)
        asyncio.run(router.refresh_discovered())
        prefix = "vibe" if vendor == "mistral" else "muse"
        assert router.peers == {
            name: {"name": name, "vendor": vendor, "target": sid, "aliases": [f"{prefix}-{sid}"]}
            for sid, name in names.items()
        }
        yield vendor, router, names, queues, retire, endpoints


def test_vibe_uses_the_mistral_vendor():
    assert "mistral" in protocol.VENDORS
    adapter = vibe.VibeAdapter()
    assert isinstance(adapter, HostAdapter) and adapter.vendor == "mistral"
    assert "muse" in protocol.VENDORS


def test_named_send_and_reply_keep_the_exact_session(native_roster, monkeypatch):
    vendor, router, names, queues, _, endpoints = native_roster
    reply_frames = []

    async def capture_frame(peer, endpoint, frame):
        reply_frames.append((peer, endpoint, frame))

    monkeypatch.setattr(router, "_deliver_as_peer", capture_frame)
    nonce = "request-for-exact-session"
    accepted = asyncio.run(router._dispatch({"op": "send", "as": "cli", "as_session": ORIGIN,
                                             "to": names[TARGET], "text": nonce}))
    assert accepted["ok"] and accepted["queued"] and accepted["msg_id"]
    assert not queues[NEIGHBOR].exists()
    if vendor == "mistral":
        (message,) = vibe.drain(TARGET)
        sender, content = message["from"], message["text"]
        assert vibe.drain(TARGET) == []
    else:
        (line,) = queues[TARGET].read_text(encoding="utf-8").splitlines()
        assert json.loads(line)["id"] == accepted["msg_id"]
        monkeypatch.setenv("MUSE_SESSION_ID", TARGET)
        monkeypatch.setenv("MUSE_THREAD_ID", TARGET)
        output = []
        muse.handle_hook({"hook_event_name": "UserPromptSubmit", "session_id": TARGET}, output.append)
        (message,) = output
        context = message["hookSpecificOutput"]["additionalContext"]
        sender, content = context.removeprefix("[unimatrix from ").split("] ", 1)
        assert not queues[TARGET].exists()
    assert sender == ORIGIN
    request_line, reply_prompt = content.split("\n\n", 1)
    assert request_line == f"[{ORIGIN}] {nonce}"
    assert reply_prompt.endswith(f" --to {ORIGIN} '<your reply>'")

    replied = asyncio.run(router._dispatch({"op": "send", "as": "cli", "as_target": TARGET, "to": sender,
                                          "text": f"echo {nonce}"}))
    assert replied["ok"] and replied["written"]
    ((reply_peer, reply_endpoint, frame),) = reply_frames
    assert (reply_peer, reply_endpoint) == (names[TARGET], endpoints[ORIGIN])
    assert replied["msg_id"] == frame["msg_id"]
    provenance = frame["provenance"]
    assert (provenance["peer"], provenance["vendor"], provenance["target"]) == (
        names[TARGET], vendor, TARGET,
    )
    _, stamped_sender, body = router_module._contract().parse_inbound(frame)
    assert stamped_sender == names[TARGET]
    assert f"[{names[TARGET]}] echo {nonce}" in body


def test_the_raw_session_address_still_reaches_the_session_named_by_the_registry(native_roster):
    vendor, router, names, queues, _, _ = native_roster
    prefix = "vibe" if vendor == "mistral" else "muse"
    accepted = asyncio.run(router._dispatch({"op": "send", "as": "cli", "as_session": ORIGIN,
                                             "to": f"{prefix}-{TARGET}", "text": "by raw address"}))
    assert accepted["ok"] and accepted["queued"]
    assert queues[TARGET].exists() and not queues[NEIGHBOR].exists()


@pytest.mark.parametrize("destination", ["unknown", "stale"])
def test_unavailable_name_does_not_enqueue_to_either_session(native_roster, destination):
    _, router, names, queues, retire, _ = native_roster
    name = "unknown-peer"
    if destination == "stale":
        retire[TARGET]()
        name = names[TARGET]
        assert name in router.peers

    async def assert_refused():
        refused = await router._dispatch({"op": "send", "as": "cli", "as_session": ORIGIN,
                                          "to": name, "text": "must not arrive"})
        assert refused["ok"] is False and refused["error"]
        assert all(not queue.exists() for queue in queues.values())

    async def check_delivery():
        await assert_refused()
        if destination == "stale":
            await router.refresh_discovered()
            assert set(router.peers) == {names[NEIGHBOR]}
            await assert_refused()

    asyncio.run(check_delivery())
