"""A cross-box send to a bare name or name+ref reaches only the named session, never the G-EM, a decoy or a raw frame endpoint.

Hermetic: tmp_path sessions dir, fixture endpoints (pipe and unix-socket forms), delivery monkeypatched.
Hops pinned: Router.resolve_sender, _transport_send_to_session, _peer_send_to_session, handle_inbound,
unimatrix-send.py main and unimatrix-relay.py _session_path.
"""
import asyncio
import importlib.util
import json
import os
import time
from pathlib import Path

import pytest
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

BIN = Path(__file__).resolve().parents[1]


def _load(filename, modname) -> "ModuleType":
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


router = _load("unimatrix-peer-router.py", "cross_box_name_ref_router")
send_cli = _load("unimatrix-send.py", "cross_box_name_ref_send")
relay = _load("unimatrix-relay.py", "cross_box_name_ref_relay")

STYLES = {
    "pipe": {"gem": r"\\.\pipe\LOCAL\cc-msg-gem", "far": r"\\.\pipe\LOCAL\cc-msg-far",
             "far_gem": r"\\.\pipe\LOCAL\cc-msg-fargem", "decoy": r"\\.\pipe\LOCAL\cc-msg-decoy",
             "frame": "uds:/tmp/cc-socks/1986.sock"},
    "unix": {"gem": "/tmp/cc-test/gem.sock", "far": "/tmp/cc-test/far.sock",
             "far_gem": "/tmp/cc-test/fargem.sock", "decoy": "/tmp/cc-test/decoy.sock",
             "frame": "/tmp/cc-socks/1986.sock"},
}
GEM, TARGET, FAR_GEM, DECOY = "group-em-ad", "example-game-repo-19", "group-em-ad.mini", "agent-klabauter-c6"
REF = "[d92c0d]"
MIRROR = {"unimatrixRemote": "mini", "macSocketPath": "/far/1.sock", "farPid": 7, "box": "mini",}


@pytest.fixture(params=sorted(STYLES))
def eps(request: pytest.FixtureRequest) -> dict[str, str]:
    return STYLES[request.param]


@pytest.fixture(autouse=True)
def fixture_endpoints_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fixture pipe names have no server behind them; the router drops a row whose pipe is absent."""
    monkeypatch.setattr(router._transport(), "endpoint_exists", lambda ep: True)


def live_mirror_fields() -> dict:
    """The stamps a roster poll leaves on a mirror whose far session it confirmed this poll."""
    return {**router._roster().supervisor_fields(), "unimatrixFarSeen": int(time.time() * 1000)}


def write_session(directory, filename, name, endpoint, **extra) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / filename).write_text(json.dumps(
        {"pid": os.getpid(), "name": name, "messagingSocketPath": endpoint,
         **(live_mirror_fields() if "unimatrixRemote" in extra else {}), **extra}), encoding="utf-8")


def roster(tmp_path, eps, with_far_gem: bool = False):
    """A live local G-EM, the far mirror of the named target, a decoy, and optionally the far box's own group-em-ad."""
    sessions = tmp_path / "sessions"
    write_session(sessions, "gem.json", GEM, eps["gem"])
    write_session(sessions, "target.json", f"{TARGET}.mini", eps["far"], unimatrixFarName=TARGET, **MIRROR)
    write_session(sessions, "decoy.json", DECOY, eps["decoy"])
    if with_far_gem:
        write_session(sessions, "fargem.json", FAR_GEM, eps["far_gem"], unimatrixFarName=GEM, **MIRROR)
    return sessions


def make_router(tmp_path, sessions, peers=()):
    return router.Router(list(peers), sessions_dir=sessions, state_dir=tmp_path / "state",
                         endpoint_dir=tmp_path / "eps")


def capture(r, monkeypatch):
    """Record every (sender, endpoint) the router would deliver to; nothing is sent."""
    sent = []

    async def deliver(peer, endpoint, frame) -> None:
        sent.append((peer, endpoint))

    async def face(source, destination) -> str:
        return "transport-face"
    monkeypatch.setattr(r, "_deliver_as_peer", deliver)
    monkeypatch.setattr(r, "_transport_face", face)
    return sent


def dispatch(r, to, text: str = "hello"):
    return asyncio.run(r._dispatch({"op": "send", "as": "cli", "to": to, "text": text}))


def test_bare_far_name_resolves_to_its_own_mirror_only(tmp_path: Path, eps) -> None:
    r = make_router(tmp_path, roster(tmp_path, eps))
    assert r.resolve_sender(TARGET) == eps["far"]
    assert r.resolve_sender(f"{TARGET}.mini") == eps["far"]


