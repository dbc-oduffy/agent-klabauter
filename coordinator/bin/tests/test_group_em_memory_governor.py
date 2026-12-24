"""group-em-memory-governor: victim choice, protection, and the pause/resume loop."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_SRC = Path(__file__).resolve().parents[1] / "group-em-memory-governor.py"
_spec = importlib.util.spec_from_file_location("group_em_memory_governor", _SRC)
assert _spec is not None and _spec.loader is not None
gov = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = gov  # dataclass resolution needs the module registered
_spec.loader.exec_module(gov)

P = gov.Proc
_REAL_FIRE_CACHE_TRIM = gov.fire_cache_trim


@pytest.fixture(autouse=True)
def _fake_start_times(monkeypatch):
    # Fake pids have no real start time; without this every freeze is skipped and `ps` runs per pid.
    monkeypatch.setattr(gov, "process_start_time", lambda pid: 1.0)
    monkeypatch.setattr(gov, "process_start_times", lambda pids: {p: 1.0 for p in pids})


@pytest.fixture(autouse=True)
def _non_windows_host(monkeypatch):
    # The win32-only cache-trim hint must not leak into the pause/resume line assertions;
    # the hint tests set their own platform.
    monkeypatch.setattr(gov.sys, "platform", "linux")


@pytest.fixture(autouse=True)
def _no_trim_task(monkeypatch):
    # Default: BoxCacheTrim absent, so no test ever spawns a real schtasks.
    monkeypatch.setattr(gov, "fire_cache_trim", lambda bin_dir: None)
    monkeypatch.setattr(gov, "cache_gib", lambda bin_dir: None)


@pytest.fixture(autouse=True)
def _inline_marker(monkeypatch):
    # pytest runs under a Claude Code session; the marker keeps in-process main() calls inline.
    monkeypatch.setenv("COORDINATOR_GUARD_DETACHED", "1")


@pytest.fixture(autouse=True)
def _isolated_instance_lock(monkeypatch, tmp_path):
    # main() takes the instance lock; keep it out of the real managed Temp dir.
    monkeypatch.setattr(gov, "instance_lockfile", lambda: tmp_path / "instance-lock.json")


_DEFAULT_PROC_CEILING = gov.PROC_CEILING
_DEFAULT_PROC_GROWTH = gov.PROC_GROWTH


@pytest.fixture(autouse=True)
def _process_leg_off(monkeypatch):
    # Tests that wire no proc table would read the real box and could signal real processes.
    monkeypatch.setattr(gov, "PROC_CEILING", 0)
    monkeypatch.setattr(gov, "PROC_GROWTH", 0)


@pytest.fixture(autouse=True)
def real_signal_log(monkeypatch):
    # Leaf sentinel: kill_tree/signal_tree bind to psutil.Process.kill/suspend/resume and os.kill, so
    # trapping those covers def-time defaults, thaw_leftovers, main() and direct callers at once.
    # A fake pid can alias a real process (the runner included). Any call that reaches a leaf fails the
    # test at teardown; tests that need a kill inject their own kill_fn/signal_fn.
    log: list[tuple] = []

    import psutil  # hard dependency (owner_watchdog imports it); a missing one fails here by name

    for meth in ("kill", "suspend", "resume", "terminate"):
        monkeypatch.setattr(psutil.Process, meth, lambda self, _m=meth: log.append((_m, self.pid)))
    monkeypatch.setattr(gov.os, "kill", lambda pid, sig: log.append(("os.kill", pid, sig)))
    # The cache-trim leaf: `from file_cache_trim import fire_box_cache_trim` resolves through
    # coordinator/bin/lib and fires the live BoxCacheTrim scheduled task, which can kill the runner.
    # Pin an inert module in sys.modules (the import in fire_cache_trim then lands on it) and refuse any
    # schtasks spawn; fire_trim_task binds subprocess.run at def time, so the module pin is the cover.
    trap = types.ModuleType("file_cache_trim")
    trap.fire_box_cache_trim = lambda *a, **kw: log.append(("fire_box_cache_trim",))
    monkeypatch.setitem(sys.modules, "file_cache_trim", trap)
    real_run = subprocess.run

    def run_guard(args, *a, **kw):
        argv = args if isinstance(args, (list, tuple)) else [args]
        if argv and Path(str(argv[0])).stem.lower() == "schtasks":
            log.append(("schtasks", tuple(argv)))
            return subprocess.CompletedProcess(argv, 1, "", "")
        return real_run(args, *a, **kw)

    monkeypatch.setattr(subprocess, "run", run_guard)
    # Handed back to the test only for the sentinel's own proof; cleared there.
    yield log
    assert not log, f"a test reached a real signal leaf: {log}"


@pytest.fixture(autouse=True)
def _never_kill_a_real_tree(monkeypatch):
    # A stuck-critical run reaches kill_engine_runaway, whose default kill_fn is the real kill_tree;
    # tests that assert a kill inject their own.
    real_run = gov.run

    def run(args, *a, **kw):
        kw.setdefault("kill_fn", lambda tree: None)
        kw.setdefault("signal_fn", lambda tree, stop: None)
        kw.setdefault("footprint_fn", lambda: {})
        return real_run(args, *a, **kw)

    monkeypatch.setattr(gov, "run", run)


@pytest.fixture(autouse=True)
def _group_em_live_by_default(monkeypatch):
    monkeypatch.setattr(gov, "group_em_live", lambda: True)


def _args(**kw):
    base = dict(interval=0, max_pauses=3, resume_after=2, psi_full=10.0, avail_pct=5.0,
                runaway_mb=0, runaway_every=1)
    base.update(kw)
    return argparse.Namespace(**base)


PROCS = [
    P(10, 1, 900, 3500, "node /x/typescript/lib/tsserver.js --useInferredProjectPerProjectRoot"),
    P(11, 1, 5000, 400, "/x/.local/bin/claude --plugin-dir /x"),
    P(20, 1, 300, 2000, "node /x/next/dist/bin/next-server"),
    P(30, 1, 60, 900, "node /x/vitest/vitest.mjs run src --maxWorkers=4"),
    P(31, 30, 50, 500, "node /x/vitest/dist/workers/forks.js"),
    P(40, 1, 10, 1200, "node /x/firebase-tools/lib/bin/firebase.js deploy --only hosting"),
    P(41, 1, 5, 800, "node /x/scratch/deploy-905588/node_modules/.bin/next build"),
    P(50, 1, 1, 100, "node /x/vitest/vitest.mjs run tiny"),
    P(60, 1, 20, 600, "node /x/X/coordinator-content-repo/node_modules/.bin/vitest run"),
]


def test_largest_freeable_tree_is_chosen():
    # 41 and 40 sit inside a deploy; 50 is under the RSS floor; 20 frees 2000MB, the most.
    assert gov.choose_victim(PROCS, set(), self_pid=999).pid == 20


def test_repo_name_containing_claude_is_not_protected():
    assert gov.is_candidate(PROCS[-1], self_pid=999)


def test_harness_language_server_and_deploy_are_protected():
    for pid in (10, 11, 40, 41):
        assert not gov.is_candidate(next(p for p in PROCS if p.pid == pid), self_pid=999)


def test_already_paused_is_skipped():
    assert gov.choose_victim(PROCS, {20}, self_pid=999).pid == 30


def test_descendants_include_workers():
    assert sorted(gov.descendants(30, PROCS)) == [30, 31]


def test_pause_on_critical_then_resume_after_calm():
    verdicts = iter([True, False, False, False])
    lines, calls = [], []
    gov.run(_args(), emit=lines.append, sample=lambda: next(verdicts), procs_fn=lambda: PROCS,
            signal_fn=lambda pids, stop: calls.append((tuple(pids), stop)),
            sleep=lambda s: None, max_ticks=4)
    assert lines[0].startswith("GOVERNOR PAUSED pid=20")
    assert lines[1] == "GOVERNOR RESUMED pid=20"
    assert calls == [((20,), True), ((20,), False)]
    assert len(lines) == 2


def test_quiet_when_never_critical():
    lines = []
    gov.run(_args(), emit=lines.append, sample=lambda: False, procs_fn=lambda: PROCS,
            signal_fn=lambda *a: None, sleep=lambda s: None, max_ticks=10)
    assert lines == []


def test_escalates_then_gives_up_once():
    lines = []
    gov.run(_args(max_pauses=2), emit=lines.append, sample=lambda: True, procs_fn=lambda: PROCS,
            signal_fn=lambda *a: None, sleep=lambda s: None, max_ticks=12)
    assert [line.split()[1] for line in lines] == [
        "PAUSED", "PAUSED", "STILL-CRITICAL", "RESUMED-ON-EXIT"]
    assert "pid=20" in lines[0] and "pid=30" in lines[1]


def test_exit_resumes_anything_still_paused():
    verdicts = iter([True])
    calls = []

    def sample():
        try:
            return next(verdicts)
        except StopIteration:
            raise SystemExit(0)  # stands in for SIGTERM at Monitor expiry

    try:
        gov.run(_args(), emit=lambda line: None, sample=sample, procs_fn=lambda: PROCS,
                signal_fn=lambda pids, stop: calls.append((tuple(pids), stop)),
                sleep=lambda s: None)
    except SystemExit:
        pass
    assert calls == [((20,), True), ((20,), False)]


def test_runaway_flagged_once_per_pid_without_signalling():
    lines, calls = [], []
    gov.run(_args(runaway_mb=12288), emit=lines.append, sample=lambda: False,
            procs_fn=lambda: PROCS, signal_fn=lambda *a: calls.append(a), sleep=lambda s: None,
            max_ticks=3, footprint_fn=lambda: {20: 66560.0, 30: 900.0})
    assert lines == ["GOVERNOR RUNAWAY pid=20 footprint=66560MB cmd=node /x/next/dist/bin/next-server"]
    assert calls == []


RAG_TREE = [
    P(70, 1, 30, 200, "python /x/project_rag_scripts/structural_index_refresh.py --run-and-record"),
    P(71, 70, 29, 150, "python /x/project_rag_scripts/structural_index_refresh.py ensure"),
    P(72, 1, 5, 2000, "python /x/project_rag_scripts/server.py"),
]


def _channel(tmp_path, *lines):
    path = tmp_path / "box" / "admission.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _crit(procs, path, ticks=1, notice_fn=None):
    lines, calls = [], []
    kw = {"notice_fn": notice_fn} if notice_fn else {}
    gov.run(_args(), emit=lines.append, sample=lambda: True, procs_fn=lambda: procs,
            signal_fn=lambda pids, stop: calls.append((tuple(pids), stop)),
            sleep=lambda s: None, max_ticks=ticks, notice_path=path, **kw)
    return lines, calls


def test_noticed_example_retrieval_repo_ensure_tree_is_paused_at_critical(tmp_path):
    path = _channel(tmp_path, '{"phase":"START","pids":[70],"note":"declared_peak_mb=6144"}')
    lines, calls = _crit(RAG_TREE, path)
    assert lines[0].startswith("GOVERNOR PAUSED pid=70")
    assert calls[0] == ((70, 71), True)


def test_unnoticed_example_retrieval_repo_server_is_never_paused(tmp_path):
    path = _channel(tmp_path, '{"phase":"START","pids":[70]}')
    lines, calls = _crit([RAG_TREE[2]], path)
    assert lines == [] and calls == []


def test_absent_or_malformed_channel_changes_nothing(tmp_path):
    for path in (tmp_path / "missing.jsonl", None):
        lines, _ = _crit(RAG_TREE, path)
        assert lines == []
    path = _channel(tmp_path, "not json", '{"phase":"START","pids":"x"}', "[1]")
    assert _crit(RAG_TREE, path)[0] == []


def test_calm_sample_never_reads_the_channel(tmp_path):
    reads = []
    gov.run(_args(), emit=lambda line: None, sample=lambda: False, procs_fn=lambda: RAG_TREE,
            signal_fn=lambda *a: None, sleep=lambda s: None, max_ticks=5,
            notice_path=tmp_path / "x", notice_fn=lambda p, procs: reads.append(1) or frozenset())
    assert reads == []


def test_dead_noticed_pid_is_ignored(tmp_path):
    path = _channel(tmp_path, '{"phase":"START","pids":[999]}', '{"phase":"END","pids":[70]}')
    assert gov.read_noticed_pids(path, RAG_TREE) == frozenset()


CONHOSTS = [
    P(80, 1, 5, 8, r"C:\Windows\System32\conhost.exe 0x4"),
    P(81, 1, 4, 7, "conhost.exe"),
]


def test_noticed_conhost_is_never_paused_and_only_hint_is_emitted(tmp_path, monkeypatch):
    monkeypatch.setattr(gov.sys, "platform", "win32")
    path = _channel(tmp_path, '{"phase":"START","pids":[80,81]}')
    lines, calls = _crit(CONHOSTS, path, ticks=3)
    assert calls == []
    assert len(lines) == 1 and lines[0].startswith("GOVERNOR CACHE-TRIM-HINT")


def test_noticed_process_under_rss_floor_is_not_paused(tmp_path):
    small = [P(90, 1, 5, 50, "python /x/job.py"), P(91, 90, 4, 40, "python /x/worker.py")]
    path = _channel(tmp_path, '{"phase":"START","pids":[90]}')
    lines, calls = _crit(small, path)
    assert calls == [] and all("PAUSED" not in line for line in lines)


def test_noticed_tree_over_floor_is_still_paused(tmp_path):
    big = [P(90, 1, 5, 50, "python /x/job.py"), P(91, 90, 4, 400, "python /x/worker.py")]
    path = _channel(tmp_path, '{"phase":"START","pids":[90]}')
    lines, calls = _crit(big, path)
    assert calls[0] == ((90, 91), True)


def test_noticed_harness_process_stays_protected(tmp_path):
    path = _channel(tmp_path, '{"phase":"START","pids":[11]}')
    assert _crit(PROCS, path)[1][0][0] == (20,)


# Freezing a store owner mid-write stalls or half-applies every client's write (example-stats-repo pid 70608).
STORE_OWNERS = [
    r"C:\Program Files\nodejs\node.exe --import tsx E:\example-stats-repo\packages\ddct\adapters\master\owner.ts E:\example-stats-repo\.ddct\pglite",  # abs-path-ok: the exact command line the governor froze
    "postgres -D /var/lib/postgresql/data",
    "/usr/sbin/mysqld --basedir=/usr",
    "node --import tsx ./pglite-server.ts",
    "sqlite3 ./app.db",
]


@pytest.mark.parametrize("cmd", STORE_OWNERS)
def test_store_and_database_owners_are_never_candidates(cmd):
    assert not gov.is_candidate(P(70608, 1, 5, 302, cmd), self_pid=999)


def test_tail_read_is_bounded_and_drops_the_cut_line(tmp_path):
    old = '{"phase":"START","pids":[70]}'
    pad = '{"phase":"END","pids":[],"note":"' + "x" * 200 + '"}'
    path = _channel(tmp_path, old, *([pad] * 400))
    assert gov.read_noticed_pids(path, RAG_TREE) == frozenset()


def test_ended_launch_pid_is_not_noticed(tmp_path):
    path = _channel(tmp_path, '{"phase":"START","pids":[70]}', '{"phase":"END","pids":[70]}')
    assert gov.read_noticed_pids(path, RAG_TREE) == frozenset()


def test_runaway_reads_footprint_only_every_n_ticks():
    reads = []
    gov.run(_args(runaway_mb=12288, runaway_every=6), emit=lambda line: None, sample=lambda: False,
            procs_fn=lambda: PROCS, signal_fn=lambda *a: None, sleep=lambda s: None,
            max_ticks=12, footprint_fn=lambda: reads.append(1) or {})
    assert len(reads) == 2


def test_help_exits_zero():
    import pytest

    with pytest.raises(SystemExit) as exc:
        gov.main(["--help"])
    assert exc.value.code == 0


def _stream(verdicts, tmp_path, plat="win32", sibling=True, monkeypatch=None, clock=None, cache=None):
    if sibling:
        (tmp_path / "trim-file-cache.py").write_text("")
    monkeypatch.setattr(gov.sys, "platform", plat)
    it = iter(verdicts)
    lines = []
    gov.run(_args(resume_after=1), emit=lines.append, sample=lambda: next(it), procs_fn=lambda: PROCS,
            signal_fn=lambda *a: None, sleep=lambda s: None, max_ticks=len(verdicts),
            bin_dir=tmp_path, **({"clock": clock} if clock else {}),
            **({"cache_gib_fn": cache} if cache else {}))
    return lines


def _tick(step):
    t = iter(range(0, 10 ** 6, step))
    return lambda: next(t)


def _hints(lines):
    return [x for x in lines if "CACHE-TRIM-HINT" in x]


def test_hint_prints_once_across_critical_streak(tmp_path, monkeypatch):
    lines = _stream([True, True, True], tmp_path, monkeypatch=monkeypatch)
    assert _hints(lines) == [
        f'GOVERNOR CACHE-TRIM-HINT run elevated: python "{tmp_path.as_posix()}/trim-file-cache.py" --apply']


def test_hint_rearms_after_calm(tmp_path, monkeypatch):
    lines = _stream([True, False, True], tmp_path, monkeypatch=monkeypatch, clock=_tick(1000))
    assert len(_hints(lines)) == 2


def _fired(lines):
    return [x for x in lines if x.startswith("GOVERNOR CACHE-TRIM fired")]


def test_task_present_fires_once_per_episode_and_replaces_the_hint(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(gov, "fire_cache_trim",
                        lambda bin_dir: calls.append(bin_dir) or "2026-10-28T16:00:00Z system cache 11.6 -> 3.0 GB")
    lines = _stream([True, True, True], tmp_path, monkeypatch=monkeypatch)
    assert len(calls) == 1
    assert _fired(lines) == ["GOVERNOR CACHE-TRIM fired 2026-10-28T16:00:00Z system cache 11.6 -> 3.0 GB"]
    assert _hints(lines) == []


def test_task_present_refires_after_calm(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(gov, "fire_cache_trim", lambda bin_dir: calls.append(1) or "tail")
    _stream([True, False, True], tmp_path, monkeypatch=monkeypatch, clock=_tick(1000))
    assert len(calls) == 2


def test_cooldown_blocks_refire_after_calm_then_allows(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(gov, "fire_cache_trim", lambda bin_dir: calls.append(1) or "tail")
    _stream([True, False, True, False, True], tmp_path, monkeypatch=monkeypatch, clock=_tick(400))
    assert len(calls) == 2  # reads 0 (fire), 400 (inside cooldown), 800 (past it)


def test_cooldown_also_rate_limits_the_hint_when_no_task(tmp_path, monkeypatch):
    lines = _stream([True, False, True], tmp_path, monkeypatch=monkeypatch, clock=_tick(100))
    assert len(_hints(lines)) == 1


def test_cache_not_the_cause_fires_nothing_and_hints_nothing(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(gov, "fire_cache_trim", lambda bin_dir: calls.append(1) or "tail")
    lines = _stream([True, True], tmp_path, monkeypatch=monkeypatch, cache=lambda: 2.0)
    assert calls == [] and _hints(lines) == [] and _fired(lines) == []


def test_cache_big_fires(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(gov, "fire_cache_trim", lambda bin_dir: calls.append(1) or "tail")
    _stream([True], tmp_path, monkeypatch=monkeypatch, cache=lambda: 46.0)
    assert len(calls) == 1


def test_task_never_fired_outside_a_critical_episode_or_off_win32(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(gov, "fire_cache_trim", lambda bin_dir: calls.append(1) or "tail")
    _stream([False, False], tmp_path, monkeypatch=monkeypatch)
    _stream([True, True], tmp_path, plat="linux", monkeypatch=monkeypatch)
    assert calls == []


def test_task_absent_keeps_the_hint_line(tmp_path, monkeypatch, real_signal_log):
    # The real function runs against the inert leaf (no task fires, no kill); its None is the absent path.
    assert _REAL_FIRE_CACHE_TRIM(tmp_path) is None
    assert [e[0] for e in real_signal_log] == ["fire_box_cache_trim"]
    real_signal_log.clear()
    monkeypatch.setattr(gov, "fire_cache_trim", _REAL_FIRE_CACHE_TRIM)
    lines = _stream([True, True], tmp_path, monkeypatch=monkeypatch)
    assert _fired(lines) == [] and len(_hints(lines)) == 1
    real_signal_log.clear()


def test_trim_error_falls_back_to_the_hint(tmp_path, monkeypatch):
    def boom(bin_dir):
        raise OSError("schtasks")

    monkeypatch.setattr(gov, "fire_cache_trim", boom)
    assert len(_hints(_stream([True], tmp_path, monkeypatch=monkeypatch))) == 1


def test_hint_silent_on_linux(tmp_path, monkeypatch):
    assert _hints(_stream([True, True], tmp_path, plat="linux", monkeypatch=monkeypatch)) == []


def test_hint_unavailable_when_sibling_absent(tmp_path, monkeypatch):
    lines = _stream([True], tmp_path, sibling=False, monkeypatch=monkeypatch)
    assert _hints(lines) == [
        "GOVERNOR CACHE-TRIM-HINT unavailable: trim-file-cache.py not beside the governor"]


def test_hint_spawns_nothing(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("spawn")

    monkeypatch.setattr(gov.subprocess, "run", boom)
    monkeypatch.setattr(gov.subprocess, "Popen", boom)
    assert gov.cache_trim_hint(tmp_path).startswith("GOVERNOR CACHE-TRIM-HINT")
    assert _hints(_stream([True, True], tmp_path, monkeypatch=monkeypatch))


def test_verdicts_identical_with_and_without_sibling(tmp_path, monkeypatch):
    seq = [True, True, False, False]
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    a = _stream(seq, tmp_path / "a", sibling=True, monkeypatch=monkeypatch)
    b = _stream(seq, tmp_path / "b", sibling=False, monkeypatch=monkeypatch)
    strip = lambda ls: [x for x in ls if "CACHE-TRIM-HINT" not in x]
    assert strip(a) == strip(b) and any("PAUSED" in x for x in a) and any("RESUMED" in x for x in a)


def test_help_exits_zero_on_linux():
    with pytest.raises(SystemExit) as exc:
        gov.main(["--help"])
    assert exc.value.code == 0


def test_pids_are_in_pidfile_before_freeze_and_cleared_on_resume(tmp_path):
    pidfile = tmp_path / "frozen.json"
    seen = []
    verdicts = iter([True, False, False])

    def signal_fn(pids, stop):
        seen.append((stop, pidfile.exists() and sorted(
            e["pid"] for e in json.loads(pidfile.read_text())["frozen"])))

    gov.run(_args(), emit=lambda line: None, sample=lambda: next(verdicts), procs_fn=lambda: PROCS,
            signal_fn=signal_fn, sleep=lambda s: None, max_ticks=3, pidfile=pidfile)
    assert seen[0] == (True, [20])  # recorded before the freeze signal
    assert seen[1][0] is False
    assert not pidfile.exists()


def test_finally_thaw_clears_pidfile(tmp_path):
    pidfile = tmp_path / "frozen.json"

    def sample():
        if pidfile.exists():
            raise SystemExit(0)
        return True

    try:
        gov.run(_args(), emit=lambda line: None, sample=sample, procs_fn=lambda: PROCS,
                signal_fn=lambda pids, stop: None, sleep=lambda s: None, pidfile=pidfile)
    except SystemExit:
        pass
    assert not pidfile.exists()


def test_start_thaws_leftover_pids_before_first_sample(tmp_path):
    pidfile = tmp_path / "frozen.json"
    _record(pidfile, 999999, 5.0, [(70, 7.0), (71, 8.0)])  # a governor hard-killed mid-freeze
    calls = []
    _run_start(pidfile, calls, {70: 7.0, 71: 8.0}.get)
    assert calls == [((70, 71), False), "sample"]
    assert not pidfile.exists()


def _record(pidfile, owner, owner_start, frozen):
    pidfile.write_text(json.dumps({
        "governor_pid": owner, "governor_start_time": owner_start,
        "frozen": [{"pid": p, "start_time": s} for p, s in frozen]}))


def _run_start(pidfile, calls, start_time_fn):

    def sample():
        calls.append("sample")
        return False

    gov.run(_args(), emit=lambda line: None, sample=sample, procs_fn=lambda: PROCS,
            signal_fn=lambda pids, stop: calls.append((tuple(pids), stop)),
            sleep=lambda s: None, max_ticks=1, pidfile=pidfile, start_time_fn=start_time_fn)


def test_alive_owner_thaws_nothing_and_keeps_file(tmp_path):
    pidfile = tmp_path / "frozen.json"
    _record(pidfile, 10, 100.0, [(70, 7.0)])
    times = {10: 100.5, 70: 7.0}
    calls = []
    assert gov.thaw_leftovers(pidfile, lambda p, s: calls.append(p), times.get) == []
    assert calls == [] and pidfile.exists()


def test_reused_pid_is_skipped(tmp_path):
    pidfile = tmp_path / "frozen.json"
    _record(pidfile, 10, 100.0, [(70, 7.0), (71, 8.0)])
    times = {70: 999.0, 71: 8.0}  # owner dead; pid 70 now a different process
    calls = []
    assert gov.thaw_leftovers(pidfile, lambda p, s: calls.append((p, s)), times.get) == [71]
    assert calls == [([71], False)]


def test_dead_owner_matching_pids_thawed_and_file_cleared(tmp_path):
    pidfile = tmp_path / "frozen.json"
    _record(pidfile, 10, 100.0, [(70, 7.0)])
    times = {70: 7.0, 10: 555.0}  # owner pid reused by another process
    calls = []
    assert gov.thaw_leftovers(pidfile, lambda p, s: calls.append(p), times.get) == [70]
    assert calls == [[70]] and not pidfile.exists()


def test_thaw_leftovers_ignores_missing_and_malformed(tmp_path):
    calls = []
    assert gov.thaw_leftovers(tmp_path / "none.json", lambda p, s: calls.append(p)) == []
    bad = tmp_path / "bad.json"
    bad.write_text("not json")
    assert gov.thaw_leftovers(bad, lambda p, s: calls.append(p)) == []
    assert calls == [] and not bad.exists()


def test_footprint_mb_from_rusage_reads_phys_footprint_field():
    import struct
    buf = bytearray(256)
    struct.pack_into("<Q", buf, 72, 3 * 1048576)
    struct.pack_into("<Q", buf, 64, 999 * 1048576)  # ri_resident_size is a different field
    assert gov.footprint_mb_from_rusage(bytes(buf)) == 3.0


@pytest.mark.skipif(sys.platform != "darwin", reason="libproc is darwin-only")
def test_darwin_footprints_spawn_nothing_and_include_self(monkeypatch):
    import os

    def boom(*a, **k):
        raise AssertionError("footprints spawned a process")

    monkeypatch.setattr(gov.subprocess, "run", boom)
    monkeypatch.setattr(gov.subprocess, "Popen", boom)
    out = gov._darwin_footprints(top_n=100000)
    assert os.getpid() in out and out[os.getpid()] > 0
    assert len(gov._darwin_footprints(top_n=3)) == 3


def test_default_pidfile_thaw_also_resumes_the_legacy_pidfile(tmp_path, monkeypatch):
    managed, legacy = tmp_path / "managed.json", tmp_path / "legacy.json"
    monkeypatch.setattr(gov, "default_pidfile", lambda: managed)
    monkeypatch.setattr(gov, "legacy_pidfile", lambda: legacy)
    _record(legacy, 999999, 5.0, [(70, 7.0)])  # frozen by a pre-upgrade governor
    calls = []
    assert gov.thaw_leftovers(managed, lambda p, s: calls.append(p), {70: 7.0}.get) == [70]
    assert calls == [[70]] and not legacy.exists()


def test_injected_pidfile_does_not_read_the_legacy_pidfile(tmp_path, monkeypatch):
    injected, legacy = tmp_path / "injected.json", tmp_path / "legacy.json"
    monkeypatch.setattr(gov, "default_pidfile", lambda: tmp_path / "managed.json")
    monkeypatch.setattr(gov, "legacy_pidfile", lambda: legacy)
    _record(legacy, 999999, 5.0, [(70, 7.0)])
    calls = []
    assert gov.thaw_leftovers(injected, lambda p, s: calls.append(p), {70: 7.0}.get) == []
    assert calls == [] and legacy.exists()


def test_pidfile_resolution_survives_an_unresolvable_engine(monkeypatch):
    monkeypatch.setattr(gov, "_temp_layout", lambda: None)
    assert gov.default_pidfile().name == "group-em-memory-governor.frozen.json"
    assert gov.legacy_pidfile().name == gov.default_pidfile().name
    assert gov.legacy_pidfile().parent != gov.default_pidfile().parent


def _klabauter_mirror(tmp_path: Path) -> Path:
    """A published-mirror shaped tree: engine marker, bin + lib, and no hooks/scripts/_engine_root.py."""
    import shutil

    bin_src = _SRC.parent
    root = tmp_path / "mirror"
    (root / "coordinator_core").mkdir(parents=True)
    (root / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    dest = root / "coordinator" / "bin"
    dest.mkdir(parents=True)
    shutil.copy2(_SRC, dest / _SRC.name)
    shutil.copytree(bin_src / "lib", dest / "lib", ignore=shutil.ignore_patterns("__pycache__"))
    assert not (root / "coordinator" / "hooks" / "scripts" / "_engine_root.py").exists()
    return root


def test_place_engine_on_path_resolves_from_a_klabauter_shaped_tree(tmp_path, monkeypatch):
    root = _klabauter_mirror(tmp_path)
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    monkeypatch.setattr(sys, "path", list(sys.path))
    for name in ("cc_invoke", "engine_bootstrap", "lib"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    spec = importlib.util.spec_from_file_location(
        "group_em_memory_governor_mirror", root / "coordinator" / "bin" / _SRC.name)
    mirror = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mirror
    try:
        spec.loader.exec_module(mirror)
        assert mirror._place_engine_on_path() is True
        assert sys.path[0] == str(root.resolve())
    finally:
        sys.modules.pop(spec.name, None)
        for name in ("cc_invoke", "engine_bootstrap", "lib"):
            sys.modules.pop(name, None)


class _FakePopen:
    calls: list = []
    fail = False

    def __init__(self, cmd, **kw):
        if _FakePopen.fail:
            raise OSError("breakaway refused")
        _FakePopen.calls.append((cmd, kw))
        self.pid = 4242


@pytest.fixture
def relaunch(monkeypatch, tmp_path):
    """A session-parented start with the spawn faked: no marker, injected ancestry, fake popen."""
    import subprocess

    monkeypatch.delenv("COORDINATOR_GUARD_DETACHED", raising=False)
    monkeypatch.setenv("COORDINATOR_GUARD_FAKE_SESSION", "1")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    _FakePopen.calls, _FakePopen.fail = [], False
    monkeypatch.setattr(subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(gov, "run", lambda *a, **k: pytest.fail("run reached on a relaunch"))
    return tmp_path


def test_session_start_relaunches_detached_and_exits_zero(relaunch, capsys):
    log = relaunch / "g.log"
    with pytest.raises(SystemExit) as exc:
        gov.main(["--interval", "3", "--log", str(log)])
    assert exc.value.code == 0
    assert f"DETACHED group-em-memory-governor pid=4242 log={log}" in capsys.readouterr().out
    (cmd, kw), = _FakePopen.calls
    assert kw["env"]["COORDINATOR_GUARD_DETACHED"] == "1"
    assert cmd[-2:] == ["--log", str(log)] and "--interval" in cmd


def test_default_log_is_settings_home_scratch_governor_log(relaunch):
    with pytest.raises(SystemExit):
        gov.main([])
    (cmd, _), = _FakePopen.calls
    assert cmd[-2:] == ["--log", str(relaunch / "home" / "scratch" / "governor.log")]


def test_strict_spawn_failure_exits_five_with_one_line_remedy(relaunch, capsys):
    _FakePopen.fail = True
    with pytest.raises(SystemExit) as exc:
        gov.main(["--log", str(relaunch / "g.log")])
    assert exc.value.code == 5
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and err[0].startswith("group-em-memory-governor: cannot leave")


def test_marker_set_runs_inline(monkeypatch):
    reached = []
    monkeypatch.setattr(gov, "run", lambda *a, **k: reached.append(1))
    monkeypatch.setattr(gov, "resolve_notice_path", lambda: None)
    monkeypatch.setattr(gov, "default_pidfile", lambda: None)
    gov.main([])
    assert reached == [1]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process-time gate")
@pytest.mark.spawns_process
@pytest.mark.cadence
def test_relaunching_parent_costs_under_budget(tmp_path, monkeypatch):
    import os
    import re
    import subprocess

    monkeypatch.undo()  # drop the module fixtures: this test spawns for real
    tests_dir = Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location(
        "box_memory_cli_process_time", tests_dir / "test_box_memory_cli_process_time.py")
    pt = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pt)
    env = {k: v for k, v in os.environ.items() if k != "COORDINATOR_GUARD_DETACHED"}
    env.update(COORDINATOR_GUARD_FAKE_SESSION="1", COORDINATOR_SETTINGS_HOME=str(tmp_path))
    proc = subprocess.Popen(
        [sys.executable, str(_SRC), "--log", str(tmp_path / "g.log")],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    out, err = proc.communicate(timeout=30)
    m = re.search(rb"pid=(\d+)", out)
    try:
        assert proc.returncode in (0, 5), err
        assert pt._cpu_seconds(proc) < 0.5
    finally:
        # Trap: "already running pid=N" names the box's live governor; kill only one that
        # carries this test's own tmp_path log on its cmdline.
        if m and _launched_by_this_test(int(m.group(1)), tmp_path):
            subprocess.run(["taskkill", "/F", "/T", "/PID", m.group(1).decode()],
                           capture_output=True, check=False,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _launched_by_this_test(pid: int, tmp_path: Path) -> bool:
    import psutil
    try:
        return any(str(tmp_path) in tok for tok in psutil.Process(pid).cmdline())
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False


def _headroom(avails, verdicts=None):
    a, v = iter(avails), iter(verdicts or [False] * len(avails))
    lines = []
    gov.run(_args(), emit=lines.append, sample=lambda: next(v), procs_fn=lambda: PROCS,
            signal_fn=lambda *x: None, sleep=lambda s: None, max_ticks=len(avails),
            avail_fn=lambda: next(a))
    return [x for x in lines if "HEADROOM" in x]


def test_headroom_prints_exactly_one_line_low_to_high():
    assert _headroom([5.0, 5.5, 6.0, 58.0, 58.5, 59.0]) == ["GOVERNOR HEADROOM available=58.0"]


def test_headroom_silent_under_threshold_and_without_avail_fn():
    assert _headroom([5.0, 8.0, 12.9]) == []
    lines = []
    gov.run(_args(), emit=lines.append, sample=lambda: False, procs_fn=lambda: PROCS,
            signal_fn=lambda *x: None, sleep=lambda s: None, max_ticks=3)
    assert lines == []


def test_headroom_fires_when_calm_returns_after_paused():
    lines = _headroom([2.0, 2.0, 3.0, 3.1], [True, True, False, False])
    assert lines == ["GOVERNOR HEADROOM available=3.1"]


def test_headroom_rearms_from_the_lower_mark_after_a_fall():
    assert len(_headroom([30.0, 10.0, 20.0, 21.0])) == 1


def test_place_engine_on_path_is_false_when_the_engine_is_unresolvable(monkeypatch):
    import types

    fake = types.ModuleType("cc_invoke")
    fake.ensure_engine_on_path = lambda _f: None
    monkeypatch.setitem(sys.modules, "cc_invoke", fake)
    assert gov._place_engine_on_path() is False


HELPER_CMDS = [
    "node /x/pyright/langserver.index.js --stdio",
    "pyright-langserver.exe --stdio",
    "node /x/typescript-language-server/lib/cli.mjs --stdio",
    "node /x/mcp-server-filesystem/dist/index.js",
    "npx -y some-pkg mcp",
]


@pytest.mark.parametrize("cmd", HELPER_CMDS)
def test_language_servers_and_mcp_children_are_never_candidates_noticed_or_not(cmd):
    p = P(7, 1, 1, 900, cmd)
    assert not gov.is_candidate(p, self_pid=999)
    assert not gov.is_candidate(p, self_pid=999, noticed=frozenset({7}))


def test_small_pyright_is_not_paused_while_big_python_trees_run(tmp_path):
    procs = [
        P(29548, 1, 5, 27, "pyright-langserver.exe --stdio"),
        P(29549, 29548, 5, 10, "node helper.js"),
        P(31820, 1, 900, 3300, "python /x/job.py"),
        P(11172, 1, 800, 1700, "python -m pytest /x/t.py"),
    ]
    path = _channel(tmp_path, '{"phase":"START","pids":[29548,31820,11172]}')
    lines, calls = _crit(procs, path)
    assert calls[0][0] == (31820,) and "pid=31820" in lines[0]
    assert all(29548 not in c[0] for c in calls)


def test_tree_below_shortfall_is_not_paused_and_larger_one_is():
    procs = [P(1000, 1, 5, 400, "node vitest run"), P(2000, 1, 9, 3000, "node vitest run b")]
    assert gov.choose_victim(procs, set(), 999, shortfall_mb=500).pid == 2000
    assert gov.choose_victim(procs[:1], set(), 999, shortfall_mb=500) is None
    assert gov.choose_victim(procs[:1], set(), 999, shortfall_mb=0).pid == 1000


def test_run_pauses_nothing_when_no_tree_covers_the_shortfall():
    procs = [P(1000, 1, 5, 400, "node vitest run")]
    lines = []
    gov.run(_args(), emit=lines.append, sample=lambda: True, procs_fn=lambda: procs,
            signal_fn=lambda *a: None, sleep=lambda s: None, max_ticks=1, shortfall_fn=lambda: 4000.0)
    assert all("PAUSED" not in line for line in lines)


def test_open_log_or_exit_appends_to_the_named_log(tmp_path):
    """Inline under box-launch-windowless the governor wrote to the launcher's log, and --log stayed empty."""
    log = tmp_path / "sub" / "governor.log"
    stream = gov.open_log_or_exit(log)
    stream.write("HEADROOM 1.0\n")
    stream.close()
    assert log.read_text(encoding="utf-8") == "HEADROOM 1.0\n"


