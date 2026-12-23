"""Exercise the shared bridge sender against the actual forced command on isolated local sockets."""
import concurrent.futures
import hashlib
import importlib.util
import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = [pytest.mark.spawns_process, pytest.mark.skipif(os.name != "posix", reason="POSIX send carrier")]
BIN = Path(__file__).resolve().parents[1]


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def pair(tmp_path, monkeypatch):
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="umx-") as d:
        root = Path(d)
        sessions = tmp_path / ".claude" / "sessions"
        sessions.mkdir(parents=True)
        for var in ("HOME", "USERPROFILE", "COORDINATOR_SETTINGS_HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "GROK_HOME"):
            monkeypatch.setenv(var, str(tmp_path))
        monkeypatch.setenv("UNIMATRIX_LOOPBACK_SOCKS", d)
        bridge = load(BIN / "unimatrix-bridge.py", "carrier_test_bridge")
        mux = load(BIN / "lib/unimatrix_box_mux.py", "carrier_test_mux")
        monkeypatch.setattr(bridge, "_box_mux", lambda: mux)
        monkeypatch.setattr(bridge, "pick_remote", lambda remote, tunnel, key=None: remote)
        monkeypatch.setattr(mux, "verified_host", lambda host, *a, **kw: host)
        monkeypatch.setattr(mux, "far_platform", lambda box: "posix")
        key = tmp_path / "key"
        key.touch()
        route = SimpleNamespace(remote="farbox", key=str(key), tunnel_remote=None)
        commands = []
        stub = tmp_path / "sshd_fixture.py"
        stub.write_text(
            "import os,runpy,sys\n"
            "command=sys.argv.pop(); relay=sys.argv.pop(); sys.argv=[relay,'--peer','nearbox']\n"
            "sys.path.insert(0,os.path.dirname(relay)); os.environ['SSH_ORIGINAL_COMMAND']=command\n"
            "with open(os.environ['COMMAND_LOG'],'a') as f: print(command,file=f)\n"
            "def audit(event,args):\n"
            " if event in ('subprocess.Popen','os.posix_spawn','os.system'):\n"
            "  with open(os.environ['COMMAND_LOG'],'a') as f: print('child '+event,file=f)\n"
            "sys.addaudithook(audit); runpy.run_path(relay,run_name='__main__')\n")
        log = tmp_path / "commands"
        monkeypatch.setenv("COMMAND_LOG", str(log))
        def ssh(box, identity, host, extra):
            assert (box, identity, host) == ("farbox", str(key), "farbox")
            commands.append(tuple(extra))
            return [sys.executable, str(stub), str(BIN / "unimatrix-relay.py")]
        monkeypatch.setattr(mux, "ssh_argv", ssh)
        def send(command, data):
            context = bridge._shared_route.set(route)
            try:
                return bridge._ssh_relay(command, data)
            finally:
                bridge._shared_route.reset(context)
        try:
            yield SimpleNamespace(root=root, sessions=sessions, send=send, log=log, bridge=bridge, mux=mux,
                                  tmp=tmp_path, stub=stub, commands=commands)
        finally:
            mux._close_send_carriers()


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()[:16]


@pytest.mark.parametrize("near_windows,far_platform", [(False, "posix"), (False, "win32"), (True, "posix")])
def test_named_sends_share_carrier_and_keep_per_recipient_receipts(pair, monkeypatch, near_windows, far_platform):
    import psutil

    monkeypatch.setattr(pair.mux, "IS_WIN", near_windows)
    monkeypatch.setenv("UNIMATRIX_TEST_ALLOWED_BOXES", "farbox")
    monkeypatch.setattr(pair.mux, "far_platform", lambda box: far_platform)
    names = ["alpha", "beta"]
    endpoints = {}
    for name in names:
        ep = str(pair.root / (name + ".sock"))
        sock = socket.socket(socket.AF_UNIX)
        sock.bind(ep)
        sock.listen(32)
        sock.settimeout(5)
        row = {"name": name, "sessionId": name, "messagingSocketPath": ep, "pid": os.getpid()}
        pid = str(os.getpid())
        (pair.sessions / f"{pid}.{digest(name)}.json").write_text(json.dumps(row))
        (pair.sessions / f"{pid}.{hashlib.sha256(ep.encode()).hexdigest()}.key").write_text("token-" + name)
        endpoints[name] = sock, f"send-session {pid} {digest(ep)} {digest(name)} {name}"
    def exchange(i):
        name = names[i % 2]
        line = json.dumps({"message": {"content": str(i)}}).encode() + b"\n"
        result = pair.send(endpoints[name][1], line)
        assert result.returncode == 0, result.stderr
        receipt = json.loads(result.stdout)
        assert receipt["reached_session"] == name, receipt
        assert receipt["digest"] == hashlib.sha256(line.rstrip(b"\n")).hexdigest()
    try:
        exchange(0)
        carrier, = pair.mux._SEND_CARRIERS.values()
        child = psutil.Process(carrier.proc.pid)
        cpu = child.cpu_times()
        start = time.process_time()
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            list(pool.map(exchange, range(1, 13)))
        end = child.cpu_times()
        print("12 warm sends CPU ms", (time.process_time() - start) * 1000,
              "receiver CPU ms", (end.user + end.system - cpu.user - cpu.system) * 1000)
        assert pair.log.read_text().splitlines() == ["capabilities", "send-mux-v1"]
        for name, (sock, command) in endpoints.items():
            expected = {str(i) for i in range(13) if names[i % 2] == name}
            received = set()
            for _ in expected:
                conn, _addr = sock.accept()
                with conn, conn.makefile("rb") as stream:
                    assert json.loads(stream.readline()) == {"type": "auth", "token": "token-" + name}
                    received.add(json.loads(stream.readline())["message"]["content"])
            assert received == expected
        path = pair.sessions / f"{os.getpid()}.{digest('alpha')}.json"
        row = json.loads(path.read_text())
        path.write_text(json.dumps({**row, "sessionId": "reassigned"}))
        refused = pair.send(endpoints["alpha"][1], b"{}\n")
        assert refused.returncode and b"target mismatch" in refused.stderr
        assert len(pair.log.read_text().splitlines()) == 2
    finally:
        for sock, _ in endpoints.values():
            sock.close()


def test_unsupported_capability_uses_original_command_and_ambiguous_write_is_never_replayed(pair):
    pair.stub.write_text(
        "import json,os,sys\n"
        "cmd=sys.argv[-1]\n"
        "with open(os.environ['COMMAND_LOG'],'a') as f: print(cmd,file=f)\n"
        "if cmd=='capabilities': print(json.dumps({'ok':True,'capabilities':[]}))\n"
        "else: print(sys.stdin.readline().strip())\n")
    command = "send-session 1 aaaaaaaaaaaaaaaa bbbbbbbbbbbbbbbb one"
    assert pair.send(command, b"{}\n").stdout == b"{}\n"
    assert pair.send(command, b"{}\n").stdout == b"{}\n"
    assert pair.log.read_text().splitlines() == ["capabilities", command, command]
    pair.mux._SEND_CARRIERS.clear()
    pair.stub.write_text(
        "import json,os,sys\n"
        "cmd=sys.argv[-1]\n"
        "if cmd=='capabilities': print(json.dumps({'ok':True,'capabilities':['send-mux-v1']}))\n"
        "else:\n"
        " with open(os.environ['COMMAND_LOG'],'a') as f: print(cmd,sys.stdin.readline().strip(),file=f)\n")
    assert pair.send(command, b"{}\n").returncode == 255
    log = pair.log.read_text().splitlines()
    assert len(log) == 4 and log[-1].startswith("send-mux-v1 ")
