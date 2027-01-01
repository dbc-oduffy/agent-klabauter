"""The ssh channel to a far box, dialled at its member host name (else the IP as given, or a verified listed address
while that name does not answer) and pinned with HostKeyAlias.

`channel(box, key=, host=)` is the only way the roster poll, the bridge relay and the inbox reach a
far box. A far box recorded POSIX (`far_platform`) rides one ssh ControlMaster per box (the roster's
`mux_options`); a Windows or unrecorded far box never gets ControlMaster options. Windows OpenSSH has
no ControlMaster, so `run` goes through a per-box broker that owns one long-lived `ssh <host> mux`
carrier per dialled host and multiplexes NDJSON request frames over it; against a far relay with no
`mux` mode the broker serves each request as a single-flight one-shot ssh, which still holds the far
sshd to one connection at a time. Loadable by path (bin scripts load siblings via
spec_from_file_location).
"""
from __future__ import annotations

import argparse
import atexit
import base64
import importlib.util
import ipaddress
import json
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

IS_WIN = sys.platform == "win32"
BIN = Path(__file__).resolve().parent.parent
BROKER_IDLE_SECONDS = 600.0
RESTART_FLOOR_SECONDS = 20.0
BROKER_START_WAIT_SECONDS = 8.0
DRAIN_JOIN_SECONDS = 5.0
_USAGE_LINE = re.compile(rb"^\s*usage:", re.MULTILINE)
_IP_HOSTS = {}
IP_HOSTS_TTL_SECONDS = 300.0
ADDRESS_TTL_SECONDS = 30.0
_VERIFIED = {}
MAX_SSH_PER_HOST = 4
_HOST_SLOTS = {}
_HOST_SLOTS_LOCK = threading.Lock()


def is_usage_refusal(stderr: bytes) -> bool:
    """True when a far relay refused the verb with a `usage:` line, even behind ssh banner lines."""
    return _USAGE_LINE.search(stderr) is not None


def host_slot(host):
    """Process-local semaphore capping concurrent ssh to one host at MAX_SSH_PER_HOST: sshd's MaxStartups drops
    pre-auth connections at random past ~10 from one source, so a fan-out must queue, not burst."""
    with _HOST_SLOTS_LOCK:
        return _HOST_SLOTS.setdefault(str(host).lower(), threading.BoundedSemaphore(MAX_SSH_PER_HOST))


def _no_window():
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WIN else 0


_LOAD_LOCK = threading.RLock()