def test_open_log_or_exit_refuses_an_unwritable_log(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        gov.open_log_or_exit(tmp_path)
    assert exc.value.code == 2
    assert "cannot write --log" in capsys.readouterr().err


def _low_stream(avails, tmp_path, monkeypatch, cache, clock=None, trim_log=None):
    monkeypatch.setattr(gov.sys, "platform", "win32")
    calls = []
    monkeypatch.setattr(gov, "fire_cache_trim", lambda bin_dir: calls.append(1) or "trimmed")
    it = iter(avails)
    last = [avails[-1]]

    def avail():  # the after-trim re-read also draws from the stream; the last value repeats
        last[0] = next(it, last[0])
        return last[0]

    lines = []
    gov.run(_args(resume_after=1), emit=lines.append, sample=lambda: False, procs_fn=lambda: PROCS,
            signal_fn=lambda *a: None, sleep=lambda s: None, max_ticks=len(avails), bin_dir=tmp_path,
            avail_fn=avail, cache_gib_fn=lambda: cache, trim_log_path=trim_log,
            **({"clock": clock} if clock else {}))
    return lines, calls


def test_under_the_admission_floor_a_cache_bound_box_trims_without_a_critical_sample(tmp_path, monkeypatch):
    """group-em-7d 2026-10-29: 7.4 GiB available, 48 GiB cache, governor silent and no trim."""
    lines, calls = _low_stream([7.4, 7.3], tmp_path, monkeypatch, cache=48.0, clock=_tick(10))
    assert calls == [1]
    assert "GOVERNOR LOW available=7.4 cache=48.0" in lines


def test_trim_fires_below_16_gib_available_and_not_at_it(tmp_path, monkeypatch):
    _, calls = _low_stream([15.9], tmp_path, monkeypatch, cache=48.0)
    assert calls == [1]
    _, calls = _low_stream([16.0], tmp_path, monkeypatch, cache=48.0)
    assert calls == []


def test_trim_fires_at_20_gb_cache_and_not_below(tmp_path, monkeypatch):
    _, calls = _low_stream([10.0], tmp_path, monkeypatch, cache=20.0)
    assert calls == [1]
    _, calls = _low_stream([10.0], tmp_path, monkeypatch, cache=19.9)
    assert calls == []


def test_trim_cooldown_is_120_seconds(tmp_path, monkeypatch):
    # First trim draws t0 and elapsed; later ticks draw the gate first.
    times = iter([0, 0, 119.9, 120, 120, 120])
    _, calls = _low_stream([10.0, 10.0, 10.0], tmp_path, monkeypatch, cache=48.0,
                           clock=lambda: next(times))
    assert calls == [1, 1]
    times = iter([0, 0, 119.9])
    _, calls = _low_stream([10.0, 10.0], tmp_path, monkeypatch, cache=48.0, clock=lambda: next(times))
    assert calls == [1]


def test_each_trim_appends_one_jsonl_record_with_before_and_after(tmp_path, monkeypatch):
    log = tmp_path / "trims.jsonl"
    _low_stream([10.0, 42.0], tmp_path, monkeypatch, cache=48.0, clock=_tick(5), trim_log=log)
    rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    r = rows[0]
    assert r["avail_before_gib"] == 10.0 and r["avail_after_gib"] == 42.0
    assert r["cache_before_gb"] == 48.0 and "cache_after_gb" in r
    assert {"ts", "elapsed_s", "reason"} <= set(r)


def test_under_the_floor_with_a_small_cache_fires_nothing(tmp_path, monkeypatch):
    lines, calls = _low_stream([7.4], tmp_path, monkeypatch, cache=2.0)
    assert calls == [] and not [x for x in lines if "LOW" in x]


def test_above_the_floor_fires_nothing(tmp_path, monkeypatch):
    lines, calls = _low_stream([16.0, 30.0], tmp_path, monkeypatch, cache=48.0)
    assert calls == []


def _guard_world(tmp_path, heartbeat_age, created=1.0, extra=()):
    """Noticed worker 90 (child of launcher 80) registered as a guarded root; returns (lines, calls)."""
    import time as _t
    now = _t.time()
    procs = [P(80, 1, now - 1.0, 100, "python launch2.py"),
             P(90, 80, now - 1.0, 4000, "python metahuman_worker.py"), *extra]
    gdir = tmp_path / "guarded-trees"
    gdir.mkdir()
    (gdir / "80.json").write_text(json.dumps(
        {"pid": 80, "create_time": created, "heartbeat": now - heartbeat_age}), encoding="utf-8")
    path = _channel(tmp_path, '{"phase":"START","pids":[90]}')
    lines, calls = [], []
    gov.run(_args(), emit=lines.append, sample=lambda: True, procs_fn=lambda: procs,
            signal_fn=lambda pids, stop: calls.append((tuple(pids), stop)),
            sleep=lambda s: None, max_ticks=1, notice_path=path, guard_path=gdir)
    return lines, calls


def test_guard_fresh_registration_tree_is_not_paused(tmp_path):
    lines, calls = _guard_world(tmp_path, heartbeat_age=5)
    assert lines == [] and calls == []


def test_guard_stale_registration_tree_is_paused_as_before(tmp_path):
    lines, calls = _guard_world(tmp_path, heartbeat_age=gov.GUARD_FRESH_S + 30)
    assert lines[0].startswith("GOVERNOR PAUSED pid=90")
    assert calls[0] == ((90,), True)


def test_guard_pid_reuse_registration_is_ignored(tmp_path):
    lines, calls = _guard_world(tmp_path, heartbeat_age=5, created=500.0)
    assert lines[0].startswith("GOVERNOR PAUSED pid=90")


def test_guard_malformed_and_missing_registrations_never_fatal(tmp_path):
    gdir = tmp_path / "g"
    gdir.mkdir()
    (gdir / "1.json").write_text("{not json", encoding="utf-8")
    (gdir / "2.json").write_text('{"pid": 2}', encoding="utf-8")
    assert gov.read_guarded(gdir, PROCS, 100.0) == frozenset()
    assert gov.read_guarded(tmp_path / "absent", PROCS, 100.0) == frozenset()
    assert gov.read_guarded(None, PROCS, 100.0) == frozenset()


def test_guard_reader_covers_the_whole_descendant_tree(tmp_path):
    gdir = tmp_path / "g"
    gdir.mkdir()
    procs = [P(80, 1, 99.0, 1, "a"), P(90, 80, 5, 1, "b"), P(91, 90, 5, 1, "c")]
    (gdir / "80.json").write_text(json.dumps({"pid": 80, "create_time": 1.0, "heartbeat": 95.0}))
    assert gov.read_guarded(gdir, procs, 100.0) == frozenset({80, 90, 91})


def test_write_guard_roundtrip_and_cli_flag(tmp_path, monkeypatch):
    path = gov.write_guard(80, tmp_path, now=100.0)
    assert path == tmp_path / "80.json"
    assert json.loads(path.read_text()) == {"pid": 80, "create_time": 1.0, "heartbeat": 100.0}
    monkeypatch.setattr(gov, "guard_dir", lambda: tmp_path / "cli")
    gov.main(["--guard", "81"])
    assert (tmp_path / "cli" / "81.json").is_file()
    monkeypatch.setattr(gov, "process_start_time", lambda pid: None)
    with pytest.raises(ValueError):
        gov.write_guard(82, tmp_path)


OLD = gov.OWNER_GONE_GRACE_S + 60


def _reap_run(procs, tmp_path, guard_path=None, ticks=1, counter=None):
    log = tmp_path / "reaps.jsonl"
    lines, killed = [], []

    def snapshot():
        if counter is not None:
            counter.append(1)
        return procs

    gov.run(_args(), emit=lines.append, sample=lambda: False, scan_fn=snapshot,
            procs_fn=lambda: pytest.fail("full snapshot on a calm tick"),
            signal_fn=lambda *a: None, kill_fn=lambda pids: killed.append(tuple(pids)),
            sleep=lambda s: None, max_ticks=ticks, reap_path=log, guard_path=guard_path)
    recs = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    return lines, killed, recs


def test_orphaned_grep_pipeline_is_reaped_whole_and_logged(tmp_path):
    procs = [P(100, 999, OLD, 10, "bash.exe -c grep -r foo / | grep -v bar"),
             P(101, 100, OLD, 700, "grep -r foo /"), P(102, 100, OLD, 5, "grep -v bar"),
             P(103, 101, OLD, 1, "conhost.exe 0x4")]
    lines, killed, recs = _reap_run(procs, tmp_path)
    assert sorted(killed[0]) == [100, 101, 102, 103]
    assert lines == ["GOVERNOR REAPED pid=100 reason=owner-gone"]
    assert recs[0]["pid"] == 100 and recs[0]["reason"] == "owner-gone"
    assert recs[0]["rss_mb"] == 716 and recs[0]["age_s"] == round(OLD) and recs[0]["cmd_head"].startswith("bash.exe")
    assert recs[0]["ts"]


_GIT = "C:\\Program Files\\Git"  # abs-path-ok: real Windows image-path shape with a space


def test_exe_reads_a_spaced_windows_path_a_quoted_head_and_an_image_name():
    assert gov._exe(P(1, 0, 1, 1, f"{_GIT}\\usr\\bin\\grep.exe -rn x .")) == "grep"
    assert gov._exe(P(1, 0, 1, 1, f'"{_GIT}\\bin\\bash.exe" -c y')) == "bash"
    assert gov._exe(P(1, 0, 1, 1, "grep.exe")) == "grep"
    assert gov._exe(P(1, 0, 1, 1, "/usr/bin/find /x")) == "find"
    assert gov._exe(P(1, 0, 1, 1, "")) == ""


def test_orphaned_spaced_path_pipeline_with_parent_absent_is_reaped_whole(tmp_path):
    # Real Windows snapshot fields: psutil cmdline joined (no quotes, spaced image path), parent
    # pid absent from the snapshot, one member with an unreadable cmdline (image name only).
    procs = [P(22648, 4242, OLD, 20, f"{_GIT}\\usr\\bin\\grep.exe -rn _TEST_ENV_PREFIXES --include=*.py ."),
             P(36728, 4242, OLD, 5, "grep.exe"),
             P(5, 1, 9000, 10, "node claude-session")]
    lines, killed, recs = _reap_run(procs, tmp_path)
    assert sorted(killed) == [(22648,), (36728,)]
    assert sorted(r["reason"] for r in recs) == ["owner-gone", "owner-gone"]


def test_orphaned_spaced_path_bash_wrapper_pipeline_is_reaped_whole(tmp_path):
    procs = [P(100, 999, OLD, 10, f"{_GIT}\\bin\\bash.exe -c grep -rn x . | grep -v ^./scratch"),
             P(101, 100, OLD, 700, f"{_GIT}\\usr\\bin\\grep.exe -rn x ."), P(102, 100, OLD, 5, "grep.exe")]
    lines, killed, recs = _reap_run(procs, tmp_path)
    assert sorted(killed[0]) == [100, 101, 102]


def test_spaced_path_wrapper_around_a_non_search_tool_still_survives(tmp_path):
    procs = [P(100, 999, 60, 10, f"{_GIT}\\bin\\bash.exe -c grep x; pytest"),
             P(101, 100, 60, 700, f"{_GIT}\\usr\\bin\\python.exe -m pytest")]
    assert _reap_run(procs, tmp_path)[1] == []


def test_live_owner_young_search_is_left_alone(tmp_path):
    procs = [P(5, 1, 9000, 10, "node claude-session"), P(6, 5, 70, 10, "bash.exe -c rg foo"),
             P(7, 6, 70, 300, "rg foo")]
    lines, killed, recs = _reap_run(procs, tmp_path)
    assert (lines, killed, recs) == ([], [], [])


def test_old_search_with_live_owner_is_reaped_by_age(tmp_path):
    procs = [P(5, 1, 9000, 10, "bash.exe"), P(7, 5, gov.REAP_AGE_S + 1, 300, "find E:/ -name x")]
    lines, killed, recs = _reap_run(procs, tmp_path)
    assert killed == [(7,)] and recs[0]["reason"] == "age"


def test_human_terminal_grep_without_claude_ancestor_is_not_owner_gone(tmp_path):
    procs = [P(5, 1, 9000, 10, "bash.exe --login -i"), P(7, 5, 30, 300, "grep -r x .")]
    assert _reap_run(procs, tmp_path)[1] == []


def test_wrapper_around_a_non_search_tool_is_never_reaped(tmp_path):
    procs = [P(100, 999, gov.REAP_AGE_S + 5, 10, "bash.exe -c pnpm test | grep ok"),
             P(101, 100, gov.REAP_AGE_S + 5, 900, "node vitest.mjs"), P(102, 100, 9, 5, "grep ok")]
    assert _reap_run(procs, tmp_path)[1] == []


def test_fresh_guard_registration_exempts_an_orphan_and_stale_does_not(tmp_path):
    import time as _t
    now = _t.time()
    procs = [P(100, 999, OLD, 10, "bash.exe -c grep -r x"), P(101, 100, OLD, 99, "grep -r x")]
    gdir = tmp_path / "g"
    gdir.mkdir()
    reg = gdir / "100.json"
    reg.write_text(json.dumps({"pid": 100, "create_time": now - OLD, "heartbeat": now - 5}))
    assert _reap_run(procs, tmp_path, guard_path=gdir)[1] == []
    reg.write_text(json.dumps({"pid": 100, "create_time": now - OLD,
                               "heartbeat": now - gov.GUARD_FRESH_S - 30}))
    assert len(_reap_run(procs, tmp_path, guard_path=gdir)[1]) == 1


def test_reap_disabled_without_a_reap_path_takes_no_snapshot(tmp_path):
    procs = [P(7, 999, 5, 300, "grep -r x")]
    scans = []
    gov.run(_args(), emit=lambda l: None, sample=lambda: False, scan_fn=lambda: scans.append(1) or procs,
            procs_fn=lambda: pytest.fail("full snapshot on a calm tick"), signal_fn=lambda *a: None,
            kill_fn=lambda p: pytest.fail("killed"), sleep=lambda s: None, max_ticks=3)
    assert scans == []


def test_calm_ticks_scan_once_per_reap_interval_and_never_take_the_full_snapshot(tmp_path):
    procs = [P(7, 1, 5, 300, "node x")]
    count = []
    _reap_run(procs, tmp_path, ticks=2 * gov.REAP_EVERY, counter=count)
    assert len(count) == 2


def test_reap_logs_rss_from_rss_fn_read_before_the_kill(tmp_path):
    procs = [P(7, 999, OLD, 0, "grep -r x /")]
    order = []
    log = tmp_path / "r.jsonl"
    gov.run(_args(), emit=lambda l: None, sample=lambda: False, scan_fn=lambda: procs,
            rss_fn=lambda pids: order.append("rss") or 123.0,
            kill_fn=lambda pids: order.append("kill"), signal_fn=lambda *a: None,
            sleep=lambda s: None, max_ticks=1, reap_path=log)
    assert order == ["rss", "kill"] and json.loads(log.read_text())["rss_mb"] == 123


def _spi_buffer(entries, base=0x10000):
    """A fixture SystemProcessInformation x64 buffer: (pid, ppid, create_filetime, wss_bytes, name[, (read, write)])."""
    import struct
    entry_len = 288
    buf = bytearray(entry_len * len(entries))
    for i, (pid, ppid, create, wss, name, *rest) in enumerate(entries):
        off = i * entry_len
        read, write = rest[0] if rest else (0, 0)
        struct.pack_into("<QQQ", buf, off + 232, read, write, 777)  # Other* must not leak in
        raw = name.encode("utf-16-le")
        name_off = off + 160
        buf[name_off:name_off + len(raw)] = raw
        nxt = entry_len if i < len(entries) - 1 else 0
        struct.pack_into("<I", buf, off, nxt)
        struct.pack_into("<Q", buf, off + 32, create)
        struct.pack_into("<HH", buf, off + 56, len(raw), len(raw))
        struct.pack_into("<Q", buf, off + 64, base + name_off)
        struct.pack_into("<QQ", buf, off + 80, pid, ppid)
        struct.pack_into("<Q", buf, off + 144, wss)
    return bytes(buf), base


def test_snapshot_parses_pid_ppid_age_rss_and_image_from_one_buffer():
    now = 2_000_000_000.0
    create = int((now - 120 + gov._FILETIME_EPOCH_S) * 1e7)
    buf, base = _spi_buffer([(0, 0, 0, 0, "Idle"), (5, 1, create, 50 * 1048576, "grep.exe"),
                             (6, 5, 0, 1048576, "bash.exe")], base=0x7000)
    out = {p.pid: p for p in gov.parse_system_process_information(buf, base, now)}
    assert set(out) == {5, 6}
    assert (out[5].ppid, out[5].cmd) == (1, "grep.exe")
    assert round(out[5].age_s) == 120 and round(out[5].rss_mb) == 50
    assert out[6].age_s == 0.0


def test_snapshot_parses_ps_output():
    out = gov.parse_ps("  10     1 1-02:03:04  2048 /bin/bash -c grep x\n  11    10       05  1024 grep x\n")
    assert out[0] == gov.Proc(10, 1, 93784.0, 2.0, "/bin/bash -c grep x")
    assert (out[1].ppid, out[1].age_s, out[1].cmd) == (10, 5.0, "grep x")


def test_snapshot_reads_cmdline_only_for_matching_images_and_never_memory_info(monkeypatch):
    asked = []

    class Pr:
        def __init__(self, pid):
            asked.append(pid)

        def cmdline(self):
            return ["bash", "-c", "grep x"]

        def memory_info(self):
            raise AssertionError("per-pid memory read")

    class FakePsutil:
        Process = Pr

        @staticmethod
        def process_iter(*a, **k):
            raise AssertionError("per-pid iteration")

    monkeypatch.setattr(gov, "psutil", FakePsutil)
    procs = [gov.Proc(1, 0, 0.0, 1.0, "notepad.exe"), gov.Proc(2, 1, 0.0, 1.0, "bash.exe"),
             gov.Proc(3, 1, 0.0, 500.0, "node.exe")]
    out = {p.pid: p for p in gov._with_cmdlines(procs)}
    assert asked == [2, 3] and out[1].cmd == "notepad.exe" and out[2].cmd == "bash -c grep x"


def test_snapshot_procs_falls_back_to_full_listing_on_a_fault(monkeypatch):
    monkeypatch.setattr(gov, "_nt_snapshot_buffer", lambda: (_ for _ in ()).throw(OSError("x")))
    monkeypatch.setattr(gov, "list_procs", lambda: [gov.Proc(9, 0, 0.0, 0.0, "x")])
    monkeypatch.setattr(gov.sys, "platform", "win32")
    assert gov.snapshot_procs()[0].pid == 9


@pytest.mark.skipif(sys.platform != "win32", reason="NtQuerySystemInformation")
def test_snapshot_live_windows_lists_this_process(monkeypatch):
    import os
    monkeypatch.setattr(gov.sys, "platform", "win32")
    out = {p.pid: p for p in gov.snapshot_procs()}
    assert os.getpid() in out and out[os.getpid()].rss_mb > 1 and out[os.getpid()].age_s >= 0


def test_guard_registration_long_dead_is_pruned_and_a_recent_stale_one_is_kept(tmp_path):
    import time as _t
    now = _t.time()
    old, recent = tmp_path / "1.json", tmp_path / "2.json"
    old.write_text(json.dumps({"pid": 1, "create_time": 1.0, "heartbeat": now - gov.GUARD_PRUNE_S - 5}))
    recent.write_text(json.dumps({"pid": 2, "create_time": 1.0, "heartbeat": now - gov.GUARD_FRESH_S - 5}))
    gov.read_guarded(tmp_path, PROCS, now)
    assert not old.exists() and recent.exists()


def test_reap_log_cli_default_sits_beside_the_log(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(gov, "run", lambda args, **kw: seen.update(kw))
    gov.main(["--log", str(tmp_path / "gov.log")])
    assert seen["reap_path"] == tmp_path / "governor-reaps.jsonl"


def test_list_procs_unreadable_cmdline_falls_back_to_image_name_and_is_reaped(monkeypatch, tmp_path):
    class _Mem:
        rss = 5 * 1048576

    class _Pr:
        def __init__(self, pid, name):
            self.info = {"pid": pid, "ppid": 4242, "create_time": time.time() - OLD,
                         "memory_info": _Mem(), "cmdline": [], "name": name}

    class _Ps:
        @staticmethod
        def process_iter(_attrs):
            return [_Pr(22648, "grep.exe"), _Pr(36728, "grep.exe")]

    monkeypatch.setattr(gov, "psutil", _Ps)
    procs = gov.list_procs()
    assert [p.cmd for p in procs] == ["grep.exe", "grep.exe"]
    lines, killed, recs = _reap_run(procs, tmp_path)
    assert sorted(killed) == [(22648,), (36728,)]
    assert sorted(r["reason"] for r in recs) == ["owner-gone", "owner-gone"]


def test_empty_cmdline_with_image_name_and_absent_parent_is_reaped_whole(tmp_path):
    procs = [P(22648, 4242, OLD, 20, "", "grep.exe"), P(36728, 4242, OLD, 5, "", "grep.exe"),
             P(5, 1, 9000, 10, "", "node.exe")]
    lines, killed, recs = _reap_run(procs, tmp_path)
    assert sorted(killed) == [(22648,), (36728,)]
    assert sorted(r["reason"] for r in recs) == ["owner-gone", "owner-gone"]
    assert gov._exe(P(1, 0, 1, 1, "", "")) == ""
    assert _reap_run([P(9, 4242, OLD, 5, "", "")], tmp_path)[1] == []


def test_young_pipe_tail_grep_with_absent_parent_is_spared(tmp_path):
    procs = [P(7, 4242, 5, 1, "grep -E passed|failed")]
    assert _reap_run(procs, tmp_path)[1] == []


def test_old_pipe_tail_with_a_live_writer_sibling_is_spared(tmp_path):
    procs = [P(7, 4242, OLD, 1, "grep -E passed|failed"),
             P(8, 4242, OLD, 300, "python.exe -m pytest x")]
    assert _reap_run(procs, tmp_path)[1] == []
    assert _reap_run(procs[:1], tmp_path)[1] == [(7,)]


def test_no_reap_flag_disables_reaping_and_default_still_reaps(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(gov, "run", lambda args, **kw: seen.update(kw))
    gov.main(["--log", str(tmp_path / "gov.log"), "--no-reap"])
    assert seen["reap_path"] is None
    gov.main(["--log", str(tmp_path / "gov.log")])
    assert seen["reap_path"] == tmp_path / "governor-reaps.jsonl"


# ---- report-only disk signal wiring ----

def _disk_run(samples, emit_to, disk_args=None, paused_probe=None):
    gd = gov._governor_disk()
    it = iter(samples)

    def disk_fn():
        item = next(it)
        if isinstance(item, Exception):
            raise item
        return item

    signals = []
    gov.run(_args(**(disk_args or {})), emit=emit_to.append, sample=lambda: False,
            procs_fn=lambda: [], signal_fn=lambda pids, stop: signals.append((pids, stop)),
            sleep=lambda s: None, max_ticks=len(samples), disk_fn=disk_fn)
    return gd, signals


def _hot(b):
    gd = sys.modules["governor_disk"]
    return ([gd.DiskStat("1 E:", 0.0, 12.0), gd.DiskStat("0 C:", 90.0, 0.0)], {777: b, 5: 10})


def test_disk_saturation_emits_one_line_with_writer_pid_and_cmd_then_stays_silent(monkeypatch):
    gd = gov._governor_disk()
    monkeypatch.setattr(gd, "cmdline_of", lambda pid: "python writer.py --big" if pid == 777 else "")
    out: list[str] = []
    _disk_run([_hot(0), _hot(500 << 20), _hot(900 << 20), _hot(1300 << 20)], out)
    disk = [l for l in out if l.startswith("GOVERNOR DISK ")]
    assert len(disk) == 1
    assert "pid=777" in disk[0] and "cmd=python writer.py --big" in disk[0] and "disk=1 E:" in disk[0]
    assert len([l for l in out if l.startswith("GOVERNOR DISK-STAT")]) == 2


def test_disk_idle_samples_emit_nothing_and_rearm_after_recovery(monkeypatch):
    gd = gov._governor_disk()
    monkeypatch.setattr(gd, "cmdline_of", lambda pid: "w")
    calm = ([gd.DiskStat("0 C:", 90.0, 0.0)], {777: 0})
    out: list[str] = []
    _disk_run([calm, calm], out)
    assert out == []
    _disk_run([_hot(0), _hot(1 << 30), calm, _hot(2 << 30)], out)
    assert len([l for l in out if l.startswith("GOVERNOR DISK pid")]) == 2


def test_disk_signal_never_pauses_anything(monkeypatch):
    gd = gov._governor_disk()
    monkeypatch.setattr(gd, "cmdline_of", lambda pid: "w")
    out: list[str] = []
    _, signals = _disk_run([_hot(0), _hot(1 << 30)], out)
    assert signals == []
    assert not any(l.startswith("GOVERNOR PAUSED") for l in out)


def test_disk_fn_raising_never_stops_the_loop(monkeypatch):
    gd = gov._governor_disk()
    monkeypatch.setattr(gd, "cmdline_of", lambda pid: "w")
    out: list[str] = []
    _disk_run([RuntimeError("pdh"), _hot(0), OSError("x"), _hot(1 << 30)], out)
    assert len([l for l in out if l.startswith("GOVERNOR DISK pid")]) == 1


def test_disk_unsupported_host_prints_one_line(monkeypatch):
    out: list[str] = []
    _disk_run([None, None, None], out)
    assert out == ["GOVERNOR DISK unsupported on this host"]


def test_disk_thresholds_come_from_args(monkeypatch):
    gd = gov._governor_disk()
    monkeypatch.setattr(gd, "cmdline_of", lambda pid: "w")
    mild = ([gd.DiskStat("d", 20.0, 6.0)], {1: 0})
    mild2 = ([gd.DiskStat("d", 20.0, 6.0)], {1: 1 << 30})
    out: list[str] = []
    _disk_run([mild, mild2], out)
    assert out == []
    _disk_run([mild, mild2], out, disk_args=dict(disk_idle_pct=25.0, disk_queue=5.0))
    assert any(l.startswith("GOVERNOR DISK pid=1") for l in out)


def test_main_parses_disk_flags_and_passes_disk_sample(monkeypatch):
    seen = {}
    monkeypatch.setattr(gov, "run", lambda args, **kw: seen.update(args=args, **kw))
    gov.main(["--log", str(Path(__file__).parent / "unused.log")])
    monkeypatch.undo()
    assert seen["args"].disk_idle_pct == 5.0 and seen["args"].disk_queue == 4.0
    assert seen["args"].disk_ticks == 1
    assert seen["disk_fn"] is gov._governor_disk().disk_sample


def test_runaway_flagged_set_stays_flat_across_many_ticks():
    flagged: set[int] = set()
    sizes = []
    for tick in range(2000):  # one short-lived runaway pid per tick, each gone the next
        foot = {tick + 1000: 20000.0, 5: 10.0}
        over = gov.new_runaways(foot, flagged, 12288, self_pid=1)
        assert list(over) == [tick + 1000]
        flagged.update(over)
        sizes.append(len(flagged))
    assert max(sizes) == 1


def test_descendants_terminates_on_a_ppid_cycle_and_a_self_parent():
    cyc = [P(1, 2, 1, 1, "a"), P(2, 1, 1, 1, "b"), P(3, 3, 1, 1, "c"), P(4, 3, 1, 1, "d")]
    assert sorted(gov.descendants(1, cyc)) == [1, 2]
    assert sorted(gov.descendants(3, cyc)) == [3, 4]


def test_tick_loop_with_disk_and_reaping_retains_nothing_across_many_ticks(tmp_path):
    import gc
    import tracemalloc

    gd = gov._governor_disk()
    # A reapable search tree whose parent chain loops back on itself (stale ppid after pid reuse).
    procs = [P(100, 101, 3000, 10, "bash.exe -c grep -r foo / | grep -v bar"),
             P(101, 100, 3000, 700, "grep -r foo /"), P(5, 5, 60, 1, "self.exe")]
    n = [0]

    def disk_fn():
        n[0] += 1
        hot = n[0] % 2
        return ([gd.DiskStat("0 C:", 0.0 if hot else 90.0, 12.0 if hot else 0.0)],
                {777: n[0] << 28, 5: n[0]})

    seen = {"DISK": 0, "REAPED": 0}  # counters, not a line list: the test's own sink must not grow

    def emit(line):
        for kind in seen:
            if line.startswith(f"GOVERNOR {kind}"):
                seen[kind] += 1

    clock = [0.0]

    def run_ticks(k):
        gov.run(_args(runaway_mb=100.0), emit=emit, sample=lambda: False,
                scan_fn=lambda: procs, procs_fn=lambda: procs, footprint_fn=lambda: {5: 1.0},
                signal_fn=lambda *a: None, kill_fn=lambda pids: None,
                sleep=lambda s: clock.__setitem__(0, clock[0] + 10), max_ticks=k,
                reap_path=tmp_path / "reaps.jsonl", guard_path=None, disk_fn=disk_fn,
                clock=lambda: clock[0])

    run_ticks(60)  # warm-up
    seen.update(DISK=0, REAPED=0)
    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.take_snapshot()
        run_ticks(3000)
        gc.collect()
        after = tracemalloc.take_snapshot()
    finally:
        tracemalloc.stop()
    grown = sum(s.size_diff for s in after.compare_to(before, "filename")
                if "group-em-memory-governor" in s.traceback[0].filename
                or "governor_disk" in s.traceback[0].filename)
    assert seen["DISK"] > 0 and seen["REAPED"] > 0
    assert grown < 64 * 1024


def test_no_disk_flag_makes_no_disk_sampler_call(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(gov, "run", lambda args, **kw: seen.update(args=args, **kw))
    gov.main(["--no-disk", "--log", str(tmp_path / "g.log")])
    assert seen["args"].no_disk is True and seen["disk_fn"] is None


def test_runaway_pid_is_reported_again_after_it_exits_and_the_pid_is_reused():
    lines = []
    feeds = iter([{20: 66560.0}, {20: 66560.0}, {}, {20: 70000.0}])
    gov.run(_args(runaway_mb=12288), emit=lines.append, sample=lambda: False,
            procs_fn=lambda: PROCS, signal_fn=lambda *a: None, sleep=lambda s: None,
            max_ticks=4, footprint_fn=lambda: next(feeds))
    assert [ln.split()[2] for ln in lines] == ["pid=20", "pid=20"]
    assert "footprint=66560MB" in lines[0] and "footprint=70000MB" in lines[1]


def _write_lock(path, pid, start):
    path.write_text(json.dumps({"pid": pid, "start_time": start}), encoding="utf-8")


def test_second_governor_at_default_args_sees_live_holder_and_exits_without_running(
        monkeypatch, tmp_path, capsys):
    lock = tmp_path / "instance-lock.json"
    _write_lock(lock, 99999, 1.0)  # fake start time for every pid is 1.0: the holder is live
    monkeypatch.setattr(gov, "run", lambda *a, **k: pytest.fail("run reached beside a live holder"))
    with pytest.raises(SystemExit) as exc:
        gov.main([])
    assert exc.value.code == 0
    assert "already running pid=99999" in capsys.readouterr().out
    assert json.loads(lock.read_text())["pid"] == 99999


# Covers main() direct and the detach pre-check; engine launchers that spawn this script are not exercised here.
def test_live_holder_blocks_before_a_detached_relaunch(monkeypatch, tmp_path):
    import subprocess

    lock = tmp_path / "instance-lock.json"
    _write_lock(lock, 99999, 1.0)
    monkeypatch.delenv("COORDINATOR_GUARD_DETACHED", raising=False)
    monkeypatch.setenv("COORDINATOR_GUARD_FAKE_SESSION", "1")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("spawned beside a live holder"))
    with pytest.raises(SystemExit) as exc:
        gov.main(["--log", str(tmp_path / "g.log")])
    assert exc.value.code == 0


def test_detached_child_exits_when_a_holder_appears_after_the_launcher_check(monkeypatch, tmp_path):
    lock = tmp_path / "instance-lock.json"
    monkeypatch.setattr(gov, "run", lambda *a, **k: pytest.fail("run reached beside a live holder"))
    monkeypatch.setattr(gov, "instance_holder", lambda *_a, **_k: None)
    monkeypatch.setattr(gov, "acquire_instance_lock", lambda *_a, **_k: 99999)
    with pytest.raises(SystemExit) as exc:
        gov.main([])
    assert exc.value.code == 0
    assert not lock.exists()


@pytest.mark.parametrize("record,start_fn", [
    ((99999, 500.0), lambda pid: 1.0),   # start-time mismatch: pid reused
    ((99999, 1.0), lambda pid: None),    # dead pid
])
def test_stale_lock_is_taken_over(tmp_path, record, start_fn):
    lock = tmp_path / "lock.json"
    _write_lock(lock, *record)
    assert gov.acquire_instance_lock(lock, start_fn) is None
    assert json.loads(lock.read_text())["pid"] == gov.os.getpid()


def test_live_lock_is_refused_and_left_intact(tmp_path):
    lock = tmp_path / "lock.json"
    _write_lock(lock, 99999, 1.0)
    assert gov.acquire_instance_lock(lock, lambda pid: 1.0) == 99999
    assert json.loads(lock.read_text())["pid"] == 99999
    assert not list(tmp_path.glob("lock.json.*.tmp"))


def test_malformed_lock_holds_nothing(tmp_path):
    lock = tmp_path / "lock.json"
    lock.write_text("{not json", encoding="utf-8")
    assert gov.instance_holder(lock) is None
    assert gov.acquire_instance_lock(lock) is None


def test_main_takes_the_lock_while_running_and_releases_it_on_exit(monkeypatch, tmp_path):
    lock = tmp_path / "instance-lock.json"
    seen = {}
    monkeypatch.setattr(gov, "run", lambda *a, **k: seen.update(held=json.loads(lock.read_text())["pid"]))
    gov.main(["--log", str(tmp_path / "g.log")])
    assert seen["held"] == gov.os.getpid()
    assert not lock.exists()


def test_release_leaves_another_owners_lock(tmp_path):
    lock = tmp_path / "lock.json"
    _write_lock(lock, 99999, 1.0)
    gov.release_instance_lock(lock)
    assert lock.exists()


# --- process-pressure leg: python+conhost count and growth pause with memory calm ---


@pytest.fixture
def _default_proc_thresholds(monkeypatch):
    monkeypatch.setattr(gov, "PROC_CEILING", _DEFAULT_PROC_CEILING)
    monkeypatch.setattr(gov, "PROC_GROWTH", _DEFAULT_PROC_GROWTH)


def _spawner_tree(root: int, n: int, name: str = "python.exe", base_pid: int = 10000) -> list:
    """A runner tree: `root` python with `n` python children, each with a conhost."""
    out = [P(root, 1, 30, 50, f"{name} -m pytest -p adhoc", name)]
    for i in range(n):
        pid = base_pid + root * 10 + i * 2
        out.append(P(pid, root, 5, 40, f"{name} -m pytest -p adhoc", name))
        out.append(P(pid + 1, pid, 5, 5, "conhost.exe 0x4", "conhost.exe"))
    return out


def _proc_run(tables, args=None, **kw):
    it = iter(tables)
    lines, calls = [], []
    last = [tables[0]]

    def procs():
        last[0] = next(it, last[0])
        return last[0]

    gov.run(args or _args(), emit=lines.append, sample=lambda: False, procs_fn=procs,
            signal_fn=lambda pids, stop: calls.append((tuple(pids), stop)),
            sleep=lambda s: None, max_ticks=len(tables), **kw)
    return lines, calls


def test_count_over_default_ceiling_pauses_with_memory_calm(_default_proc_thresholds):
    table = PROCS + _spawner_tree(7, (gov.PROC_CEILING // 2) + 5)
    lines, calls = _proc_run([table])
    assert lines[0].startswith("GOVERNOR PAUSED pid=7 ")
    assert "procs=" in lines[0] and "total=" in lines[0]
    assert calls[0][1] is True and 7 in calls[0][0]


def test_growth_over_default_rate_pauses_the_fastest_growing_tree(_default_proc_thresholds):
    quiet = _spawner_tree(7, 20, base_pid=20000) + _spawner_tree(8, 2, base_pid=30000)
    storm = _spawner_tree(7, 20, base_pid=20000) + _spawner_tree(8, gov.PROC_GROWTH, base_pid=30000)
    lines, calls = _proc_run([quiet, storm])
    assert [x.split()[1] for x in lines] == ["PAUSED", "RESUMED-ON-EXIT"]
    assert lines[0].startswith("GOVERNOR PAUSED pid=8 ")
    assert f"growth=+{(gov.PROC_GROWTH * 2 + 1) - 5}" in lines[0]
    assert 8 in calls[0][0] and 7 not in calls[0][0]


def test_below_both_thresholds_is_silent(_default_proc_thresholds):
    quiet = _spawner_tree(7, 20, base_pid=20000)
    lines, calls = _proc_run([quiet, quiet, quiet])
    assert lines == [] and calls == []


def test_first_sample_has_no_growth_baseline(_default_proc_thresholds):
    # A box that starts already above the growth rate but under the ceiling is not a storm.
    big = _spawner_tree(7, gov.PROC_GROWTH * 2, base_pid=20000)
    assert len(big) < gov.PROC_CEILING
    lines, _ = _proc_run([big])
    assert lines == []


def test_protected_tree_stays_exempt_even_over_ceiling(_default_proc_thresholds):
    n = gov.PROC_CEILING
    table = [P(7, 1, 30, 50, "python.exe /x/example_retrieval_repo/server.py", "python.exe")]
    table += [P(20000 + i, 7, 5, 5, "python.exe /x/example_retrieval_repo/w.py", "python.exe") for i in range(n)]
    lines, calls = _proc_run([table])
    assert lines == [] and calls == []


def test_guarded_tree_stays_exempt(_default_proc_thresholds):
    table = _spawner_tree(7, gov.PROC_CEILING)
    guarded = frozenset(t for t in gov.descendants(7, table))
    lines, calls = _proc_run([table], guard_path=Path("x"), guard_fn=lambda *a: guarded)
    assert lines == [] and calls == []


def test_process_pause_resumes_after_calm(_default_proc_thresholds):
    hot = _spawner_tree(7, gov.PROC_CEILING)
    lines, calls = _proc_run([hot, [], [], []], args=_args(resume_after=2))
    assert lines[0].startswith("GOVERNOR PAUSED pid=7 ")
    assert lines[-1] == "GOVERNOR RESUMED pid=7"
    assert calls[-1][1] is False


def test_process_leg_disabled_by_zero_thresholds(_default_proc_thresholds):
    hot = _spawner_tree(7, gov.PROC_CEILING)
    lines, _ = _proc_run([hot], args=_args(proc_ceiling=0, proc_growth=0))
    assert lines == []


def test_process_leg_spawns_nothing(_default_proc_thresholds, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("spawned")
    monkeypatch.setattr(gov.subprocess, "run", boom)
    monkeypatch.setattr(gov.subprocess, "Popen", boom)
    _proc_run([_spawner_tree(7, gov.PROC_CEILING)])


def _tiny_tree(root: P, n: int) -> list:
    """`root` plus `n` 3MB python children, each with a conhost: a high count, a tiny footprint."""
    out = [root]
    for i in range(n):
        pid = 40000 + i * 2
        out.append(P(pid, root.pid, 5, 3, "python3 -c x", "python3.exe"))
        out.append(P(pid + 1, pid, 5, 0.5, "conhost.exe 0x4", "conhost.exe"))
    return out


def test_tiny_hook_tree_at_high_total_is_not_paused(_default_proc_thresholds):
    root = P(95348, 1, 2, 3, "python3 -c # COORDINATOR HOOK SEAM bootstrap", "python3.exe")
    lines, calls = _proc_run([_tiny_tree(root, gov.PROC_CEILING // 2 + 13)])
    assert lines == [] and calls == []


@pytest.mark.parametrize("cmd,image", [
    ("bash.exe -c source /c/Users/x/.claude/shell-snapshots/snapshot-bash-1.sh", "bash.exe"),
    ("python3 -c # COORDINATOR HOOK SEAM", "python3.exe"),
    ("python3 /x/_hook_boot.py", "python3.exe"),
])
def test_tool_shell_and_hook_seam_roots_are_never_paused_even_when_heavy(_default_proc_thresholds, cmd, image):
    root = P(7, 1, 2, 50, cmd, image)
    table = [root] + [P(20000 + i, 7, 5, 40, "python.exe -m x", "python.exe") for i in range(gov.PROC_CEILING)]
    lines, calls = _proc_run([table])
    assert lines == [] and calls == []


def test_small_tree_under_rss_floor_is_not_paused_but_heavy_one_is(_default_proc_thresholds):
    small = P(7, 1, 2, 3, "python.exe -m runner", "python.exe")
    assert gov.choose_process_victim(_tiny_tree(small, 20), {7: 41}, None, set(), 999) is None
    heavy = P(7, 1, 2, 400, "python.exe -m runner", "python.exe")
    pick = gov.choose_process_victim(_tiny_tree(heavy, 20), {7: 41}, None, set(), 999)
    assert pick is not None and pick[0].pid == 7


def test_no_live_group_em_skips_the_critical_trim_with_one_line(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(gov, "fire_cache_trim", lambda bin_dir: calls.append(1) or "tail")
    monkeypatch.setattr(gov.sys, "platform", "win32")
    it = iter([True, True, True])
    lines = []
    # A holder that vanishes after tick 1 stays inside the exit window, so the loop keeps sampling.
    live = iter([True, False, False])
    gov.run(_args(resume_after=1), emit=lines.append, sample=lambda: next(it), procs_fn=lambda: PROCS,
            signal_fn=lambda *a: None, sleep=lambda s: None, max_ticks=3, bin_dir=tmp_path,
            cache_gib_fn=lambda: 46.0, group_em_live_fn=lambda: next(live))
    assert calls == [1]
    live = iter([True, False, False])
    calls.clear()
    lines.clear()
    it = iter([False, True, True])
    gov.run(_args(resume_after=1), emit=lines.append, sample=lambda: next(it), procs_fn=lambda: PROCS,
            signal_fn=lambda *a: None, sleep=lambda s: None, max_ticks=3, bin_dir=tmp_path,
            cache_gib_fn=lambda: 46.0, group_em_live_fn=lambda: next(live))
    assert calls == []
    assert lines.count("GOVERNOR CACHE-TRIM skipped: no live group-em") == 1


def test_no_live_group_em_skips_the_low_trim(tmp_path, monkeypatch):
    monkeypatch.setattr(gov.sys, "platform", "win32")
    calls = []
    monkeypatch.setattr(gov, "fire_cache_trim", lambda bin_dir: calls.append(1) or "trimmed")
    live = iter([True, False, False])
    lines = []
    gov.run(_args(), emit=lines.append, sample=lambda: False, procs_fn=lambda: PROCS,
            signal_fn=lambda *a: None, sleep=lambda s: None, max_ticks=3, bin_dir=tmp_path,
            avail_fn=lambda: 10.0, cache_gib_fn=lambda: 48.0, group_em_live_fn=lambda: next(live),
            clock=_tick(1000))
    assert calls == [1]  # tick 1 live; ticks 2-3 not live
    assert lines.count("GOVERNOR CACHE-TRIM skipped: no live group-em") == 1


def test_liveness_probe_error_reads_as_not_live():
    lines = []

    def boom():
        raise OSError("x")

    gov.run(_args(), emit=lines.append, sample=lambda: False, procs_fn=lambda: PROCS,
            signal_fn=lambda *a: None, sleep=lambda s: None, max_ticks=5, group_em_live_fn=boom)
    assert lines == ["GOVERNOR EXIT: no live group-em"]


def test_startup_without_a_holder_exits_on_the_first_tick():
    lines, ticks = [], []
    gov.run(_args(), emit=lines.append, sample=lambda: ticks.append(1) or False, procs_fn=lambda: PROCS,
            signal_fn=lambda *a: None, sleep=lambda s: None, max_ticks=50, group_em_live_fn=lambda: False)
    assert lines == ["GOVERNOR EXIT: no live group-em"] and ticks == []


def test_sustained_absence_exits_and_resumes_paused_trees():
    live = iter([True] + [False] * (gov.GEM_ABSENT_EXIT_SAMPLES + 5))
    lines, calls = [], []
    gov.run(_args(resume_after=99), emit=lines.append, sample=lambda: True, procs_fn=lambda: PROCS,
            signal_fn=lambda pids, stop: calls.append((tuple(pids), stop)), sleep=lambda s: None,
            max_ticks=100, group_em_live_fn=lambda: next(live))
    assert lines[-2] == "GOVERNOR EXIT: no live group-em"
    assert lines[-1].startswith("GOVERNOR RESUMED-ON-EXIT") and "pid=20" in lines[-1]
    paused = {pids for pids, stop in calls if stop}
    resumed = {pids for pids, stop in calls if not stop}
    assert paused and paused == resumed


def test_holder_returning_inside_the_window_keeps_the_loop_running():
    pattern = ([True] + [False] * (gov.GEM_ABSENT_EXIT_SAMPLES - 1)) * 3
    live = iter(pattern)
    lines = []
    gov.run(_args(), emit=lines.append, sample=lambda: False, procs_fn=lambda: PROCS,
            signal_fn=lambda *a: None, sleep=lambda s: None, max_ticks=len(pattern),
            group_em_live_fn=lambda: next(live))
    assert lines == []


def test_handover_gap_keeps_sampling_then_exits_after_the_grace_window():
    """A holderless gap longer than the old 6-sample window keeps sampling; the full window ends it."""
    gap = 7  # old exit point was 6
    assert gov.GEM_ABSENT_EXIT_SAMPLES > 6 * 10
    live = iter([True] + [False] * gap + [True] * 3)
    samples, lines = [], []
    gov.run(_args(), emit=lines.append, sample=lambda: samples.append(1) or False,
            procs_fn=lambda: PROCS, signal_fn=lambda *a: None, sleep=lambda s: None,
            max_ticks=1 + gap + 3, group_em_live_fn=lambda: next(live))
    assert lines == [] and len(samples) == 1 + gap + 3

    live = iter([True] + [False] * (gov.GEM_ABSENT_EXIT_SAMPLES + 10))
    samples, lines = [], []
    gov.run(_args(), emit=lines.append, sample=lambda: samples.append(1) or False,
            procs_fn=lambda: PROCS, signal_fn=lambda *a: None, sleep=lambda s: None,
            max_ticks=500, group_em_live_fn=lambda: next(live))
    assert lines == ["GOVERNOR EXIT: no live group-em"]
    assert len(samples) == gov.GEM_ABSENT_EXIT_SAMPLES  # tick 1 live + (N-1) absent sampled, Nth absent exits


def _boom():
    raise MemoryError("commit exhausted")


def test_memory_error_in_enumeration_degrades_and_keeps_sampling():
    """Every enumeration seam raises MemoryError: run() finishes its ticks, says so once, and recovers."""
    lines, samples = [], []
    state = {"bad": True}

    def procs():
        if state["bad"]:
            _boom()
        return PROCS

    def sample():
        samples.append(1)
        state["bad"] = len(samples) < 3
        return True

    gov.run(_args(runaway_mb=100), emit=lines.append, sample=sample, procs_fn=procs,
            footprint_fn=lambda: _boom() if state["bad"] else {},
            scan_fn=_boom, reap_path=Path("unused.jsonl"), signal_fn=lambda *a: None,
            sleep=lambda s: None, max_ticks=5)
    assert len(samples) == 5
    assert sum("DEGRADED" in line for line in lines) == 1
    assert any("RECOVERED" in line for line in lines)
    assert any("PAUSED" in line for line in lines)  # once readable, the pause still happens


def test_memory_error_in_the_verdict_read_does_not_raise():
    lines = []
    gov.run(_args(), emit=lines.append, sample=_boom, procs_fn=lambda: PROCS,
            signal_fn=lambda *a: None, sleep=lambda s: None, max_ticks=3)
    assert sum("DEGRADED" in line for line in lines) == 1


def test_stamped_stream_prefixes_every_line_including_split_writes(tmp_path):
    log = tmp_path / "governor.log"
    stream = gov.TimestampedStream(gov.open_log_or_exit(log), log, clock=lambda: 0)
    print("GOVERNOR PAUSED pid=1", file=stream)  # print writes the text and the newline separately
    stream.write("a\nb\n")
    stream.close()
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines == ["1970-01-01T00:00:00Z GOVERNOR PAUSED pid=1", "1970-01-01T00:00:00Z a",
                     "1970-01-01T00:00:00Z b"]


def test_log_rotates_past_the_cap_and_stays_bounded(tmp_path):
    log = tmp_path / "governor.log"
    stream = gov.TimestampedStream(gov.open_log_or_exit(log), log, max_bytes=200)
    for i in range(50):
        stream.write(f"GOVERNOR LINE {i}\n")
    stream.close()
    backup = tmp_path / "governor.log.1"
    assert backup.exists() and log.stat().st_size < 200 + 60
    assert all(line[:4].isdigit() for line in log.read_text(encoding="utf-8").splitlines())
    assert log.read_text(encoding="utf-8").splitlines()[-1].endswith("GOVERNOR LINE 49")


def test_rotation_disabled_with_zero_cap(tmp_path):
    log = tmp_path / "governor.log"
    stream = gov.TimestampedStream(gov.open_log_or_exit(log), log, max_bytes=0)
    for i in range(20):
        stream.write(f"L{i}\n")
    stream.close()
    assert not (tmp_path / "governor.log.1").exists()


_PYTEST_TREE = [
    P(500, 1, 100, 200, "python -m pytest -n 8 tests"),
    P(501, 500, 100, 3000, "python -m pytest worker"),
    P(502, 500, 100, 3000, "python -m pytest worker"),
]


def _stuck(procs, *, ticks=3, **kw):
    lines, killed = [], []
    gov.run(_args(max_pauses=0, **kw.pop("args", {})), emit=lines.append, sample=kw.pop("sample", lambda: True),
            procs_fn=lambda: procs, signal_fn=lambda *a: None, sleep=lambda s: None, max_ticks=ticks,
            kill_fn=lambda pids: killed.append(sorted(pids)), **kw)
    return lines, killed


def test_still_critical_kills_the_engine_owned_pytest_tree():
    lines, killed = _stuck(PROCS + _PYTEST_TREE)
    assert killed == [[500, 501, 502]]
    assert any(line.startswith("GOVERNOR KILLED pid=500") for line in lines)


def test_kill_never_touches_guarded_noticed_or_protected_trees(tmp_path):
    guard = lambda path, procs, now: frozenset({500, 501, 502})
    assert _stuck(PROCS + _PYTEST_TREE, guard_fn=guard)[1] == []
    notice = lambda path, procs: frozenset({500})
    assert _stuck(PROCS + _PYTEST_TREE, notice_fn=notice)[1] == []
    protected = [P(600, 1, 5, 3000, "claude pytest-driver --mcp")]
    assert _stuck(protected)[1] == []


def test_kill_leaves_non_engine_and_small_trees_alone():
    small = [P(700, 1, 5, 50, "python -m pytest tiny")]
    assert _stuck(PROCS + small)[1] == []  # vitest trees are not engine-owned; the pytest tree is under the floor


def test_kill_is_not_attempted_while_a_victim_is_pausable():
    lines, killed = [], []
    gov.run(_args(), emit=lines.append, sample=lambda: True, procs_fn=lambda: PROCS + _PYTEST_TREE,
            signal_fn=lambda *a: None, sleep=lambda s: None, max_ticks=2,
            kill_fn=lambda pids: killed.append(pids))
    assert killed == []


def _stuck_with_trim(monkeypatch, readings):
    """Stuck on Windows with a trim that fires; `readings` are the critical verdicts after the first."""
    monkeypatch.setattr(gov.sys, "platform", "win32")
    verdicts = iter([True, True, True] + readings)
    fired = []
    lines, killed = _stuck(PROCS + _PYTEST_TREE, sample=lambda: next(verdicts),
                           trim_fn=lambda: fired.append(1) or "system cache 40.0 -> 2.0 GB")
    return lines, killed, fired


def test_a_floor_the_cache_trim_clears_is_not_killed(monkeypatch):
    lines, killed, fired = _stuck_with_trim(monkeypatch, [False])
    assert killed == [] and len(fired) == 2  # the first critical sample's trim, then one before the kill
    assert "GOVERNOR KILL-AVERTED cache trim cleared the floor" in lines
    assert not any(line.startswith("GOVERNOR KILLED") for line in lines)


def test_a_floor_still_breached_after_the_trim_is_killed(monkeypatch):
    lines, killed, fired = _stuck_with_trim(monkeypatch, [True])
    assert killed == [[500, 501, 502]] and len(fired) == 2  # one trim before the kill, never a loop
    assert any(line.startswith("GOVERNOR KILLED pid=500") for line in lines)


def test_a_trim_that_does_not_fire_leaves_the_kill_unchanged(monkeypatch):
    monkeypatch.setattr(gov.sys, "platform", "win32")
    lines, killed = _stuck(PROCS + _PYTEST_TREE, trim_fn=lambda: None)
    assert killed == [[500, 501, 502]]

def test_real_kill_tree_and_signal_tree_hit_the_sentinel_not_a_process(real_signal_log):
    # The real functions are reachable only through the sentinel leaf; the autouse teardown fails any
    # other test that leaves an entry behind.
    # The runner's own pid exists, so psutil.Process(pid) resolves and the call reaches the leaf; a
    # nonexistent pid raises NoSuchProcess first and the sentinel would prove nothing.
    me = gov.os.getpid()
    gov.kill_tree([me])
    gov.signal_tree([me], True)
    gov.signal_tree([me], False)
    assert len(real_signal_log) == 3
    real_signal_log.clear()


def test_real_fire_cache_trim_and_schtasks_hit_the_sentinel_not_the_live_task(tmp_path, real_signal_log):
    assert _REAL_FIRE_CACHE_TRIM is not gov.fire_cache_trim  # the autouse default is the absent stub
    assert _REAL_FIRE_CACHE_TRIM(tmp_path) is None
    subprocess.run(["schtasks", "/run", "/tn", "BoxCacheTrim"], capture_output=True, text=True)
    assert [e[0] for e in real_signal_log] == ["fire_box_cache_trim", "schtasks"]
    real_signal_log.clear()


def test_def_time_default_signal_fn_of_thaw_leftovers_is_the_real_one_and_trapped(tmp_path, real_signal_log):
    # Replacing the module attribute would not rebind this default; the leaf trap catches it anyway.
    assert gov.thaw_leftovers.__defaults__[0] is gov.signal_tree
    gov.signal_tree([gov.os.getpid()], False)
    assert real_signal_log
    real_signal_log.clear()


def test_the_retention_run_is_spawned_with_the_governor_trigger(monkeypatch):
    from coordinator_core.ops import retention_run

    seen = []
    monkeypatch.setattr(retention_run, "spawn_if_due", lambda root, **kw: seen.append(kw) or True)

    assert gov.spawn_retention_if_due() is True
    assert seen == [{"trigger": "memory-governor"}]
