"""Exercise Windows anonymous-pipe sender transport on every platform, including native Windows."""
import concurrent.futures
import hashlib
import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.spawns_process
MODULE = Path(__file__).resolve().parents[1] / "lib" / "unimatrix_box_mux.py"
COMMAND = "send-session 1 aaaaaaaaaaaaaaaa bbbbbbbbbbbbbbbb fixture"
STUB = """
import base64, hashlib, json, pathlib, sys, time
log, mode, cmd = sys.argv[1:]
with open(log, 'a') as f: print(cmd, file=f)
if cmd == 'capabilities':
    if mode in ('relay-usage','ssh-usage'):
        print('usage: roster | send <pid>' if mode == 'relay-usage' else 'usage: ssh host', file=sys.stderr)
        sys.exit(1 if mode == 'relay-usage' else 255)
    if mode == 'stall-caps': time.sleep(30)
    if mode == 'slow-caps': time.sleep(1)
    if mode == 'caps-255':
        print('ssh: connect timed out', file=sys.stderr)
        sys.exit(255)
    if mode == 'garbage': print('not json'); sys.exit(0)
    print(json.dumps({'ok': mode != 'invalid', 'capabilities': [] if mode == 'legacy' else ['send-mux-v1']}))
elif cmd == 'send-mux-v1':
    if mode == 'stall-write': time.sleep(30)
    for line in sys.stdin.buffer:
        row = json.loads(line)
        with open(log, 'a') as f: print('received', row['id'], file=f)
        if mode == 'stall-reply': time.sleep(30)
        if mode == 'lost': sys.exit()
        sid = row['cmd'].split()[-1]
        receipt = json.dumps({'reached_session':sid,'digest':hashlib.sha256(base64.b64decode(row['data'])).hexdigest()})
        print(json.dumps({'id':row['id'],'rc':0,'stdout':base64.b64encode(receipt.encode()).decode(),'stderr':''}), flush=True)
else:
    print('legacy')
"""


@pytest.fixture
def sender(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("windows_named_send_test", MODULE)
    mux = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mux)
    monkeypatch.setattr(mux, "IS_WIN", True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setenv("UNIMATRIX_TEST_HOME", "1")
    monkeypatch.setenv("UNIMATRIX_TEST_ALLOWED_BOXES", "test-far")
    stub = tmp_path / "far.py"
    stub.write_text(STUB)
    key = tmp_path / "key"
    key.touch()
    log = tmp_path / "calls"
    mode = ["normal"]

    def ssh(box, identity, host, extra):
        assert (box, identity, host) == ("test-far", str(key), "test-far")
        return [sys.executable, str(stub), str(log), mode[0]]
    monkeypatch.setattr(mux, "ssh_argv", ssh)
    channel = mux.channel("test-far", key=str(key), host="test-far", home=tmp_path,
                          spawn_broker=lambda: pytest.fail("detached second broker"))
    try:
        yield mux, channel, mode, log
    finally:
        mux._close_send_carriers()


def test_warm_windows_pipe_preserves_receipts_and_exits_idle(sender, monkeypatch):
    mux, channel, _, log = sender
    monkeypatch.setattr(mux, "SEND_PIPE_IDLE_SECONDS", .4)

    def send(i):
        body = f'{{"n":{i}}}\n'.encode()
        sid = f"session-{i}"
        packet = mux.run_shared_send(channel, COMMAND.replace("fixture", sid), body, timeout=5)
        assert packet.returncode == 0, packet.stderr
        assert json.loads(packet.stdout) == {"reached_session": sid, "digest": hashlib.sha256(body).hexdigest()}
    send(0)
    worker = next(iter(mux._SEND_CARRIERS.values())).proc
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        list(pool.map(send, range(1, 13)))
    assert worker.wait(timeout=3) is not None
    assert [c for c in log.read_text().splitlines() if not c.startswith("received ")] == ["capabilities", "send-mux-v1"]
    send(13)
    assert log.read_text().splitlines().count("send-mux-v1") == 2


@pytest.mark.deliberate_wall_clock(reason="the write is never confirmed; its limit must end the wait")
@pytest.mark.parametrize("mode", ["lost", "stall-reply", "stall-write"])
def test_unconfirmed_windows_pipe_write_never_replays(sender, mode):
    mux, channel, options, log = sender
    options[:] = [mode]
    body = b"z" * (250 * 1024) + b"\n" if mode == "stall-write" else b"{}\n"
    start = time.monotonic()
    result = mux.run_shared_send(channel, COMMAND, body, timeout=1.5)
    assert time.monotonic() - start < 4
    assert result.returncode == 255
    assert log.read_text().splitlines()[:2] == ["capabilities", "send-mux-v1"]
    assert COMMAND not in log.read_text()


@pytest.mark.parametrize("mode", ["invalid", "ssh-usage", "relay-usage", "legacy", "caps-255", "garbage"])
def test_failed_negotiation_delivers_once_over_plain_send(sender, mode):
    mux, channel, options, log = sender
    options[:] = [mode]
    assert mux.run_shared_send(channel, COMMAND, b"{}\n", 5).returncode == 0
    assert log.read_text().splitlines() == ["capabilities", COMMAND]


@pytest.mark.deliberate_wall_clock(reason="the negotiation stands still; its limit must end the wait")
def test_stalled_negotiation_delivers_once_and_backs_the_carrier_off(sender, monkeypatch, capfd):
    mux, channel, options, log = sender
    monkeypatch.setattr(mux, "NEGOTIATION_BUDGET_SECONDS", 0.5)
    options[:] = ["stall-caps"]
    start = time.monotonic()
    assert mux.run_shared_send(channel, COMMAND, b"{}\n", 10).returncode == 0
    assert time.monotonic() - start < 5
    assert log.read_text().splitlines().count(COMMAND) == 1
    assert "sending over per-call ssh" in capfd.readouterr().err
    assert mux.run_shared_send(channel, COMMAND, b"{}\n", 10).returncode == 0
    assert log.read_text().splitlines().count("capabilities") == 1
    assert log.read_text().splitlines().count(COMMAND) == 2


def test_slow_but_healthy_negotiation_still_brings_up_the_carrier(sender, monkeypatch):
    mux, channel, options, log = sender
    options[:] = ["slow-caps"]
    result = mux.run_shared_send(channel, COMMAND, b"{}\n", 10)
    assert result.returncode == 0
    assert [c for c in log.read_text().splitlines() if not c.startswith("received ")] == ["capabilities", "send-mux-v1"]


def test_test_home_refuses_unregistered_foreign_box_before_any_spawn(sender):
    mux, channel, _, log = sender
    channel.host = "other-box"
    with pytest.raises(RuntimeError, match="refuses real far_box"):
        mux.run_shared_send(channel, COMMAND, b"{}\n", 5)
    assert not log.exists()

