"""A far or Claude-registry-shadowed Muse session receives unimatrix sends in the leg queue its hook drains."""
import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix import message_status, observed_state, proc  # noqa: E402
from _unimatrix.adapters import muse  # noqa: E402

SPEC = importlib.util.spec_from_file_location("far_muse_router", BIN / "unimatrix-peer-router.py")
router_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(router_module)

SID = "5e55105a-0000-7000-8000-0000000000a1"
NAME = "group-em-b3"
FAR_BOX = "machine-a"
ORIGIN = "claude-origin"


def _write(path, **row):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(row), encoding="utf-8")


@pytest.fixture
def native_root(tmp_path, monkeypatch):
    home = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    for key in ("COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER", "COORDINATOR_PARENT_SESSION_ID",
                "MUSE_SESSION_ID", "MUSE_THREAD_ID"):
        monkeypatch.delenv(key, raising=False)
    pid = os.getpid()
    record = muse._native_record(SID)
    _write(record, schema_version=1, session_id=SID, target_eligibility="message_capable",
           process_generation_hint=f"pid={pid}")
    return home, record


@pytest.fixture(params=["shadowed", "unshadowed"])
def far_muse(request, tmp_path, monkeypatch, native_root):
    """A live Muse root named NAME, a sending Claude row, and (shadowed) a Claude registry row of the same name."""
    home, record = native_root
    pid = os.getpid()
    monkeypatch.setattr(muse, "_native_send", lambda *a: pytest.fail("ordinary Muse delivery attempted native push"))
    legs = home / "unimatrix" / "muse-legs"
    _write(legs / f"{SID}.json", session_id=SID, pid=pid, proc_start=proc.proc_start(pid), native_record=str(record))
    _write(home / "host-sessions" / "muse" / f"{SID}.json", provider="muse", session_id=SID, name=NAME)
    sessions = tmp_path / "roster"
    endpoints = {ORIGIN: str(tmp_path / f"{ORIGIN}.sock")}
    if request.param == "shadowed":
        endpoints[NAME] = str(tmp_path / f"{NAME}.sock")
    for name, ep in endpoints.items():
        own = {"sessionId": SID, "version": "2.1.0"} if name == NAME else {}
        _write(sessions / f"{name}.json", name=name, pid=pid, messagingSocketPath=ep, startedAt=1, **own)
    monkeypatch.setattr(router_module._transport(), "endpoint_exists", lambda ep: ep in endpoints.values())
    router = router_module.Router([], sessions_dir=sessions, state_dir=tmp_path / "state",
                                  endpoint_dir=tmp_path / "eps", codex_locks_dir=tmp_path / "codex" / "locks")

    async def skip_listen(_name):
        pass

    monkeypatch.setattr(router, "_spawn_face", skip_listen)
    asyncio.run(router.refresh_discovered())
    return router, legs / f"{SID}.queue", endpoints


def _drained(monkeypatch):
    monkeypatch.setenv("MUSE_SESSION_ID", SID)
    monkeypatch.setenv("MUSE_THREAD_ID", SID)
    out = []
    muse.handle_hook({"hook_event_name": "UserPromptSubmit", "session_id": SID}, out.append)
    return out


def _queued_texts(queue):
    return [json.loads(line)["text"] for line in queue.read_text(encoding="utf-8").splitlines()]


def _inbound_journalled(router, frame):
    """The face's ack; what the router owes after it has run, and stands in the journal."""
    async def dispatch():
        ack = await router._dispatch({"op": "inbound", "peer": NAME, "frame": frame})
        await asyncio.gather(*list(router.tasks))
        return ack

    return asyncio.run(dispatch())


def test_a_name_also_held_by_a_claude_registry_row_reaches_the_muse_queue(far_muse, monkeypatch):
    router, queue, _ = far_muse
    posted = []

    async def capture(peer, endpoint, frame):
        posted.append(endpoint)

    monkeypatch.setattr(router, "_deliver_as_peer", capture)
    receipt = asyncio.run(router._dispatch({"op": "send", "as": "cli", "as_session": ORIGIN,
                                            "to": NAME, "text": "probe-1"}))
    assert receipt["ok"] and receipt["queued"], receipt
    assert "probe-1" in _queued_texts(queue)[0]
    assert not posted
    (message,) = _drained(monkeypatch)
    assert "probe-1" in message["hookSpecificOutput"]["additionalContext"]


async def _inbound(router, frame) -> tuple:
    """The face's ack, and the receipt the router journals once the turn it owes has run."""
    journalled = []
    router._journal_after_ack = lambda _peer, _msg_id, receipt: journalled.append(receipt)
    ack = await router._dispatch({"op": "inbound", "peer": NAME, "frame": frame})
    await asyncio.gather(*router.tasks)
    (receipt,) = journalled
    return ack, receipt


