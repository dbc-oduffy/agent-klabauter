"""The peer router under a 256-fd ceiling: 300 peers plus far mirror routes never fail a send."""
import errno
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
ROUTER = BIN / "unimatrix-peer-router.py"
_spec = importlib.util.spec_from_file_location("unimatrix_peer_router_fdb", ROUTER)
pr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pr)

pytestmark = [
    pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence,
    pytest.mark.skipif(os.name == "nt", reason="RLIMIT_NOFILE and AF_UNIX listeners are POSIX only"),
]

SOFT = 256
PEER_COUNT = 300
MIRROR_REMOTES = 6
MIRRORS_PER_REMOTE = 25
FAR_SID = "5a1f0c2e-1111-4222-8333-444455556666"

# Runs the real `main` of the router with only the vendor adapters and the Codex state DB faked.
LAUNCHER = r'''
import asyncio, errno, importlib.util, json, os, resource, sys

spec = importlib.util.spec_from_file_location("unimatrix_peer_router", os.environ["FDTEST_ROUTER"])
pr = importlib.util.module_from_spec(spec)
sys.modules["unimatrix_peer_router"] = pr
spec.loader.exec_module(pr)


class AnyRoot(dict):
    ROW = {"cwd": "/w", "source": "cli", "thread_source": "user", "agent_path": None}

    def get(self, key, default=None):
        return self.ROW

    def __contains__(self, key):
        return True

    def __getitem__(self, key):
        return self.ROW


pr.codex_thread_metadata = lambda home, targets=None: AnyRoot()


async def echo(peer, text):
    return "echo: " + text


pr.default_adapters = lambda: {"codex": echo, "agy": echo, "grok": echo, "mistral": echo, "muse": echo}

real_serve = pr.serve


async def serve(*args, **kwargs):
    with open(os.environ["FDTEST_RLIMIT_PROBE"], "w") as f:
        json.dump(resource.getrlimit(resource.RLIMIT_NOFILE), f)
    return await real_serve(*args, **kwargs)


pr.serve = serve

boom = {n for n in os.environ.get("FDTEST_EMFILE_PEERS", "").split(",") if n}
if boom:
    real_bind = pr.start_private_server
    doomed = {pr.peer_endpoint(n, os.environ["FDTEST_ENDPOINT_DIR"]) for n in boom}

    async def bind(handler, endpoint, *a, **k):
        if endpoint in doomed:
            raise OSError(errno.EMFILE, "Too many open files (injected)")
        return await real_bind(handler, endpoint, *a, **k)

    pr.start_private_server = bind

sys.exit(pr.main(sys.argv[1:]))
'''


