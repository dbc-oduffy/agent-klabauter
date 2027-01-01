"""autolink -> supervisors -> ssh: a dead alias with a host-key-verified address is dialled there, strictly.

Real: unimatrix-autolink.run, unimatrix-roster.main, mirror-all's mux_cmd, unimatrix-inbox mux, the box
channel. Faked: the machine-local reader, TCP connects, subprocess run/Popen, the clock between polls.
"""
import importlib.util
import io
import socket
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
ALIAS = "box-a"
ALIAS_HOST = "box-a.example.invalid"
TUNNEL, TUNNEL_HOST = "box-a-tunnel", "box-a-tunnel.example.invalid"
ONE, TWO = "192.0.2.10", "192.0.2.11"
BOTH = {ONE, TWO}
FRESH = ("unimatrix_roster", "unimatrix_box_mux", "unimatrix_far_addresses", "unimatrix_box_mux_liveness")


def load(name, key=None):
    key = key or name.replace("-", "_")
    spec = importlib.util.spec_from_file_location(key, BIN / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    spec.loader.exec_module(mod)
    return mod


class Edges:
    """The faked outside world: which hosts accept TCP, which addresses hold the box's key, and every ssh argv."""

    def __init__(self):
        self.up = set(BOTH)
        self.good_keys = set(BOTH)
        self.values = {f"unimatrix.addresses.{ALIAS}": f"{ONE},{TWO}",
                       f"unimatrix.hostkey.{ALIAS}": "SHA256:test"}
        self.reads = []
        self.traffic = []

    def read(self, name):
        self.reads.append(name)
        return self.values.get(name, "")

    def reachable(self, host):
        return {ALIAS: ALIAS_HOST, TUNNEL: TUNNEL_HOST}.get(host, host) in self.up

    def run(self, argv, *args, **kw):
        argv = [str(a) for a in argv]
        rc, out, err = 1, "", ""
        if len(argv) > 2 and argv[1].endswith("_machine_local.py"):
            out = self.read(argv[-1])
            rc = 0 if out else 1
        elif argv[0] == "ssh" and "-G" in argv:
            hostname = TUNNEL_HOST if argv[-1] == TUNNEL else ALIAS_HOST
            rc, out = 0, f"hostname {hostname}\nport 22\nuser kim\n"
        elif argv[0] == "ssh":
            host = argv[-2].rpartition("@")[2]
            if "IdentityAgent=none" in argv:  # the box channel's own argv: supervisor traffic
                self.traffic.append(argv)
            if "StrictHostKeyChecking=yes" in argv and host not in self.good_keys:
                rc, err = 255, "Host key verification failed."
            else:
                rc = 0 if self.reachable(host) else 255
        if not (kw.get("text") or kw.get("encoding")):
            out, err = out.encode(), err.encode()
        return subprocess.CompletedProcess(argv, rc, out, err)

    def popen(self, argv, *args, **kw):
        argv = [str(a) for a in argv]
        if argv[0] == "ssh":
            self.traffic.append(argv)

        class Proc:
            pid, returncode = 4242, 0
            stdin, stdout, stderr = io.BytesIO(), io.BytesIO(), io.BytesIO()

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                pass

            kill = terminate

        return Proc()

    def connect(self, address, timeout=None, *args, **kw):
        if address[0] not in self.up:
            raise ConnectionRefusedError(f"{address[0]} is down")
        return io.BytesIO()


class Spawner:
    def __init__(self):
        self.cmds, self.pids = [], []

    def __call__(self, cmd):
        self.cmds.append(cmd)
        pid = 1000 + len(self.cmds)
        self.pids.append(pid)

        class Proc:
            pass

        proc = Proc()
        proc.pid = pid
        return proc


@pytest.fixture
def rig(tmp_path, monkeypatch):
    home = tmp_path / "settings"
    (home / "bin").mkdir(parents=True)
    (home / "bin" / "_machine_local.py").write_text("", encoding="utf-8")
    key = home / ".secrets" / "ssh" / "unimatrix-zero"
    key.parent.mkdir(parents=True)
    key.write_text("k", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.delenv("UNIMATRIX_TUNNEL_REMOTE", raising=False)
    monkeypatch.setenv("UNIMATRIX_AUTOLINK_NO_ROUTER", "1")
    monkeypatch.setenv("UNIMATRIX_TEST_ALLOWED_BOXES", f"{ALIAS} {ONE} {TWO}")

    edges = Edges()
    # Patched before any load: several helpers bind subprocess.run as a default argument.
    monkeypatch.setattr(subprocess, "run", edges.run)
    monkeypatch.setattr(subprocess, "Popen", edges.popen)
    monkeypatch.setattr(socket, "create_connection", edges.connect)
    for name in FRESH:
        monkeypatch.setitem(sys.modules, name, None)
        del sys.modules[name]
    for name in ("unimatrix_autolink", "unimatrix_mirror_all", "unimatrix_inbox"):
        monkeypatch.setitem(sys.modules, name, None)

    roster = load("unimatrix-roster")
    mux = roster._box_mux()
    autolink = load("unimatrix-autolink")
    monkeypatch.setattr(mux, "machine_local_value", edges.read)

    def read_key(_roster, name) -> "tuple[int, str, str]":
        value = edges.read(name)
        return (0, value, "") if value else (1, "", "")

    monkeypatch.setattr(autolink, "_read_key", read_key)

    spawner = Spawner()
    monkeypatch.setattr(roster, "pid_alive", lambda pid: pid in spawner.pids)
    monkeypatch.setattr(roster, "proc_start", lambda pid, platform=None: f"start-{pid}")
    liveness = autolink._liveness()
    monkeypatch.setattr(liveness, "pid_alive", lambda pid: pid in spawner.pids)
    monkeypatch.setattr(liveness, "proc_start", lambda pid, platform=None: f"start-{pid}")
    monkeypatch.setattr(roster, "WINDOWS_DIAL_MIN_SECONDS", 0, raising=False)

    class Rig:
        pass

    r = Rig()
    r.edges, r.roster, r.mux, r.autolink, r.spawner = edges, roster, mux, autolink, spawner
    r.home, r.key, r.sdir, r.monkeypatch = home, str(key), home / "unimatrix", monkeypatch
    return r


def start_supervisors(rig):
    """One real autolink pass; the (bridge, inbox) commands it spawned, with the reader log cleared."""
    rig.autolink.run(roster=rig.roster, boxes=[ALIAS], spawn=rig.spawner, agent_fn=lambda key: "unencrypted")
    bridge, inbox = rig.spawner.cmds
    assert Path(bridge[1]).name == "unimatrix-roster.py" and Path(inbox[1]).name == "unimatrix-mirror-all.py"
    for cmd in (bridge, inbox):
        assert cmd[cmd.index("--remote") + 1] == ALIAS
    rig.edges.reads.clear()
    rig.edges.traffic.clear()
    return bridge, inbox


def run_bridge(rig, cmd, polls=2, between=None):
    """The real roster main on autolink's arguments for `polls` polls; the roster ssh argv of each poll."""
    seen, marks = [], [0]

    def next_poll(seconds, own_start, sleep=None):
        seen.append([a for a in rig.edges.traffic[marks[-1]:] if a[-1] == "roster"])
        marks.append(len(rig.edges.traffic))
        if len(seen) >= polls:
            return True
        if between:
            between(len(seen))
        return False

    rig.monkeypatch.setattr(rig.roster, "wait_or_stop", next_poll)
    marks[0] = len(rig.edges.traffic)
    rig.roster.main(cmd[2:])
    assert len(seen) == polls
    return seen


def run_inbox(rig, cmd):
    """mirror-all's own arguments -> its mux_cmd -> the real inbox mux; the inbox-mux ssh argv."""
    mirror = load("unimatrix-mirror-all")
    cfg = mirror.parse_args(cmd[2:])
    child = mirror.mux_cmd(str(rig.sdir), cfg.remote, cfg.key, cfg.tunnel_remote)
    assert child[child.index("--remote") + 1] == ALIAS
    before = len(rig.edges.traffic)
    load("unimatrix-inbox").main(child[2:])
    argv = [a for a in rig.edges.traffic[before:] if a[-1] == "inbox-mux"]
    assert len(argv) == 1
    return argv[0]


def assert_route(argv, address):
    assert argv[-2] == f"kim@{address}"
    assert "StrictHostKeyChecking=yes" in argv and f"HostKeyAlias={ALIAS}" in argv


def assert_alias(argv):
    assert argv[-2] == ALIAS
    assert "StrictHostKeyChecking=accept-new" in argv and f"HostKeyAlias={ALIAS}" in argv


def link_state(rig):
    return rig.roster.read_link_state(rig.roster.link_state_path(ALIAS))


def stale(rig):
    return rig.autolink.stop_stale_supervisors(rig.roster, rig.sdir, lambda msg: None, time.time() + 1000)


def test_dead_alias_supervisors_dial_the_verified_address_and_are_not_stale(rig):
    bridge, inbox = start_supervisors(rig)
    polls = run_bridge(rig, bridge)
    for poll in polls:
        assert_route(poll[-1], ONE)
    assert_route(run_inbox(rig, inbox), ONE)
    assert link_state(rig) == "up"
    assert stale(rig) == []


def test_identity_stays_on_the_alias(rig):
    bridge, inbox = start_supervisors(rig)
    run_bridge(rig, bridge)
    run_inbox(rig, inbox)
    assert rig.mux.resolve_remote(ALIAS) == (ALIAS, ALIAS)
    assert rig.roster.link_state_path(ALIAS).is_file()
    assert [p.name for p in (rig.sdir / "link-state").iterdir()] == [f"{ALIAS}.json"]
    assert rig.autolink.read_record(rig.autolink.record_path(rig.sdir, ALIAS))["box"] == ALIAS
    assert Path(bridge[2]).name == f"bridge-{ALIAS}.log" and Path(inbox[2]).name == f"inbox-{ALIAS}.log"
    for argv in rig.edges.traffic:
        assert f"HostKeyAlias={ALIAS}" in argv


def test_broker_carrier_dials_the_verified_address_strictly_under_the_alias_box(rig):
    channel = rig.mux.for_remote(ALIAS, key=rig.key)
    assert channel.host == f"kim@{ONE}"
    assert channel.box == ALIAS  # names the broker lock
    broker = rig.mux.Broker(ALIAS, rig.key, ALIAS, rig.home)
    broker.handle({"cmd": "roster", "data": "", "timeout": 0.2, "host": channel.host})
    carrier = [a for a in rig.edges.traffic if a[-1] == "mux"]
    assert len(carrier) == 1
    assert_route(carrier[0], ONE)


def test_answering_tunnel_alias_does_not_displace_the_verified_address(rig):
    rig.edges.up = {TUNNEL_HOST, ONE}
    rig.monkeypatch.setenv("UNIMATRIX_TUNNEL_REMOTE", TUNNEL)
    bridge, inbox = start_supervisors(rig)
    for cmd in (bridge, inbox):
        assert cmd[cmd.index("--tunnel-remote") + 1] == TUNNEL
    assert rig.roster.lan_reachable(TUNNEL)
    for poll in run_bridge(rig, bridge):
        assert_route(poll[-1], ONE)
    assert_route(run_inbox(rig, inbox), ONE)


def test_route_that_stops_answering_is_replaced_on_the_next_poll(rig):
    bridge, _ = start_supervisors(rig)
    polls = run_bridge(rig, bridge, polls=3, between=lambda n: n == 2 and rig.edges.up.discard(ONE))
    assert_route(polls[1][-1], ONE)
    assert_route(polls[2][-1], TWO)


def test_when_no_address_answers_any_more_the_next_poll_returns_to_the_alias(rig):
    bridge, _ = start_supervisors(rig)
    polls = run_bridge(rig, bridge, polls=3, between=lambda n: n == 2 and rig.edges.up.clear())
    assert_route(polls[1][-1], ONE)
    assert_alias(polls[2][-1])


def test_no_route_reads_down_and_the_stale_check_can_fail(rig):
    bridge, _ = start_supervisors(rig)
    rig.edges.up.clear()
    run_bridge(rig, bridge)
    assert link_state(rig) == "down"
    assert stale(rig) == [ALIAS]


def test_wrong_host_key_is_never_dialled_and_never_reads_up(rig):
    bridge, inbox = start_supervisors(rig)
    rig.edges.good_keys.clear()
    run_bridge(rig, bridge)
    run_inbox(rig, inbox)
    assert link_state(rig) == "down"
    assert rig.edges.traffic
    for argv in rig.edges.traffic:
        assert_alias(argv)


def test_working_alias_is_dialled_as_before_and_no_address_list_is_read(rig):
    rig.edges.up.add(ALIAS_HOST)
    bridge, inbox = start_supervisors(rig)
    polls = run_bridge(rig, bridge)
    for poll in polls:
        assert_alias(poll[-1])
    assert_alias(run_inbox(rig, inbox))
    assert link_state(rig) == "up"
    assert not [n for n in rig.edges.reads if n.startswith("unimatrix.addresses.")]


def test_the_plain_ssh_probe_takes_the_tunnel_over_a_routed_dead_alias(rig) -> None:
    rig.edges.up = {TUNNEL_HOST, ONE}
    rig.monkeypatch.setenv("UNIMATRIX_TUNNEL_REMOTE", TUNNEL)
    dialled = []

    def run(cmd, **kw) -> subprocess.CompletedProcess:
        dialled.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    held = {f"HostKeyAlias={ALIAS}", "StrictHostKeyChecking=accept-new"}
    assert rig.autolink.probe(rig.roster, ALIAS, rig.key, run=run) is None
    assert dialled[-1][-2] == TUNNEL and held <= set(dialled[-1])

    # a name the caller gave is dialled as given
    assert rig.autolink.probe(rig.roster, ALIAS, rig.key, run=run, remote=TUNNEL) is None
    assert not held & set(dialled[-1])

    rig.edges.up = {ALIAS_HOST}
    rig.edges.good_keys.add(ALIAS)
    assert rig.autolink.probe(rig.roster, ALIAS, rig.key, run=run) is None
    assert dialled[-1][-2] == ALIAS and not held & set(dialled[-1])


def test_a_tunnel_is_dialled_under_the_alias_of_the_box_by_bridge_and_inbox(rig) -> None:
    rig.edges.up = {TUNNEL_HOST}
    rig.monkeypatch.setenv("UNIMATRIX_TUNNEL_REMOTE", TUNNEL)
    bridge, inbox = start_supervisors(rig)
    argvs = [poll[-1] for poll in run_bridge(rig, bridge)] + [run_inbox(rig, inbox)]
    for argv in argvs:
        assert argv[-2] == TUNNEL
        assert f"HostKeyAlias={ALIAS}" in argv and "StrictHostKeyChecking=accept-new" in argv


def test_every_supervisor_leg_picks_the_remote_under_its_own_key(rig) -> None:
    own = str(rig.home / "own-key")
    seen = []

    def pick(lan, tunnel=None, key=None) -> str:
        seen.append(key)
        return lan

    for name in ("unimatrix_bridge", "unimatrix_mirror_all", "unimatrix_inbox"):
        rig.monkeypatch.setitem(sys.modules, name, None)
    bridge, mirror = load("unimatrix-bridge"), load("unimatrix-mirror-all")
    inbox = load("unimatrix-inbox")
    for module in (bridge, mirror, inbox):
        rig.monkeypatch.setattr(module._roster(), "pick_remote", pick)
    cfg = types.SimpleNamespace(remote=ALIAS, tunnel_remote=TUNNEL, key=own)
    rig.sdir.mkdir(parents=True, exist_ok=True)
    bridge.cfg = cfg
    bridge._ssh_relay("capabilities", b"")
    mirror._send_stale_mark(cfg, "mirror-stale x")
    inbox.main(mirror.mux_cmd(str(rig.sdir), ALIAS, own, TUNNEL)[2:])
    assert seen == [own, own, own]


def test_autolink_log_says_supervisors_keep_the_alias(rig):
    start_supervisors(rig)
    log = (rig.sdir / "autolink.log").read_text(encoding="utf-8")
    assert (f"verified LAN route kim@{ONE}; supervisors keep {ALIAS} and dial a verified route "
            "while it does not answer") in log
