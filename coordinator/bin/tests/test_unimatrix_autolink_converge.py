"""converge_supervisors: stale and duplicate supervisors stop, one pair per alias starts. Spawn, kill and process reads are faked."""
import importlib.util
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
ALIAS = "example-operator@machine-b"
SINCE = 1000.0
OLD, NEW = 500.0, 1500.0


class FakeProc:
    def __init__(self, pid):
        self.pid = pid


class Spawner:
    def __init__(self):
        self.cmds = []
        self.next_pid = 5000

    def __call__(self, cmd):
        self.cmds.append(cmd)
        self.next_pid += 1
        return FakeProc(self.next_pid)


class Env:
    pass


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "settings"
    (home / "bin").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    engine = tmp_path / "engine"
    (engine / "coordinator_core").mkdir(parents=True)
    (engine / "pyproject.toml").write_text("", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(engine))
    monkeypatch.delenv("UNIMATRIX_TUNNEL_REMOTE", raising=False)
    monkeypatch.setenv("UNIMATRIX_AUTOLINK_NO_ROUTER", "1")
    monkeypatch.setenv("UNIMATRIX_TEST_ALLOWED_BOXES", f"{ALIAS} other")
    spec = importlib.util.spec_from_file_location("unimatrix_autolink", BIN / "unimatrix-autolink.py")
    al = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(al)
    monkeypatch.setattr(al, "pull_membership", lambda *a, **k: False)
    monkeypatch.setattr(al, "supervisor_code_since", lambda *a: 0.0)  # the fake pids may be real, older processes
    monkeypatch.setattr(al, "ssh_identity_file", lambda roster, alias, run=None: None)
    monkeypatch.setattr(al, "pin_key_value", lambda roster, run=None: None)
    roster = al._roster()
    live = set()
    monkeypatch.setattr(roster, "pid_alive", lambda pid: pid in live)
    monkeypatch.setattr(roster, "proc_start", lambda pid: f"start-{pid}")
    liveness = al._liveness()
    monkeypatch.setattr(liveness, "pid_alive", lambda pid: pid in live)
    monkeypatch.setattr(liveness, "proc_start", lambda pid, platform=None: roster.proc_start(pid))
    e = Env()
    e.home, e.al, e.roster, e.live = home, al, roster, live
    e.sdir = home / "unimatrix"
    e.sdir.mkdir(parents=True)
    e.key = Path(roster.default_key())
    e.key.parent.mkdir(parents=True)
    e.key.write_text("k")
    e.born = {}
    e.killed = []
    e.honour = True
    e.spawner = Spawner()

    def kill(pid):
        e.killed.append(pid)
        live.discard(pid)

    def sleep(_):
        if e.honour:
            for pid in list(live):
                if roster.stop_request_path(pid).exists():
                    live.discard(pid)

    def link():
        return al.run(roster=roster, spawn=e.spawner, probe_fn=lambda r, a, k, remote=None: None, self_names=set(),
                      boxes=[ALIAS], key_fn=lambda r, a: str(e.key), pull_fn=lambda *a: False, kill=kill,
                      ignore_backoff=True)

    e.kill, e.sleep, e.link = kill, sleep, link
    (home / "bin" / "_machine_local.py").write_text(
        "EXIT_OK, EXIT_NOT_FOUND = 0, 1\n\n\ndef _dead_repo_path(key, val):\n    return False\n\n\n"
        "def resolve_one(key, layers=None):\n"
        "    return (0, 'example-operator@machine-b') if key == 'unimatrix.far_boxes' else (1, None)\n")
    return e


def seed(e, alias, pids, born):
    e.live.update(pids)
    for p in pids:
        e.born[p] = born
    rec = {"bridge": {"pid": pids[0], "procStart": f"start-{pids[0]}"},
           "inbox": {"pid": pids[1], "procStart": f"start-{pids[1]}"}}
    path = e.sdir / f"autolink-{e.al.slug(alias)}.json"
    path.write_text(json.dumps(rec))
    return path


def converge(e, code_since=SINCE, **kw):
    kw.setdefault("scan", lambda: [])
    return e.al.converge_supervisors(e.roster, e.sdir, lambda m: None, code_since, kill=e.kill, wait=2,
                                     pid_alive=e.roster.pid_alive, sleep=e.sleep, link=e.link,
                                     started=lambda pid: e.born.get(pid), **kw)