class Router:
    """One spawned router process and the tmp dirs it owns."""

    def __init__(self, peers, hard, soft=SOFT, boom=()):
        self.root = Path(tempfile.mkdtemp(prefix="fdb-", dir="/tmp"))
        self.endpoints = self.root / "eps"
        self.state = self.root / "state"
        self.sessions = self.root / "sessions"
        for d in (self.endpoints, self.state, self.sessions, self.root / "settings"):
            d.mkdir()
        self.peers = peers
        (self.root / "peers.json").write_text(json.dumps(peers), encoding="utf-8")
        (self.root / "launcher.py").write_text(LAUNCHER, encoding="utf-8")
        self.rlimit_probe = self.root / "rlimit.json"
        self.log_path = self.state / "unimatrix-peer-router.log"
        self.env = {
            **os.environ,
            "FDTEST_ROUTER": str(ROUTER),
            "FDTEST_RLIMIT_PROBE": str(self.rlimit_probe),
            "FDTEST_ENDPOINT_DIR": str(self.endpoints),
            "FDTEST_EMFILE_PEERS": ",".join(boom),
            "COORDINATOR_SETTINGS_HOME": str(self.root / "settings"),
            "AGY_BRAIN_DIR": str(self.root / "agy-brain"),
            "UNIMATRIX_PEER_NAME": "probe",
        }
        self.stderr = open(self.root / "router.stderr", "wb")

        def limit():
            import resource
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))

        self.proc = subprocess.Popen(
            [sys.executable, str(self.root / "launcher.py"),
             "--peers", str(self.root / "peers.json"), "--sessions-dir", str(self.sessions),
             "--state-dir", str(self.state), "--endpoint-dir", str(self.endpoints)],
            env=self.env, stdout=self.stderr, stderr=self.stderr, preexec_fn=limit)

    @property
    def ctl(self):
        return pr.endpoint_path(pr.ROUTER_ENDPOINT_SEED, str(self.endpoints))

    def request(self, req):
        return pr.request_line(self.ctl, req)

    def wait_ready(self, timeout=60):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                break
            try:
                if self.request({"op": "ping"}).get("ok"):
                    return
            except Exception:
                pass
            time.sleep(0.2)
        raise AssertionError(f"router never answered ping (exit={self.proc.poll()})\n{self.diagnostics()}")

    def send(self, peer, text="fd-budget-probe"):
        return subprocess.run(
            [sys.executable, str(ROUTER), "send", "--as", "probe", "--endpoint-dir", str(self.endpoints), peer, text],
            env=self.env, capture_output=True, text=True, timeout=90)

    def log(self):
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def open_unix_listeners(self):
        """Open fds of the router that name a path under this router's endpoint dir."""
        out = subprocess.run(["lsof", "-nP", "-a", "-p", str(self.proc.pid), "-U"],
                             capture_output=True, text=True, timeout=60).stdout
        return sum(1 for line in out.splitlines() if str(self.endpoints) in line)

    def diagnostics(self):
        try:
            err = (self.root / "router.stderr").read_text(errors="replace")[-2000:]
        except OSError:
            err = ""
        return f"--- router log tail ---\n{self.log()[-2000:]}\n--- stderr tail ---\n{err}"

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(10)
        self.stderr.close()
        shutil.rmtree(self.root, ignore_errors=True)


@pytest.fixture
def holders():
    """Distinct live pids, since the router retires every Codex peer but one per shared pid."""
    procs = []

    def spawn(count):
        procs.extend(subprocess.Popen(["sleep", "600"], stdin=subprocess.DEVNULL) for _ in range(count))
        return [p.pid for p in procs[-count:]]

    yield spawn
    for p in procs:
        p.kill()
    for p in procs:
        p.wait()


def _peers(pids):
    return [{"name": f"codex-p{i:03d}", "vendor": "codex", "target": str(uuid.UUID(int=i + 1)),
             "codexPid": pid, "role": "em"} for i, pid in enumerate(pids)]


def _seed_mirrors(router):
    """Register far shared mirror routes through the control op that reaches `_bind_mirror_route`."""
    roster = pr._roster()
    owner = roster.supervisor_fields()
    seen = roster.FAR_SEEN_FIELD
    now = int(time.time() * 1000)
    results = []
    for r in range(MIRROR_REMOTES):
        remote = f"far-box-{r}"
        routes = []
        for i in range(MIRRORS_PER_REMOTE):
            far_pid = 10000 + r * 1000 + i
            routes.append({**owner, roster.FAR_SOCKET_FIELD: f"/far/{r}-{i}.sock", seen: now - 1000,
                           "sessionId": str(uuid.UUID(int=(r + 1) * 1000 + i + 1)),
                           "unimatrixFarName": f"far{r}-{i}", "name": f"far{r}-{i}.{remote}",
                           "farPid": far_pid, "unimatrixRemote": remote})
        results.append(router.request({"op": "sync-mirrors", "remote": remote, "key": f"key-{r}",
                                       "owner": owner, "routes": routes}))
    return results


@pytest.fixture
def hard_limit_ok():
    import resource
    _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard < 4096:
        pytest.skip(f"hard NOFILE limit {hard} is below the 4096 the raise case needs")
    return 4096