def test_a_far_inbound_frame_for_the_muse_peer_reaches_the_muse_queue(far_muse, monkeypatch):
    router, queue, endpoints = far_muse
    contract = router_module._contract()
    frame = contract.build_frame(endpoints[ORIGIN], ORIGIN, "probe-2", from_box="mac-mini")
    frame = router_module.routable_from(frame, f"{ORIGIN}.mac-mini")
    ack, receipt = asyncio.run(_inbound(router, frame))
    assert ack == {"ok": True} and receipt["ok"], receipt
    assert any("probe-2" in text for text in _queued_texts(queue))
    (message,) = _drained(monkeypatch)
    assert "probe-2" in message["hookSpecificOutput"]["additionalContext"]


def test_a_far_mirror_row_vendor_claude_for_the_muse_name_never_takes_the_claude_leg(far_muse, monkeypatch, tmp_path):
    router, queue, _ = far_muse
    mirror_ep = str(tmp_path / "mirror.sock")
    _write(Path(router.sessions_dir) / f"{NAME}.{FAR_BOX}.json", name=f"{NAME}.{FAR_BOX}", pid=os.getpid(),
           messagingSocketPath=mirror_ep, startedAt=2, vendor="claude", unimatrixRemote=FAR_BOX,
           unimatrixFarName=NAME, box=FAR_BOX)
    posted = []

    async def capture(peer, endpoint, frame):
        posted.append(endpoint)

    monkeypatch.setattr(router, "_deliver_as_peer", capture)
    receipt = asyncio.run(router._dispatch({"op": "send", "as": "cli", "as_session": ORIGIN,
                                            "to": NAME, "text": "probe-3"}))
    assert receipt["ok"] and receipt["queued"], receipt
    assert not posted and any("probe-3" in text for text in _queued_texts(queue))


def test_the_roster_lists_a_muse_registered_sessions_entry_as_vendor_muse(far_muse):
    router, _, _ = far_muse
    roster = router_module._roster()
    entry = {"name": NAME, "sessionId": SID, "version": "2.1.0", "pid": os.getpid()}
    assert roster.session_identity(entry)["vendor"] == "muse"
    assert roster.session_identity({**entry, "sessionId": "5e55105a-0000-7000-8000-0000000000ff"})["vendor"] == "claude"
    assert roster.session_identity({**entry, "vendor": "claude"})["vendor"] == "claude"


class _Run:
    def __init__(self, stdout, returncode=0):
        self.stdout, self.returncode = stdout, returncode


def _native(monkeypatch, run, binary="/bin/muse"):
    if binary:
        monkeypatch.setenv("MUSE_BIN", sys.executable)
    else:
        monkeypatch.delenv("MUSE_BIN", raising=False)
        monkeypatch.setenv("HOME", "/nonexistent-muse-home")
        monkeypatch.setenv("PATH", "/nonexistent-muse-path")
    monkeypatch.setattr(muse.subprocess, "run", run)


PEER = {"target": SID, "source_name": "codex.box"}


def test_native_send_accepted_returns_a_delivered_native_receipt(native_root, monkeypatch):
    seen = {}

    def run(argv, **kw):
        seen.update(argv=argv, **kw)
        return _Run(b'{"status": "accepted", "target_verification": "verified"}')

    _native(monkeypatch, run)
    receipt = muse._native_send(PEER, "hi")
    assert receipt == {"written": True, "delivery_state": "delivered-native", "target_verification": "verified"}
    assert seen["argv"][-3:] == ["--target", SID, "--json"] or SID in seen["argv"]
    assert seen["input"] == b"[unimatrix from codex.box] hi"


@pytest.mark.parametrize("run, reason", [
    (lambda argv, **kw: _Run(b'{"status": "rejected"}'), "native send refused"),
    (lambda argv, **kw: _Run(b'{"status": "accepted"}', 1), "native send refused"),
    (lambda argv, **kw: _Run(b"[]"), "native send returned no receipt"),
    (lambda argv, **kw: _Run(b"not json"), "native send unavailable: JSONDecodeError"),
    (lambda argv, **kw: (_ for _ in ()).throw(muse.subprocess.TimeoutExpired("muse", 10)),
     "native send unavailable: TimeoutExpired"),
])
def test_native_send_refusals_name_their_reason(native_root, monkeypatch, run, reason):
    _native(monkeypatch, run)
    assert muse._native_send(PEER, "hi").startswith(reason)


def test_native_send_without_the_cli_is_refused(native_root, monkeypatch):
    _native(monkeypatch, lambda *a, **k: pytest.fail("ran"), binary=None)
    assert muse._native_send(PEER, "hi").startswith("muse CLI not found")