@pytest.mark.parametrize("name", [f"{GEM} {REF}", f"{TARGET} {REF}", f"{GEM}{REF}", REF])
def test_name_plus_ref_never_resolves_to_another_session(tmp_path: Path, eps, name) -> None:
    r = make_router(tmp_path, roster(tmp_path, eps, with_far_gem=True))
    assert r.resolve_sender(name, "") == ""
    assert r.resolve_sender(name) not in {eps["gem"], eps["decoy"], eps["far"], eps["far_gem"]}


@pytest.mark.parametrize("name", [f"{GEM} {REF}", f"{TARGET} {REF}", "no-such-session"])
def test_unresolved_send_delivers_nothing_and_errors_by_name(tmp_path: Path, eps, monkeypatch: pytest.MonkeyPatch, name) -> None:
    r = make_router(tmp_path, roster(tmp_path, eps))
    sent = capture(r, monkeypatch)
    response = dispatch(r, name)
    assert not response["ok"] and name in response["error"]
    assert sent == []


def test_bare_name_carried_by_local_gem_and_far_mirror_is_refused_not_won_by_the_gem(tmp_path: Path, eps) -> None:
    r = make_router(tmp_path, roster(tmp_path, eps, with_far_gem=True))
    assert r.resolve_sender(GEM) == ""


def test_transport_send_to_a_name_two_live_sessions_carry_never_reaches_the_gem(tmp_path: Path, eps, monkeypatch: pytest.MonkeyPatch) -> None:
    r = make_router(tmp_path, roster(tmp_path, eps, with_far_gem=True))
    sent = capture(r, monkeypatch)
    response = dispatch(r, GEM)
    assert not response["ok"] and sent == []


def test_peer_send_to_a_name_two_live_sessions_carry_never_reaches_the_gem(tmp_path: Path, eps, monkeypatch: pytest.MonkeyPatch) -> None:
    peer = {"name": "agy-a", "vendor": "agy", "target": "conv-1"}
    r = make_router(tmp_path, roster(tmp_path, eps, with_far_gem=True), peers=[peer])
    sent = capture(r, monkeypatch)
    response = asyncio.run(r._peer_send_to_session("agy-a", GEM, "hello"))
    assert not response["ok"] and sent == []


def test_peer_send_to_a_bare_far_name_reaches_only_that_mirror(tmp_path: Path, eps, monkeypatch: pytest.MonkeyPatch) -> None:
    peer = {"name": "agy-a", "vendor": "agy", "target": "conv-1"}
    r = make_router(tmp_path, roster(tmp_path, eps), peers=[peer])
    sent = capture(r, monkeypatch)
    # Off Windows relay_route refuses a pipe endpoint by design; this test pins name resolution, not relaying.
    monkeypatch.setattr(router, "_off_windows", lambda: False)
    assert asyncio.run(r._peer_send_to_session("agy-a", TARGET, "hello"))["ok"]
    assert sent == [("agy-a", eps["far"])]


def reply_endpoints(r, monkeypatch, sender_name, frame_endpoint):
    """Run handle_inbound for a peer whose frame names `sender_name` at `frame_endpoint`; return the delivery endpoints."""
    sent = capture(r, monkeypatch)

    async def turn(peer, text, addressed=None, *, source_name) -> str:
        assert source_name == sender_name
        return "answer"
    monkeypatch.setattr(r, "turn", turn)
    frame = router._contract().build_frame(frame_endpoint, sender_name, "question")
    asyncio.run(r.handle_inbound("agy-a", frame))
    return [endpoint for _, endpoint in sent]


def test_reply_to_a_far_sender_sharing_a_local_session_name_never_lands_on_that_local_session(tmp_path: Path, eps, monkeypatch: pytest.MonkeyPatch) -> None:
    peer = {"name": "agy-a", "vendor": "agy", "target": "conv-1"}
    r = make_router(tmp_path, roster(tmp_path, eps), peers=[peer])
    endpoints = reply_endpoints(r, monkeypatch, GEM, eps["frame"])
    assert eps["gem"] not in endpoints and eps["decoy"] not in endpoints


def test_reply_to_a_sender_with_no_roster_row_goes_to_its_own_frame_endpoint(tmp_path: Path, eps, monkeypatch: pytest.MonkeyPatch) -> None:
    peer = {"name": "agy-a", "vendor": "agy", "target": "conv-1"}
    r = make_router(tmp_path, roster(tmp_path, eps), peers=[peer])
    assert reply_endpoints(r, monkeypatch, "cli-sender", eps["frame"]) == [eps["frame"]]