def test_stale_pairs_are_stopped_and_exactly_one_new_pair_is_spawned(env):
    seed(env, ALIAS, (2001, 2002), OLD)
    out = converge(env)
    assert sorted(out["stopped"]) == [2001, 2002]
    assert out["started"] == [ALIAS]
    assert len(env.spawner.cmds) == 2
    assert env.live == set() and env.killed == []


def test_two_stale_pairs_for_one_alias_both_stop_and_one_pair_spawns(env):
    seed(env, ALIAS, (2001, 2002), OLD)
    seed(env, "example-operator@Machine-b.local", (2003, 2004), OLD)
    out = converge(env)
    assert sorted(out["stopped"]) == [2001, 2002, 2003, 2004]
    assert out["started"] == [ALIAS]
    assert len(env.spawner.cmds) == 2


def test_a_current_pair_stops_nothing_and_spawns_nothing(env):
    seed(env, ALIAS, (2001, 2002), NEW)
    out = converge(env)
    assert out == {"stopped": [], "started": [], "duplicates": []}
    assert env.spawner.cmds == [] and env.live == {2001, 2002}


def test_a_supervisor_ignoring_the_request_is_killed_when_pid_and_procstart_match(env):
    seed(env, ALIAS, (2001, 2002), OLD)
    env.honour = False
    out = converge(env)
    assert sorted(env.killed) == [2001, 2002]
    assert sorted(out["stopped"]) == [2001, 2002]


def test_a_reused_pid_whose_procstart_changed_is_never_killed(env):
    seed(env, ALIAS, (2001, 2002), OLD)
    env.honour = False
    env.roster.proc_start = lambda pid: "start-reused" if pid == 2002 else f"start-{pid}"
    converge(env)
    assert env.killed == [2001]
    assert 2002 in env.live


def test_an_unrecorded_live_supervisor_older_than_the_code_is_stopped(env):
    seed(env, ALIAS, (2001, 2002), NEW)
    env.live.add(3001)
    env.born[3001] = OLD
    out = converge(env, scan=lambda: [(3001, "bridge"), (2001, "bridge")])
    assert out["stopped"] == [3001]
    assert env.live == {2001, 2002}


def test_an_unrecorded_supervisor_born_after_the_code_is_left_alone(env):
    seed(env, ALIAS, (2001, 2002), NEW)
    env.live.add(3001)
    env.born[3001] = NEW
    out = converge(env, scan=lambda: [(3001, "bridge")])
    assert out["stopped"] == [] and 3001 in env.live


def test_code_since_none_stops_nothing_for_staleness(env):
    seed(env, ALIAS, (2001, 2002), OLD)
    env.live.add(3001)
    env.born[3001] = OLD
    out = converge(env, code_since=None, scan=lambda: [(3001, "bridge")])
    assert out["stopped"] == [] and env.live == {2001, 2002, 3001}
    assert env.spawner.cmds == []


def test_a_supervisor_with_an_unreadable_birth_is_not_judged_stale(env):
    seed(env, ALIAS, (2001, 2002), OLD)
    env.born.clear()
    out = converge(env)
    assert out["stopped"] == [] and env.live == {2001, 2002}


def test_a_duplicate_current_pair_is_reported_under_duplicates(env):
    seed(env, ALIAS, (2001, 2002), NEW)
    seed(env, "example-operator@Machine-b.local", (2003, 2004), NEW)
    out = converge(env)
    assert sorted(out["duplicates"]) == [2003, 2004]
    assert out["stopped"] == [] and env.live == {2001, 2002}


def test_the_ps_scan_matches_only_python_interpreters_running_a_supervisor_script(env, monkeypatch):
    al = env.al
    roster_py, mirror_py = BIN / "unimatrix-roster.py", BIN / "unimatrix-mirror-all.py"
    ps = "\n".join([
        f"  101 /usr/bin/python3 {roster_py} --loop",
        f"  102 /opt/venv/bin/python {mirror_py}",
        f"  103 vim {roster_py}",
        f"  104 grep unimatrix-roster.py {roster_py}",
        f"  105 /usr/bin/python3 -m other {BIN / 'unimatrix-send.py'}",
        f"  {al.os.getpid()} python3 {roster_py}",
        "  notapid python3 x",
    ])

    class Done:
        stdout = ps

    monkeypatch.setattr(al.sys, "platform", "linux")
    monkeypatch.setattr(al.subprocess, "run", lambda *a, **k: Done())
    assert al._scan_supervisor_processes(env.roster) == [(101, "bridge"), (102, "inbox")]
    monkeypatch.setattr(al.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("no ps")))
    assert al._scan_supervisor_processes(env.roster) == []