def test_a_send_queues_with_state_even_if_native_would_refuse(far_muse, monkeypatch):
    _, queue, _ = far_muse
    calls = []
    monkeypatch.setattr(muse, "_native_send", lambda *args: calls.append(args) or "native send refused")
    receipt = muse._deliver(PEER, "fallback-1")
    assert receipt["delivery_state"] == "queued-until-next-turn" and receipt["queued"]
    assert receipt["delivers_on"] == "next-boundary" and receipt["msg_id"]
    assert not calls
    assert "fallback-1" in _queued_texts(queue)[0]


def test_a_send_queues_even_if_native_would_accept(far_muse, monkeypatch):
    _, queue, _ = far_muse
    calls = []
    monkeypatch.setattr(muse, "_native_send", lambda *args: calls.append(args) or {"written": True, "delivery_state": "delivered-native"})
    receipt = muse._deliver(PEER, "native-1")
    assert receipt["delivery_state"] == "queued-until-next-turn" and receipt["queued"]
    assert receipt["msg_id"] and Path(receipt["custody"]).is_file()
    assert _queued_texts(queue) == ["native-1"] and not calls


def test_native_capable_but_unenrolled_root_is_not_receiving(native_root, monkeypatch):
    monkeypatch.setattr(muse, "_native_send", lambda *a: pytest.fail("unenrolled root attempted native push"))
    result = muse._deliver(PEER, "x")
    assert isinstance(result, str) and result.startswith("not handed off: not-receiving:") and "not enrolled" in result


def test_a_native_push_the_leg_accepted_is_a_receipt_without_a_msg_id():
    push = {"written": True, "delivery_state": "delivered-native", "target_verification": "verified"}
    assert router_module._native_receipt("p", push) == {"ok": True, "written": True, "delivery_state": "delivered-native"}


@pytest.mark.parametrize("reply", [
    {"written": True},
    {"written": True, "delivery_state": "queued-until-next-turn"},
    {"queued": True, "delivery_state": "delivered-native"},
    {"ok": False, "written": True, "delivery_state": "delivered-native"},
    "not handed off: not-receiving: x",
    None,
])
def test_a_reply_without_proof_of_receipt_stays_a_refusal(reply):
    receipt = router_module._native_receipt("p", reply)
    assert receipt["ok"] is False and receipt["error"]


def test_a_queued_receipt_keeps_its_delivery_state():
    queued = {"queued": True, "msg_id": "m1", "delivery_state": "queued-until-next-turn", "delivers_on": "next-prompt"}
    assert router_module._native_receipt("p", queued) == {
        "ok": True, "queued": True, "msg_id": "m1", "delivery_state": "queued-until-next-turn",
        "delivers_on": "next-prompt"}


def test_a_far_inbound_frame_proves_queue_admission_and_receiver_handoff_separately(far_muse, monkeypatch):
    router, queue, endpoints = far_muse
    contract = router_module._contract()
    frame = contract.build_frame(endpoints[ORIGIN], ORIGIN, "probe-queue", from_box="mac-mini")
    frame = router_module.routable_from(frame, f"{ORIGIN}.mac-mini")
    receipt = _inbound_journalled(router, frame)
    assert receipt == {"ok": True}
    message, = [json.loads(line) for line in queue.read_text(encoding="utf-8").splitlines()]
    mid = message["id"]
    assert "probe-queue" in message["text"] and not observed_state.seen_rows(mid)
    verdict, status = message_status.delivery_verdict(frame["msg_id"])
    assert verdict == "pending" and status["route"] == "after-ack"
    assert "receiver observation unknown" in message_status.describe(status)
    assert message_status.delivery_verdict(mid)[0] == "pending"
    drained, = _drained(monkeypatch)
    assert mid in drained["hookSpecificOutput"]["additionalContext"]
    rows = observed_state.seen_rows(mid, session=SID, generation=message["generation"])
    assert [row["stage"] for row in rows] == [observed_state.MUSE_HANDED_TO_ADAPTER]
    assert message_status.delivery_verdict(mid)[0] == "pending"
    assert message_status.delivery_verdict(frame["msg_id"])[0] == "pending"


def _send_module():
    spec = importlib.util.spec_from_file_location("far_muse_send", BIN / "unimatrix-send.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_send_receipt_wording_follows_the_muse_delivery_state():
    send = _send_module()
    assert send._muse_target({"delivery_state": "delivered-native"}) and send._muse_target({"vendor": "muse"})
    assert not send._muse_target({"reached": "muse-lookalike"})
    assert send._muse_state({"delivery_state": "queued-until-next-turn"}) == "queued-until-next-turn"
    unreported = send._muse_state({})
    assert "not reported" in unreported and "reached" not in unreported
