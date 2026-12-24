"""A running send carrier hands its next request to the replaced relay file."""
import base64
import importlib.util
import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import psutil
import pytest

pytestmark = pytest.mark.spawns_process

BIN = Path(__file__).resolve().parents[1]
PYTHON = getattr(sys, "_base_executable", None) or sys.executable
REJECT = '"send-mux-v1 accepts only send-session"'


def relay_copy(root):
    for name in ("lib", "_unimatrix"):
        shutil.copytree(BIN / name, root / name, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(BIN / "unimatrix-relay.py", root / "unimatrix-relay.py")
    return root / "unimatrix-relay.py"


def source(generation):
    text = (BIN / "unimatrix-relay.py").read_text(encoding="utf-8")
    assert text.count(REJECT) == 1
    return text.replace(REJECT, f'"{generation} peer=" + str(_PEER.get("box"))')


def roll(relay, text):
    fresh = relay.with_suffix(".new")
    fresh.write_text(text, encoding="utf-8")
    os.replace(fresh, relay)


def request(*ids):
    return b"".join(json.dumps({"id": i, "cmd": "roster", "data": ""}).encode() + b"\n" for i in ids)


class Carrier:
    def __init__(self, relay, home):
        env = {k: v for k, v in os.environ.items() if not k.startswith("UNIMATRIX_RELAY_")}
        env.update(SSH_ORIGINAL_COMMAND="send-mux-v1", COORDINATOR_SETTINGS_HOME=str(home),
                   HOME=str(home), USERPROFILE=str(home), CLAUDE_HOME=str(home))
        self.errors = home / "relay.err"
        with self.errors.open("wb") as err:
            self.proc = subprocess.Popen([PYTHON, str(relay), "--peer", "nearbox"], env=env, stderr=err,
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.lines = queue.Queue()
        threading.Thread(target=lambda: [self.lines.put(x) for x in self.proc.stdout], daemon=True).start()

    def write(self, data):
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def reply(self):
        try:
            row = json.loads(self.lines.get(timeout=30))
        except queue.Empty:
            pytest.fail("no reply: " + self.errors.read_text(errors="replace"))
        return row["id"], base64.b64decode(row["stderr"]).decode()

    def relays(self):
        return [p for p in psutil.Process(self.proc.pid).children(recursive=True)
                if any("unimatrix-relay.py" in a for a in p.cmdline())]

    def close(self):
        self.proc.stdin.close()
        return self.proc.wait(timeout=30)


@pytest.fixture
def carrier(tmp_path):
    root, home = tmp_path / "bin", tmp_path / "home"
    root.mkdir()
    home.mkdir()
    relay = relay_copy(root)
    started = Carrier(relay, home)
    try:
        yield relay, home, started
    finally:
        for child in psutil.Process(started.proc.pid).children(recursive=True) if started.proc.poll() is None else []:
            child.kill()
        if started.proc.poll() is None:
            started.proc.kill()
        started.proc.wait(timeout=30)


def test_two_rolls_reach_the_new_file_on_the_same_streams(carrier):
    relay, home, c = carrier
    c.write(request(1))
    assert c.reply() == (1, "send-mux-v1 accepts only send-session")
    assert c.relays() == []
    for number, generation in ((2, "second"), (3, "third")):
        roll(relay, source(generation))
        c.write(request(number))
        assert c.reply() == (number, f"{generation} peer=nearbox")
        assert len(c.relays()) == (1 if os.name == "nt" else 0)
        assert c.proc.poll() is None
    assert c.close() == 0
    assert c.lines.empty()
    assert list((home / "unimatrix" / "relay-handover").glob("state-*")) == []


def test_requests_in_one_chunk_across_the_change_get_one_reply_each(carrier):
    relay, _, c = carrier
    c.write(request(1))
    c.reply()
    roll(relay, source("second"))
    c.write(request(2, 3, 4))
    assert [c.reply() for _ in range(3)] == [(i, "second peer=nearbox") for i in (2, 3, 4)]
    assert c.close() == 0
    assert c.lines.empty()


@pytest.mark.parametrize("bad", [
    lambda: "def (:\n",
    lambda: source("second").replace('"handover": 1', '"handover": 0'),
], ids=["syntax-error", "no-handover"])
def test_a_file_that_cannot_take_over_leaves_the_old_code_serving(carrier, bad):
    relay, _, c = carrier
    c.write(request(1))
    c.reply()
    roll(relay, bad())
    c.write(request(2))
    assert c.reply() == (2, "send-mux-v1 accepts only send-session")
    assert c.relays() == []
    assert "keeping the running code" in c.errors.read_text()


class Inbox:
    """A relay started through `main()` in a mirror inbox mode, with its registry under a throwaway home."""

    def __init__(self, relay, home, mode, socks):
        self.relay, self.home, self.socks = relay, home, socks
        self.sess = home / ".claude" / "sessions"
        self.sess.mkdir(parents=True)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("UNIMATRIX_RELAY_") and k not in ("SSH_CONNECTION", "CLAUDE_CODE_SESSION_ID")}
        env.update(SSH_ORIGINAL_COMMAND=mode, COORDINATOR_SETTINGS_HOME=str(home), HOME=str(home),
                   USERPROFILE=str(home), CLAUDE_HOME=str(home), UNIMATRIX_LOOPBACK_SOCKS=str(socks))
        self.errors = home / "relay.err"
        with self.errors.open("wb") as err:
            self.proc = subprocess.Popen([PYTHON, str(relay)], env=env, stderr=err, stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE,
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.lines = queue.Queue()
        threading.Thread(target=lambda: [self.lines.put(x) for x in self.proc.stdout], daemon=True).start()

    def write(self, *frames):
        self.proc.stdin.write(b"".join(json.dumps(f).encode() + b"\n" for f in frames))
        self.proc.stdin.flush()

    def ping(self):
        self.proc.stdin.write(b'{"op":"ping"}\n')
        self.proc.stdin.flush()

    def entries(self):
        found = {}
        for path in self.sess.glob("*.json"):
            try:
                entry = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            found[entry["name"]] = entry
        return found

    def until(self, predicate):
        end = time.monotonic() + 30
        while time.monotonic() < end:
            if predicate():
                return
            time.sleep(0.05)
        pytest.fail("timed out: " + self.errors.read_text(errors="replace"))

    def registered(self, names):
        self.until(lambda: set(self.entries()) == set(names) and len(list(self.sess.glob("*.key"))) == len(names))

    def change_over(self, names):
        """Send the near side's ping and wait until the new code holds every name."""
        marker = self.home / "unimatrix" / "relay-handover" / str(self.proc.pid)
        before = {n: e["pid"] for n, e in self.entries().items()}
        os.utime(marker, (1, 1))
        self.ping()
        if os.name == "nt":
            self.until(lambda: set(self.entries()) == set(names)
                       and all(e["pid"] != before[n] for n, e in self.entries().items()))
            self.registered(names)
        else:
            self.until(lambda: marker.stat().st_mtime > 1)

    def send(self, name, text):
        endpoint = self.entries()[name]["messagingSocketPath"]
        line = json.dumps({"type": "msg", "text": text}).encode() + b"\n"
        if os.name == "nt":
            import pywintypes
            import win32file
            import win32pipe
            win32pipe.WaitNamedPipe(endpoint, 10000)
            pipe = win32file.CreateFile(endpoint, win32file.GENERIC_READ | win32file.GENERIC_WRITE, 0, None,
                                        win32file.OPEN_EXISTING, 0, None)
            try:
                win32file.WriteFile(pipe, line)
                try:
                    win32file.ReadFile(pipe, 1)  # trap: closing before delivery ends loses the message
                except pywintypes.error:
                    pass
            finally:
                pipe.Close()
        else:
            with socket.socket(socket.AF_UNIX) as client:
                client.connect(endpoint)
                client.sendall(line)

    def received(self):
        try:
            return self.lines.get(timeout=30).decode().strip()
        except queue.Empty:
            pytest.fail("nothing arrived: " + self.errors.read_text(errors="replace"))

    def close(self):
        self.proc.stdin.close()
        return self.proc.wait(timeout=30)

    def assert_nothing_left(self):
        assert list(self.sess.iterdir()) == []
        assert list(self.socks.glob("*.sock")) == []
        assert list((self.home / "unimatrix" / "relay-handover").glob("state-*")) == []
        assert self.lines.empty()


@pytest.fixture
def inbox_host(tmp_path):
    if os.name == "nt":
        pytest.importorskip("win32pipe")
    root, home = tmp_path / "bin", tmp_path / "home"
    root.mkdir()
    home.mkdir()
    relay = relay_copy(root)
    shutil.copy2(BIN / "unimatrix-roster.py", root / "unimatrix-roster.py")
    # external-constraint: macOS caps AF_UNIX paths near 104 bytes, shorter than pytest's tmp_path allows
    socks = tmp_path / "s" if os.name == "nt" else Path(tempfile.mkdtemp(prefix="ux", dir="/tmp"))
    started = []

    def start(mode):
        started.append(Inbox(relay, home, mode, socks))
        return relay, started[-1]

    try:
        yield start
    finally:
        for host in started:
            if host.proc.poll() is None:
                for child in psutil.Process(host.proc.pid).children(recursive=True):
                    child.kill()
                host.proc.kill()
                host.proc.wait(timeout=30)
        shutil.rmtree(socks, ignore_errors=True)


def mux_source(generation):
    old = 'obj = {"name": name, "frame": frame} if'
    text = (BIN / "unimatrix-relay.py").read_text(encoding="utf-8")
    assert text.count(old) == 1
    return text.replace(old, f'obj = {{"name": name, "frame": frame, "by": "{generation}"}} if')


def raw_source(generation):
    old = "            out.write(buf)\n            out.flush()\n"
    text = (BIN / "unimatrix-relay.py").read_text(encoding="utf-8")
    assert text.count(old) == 1
    return text.replace(old, f'            out.write(b"{generation} " + buf)\n            out.flush()\n')


@pytest.mark.parametrize("count", [1, 3])
def test_mux_names_survive_two_rolls_and_eof_removes_them(inbox_host, count):
    relay, host = inbox_host("inbox-mux")
    names = [f"face-{uuid.uuid4().hex[:8]}" for _ in range(count)]
    host.write(*({"op": "add", "name": n, "entry": {}, "key": "K"} for n in names))
    host.registered(names)
    sent = []

    def deliver(text, generation):
        for name in names:
            host.send(name, f"{text} {name}")
            row = json.loads(host.received())
            assert (row["name"], row["frame"]["text"], row.get("by")) == (name, f"{text} {name}", generation)
            sent.append(row)

    deliver("before", None)
    for generation in ("second", "third"):
        roll(relay, mux_source(generation))
        host.change_over(names)
        deliver(generation, generation)
        assert host.proc.poll() is None
    assert len(sent) == 3 * count
    assert host.close() == 0
    host.assert_nothing_left()


@pytest.mark.parametrize("mode", ["inbox", "reply-inbox"])
def test_a_single_inbox_keeps_its_name_across_a_roll(inbox_host, mode):
    name = f"face-{uuid.uuid4().hex[:8]}"
    relay, host = inbox_host(f"{mode} {name}")
    host.write({"name": name}, "K")
    host.registered([name])
    host.send(name, "before")
    assert json.loads(host.received())["text"] == "before"
    roll(relay, raw_source("second"))
    host.change_over([name])
    assert host.entries()[name].get("unimatrixReplyInbox", False) is (mode == "reply-inbox")
    host.send(name, "after")
    generation, _, body = host.received().partition(" ")
    assert (generation, json.loads(body)["text"]) == ("second", "after")
    assert host.close() == 0
    host.assert_nothing_left()


def load(path):
    spec = importlib.util.spec_from_file_location("unimatrix_relay_handover_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def unit(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(sys, "argv", ["unimatrix-relay.py", "--peer", "nearbox"])
    target = tmp_path / "relay.py"
    target.write_text("old\n", encoding="utf-8")
    now = [0.0]
    mod = load(BIN / "unimatrix-relay.py")
    return mod, target, now, mod.Handover(path=target, clock=lambda: now[0])


def test_unchanged_or_merely_touched_file_starts_no_child(unit, monkeypatch):
    mod, target, _, handover = unit
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: pytest.fail("child started"))
    assert handover.due() is False
    later = time.time() + 5
    os.utime(target, (later, later))
    assert handover.due() is False
    target.unlink()
    assert handover.due() is False


def test_a_refused_file_is_tried_again_only_after_the_wait(unit, tmp_path):
    mod, target, now, handover = unit
    target.write_text("import json, sibling\nprint(json.dumps({'handover': 1}))\n", encoding="utf-8")
    assert handover.due() is False
    (tmp_path / "sibling.py").write_text("", encoding="utf-8")
    now[0] = mod.HANDOVER_RETRY_S - 1
    assert handover.due() is False
    now[0] = mod.HANDOVER_RETRY_S
    assert handover.due() is True


def test_a_failed_start_leaves_the_pending_request_with_the_old_code(unit, monkeypatch):
    mod, _, _, handover = unit

    def refuse(*a, **k):
        raise OSError("no")

    monkeypatch.setattr(mod.os, "execv", refuse)
    monkeypatch.setattr(mod.subprocess, "Popen", refuse)
    assert handover.hand_over({"pending": "eA=="}) == {"pending": "eA=="}
    assert list(handover.dir.glob("state-*")) == []
    assert mod.HANDOVER_STATE_ENV not in os.environ


@pytest.mark.skipif(os.name != "nt", reason="only Windows supervises a child")
def test_a_child_that_dies_before_taking_over_leaves_the_requests_with_the_old_code(carrier):
    relay, home, c = carrier
    c.write(request(1))
    c.reply()
    dies = "import os\nif os.environ.get('UNIMATRIX_RELAY_STATE'):\n    os._exit(3)\n"
    head, mark, rest = source("second").partition("import base64\n")
    assert mark
    roll(relay, head + dies + mark + rest)
    c.write(request(2, 3))
    assert [c.reply() for _ in range(2)] == [(i, "send-mux-v1 accepts only send-session") for i in (2, 3)]
    assert c.relays() == []
    assert "exited 3 before it took over" in c.errors.read_text()
    assert list((home / "unimatrix" / "relay-handover").glob("state-*")) == []
    assert c.close() == 0


def test_the_line_reader_keeps_read_ahead_bytes_and_honours_the_limit():
    mod = load(BIN / "unimatrix-relay.py")

    class Stream:
        chunks = [b"b\nsecond\nthi", b"rd", b"", b""]

        def read(self, size):
            return self.chunks.pop(0)

    reader = mod._LineReader(Stream(), b"a")
    assert reader.readline(100) == b"ab\n"
    assert bytes(reader.buffer) == b"second\nthi"
    assert reader.readline(3) == b"sec"
    assert reader.readline(100) == b"ond\n"
    assert reader.readline(100) == b"third"
    assert reader.readline(100) == b""