def _sibling(path, key):
    with _LOAD_LOCK:
        mod = sys.modules.get(key)
        if mod is None:
            spec = importlib.util.spec_from_file_location(key, path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            sys.modules[key] = mod
        return mod


def _roster():
    return _sibling(BIN / "unimatrix-roster.py", "unimatrix_roster")


def _door_to(host):
    """The `cloud_door` module when `host` is the box behind this cloud session's door, else None. Every ssh passes
    here, so nothing is loaded where no door is named."""
    if not os.environ.get("UNIMATRIX_CLOUD_DOOR_URL"):
        return None
    door = _roster()._core_module("cloud_door")
    return door if door.serves(host) else None


def _liveness():
    return _sibling(BIN / "unimatrix-liveness.py", "unimatrix_box_mux_liveness")


def refuse_real(kind, value):
    """Raise unimatrix_test_home.TestHomeRefusal when a test home would reach a real `kind`; else a no-op."""
    if not os.environ.get("UNIMATRIX_TEST_HOME"):
        return
    path = Path(__file__).resolve().parent / "unimatrix_test_home.py"
    if path.is_file():
        _sibling(path, "unimatrix_test_home").refuse_real(kind, value)


def is_ip_literal(host):
    h = str(host).strip()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    try:
        ipaddress.ip_address(h.split("%", 1)[0])
        return True
    except ValueError:
        return False


def member_ip_hosts():
    """ip literal -> member host name from the verified membership, cached; {} when membership is unusable."""
    now = time.monotonic()
    hit = _IP_HOSTS.get("v")
    if hit and now < hit[1]:
        return hit[0]
    try:
        found = _sibling(BIN / "unimatrix-send.py", "unimatrix_send_mux")._member_ip_hosts()
    except Exception:
        found = {}
    _IP_HOSTS["v"] = (found, now + (IP_HOSTS_TTL_SECONDS if found else 30.0))
    return found


def box_of(host):
    """The box id of a host: an IP literal is its own id (`:` -> `-`, file-name safe); else first dot label, no trailing `-lan`, lowercase."""
    h = str(host).rpartition("@")[2]
    if is_ip_literal(h):
        return h.strip("[]").lower().replace(":", "-")
    label = h.partition(".")[0].lower()
    return label[:-4] if label.endswith("-lan") else label


def resolve_remote(remote, ip_hosts=None):
    """(ssh target, box id) for `remote`; an IP literal is replaced by its member host name when membership maps it.

    An unmapped IP stays as dialled, its box id the IP itself (so HostKeyAlias=<ip>): no membership, no refusal."""
    user, _, host = str(remote).rpartition("@")
    if is_ip_literal(host):
        named = (ip_hosts if ip_hosts is not None else member_ip_hosts()).get(host.strip("[]").lower())
        if named and not is_ip_literal(named):
            host = named
    return (f"{user}@{host}" if user else host), box_of(host)


def is_address_route(box, host) -> bool:
    """True when `host` is an IP literal dialled for a box named by something other than that address."""
    return is_ip_literal(str(host).rpartition("@")[2]) and box != box_of(host)


def ssh_argv(box, key, host, extra=()) -> list:
    """The ssh argv up to (not including) the remote command: pinned key only (IdentitiesOnly, IdentityAgent=none so
    SSH_AUTH_SOCK/1Password is never consulted), batch mode, HostKeyAlias=<box>, keepalive. An address dialled for a
    named box (`is_address_route`) is checked strictly against the pinned host key; anything else is accept-new.

    `extra` leads the options: ssh keeps the first value of a repeated -o, so a caller's keepalive overrides the default.
    The box behind a cloud session's door gets the HTTPS leg instead, which stands where ssh stands."""
    door = _door_to(host)
    if door:
        return door.argv()
    strict = "yes" if is_address_route(box, host) else "accept-new"
    return ["ssh", *extra, "-i", key, "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o", "BatchMode=yes", "-o", "AddressFamily=inet",
            "-o", f"HostKeyAlias={box}", "-o", f"StrictHostKeyChecking={strict}", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
            host]


def _fault(command, ex):
    return subprocess.CompletedProcess([command], 255, b"", f"{type(ex).__name__}: {ex}".encode())


class DirectChannel:
    """One ssh per call; on POSIX the `mux_options` ControlMaster turns them into one connection per box."""

    def __init__(self, box, key, host, extra=(), mux_options=None):
        self.box, self.key, self.host = box, key, host
        self.extra, self._mux_options = list(extra), mux_options

    def _argv(self):
        mux = self._mux_options(self.host) if self._mux_options else []
        return ssh_argv(self.box, self.key, self.host, [*self.extra, *mux])

    def run(self, command, data=b"", timeout=30):
        """ssh `command` with `data` on stdin; any fault is a returncode-255 result."""
        deadline = time.monotonic() + timeout
        slot = host_slot(self.host)
        if not slot.acquire(timeout=max(0, timeout)):
            return _fault(command, TimeoutError("box ssh slot timed out"))
        try:
            return subprocess.run([*self._argv(), command], input=data, capture_output=True,
                                  timeout=max(0.001, deadline - time.monotonic()), creationflags=_no_window())
        except Exception as ex:
            return _fault(command, ex)
        finally:
            slot.release()

    def subscribe(self, command, data=b""):
        """Start the long-lived `command` (inbox streams), write `data` to its stdin, return the Popen."""
        p = subprocess.Popen([*self._argv(), command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, creationflags=_no_window())
        p.stdin.write(data)
        p.stdin.flush()
        return p


_SEND_CARRIERS = {}
_SEND_CARRIERS_LOCK = threading.Lock()
MAX_SEND_CARRIERS = 16
SEND_MUX = "send-mux-v1"
SEND_PIPE_IDLE_SECONDS = 90.0
SEND_CARRIER_TTL_SECONDS = 90.0
NEGOTIATION_BUDGET_SECONDS = 5.0
NEGOTIATION_BACKOFF_SECONDS = 15.0


class NegotiationFailed(Exception):
    """The carrier `capabilities` negotiation failed before any frame was written: nothing reached the far box."""


class _NamedSendCarrier:
    def __init__(self):
        self.lock = threading.Lock()
        self.admission = threading.BoundedSemaphore(8)
        self.proc = self.sock = self.pipe_jobs = None
        self.unsupported_until = 0
        self.last_use = time.monotonic()
        self.sequence = 0

    def close(self):
        if self.sock:
            self.sock.close()
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
        if self.pipe_jobs is not None:
            try:
                self.pipe_jobs.put_nowait(None)
            except queue.Full:
                pass
        self.proc = self.sock = self.pipe_jobs = None

    def _reap(self, proc):
        proc.wait()
        with self.lock:
            if self.proc is proc:
                self.close()

    def _serve_pipe(self, proc, jobs):
        try:
            while True:
                try:
                    job = jobs.get(timeout=SEND_PIPE_IDLE_SECONDS)
                except queue.Empty:
                    if self.lock.acquire(False):
                        try:
                            if self.proc is not proc:
                                break
                            if jobs.empty() and time.monotonic() - self.last_use >= SEND_PIPE_IDLE_SECONDS:
                                self.close()
                                break
                        finally:
                            self.lock.release()
                    continue
                if job is None:
                    break
                frame, done, result = job
                try:
                    proc.stdin.write(frame)
                    proc.stdin.flush()
                    line = proc.stdout.readline(512 * 1024 + 1)
                    if not line.endswith(b"\n") or len(line) > 512 * 1024:
                        raise OSError("carrier reply absent or oversized; delivery unconfirmed")
                    result.append(line)
                except (OSError, ValueError) as exc:
                    result.append(exc)
                    break
                finally:
                    done.set()
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdin.close()
            proc.stdout.close()

    def _negotiate(self, channel, deadline) -> subprocess.CompletedProcess:
        """Run `capabilities` bounded by NEGOTIATION_BUDGET_SECONDS, whatever the channel does with its timeout.

        A stalled negotiation raises NegotiationFailed (nothing was sent) so the caller falls back to the plain send
        verb; the budget leaves half the remaining deadline for that fallback."""
        budget = max(0.001, min(NEGOTIATION_BUDGET_SECONDS, (deadline - time.monotonic()) / 2))
        done, box = threading.Event(), []

        def ask() -> None:
            try:
                box.append(channel.run("capabilities", timeout=budget))
            except Exception as exc:
                box.append(exc)
            finally:
                done.set()
        threading.Thread(target=ask, daemon=True).start()
        if not done.wait(budget):
            raise NegotiationFailed("carrier negotiation timed out before send")
        if isinstance(box[0], Exception):
            raise NegotiationFailed(f"{type(box[0]).__name__}: {box[0]}")
        return box[0]

    def exchange(self, channel, command, data, deadline) -> "subprocess.CompletedProcess | None":
        if self.proc is None or self.proc.poll() is not None:
            self.close()
            caps = self._negotiate(channel, deadline)
            if caps.returncode == 0:
                try:
                    info = json.loads(caps.stdout)
                except ValueError as exc:
                    raise NegotiationFailed(f"unreadable carrier capabilities response: {exc}") from exc
                if not isinstance(info, dict) or info.get("ok") is not True or not isinstance(info.get("capabilities"), list):
                    raise NegotiationFailed("invalid carrier capabilities response")
                supported = SEND_MUX in info["capabilities"]
            elif caps.returncode not in (0, 255) and re.search(rb"^\s*usage:\s*roster\s*\|", caps.stderr, re.MULTILINE):
                supported = False
            else:
                raise NegotiationFailed(f"carrier capabilities returned rc {caps.returncode}")
            if not supported:
                self.unsupported_until = time.monotonic() + 60
                return None
            if IS_WIN:
                argv = ssh_argv(channel.box, channel.key, channel.host, channel.extra)
                self.proc = subprocess.Popen([*argv, SEND_MUX], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                             stderr=subprocess.DEVNULL, creationflags=_no_window())
                self.pipe_jobs = queue.Queue(maxsize=1)
                threading.Thread(target=self._serve_pipe, args=(self.proc, self.pipe_jobs), daemon=True).start()
            else:
                self.sock, child = socket.socketpair()
                try:
                    argv = ssh_argv(channel.box, channel.key, channel.host,
                                    [*channel.extra, "-o", "ControlPath=none", "-o", "ControlMaster=no"])
                    self.proc = subprocess.Popen([*argv, SEND_MUX], stdin=child, stdout=child, stderr=subprocess.DEVNULL,
                                                 creationflags=_no_window())
                    threading.Thread(target=self._reap, args=(self.proc,), daemon=True).start()
                finally:
                    child.close()
        self.sequence += 1
        request = {"id": self.sequence, "cmd": command, "data": _b64(data)}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("carrier negotiation timed out before send")
        frame = json.dumps(request).encode() + b"\n"
        if self.pipe_jobs is not None:
            done, reply = threading.Event(), []
            self.pipe_jobs.put_nowait((frame, done, reply))
            if not done.wait(remaining):
                raise TimeoutError("carrier timed out; delivery unconfirmed")
            line = reply[0]
            if isinstance(line, Exception):
                raise line
        else:
            self.sock.settimeout(remaining)
            self.sock.sendall(frame)
            line = bytearray()
            while not line.endswith(b"\n"):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("carrier timed out; delivery unconfirmed")
                self.sock.settimeout(remaining)
                chunk = self.sock.recv(65536)
                if not chunk or len(line) + len(chunk) > 512 * 1024:
                    raise OSError("carrier reply absent or oversized; delivery unconfirmed")
                line.extend(chunk)
        result = json.loads(line)
        if not isinstance(result, dict) or result.get("id") != self.sequence or type(result.get("rc")) is not int:
            raise OSError("carrier reply identity mismatch; delivery unconfirmed")
        return subprocess.CompletedProcess([command], result["rc"], base64.b64decode(result["stdout"], validate=True),
                                           base64.b64decode(result["stderr"], validate=True))


def run_shared_send(channel, command, data, timeout) -> subprocess.CompletedProcess:
    """Run a fully addressed send from the shared hub over one authenticated box carrier."""
    if not isinstance(channel, DirectChannel) or not command.startswith("send-session "):
        return channel.run(command, data, timeout)
    if len(command) > 256 or len(data) > 256 * 1024 or not data.endswith(b"\n") or data.count(b"\n") > 64:
        if IS_WIN:
            return _fault(command, ValueError("send exceeds named carrier frame limits"))
        return channel.run(command, data, timeout)
    if IS_WIN:
        refuse_real("far_box", channel.host)
        refuse_real("key_path", channel.key)
        # invariant: the hub already owns this send carrier; a second detached broker cannot add sharing.
        channel = DirectChannel(channel.box, channel.key, channel.host, channel.extra)
    try:
        st = os.stat(channel.key)
    except OSError as exc:
        if IS_WIN:
            return _fault(command, exc)
        return channel.run(command, data, timeout)
    identity = (channel.box, channel.host, os.path.abspath(channel.key), st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size,
                tuple(channel.extra))
    now = time.monotonic()
    deadline = now + timeout
    with _SEND_CARRIERS_LOCK:
        carrier = _SEND_CARRIERS.get(identity)
        if carrier is None:
            for name, held in list(_SEND_CARRIERS.items()):
                if now - held.last_use >= SEND_CARRIER_TTL_SECONDS and held.lock.acquire(False):
                    try:
                        held.close()
                        del _SEND_CARRIERS[name]
                    finally:
                        held.lock.release()
            if len(_SEND_CARRIERS) < MAX_SEND_CARRIERS:
                carrier = _SEND_CARRIERS[identity] = _NamedSendCarrier()
        if carrier:
            carrier.last_use = now
    if carrier is None:
        return _fault(command, OSError("box carrier capacity reached"))
    if not carrier.admission.acquire(False):
        return _fault(command, OSError("box send queue full"))
    try:
        if not carrier.lock.acquire(timeout=max(0, deadline - time.monotonic())):
            return _fault(command, TimeoutError("box send queue timed out"))
        try:
            if now >= carrier.unsupported_until:
                try:
                    result = carrier.exchange(channel, command, data, deadline)
                except NegotiationFailed as exc:
                    carrier.close()
                    carrier.unsupported_until = time.monotonic() + NEGOTIATION_BACKOFF_SECONDS
                    print(f"unimatrix: carrier negotiation to {channel.box} failed ({exc}); "
                          f"sending over per-call ssh", file=sys.stderr)
                    result = None
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    carrier.close()
                    return _fault(command, exc)
                if result is not None:
                    return result
            else:
                print(f"unimatrix: carrier to {channel.box} is backed off after a negotiation fault; "
                      f"sending over per-call ssh", file=sys.stderr)
        finally:
            carrier.lock.release()
        return channel.run(command, data, max(0.001, deadline - time.monotonic()))
    finally:
        carrier.admission.release()


@atexit.register
def _close_send_carriers():
    for carrier in list(_SEND_CARRIERS.values()):
        with carrier.lock:
            carrier.close()


def _b64(b):
    return base64.b64encode(b or b"").decode("ascii")


def lock_path(home, box):
    return Path(home) / "unimatrix" / "mux" / f"{box}.lock"


def read_lock(path):
    try:
        rec = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def lock_live(rec):
    """True when the lock's pid is alive and its start stamp still matches (a reused pid is not a broker)."""
    lv = _liveness()
    pid = rec.get("pid")
    try:
        return isinstance(pid, int) and lv.pid_alive(pid) and lv.proc_start(pid) == rec.get("procStart")
    except OSError:
        return False


def _is_publish_working_dir(path) -> bool:
    """True when `path` sits inside a publish round dir; a ModuleNotFoundError reads as not a round (older engine)."""
    try:
        from coordinator_core import publish_round
    except ImportError:
        return False
    return publish_round.is_round_path(path)


def _engine_root() -> Path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from cc_invoke import _resolve_agent_klabauter_root
    finally:
        sys.path.pop(0)
    return Path(_resolve_agent_klabauter_root())


def broker_script() -> Path:
    """This module's file, or the engine root's copy when this one was loaded from a publish working dir; the broker
    is a fleet daemon and never runs unpublished bytes."""
    here = Path(__file__).resolve()
    if not _is_publish_working_dir(here):
        return here
    root = _engine_root()
    script = (root / "coordinator" / "bin" / "lib" / here.name).resolve()
    if _is_publish_working_dir(script) or not script.is_file():
        raise RuntimeError(f"unimatrix broker: no engine-root copy of {here.name} outside a publish working dir (resolved {script})")
    return script


class BrokerChannel(DirectChannel):
    """`run` rides the box's broker (started on demand); `subscribe` stays one stream per call."""

    def __init__(self, box, key, host, home, extra=(), spawn_broker=None):
        super().__init__(box, key, host, extra)
        self.home = Path(home)
        self._spawn = spawn_broker or self._spawn_detached

    def _spawn_detached(self) -> None:
        # Trap: never DETACHED_PROCESS. It overrides CREATE_NO_WINDOW, leaving the broker without a console,
        # so every console grandchild opens a visible window.
        flags = _no_window() | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen([_roster().console_python(), str(broker_script()), "broker", "--box", self.box, "--host", self.host,
                          "--key", self.key, "--home", str(self.home), *[f"--extra={e}" for e in self.extra]],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=flags, close_fds=True)

    def _lock(self):
        path = lock_path(self.home, self.box)
        rec = read_lock(path)
        if rec is not None and lock_live(rec):
            return rec
        refuse_real("far_box", self.host)
        refuse_real("key_path", self.key)
        path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + BROKER_START_WAIT_SECONDS
        locks = _roster()._core_module("transport")
        with path.with_suffix(".start").open("a+b") as launch:
            spawned = False
            while time.monotonic() < deadline:
                if not spawned and locks.lock_file(launch):
                    rec = read_lock(path)
                    if rec is not None and lock_live(rec):
                        return rec
                    self._spawn()
                    spawned = True
                time.sleep(0.05)
                rec = read_lock(path)
                if rec is not None and lock_live(rec):
                    return rec
        raise OSError(f"broker for {self.box} did not start")

    def run(self, command, data=b"", timeout=30) -> subprocess.CompletedProcess:
        """The one-connection send: a returncode-255 result on any fault."""
        try:
            rec = self._lock()
            # A broker whose record lacks follows_host dials its own --host whatever the request says.
            if not rec.get("follows_host") and self.box != box_of(self.host):
                return super().run(command, data, timeout)
            req = json.dumps({"cmd": command, "data": _b64(data), "timeout": timeout, "host": self.host}).encode() + b"\n"
            with socket.create_connection(("127.0.0.1", rec["port"]), timeout=timeout + 5) as s:
                s.sendall(str(rec["token"]).encode() + b"\n" + req)
                buf = b""
                while not buf.endswith(b"\n"):
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
            reply = json.loads(buf)
            return subprocess.CompletedProcess([command], reply["rc"], base64.b64decode(reply["stdout"]),
                                               base64.b64decode(reply["stderr"]))
        except Exception as ex:
            return _fault(command, ex)


_FAR_PLATFORM = {}
_ALIAS_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")  # the filename rule of unimatrix-install control_far_record_path
UNKNOWN_FAR_PLATFORM_TTL_SECONDS = 30.0
_POSIX_DOMAINS = ("darwin", "linux")


def _platform_class(value):
    """'win32' | 'posix' | None for a probe platform ('win32', 'darwin', 'linux') or a pidDomain ('win32:<host>')."""
    v = str(value or "").strip().lower()
    if v == "win32" or v.startswith("win32:"):
        return "win32"
    return "posix" if v in _POSIX_DOMAINS else None


def _recorded_far_platform(box):
    """The platform class of far `box` from the control-far record, else from a mirror session entry, else None."""
    roster = _roster()
    safe = _ALIAS_UNSAFE.sub("-", box)
    try:
        rec = json.loads((Path(roster.delivery_settings_home()) / "unimatrix" / "control-far" / f"{safe}.json").read_text(encoding="utf-8"))
        found = _platform_class(rec.get("platform")) if isinstance(rec, dict) else None
    except (OSError, ValueError):
        found = None
    if found:
        return found
    sessions = Path(roster.sessions_dir())
    try:
        names = sorted(os.listdir(sessions))
    except OSError:
        return None
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            entry = json.loads((sessions / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        # A mirror's own `pidDomain` is the local bridge's; the far session's is `farPidDomain`.
        if isinstance(entry, dict) and str(entry.get("box") or "").lower() == box.lower():
            found = _platform_class(entry.get("farPidDomain"))
            if found:
                return found
    return None


def far_platform(box):
    """'win32', 'posix' or None (unknown) for far `box`, from records on disk only; cached per process per box.

    A known platform is cached for the process; an unknown one for UNKNOWN_FAR_PLATFORM_TTL_SECONDS so a record
    written later (unimatrix-install, a new mirror) is picked up."""
    now = time.monotonic()
    hit = _FAR_PLATFORM.get(box)
    if hit and (hit[0] is not None or now < hit[1]):
        return hit[0]
    found = _recorded_far_platform(box)
    _FAR_PLATFORM[box] = (found, now + UNKNOWN_FAR_PLATFORM_TTL_SECONDS)
    return found


def channel(box, *, key, host, home=None, extra=(), direct=False, mux_options=None, win=None,
            spawn_broker=None):
    """The channel to far `box`, dialled at `host` (a member host name or a verified address); never connects at construction.

    `direct=True` or a non-Windows `win` gives a DirectChannel, ControlMaster-backed only when `far_platform(box)`
    is 'posix' (a Windows or unrecorded far box gets no Control* option, whatever `mux_options` the caller
    passes); Windows gives the broker-backed channel, which under a test home refuses to start a broker for a box
    or key the C1 guard calls real."""
    door = _door_to(host)
    if door:
        # The program stands for the key: a send carrier is kept for as long as this file is the same.
        return DirectChannel(box, str(door.program()), host)
    if direct or not (IS_WIN if win is None else win):
        if mux_options is None:
            mux_options = lambda h: _roster().mux_options(h, key)
        if far_platform(box) != "posix":
            # Windows sshd replays a master's first command to later channels: a send lands in the wrong session.
            mux_options = lambda h: []
        return DirectChannel(box, key, host, extra, mux_options)
    return BrokerChannel(box, key, host, home or _roster().delivery_settings_home(), extra, spawn_broker)


def _far_addresses():
    return _sibling(Path(__file__).resolve().parent / "unimatrix_far_addresses.py", "unimatrix_far_addresses")


def machine_local_value(name):
    """The machine-local value of `name` (one reader spawn), '' when the reader is missing or fails."""
    reader = _roster().delivery_settings_home() / "bin" / "_machine_local.py"
    if not reader.is_file():
        return ""
    try:
        try:
            from coordinator_core import machine_local_spawn
        except ImportError:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from cc_invoke import ensure_engine_on_path

            ensure_engine_on_path(str(BIN / "unimatrix-roster.py"))
            from coordinator_core import machine_local_spawn
        value, ok = machine_local_spawn.get(str(reader), name)
    except Exception:  # no engine on this box: the value reads as unset
        return ""
    return value.strip() if ok and value else ""


def verified_host(host, box, key, *, alias_answers=None, connect=None, read_key=None, verify=None,
                  now=time.monotonic) -> str:
    """`host` while its ssh endpoint accepts a TCP connection; else `user@<address>` of the first listed address of
    `box` whose host key verifies, else `host`. The caller keeps `box` as the channel's box id (HostKeyAlias).

    `alias_answers(host) -> bool` replaces the endpoint test. Both outcomes of a failed name are cached for
    ADDRESS_TTL_SECONDS; a cached address is returned only while it still accepts a connection."""
    far = _far_addresses()
    user, _, name = host.rpartition("@")
    injected = connect
    connect = connect or getattr(far, "tcp_connect", None)
    if connect is None:
        print("unimatrix: installed unimatrix_far_addresses lacks tcp_connect; upgrade it (version skew); "
              f"dialling {host} unverified", file=sys.stderr)
        return host
    if is_ip_literal(name):
        return host
    cached = (box, host, key)
    hit = _VERIFIED.get(cached)
    if hit and now() < hit[1]:
        if hit[0] == host or connect(hit[0].rpartition("@")[2]):
            return hit[0]
        del _VERIFIED[cached]
    if alias_answers is None:
        alias_answers = (lambda _h: injected(name)) if injected else _roster().lan_reachable
    if alias_answers(host):
        return host
    addresses = far.box_addresses(box, read_key or machine_local_value)
    who, address = user, None
    if addresses:
        roster = _roster()
        if not who:
            try:
                who = roster.ssh_fields(host).get("user") or ""
            except Exception:  # no ssh answer: dial with no user
                who = ""
        deadline = time.monotonic() + roster.FAR_ADDRESS_BUDGET_SECONDS

        def within(candidate) -> bool:
            return time.monotonic() < deadline and connect(candidate)

        def bounded(target) -> tuple:
            left = max(1, int(deadline - time.monotonic()))
            return far.make_verify(box, key, timeout=left)(target)

        address, _skipped = far.first_answering(box, who, addresses, connect=within, verify=verify or bounded)
    found = far.target_for(who, address) if address else host
    _VERIFIED[cached] = (found, now() + ADDRESS_TTL_SECONDS)
    return found


def verified_route(remote, *, key, alias_answers=None, connect=None, read_key=None, verify=None) -> "str | None":
    """`user@address` when `remote`'s alias does not answer and a listed address passes the strict host-key check,
    else None. A returned address accepted a TCP connection during this call."""
    host, box = resolve_remote(remote)
    found = verified_host(host, box, key, alias_answers=alias_answers, connect=connect, read_key=read_key, verify=verify)
    return found if found != host else None


def for_remote(remote, *, key, peer=None, ip_hosts=None, connect=None, read_key=None, verify=None, **kw):
    """`channel` for an ssh `remote` (alias or user@host): an IP remote is mapped to its member host name first.

    `peer` is the ssh name of the box that is meant, when `remote` is another way to it (a tunnel): the host is
    that of `remote`, the box id (HostKeyAlias) that of `peer`. When the host name fails a TCP connect, the channel
    dials the box's first host-key-verified listed address (`verified_host`) with the box id, so HostKeyAlias,
    unchanged."""
    host, box = resolve_remote(remote, ip_hosts)
    if peer:
        box = resolve_remote(peer, ip_hosts)[1]
    if _door_to(host):  # its certificate names the door; there is no address and no host key to check
        return channel(box, key=key, host=host, **kw)
    host = verified_host(host, box, key, connect=connect, read_key=read_key, verify=verify)
    return channel(box, key=key, host=host, **kw)


class _Carrier:
    """One `ssh <host> mux` process and its start time, stderr and last use."""

    def __init__(self, host) -> None:
        self.host = host
        self.proc = None
        self.started_at = self.last_use = time.monotonic()
        self.stderr = bytearray()
        self.wlock = threading.Lock()

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def terminate(self) -> None:
        if self.alive():
            self.proc.terminate()


class Broker:
    """Owns one `ssh <host> mux` carrier per dialled host of `box` and serves local clients over a token-guarded
    loopback port. A request naming no host dials the broker's own `host`."""

    def __init__(self, box, key, host, home, extra=(), argv_factory=None, idle=BROKER_IDLE_SECONDS,
                 restart_floor=RESTART_FLOOR_SECONDS) -> None:
        self.box, self.key, self.host, self.home = box, key, host, Path(home)
        self._factory = (lambda _h: argv_factory()) if argv_factory else (lambda h: ssh_argv(box, key, h, extra))
        self.idle, self.restart_floor = idle, restart_floor
        self.degraded = False
        self.stopped = threading.Event()
        self._lock = threading.Lock()
        self._oneshot = threading.Lock()
        self._pending = {}
        self._next_id = 0
        self._carriers = {}
        self._last_use = time.monotonic()
        self._sock = None

    def _ensure_carrier(self, host) -> _Carrier:
        """The live carrier to `host`, started if needed; the caller holds `_lock`."""
        held = self._carriers.get(host)
        if held is not None:
            if held.alive():
                return held
            if time.monotonic() - held.started_at < self.restart_floor:
                raise OSError(f"carrier to {self.box} restarted inside {self.restart_floor:g}s; not redialling")
        carrier = self._carriers[host] = _Carrier(host)
        p = carrier.proc = subprocess.Popen([*self._factory(host), "mux"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE, creationflags=_no_window())
        drain = threading.Thread(target=self._drain_stderr, args=(p, carrier.stderr), daemon=True)
        drain.start()
        threading.Thread(target=self._read_replies, args=(carrier, drain), daemon=True).start()
        return carrier

    def _retire_idle(self, keep) -> None:
        """Drop other hosts' carriers with nothing pending and unused for `restart_floor`; the caller holds `_lock`."""
        busy = {slot["carrier"] for slot in list(self._pending.values())}
        now = time.monotonic()
        for host, carrier in list(self._carriers.items()):
            if host != keep and carrier not in busy and now - carrier.last_use >= self.restart_floor:
                carrier.terminate()
                del self._carriers[host]

    @staticmethod
    def _drain_stderr(p, sink):
        for raw in p.stderr:
            if len(sink) < 4096:
                sink.extend(raw)

    def _read_replies(self, carrier: _Carrier, drain=None) -> None:
        p = carrier.proc
        for line in p.stdout:
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            slot = self._pending.get(reply.get("id")) if isinstance(reply, dict) else None
            if slot is not None and slot["carrier"] is carrier:
                slot["result"] = reply
                slot["event"].set()
        p.wait()
        if drain is not None:
            drain.join(DRAIN_JOIN_SECONDS)
        # An old far relay answers `usage:` to `mux`: serve every request one-shot from here on.
        if is_usage_refusal(bytes(carrier.stderr)):
            self.degraded = True
        for slot in list(self._pending.values()):
            if slot["carrier"] is carrier:
                slot["event"].set()

    def _one_shot(self, cmd, data, timeout, host) -> dict:
        with self._oneshot:
            try:
                r = subprocess.run([*self._factory(host), cmd], input=data, capture_output=True, timeout=timeout,
                                   creationflags=_no_window())
            except Exception as ex:
                r = _fault(cmd, ex)
        return {"rc": r.returncode, "stdout": _b64(r.stdout), "stderr": _b64(r.stderr)}

    def handle(self, req) -> dict:
        """The reply dict for one client request {cmd, data, timeout, host}."""
        self._last_use = time.monotonic()
        cmd, data = req["cmd"], base64.b64decode(req.get("data") or "")
        timeout = float(req.get("timeout") or 30)
        host = str(req.get("host") or self.host)
        if host != self.host and host not in self._carriers:
            try:
                if host.startswith("-"):
                    raise ValueError(f"refusing ssh host {host!r}")
                refuse_real("far_box", host)
            except (ValueError, RuntimeError) as ex:
                return {"rc": 255, "stdout": "", "stderr": _b64(f"{type(ex).__name__}: {ex}".encode())}
        if not self.degraded:
            rid = carrier = None
            try:
                with self._lock:
                    self._retire_idle(host)
                    carrier = self._ensure_carrier(host)
                    self._next_id += 1
                    rid = self._next_id
                    slot = self._pending[rid] = {"event": threading.Event(), "result": None, "carrier": carrier}
                with carrier.wlock:
                    carrier.proc.stdin.write(json.dumps({"id": rid, "cmd": cmd, "data": _b64(data)}).encode() + b"\n")
                    carrier.proc.stdin.flush()
                slot["event"].wait(timeout)
                if slot["result"] is not None:
                    r = slot["result"]
                    return {"rc": r.get("rc", 255), "stdout": r.get("stdout", ""), "stderr": r.get("stderr", "")}
                if not self.degraded:
                    tail = bytes(carrier.stderr)[-300:]
                    return {"rc": 255, "stdout": "", "stderr": _b64(b"carrier ended: " + tail)}
            except OSError as ex:
                return {"rc": 255, "stdout": "", "stderr": _b64(f"{type(ex).__name__}: {ex}".encode())}
            finally:
                if carrier is not None:
                    carrier.last_use = time.monotonic()
                    self._pending.pop(rid, None)
        return self._one_shot(cmd, data, timeout, host)

    def _serve_client(self, conn, token):
        with conn:
            conn.settimeout(10)
            f = conn.makefile("rb")
            if f.readline().strip() != token.encode():
                return
            req = json.loads(f.readline())
            conn.settimeout(None)
            conn.sendall(json.dumps(self.handle(req)).encode() + b"\n")

    def serve(self):
        """Take the box lock, then serve until idle or stopped; releases the lock and the carrier on exit."""
        path = lock_path(self.home, self.box)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".owner").open("a+b") as owner:
            if not _roster()._core_module("transport").lock_file(owner):
                return
            try:
                previous = path.stat()
            except FileNotFoundError:
                previous = None
            held = read_lock(path)
            if held is not None and lock_live(held):
                return
            if held is None and previous is not None:
                # external-constraint: a legacy publisher writes JSON in place after exclusive creation.
                if time.time() - previous.st_mtime < BROKER_START_WAIT_SECONDS:
                    return
            with socket.socket() as self._sock:
                self._serve_owned(path, held, previous)

    def _serve_owned(self, path, held, previous) -> None:
        token = os.urandom(16).hex()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(64)
        self._sock.settimeout(1.0)
        rec = {"pid": os.getpid(), "procStart": _liveness().proc_start(os.getpid()),
               "port": self._sock.getsockname()[1], "token": token, "follows_host": True}
        staged = path.with_suffix(".next")
        staged.unlink(missing_ok=True)
        try:
            with os.fdopen(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
                json.dump(rec, file)
            if previous is not None:
                try:
                    if os.path.samestat(previous, path.stat()) and read_lock(path) == held:
                        path.unlink()
                except FileNotFoundError:
                    pass
            try:
                os.link(staged, path)
            except FileExistsError:
                return
        finally:
            staged.unlink(missing_ok=True)
        try:
            while not self.stopped.is_set() and time.monotonic() - self._last_use < self.idle:
                try:
                    conn, _ = self._sock.accept()
                except socket.timeout:
                    continue
                threading.Thread(target=self._serve_client, args=(conn, token), daemon=True).start()
        finally:
            if read_lock(path) == rec:
                path.unlink(missing_ok=True)
            with self._lock:
                for carrier in self._carriers.values():
                    carrier.terminate()


def main(argv=None):
    p = argparse.ArgumentParser(prog="unimatrix_box_mux.py")
    p.add_argument("mode", choices=["broker"])
    p.add_argument("--box", required=True)
    p.add_argument("--host", required=True)
    p.add_argument("--key", required=True)
    p.add_argument("--home", required=True)
    p.add_argument("--extra", action="append", default=[])
    a = p.parse_args(argv)
    refuse_real("far_box", a.host)
    refuse_real("key_path", a.key)
    Broker(a.box, a.key, a.host, a.home, a.extra).serve()


if __name__ == "__main__":
    main()