def test_three_hundred_peers_and_far_mirrors_at_256_fds_shed_one_bind_and_never_fail_a_send(holders):
    if shutil.which("lsof") is None:
        pytest.skip("lsof is needed to count the router's open listeners")
    peers = _peers(holders(PEER_COUNT))
    router = Router(peers, hard=SOFT)
    try:
        router.wait_ready()
        seeded = _seed_mirrors(router)
        sends = {name: router.send(name) for name in (peers[0]["name"], peers[PEER_COUNT // 2]["name"],
                                                       peers[-1]["name"])}
        failed = {n: (p.returncode, p.stderr.strip()) for n, p in sends.items() if p.returncode != 0}
        assert not failed, f"sends refused under a 256 soft limit: {failed}\nseed={seeded[:1]}\n{router.diagnostics()}"
        assert router.proc.poll() is None, f"router died\n{router.diagnostics()}"

        log = router.log()
        shed = [line for line in log.splitlines() if "FD-SHED" in line]
        assert shed, f"no FD-SHED line although {PEER_COUNT} peers plus mirrors exceed 256 fds\n{router.diagnostics()}"
        names = set()
        for line in shed:
            m = re.search(r"FD-SHED (face|mirror|transport) (\S+)", line)
            assert m, f"FD-SHED line does not name one kind and one peer: {line!r}"
            names.add(m.group(2))
        assert names

        budget = SOFT - max(64, SOFT // 4)
        open_listeners = router.open_unix_listeners()
        assert open_listeners <= budget, \
            f"{open_listeners} unix listeners open, budget is {budget}\n{router.diagnostics()}"
    finally:
        router.close()


def test_an_emfile_on_one_bind_logs_exactly_one_alarm_and_the_router_keeps_serving(holders):
    peers = [{"name": n, "vendor": "codex", "target": str(uuid.UUID(int=i + 1)), "codexPid": pid, "role": "em"}
             for i, (n, pid) in enumerate(zip(("codex-boom-1", "codex-boom-2", "codex-fine"), holders(3)))]
    router = Router(peers, hard=4096, soft=1024, boom=("codex-boom-1", "codex-boom-2"))
    try:
        router.wait_ready()
        router.send("codex-boom-1")
        router.send("codex-boom-2")
        ok = router.send("codex-fine")
        assert ok.returncode == 0, f"router stopped serving after one EMFILE bind: {ok.stderr}\n{router.diagnostics()}"
        assert router.proc.poll() is None, f"router died\n{router.diagnostics()}"
        alarms = [line for line in router.log().splitlines() if "FD-EMFILE-ALARM" in line]
        assert len(alarms) == 1, f"expected exactly one FD-EMFILE-ALARM, got {len(alarms)}\n{router.diagnostics()}"
    finally:
        router.close()


def test_a_soft_limit_of_256_under_a_higher_hard_limit_is_raised_before_serving(hard_limit_ok, holders):
    router = Router(_peers(holders(3)), hard=hard_limit_ok)
    try:
        router.wait_ready()
        soft, hard = json.loads(router.rlimit_probe.read_text())
        assert hard == hard_limit_ok
        assert soft > SOFT, f"soft NOFILE limit still {soft} when serving starts\n{router.diagnostics()}"
    finally:
        router.close()


def _stub_router(capacity_soft=100):
    import asyncio
    import types
    budget = pr._FdBudget(soft_limit=capacity_soft)
    stub = types.SimpleNamespace(fd_budget=budget, fd_active={}, faces={}, transport_servers={},
                                 transport_sending={}, mirror_routes={}, fd_unbound=set(),
                                 _mirror_for_key=lambda key: object())
    stub._fd_busy = lambda key: pr.Router._fd_busy(stub, key)

    async def evict(key):
        budget.release(key)
    stub._fd_evict = evict
    return stub, budget, asyncio


def test_a_face_bind_never_evicts_a_mirror_and_a_mirror_bind_evicts_an_idle_face():
    stub, budget, asyncio = _stub_router()
    for i in range(budget.capacity):
        budget.admit("mirror", f"mirror:/m{i}")
    admitted = asyncio.run(pr.Router._fd_admit(stub, "face", "codex-x", ("face",)))
    assert not admitted, "a face bind took a mirror's slot"
    assert budget.open_count == budget.capacity and all(budget.kind_of(f"mirror:/m{i}") for i in range(budget.capacity))

    stub, budget, asyncio = _stub_router()
    for i in range(budget.capacity):
        budget.admit("face", f"codex-f{i}")
        stub.faces[f"codex-f{i}"] = object()
    admitted = asyncio.run(pr.Router._fd_admit(stub, "mirror", "mirror:/new", ("face",)))
    assert admitted and budget.kind_of("mirror:/new") == "mirror"