class RouterOverDispatch:
    """The router module as unimatrix-send.py sees it, with request_line answered by an in-process router."""

    def __init__(self, r) -> None:
        self._r = r

    def __getattr__(self, attr):
        return getattr(router, attr)

    def request_line(self, ctl, req, *a):
        return asyncio.run(self._r._dispatch(req))


@pytest.mark.parametrize("to", [f"{GEM} {REF}", f"{TARGET} {REF}", "no-such-session"])
def test_send_cli_exits_nonzero_naming_an_unresolved_target(tmp_path: Path, eps, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], to) -> None:
    r = make_router(tmp_path, roster(tmp_path, eps))
    sent = capture(r, monkeypatch)
    monkeypatch.setattr(send_cli, "_router", lambda: RouterOverDispatch(r))
    assert send_cli.main(["--to", to, "--endpoint-dir", str(tmp_path / "eps"), "hello"]) == 1
    assert to in capsys.readouterr().err and sent == []


def test_send_cli_to_a_name_two_live_sessions_carry_exits_nonzero_and_delivers_nothing(tmp_path: Path, eps, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    r = make_router(tmp_path, roster(tmp_path, eps, with_far_gem=True))
    sent = capture(r, monkeypatch)
    monkeypatch.setattr(send_cli, "_router", lambda: RouterOverDispatch(r))
    assert send_cli.main(["--to", GEM, "--endpoint-dir", str(tmp_path / "eps"), "hello"]) == 1
    assert GEM in capsys.readouterr().err and sent == []


def relay_entries(eps, monkeypatch, rows) -> None:
    monkeypatch.setattr(relay, "entries", lambda: iter((pid, d, f"{pid}.key") for pid, d in rows))


def test_far_relay_refuses_a_pid_that_no_longer_holds_the_addressed_session(eps, monkeypatch: pytest.MonkeyPatch) -> None:
    relay_entries(eps, monkeypatch, [(11, {"name": DECOY, "sessionId": "sid-decoy", "messagingSocketPath": eps["decoy"]})])
    with pytest.raises(SystemExit) as refused:
        relay._session_path(11, expected_name_digest=relay.name_digest(GEM))
    assert str(refused.value).startswith("target mismatch")
    with pytest.raises(SystemExit) as refused:
        relay._session_path(11, expected_session_id="sid-gem")
    assert str(refused.value).startswith("target mismatch")


def test_far_relay_refuses_a_name_two_live_far_sessions_carry(eps, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [(11, {"name": GEM, "sessionId": "sid-1", "messagingSocketPath": eps["gem"]}),
            (12, {"name": GEM, "sessionId": "sid-2", "messagingSocketPath": eps["far_gem"]})]
    relay_entries(eps, monkeypatch, rows)
    with pytest.raises(SystemExit) as refused:
        relay._session_path(11, expected_name_digest=relay.name_digest(GEM))
    assert str(refused.value).startswith("ambiguous")


def home_roster(tmp_path, eps, monkeypatch):
    """Place a live mirror in the CLI's normal home-relative sessions directory."""
    home = tmp_path / "home"
    for var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(var, str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    sessions = roster(home / ".claude", eps)
    deliveries = tmp_path / "settings" / "unimatrix" / "deliveries.jsonl"
    deliveries.parent.mkdir(parents=True)
    return sessions


@pytest.mark.parametrize("to", [f"{TARGET}.mini", TARGET])
def test_send_cli_surfaces_a_far_relay_failure_for_the_mirror_by_full_or_bare_name(tmp_path: Path, eps, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], to) -> None:
    r = make_router(tmp_path, home_roster(tmp_path, eps, monkeypatch))
    capture(r, monkeypatch)
    bridge = _load("unimatrix-bridge.py", "cross_box_receipt_bridge")
    monkeypatch.setattr(bridge, "notify_sender", lambda *args: None)

    async def relay_refusal(peer, endpoint, frame):
        bridge._record_outcome(router._wire_frame(frame), f"{TARGET}.mini (pid 7, session sid-far)",
                               "now", 1, "relay: far refused")

    monkeypatch.setattr(r, "_deliver_as_peer", relay_refusal)
    monkeypatch.setattr(send_cli, "_router", lambda: RouterOverDispatch(r))
    assert send_cli.main(["--to", to, "--endpoint-dir", str(tmp_path / "eps"), "hello"]) == 1
    captured = capsys.readouterr()
    assert captured.err.startswith(f"undelivered: {to}:") and "sent to" not in captured.out


def test_pipe_endpoint_off_windows_with_no_relay_route_is_refused_never_opened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    far = STYLES["pipe"]
    r = make_router(tmp_path, roster(tmp_path, far))
    sent = capture(r, monkeypatch)
    monkeypatch.setattr(router, "_off_windows", lambda: True)
    response = dispatch(r, TARGET)
    assert not response["ok"] and "no relay route" in response["error"]
    assert sent == []


def test_a_resolve_in_another_thread_leaves_this_threads_answer(tmp_path, monkeypatch):
    import threading

    r = make_router(tmp_path, home_roster(tmp_path, STYLES["unix"], monkeypatch))
    r.resolve_send_target(TARGET)
    answer = (r.last_resolved_far, r.last_resolved_row, r.last_transport_identity, r.last_refusal)
    assert answer[0] and answer[1]
    worker = threading.Thread(target=r.resolve_sender, args=("no-such-session",))
    worker.start()
    worker.join()
    assert (r.last_resolved_far, r.last_resolved_row, r.last_transport_identity, r.last_refusal) == answer


@pytest.mark.parametrize("spelled, expected", [
    ("root-codex-host-7.Mini", "root-codex-host-7.mini"), ("root-codex-host-7.mini", "root-codex-host-7.mini"),
    ("root-codex-host-7.other", ""), ("another-name.mini", "")])
def test_a_return_address_names_its_box_by_id_not_by_spelling(spelled, expected):
    frame = {"from": "uds:/x", "msg_id": "m", "message": {"content":
             f'<cross-session-message from="{spelled}" from-name="face" from-box="mini">\nhi\n</cross-session-message>'},
             "provenance": {"peer": "face", "vendor": "transport", "target": "root-codex-host-7", "box": "mini", "msg_id": "m"}}
    assert router._contract().parse_inbound(frame, with_reply_to=True)[3] == expected


def test_concurrent_cli_sends_to_one_mirror_get_their_own_outcomes(tmp_path, monkeypatch, capsys):
    from concurrent.futures import ThreadPoolExecutor
    import hashlib
    import threading

    r = make_router(tmp_path, home_roster(tmp_path, STYLES["unix"], monkeypatch))
    capture(r, monkeypatch)
    # invariant: the router's send state belongs to one event loop; both senders share it, as in production.
    loop = asyncio.new_event_loop()
    runner = threading.Thread(target=loop.run_forever)

    class OnOneLoop(RouterOverDispatch):
        def request_line(self, ctl, req, *a):
            return asyncio.run_coroutine_threadsafe(self._r._dispatch(req), loop).result(30)

    monkeypatch.setattr(send_cli, "_router", lambda: OnOneLoop(r))
    monkeypatch.setattr(send_cli, "own_target", lambda: None)
    monkeypatch.setattr(send_cli, "own_session_name", lambda: None)
    bridge = _load("unimatrix-bridge.py", "concurrent_receipt_bridge")
    monkeypatch.setattr(bridge, "notify_sender", lambda *args: None)
    ids = {}
    both_recorded = asyncio.Barrier(2)
    target = f"{TARGET}.mini (pid 7, session far-sid)"

    async def deliver(peer, endpoint, frame):
        line = router._wire_frame(frame)
        accepted = "first-message" in frame["message"]["content"]
        ids[accepted] = frame["msg_id"]
        if accepted:
            bridge.record_delivery({"target": target, "at": time.time(), "ok": True,
                                    "injected": True, "reached_session": "far-sid",
                                    "digest": hashlib.sha256(line).hexdigest()})
        else:
            bridge._record_outcome(line, target, "now", 0, "far refused second-message")
        await asyncio.wait_for(both_recorded.wait(), 10)

    monkeypatch.setattr(r, "_deliver_as_peer", deliver)
    args = [["--to", TARGET, text] for text in ("first-message", "second-message")]
    runner.start()
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert list(pool.map(send_cli.main, args)) == [0, 1]
    finally:
        loop.call_soon_threadsafe(loop.stop)
        runner.join()
        loop.close()
    output = capsys.readouterr()
    assert ids[True] != ids[False]
    assert f"in-model for {TARGET}:" in output.out
    assert f"undelivered: {TARGET}: far refused second-message" in output.err


def test_push_receipts_cover_only_the_forwarded_message_and_exclude_auth(tmp_path, monkeypatch):
    import io
    import hashlib

    rows = []
    monkeypatch.setattr(relay, "record_delivery", rows.append)
    line = b'{"type":"user","msg_id":"actual"}'
    relay._wrap_line("root", io.BytesIO())(b'{"type":"auth","token":"secret"}\n' + line + b'\n')
    assert rows == [{"side": "mirror-out", "ok": True, "written": True, "reached": "root",
                     "digest": hashlib.sha256(line).hexdigest(), "msg_id": "actual"}]
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    path = tmp_path / "unimatrix" / "deliveries.jsonl"
    path.parent.mkdir()
    path.write_text(json.dumps({**rows[0], "at": 1}) + "\n")
    receipt = {"msg_id": "actual", "wire_digest": rows[0]["digest"]}
    assert send_cli.relay_outcome("root.far", 0, receipt, wait=0)["transport"] == "push"
    assert send_cli.relay_outcome("root.far", 0, {**receipt, "msg_id": "other"}, wait=0) is None
    assert send_cli.relay_outcome("root.far", 0, {**receipt, "wire_digest": "0" * 64}, wait=0) is None
    path.write_text(json.dumps({"target": "root.far (pid 7)", "ok": True, "at": 1}) + "\n")
    assert send_cli.relay_outcome("root.far", 0, receipt, wait=0) is None


@pytest.mark.parametrize("case", ["bound", "raw-as", "ended", "wrong-name", "worker", "redirect"])
def test_dead_holder_codex_transport_reply_hint_at_far_native_ingress(tmp_path, monkeypatch, case):
    import socket

    name, sid = "agent-klabauter-codex-machine-a-2738", "01234567-89ab-4def-8123-456789abcdef"
    target_sid = "01234567-89ab-4def-8123-456789abcdee"
    source = dict(name=name, vendor="codex", provider="codex", target=sid, session_id=sid,
                  schema_version=1, address_version=1, box=socket.gethostname())
    binding = dict(source, role="em")
    if case == "ended":
        binding["ended_at"] = "now"
    if case == "wrong-name":
        binding["name"] = "agent-klabauter-codex-machine-a-2739"
    if case == "worker":
        binding["role"] = "worker"
    home = tmp_path / "settings"
    directory = home / "host-sessions" / "codex"
    directory.mkdir(parents=True)
    (directory / f"{sid}.json").write_text(json.dumps(binding))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(router, "codex_thread_metadata", lambda _, ids: {id_: {"source": "cli"} for id_ in ids})
    sender = make_router(tmp_path, roster(tmp_path, STYLES["unix"]), [source])
    sender.dead_holders.add(name)
    monkeypatch.setattr(sender, "codex_subagent_root", lambda ident: sid if ident == "child" else None)
    far = make_router(tmp_path, tmp_path / "far-sessions",
                      [dict(source, name="receiver", target=target_sid, session_id=target_sid)])
    far.dead_holders.add("receiver")
    queued = []

    async def enqueue(peer, text, **kwargs):
        assert peer == "receiver" and kwargs["daemon_address"]
        queued.append(text)
        return {"ok": True, "queued": True, "msg_id": "queue-receipt"}

    async def forward(peer, endpoint, frame):
        assert peer == "transport-face" and endpoint == STYLES["unix"]["far"]
        relay_entries(None, monkeypatch, [(7, {
            "unimatrixMirror": True, "unimatrixRemoteSocket": frame["from"].removeprefix("uds:"),
            "messagingSocketPath": "/receiver/inbox"})])
        wire = json.loads(relay.local_reply_address(json.dumps(frame).encode()))
        assert wire["from"] == "uds:/receiver/inbox"
        result = await far._dispatch({"op": "daemon-inbound", "frame": wire, "router_pid": os.getpid(),
                                     "session_id": target_sid, "name": "receiver"})
        assert result["queued"]

    capture(sender, monkeypatch)
    monkeypatch.setattr(relay, "client_address", lambda: None)
    monkeypatch.setattr(sender, "_deliver_as_peer", forward)
    monkeypatch.setattr(far, "turn", enqueue)
    request = {"op": "send", "to": TARGET, "as": name, "text": f"[{name}] WIN-2738-R842"}
    if case != "raw-as":
        request["as_target"] = "child" if case == "redirect" else sid
    if case == "redirect":
        request["as"] = "cli"
    result = asyncio.run(sender._dispatch(request))
    assert result["ok"], result
    expected = f"{name}.{router._contract().local_box()}" if case == "bound" else "transport-face"
    assert queued[0].endswith(f"--to {expected} '<your reply>'")
