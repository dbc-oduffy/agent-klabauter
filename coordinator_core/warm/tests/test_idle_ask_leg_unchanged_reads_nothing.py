"""The held-ask idle leg reads nothing while its spool and blockers are unchanged, and runs again on each change."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, held, record
from coordinator_core.warm import idle_watch

FILE_BLOCKER = {"kind": "file_state", "ref": "gate/ready.txt"}


@pytest.fixture(autouse=True)
def _fresh_gate(monkeypatch):
    idle_watch.GATE.reset_for_test()
    monkeypatch.setattr(drain, "_refresh_commits_in_background", lambda root: None)
    yield
    idle_watch.GATE.reset_for_test()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "served"
    (path / ".git").mkdir(parents=True)
    (path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    return path


def _age(repo: Path, secs: float = 60.0) -> None:
    """Back-date every file and folder under the spool so no stat reads as freshly written."""
    stamp = time.time() - secs
    spool = Path(record.spool_dir(str(repo)))
    for path in [*spool.rglob("*"), spool]:
        os.utime(path, (stamp, stamp))
    gate = repo / "gate"
    if gate.exists():
        for path in [*gate.rglob("*"), gate]:
            os.utime(path, (stamp, stamp))


def _hold(repo: Path, blocker: dict = FILE_BLOCKER, n: int = 1) -> str:
    payload = {"session_id": "s", "tool_use_id": f"tu{n}", "tool_input": {"name": "ask", "args": {"ask": f"a{n}"}}}
    return held.hold(repo, payload, [blocker], session_id="s", tool_use_id=f"tu{n}")


def test_unchanged_held_entry_stays_busy_and_a_cleared_blocker_kicks_next_tick(repo: Path) -> None:
    _hold(repo)
    _age(repo)
    kicked: list = []
    assert drain.held_tick([repo], kicked.append) is True
    assert drain.held_tick([repo], kicked.append) is True and kicked == []
    (repo / "gate").mkdir()
    (repo / "gate" / "ready.txt").write_text("x")
    assert drain.held_tick([repo], kicked.append) is True and kicked == [repo]


def test_an_empty_repo_is_idle_and_a_new_entry_wakes_the_leg(repo: Path) -> None:
    assert drain.held_tick([repo], lambda r: None) is False
    _age(repo) if Path(record.spool_dir(str(repo))).exists() else None
    assert drain.held_tick([repo], lambda r: None) is False
    _hold(repo)
    assert drain.held_tick([repo], lambda r: None) is True


def test_a_due_retry_runs_on_the_tick_after_its_time(repo: Path) -> None:
    sid = _hold(repo)
    path = record.entry_path(str(repo), sid)
    header, payload = record.read_entry(path)
    (repo / "gate").mkdir()
    (repo / "gate" / "ready.txt").write_text("x")
    header["next_attempt_at"] = 1000.0
    with open(path, "wb") as fh:
        fh.write(json.dumps(header).encode() + b"\n" + payload)
    _age(repo)
    kicked: list = []
    assert drain.held_tick([repo], kicked.append, now=900.0) is True and kicked == []
    assert drain.held_tick([repo], kicked.append, now=950.0) is True and kicked == []
    assert drain.held_tick([repo], kicked.append, now=1001.0) is True and kicked == [repo]
    assert drain.held_tick([repo], kicked.append, now=1016.0) is True and kicked == [repo]
    assert drain.held_tick([repo], kicked.append, now=1001.0 + drain.HELD_REVALIDATE_S) is True
    assert kicked == [repo, repo]


def test_an_owed_fire_is_busy_until_due_then_kicks(repo: Path) -> None:
    spool = Path(record.spool_dir(str(repo)))
    spool.mkdir(parents=True)
    (spool / ("abc" + drain.FIRE_RETRY_SUFFIX)).write_text(json.dumps({"next_attempt_at": 2000.0}))
    _age(repo)
    kicked: list = []
    assert drain.held_tick([repo], kicked.append, now=1000.0) is True
    assert drain.held_tick([repo], kicked.append, now=1015.0) is True and kicked == []
    drain.held_tick([repo], kicked.append, now=2001.0)
    assert kicked == [repo]


def test_a_kick_the_drain_left_alone_runs_again_after_the_revalidate_bound(repo: Path) -> None:
    _hold(repo)
    (repo / "gate").mkdir()
    (repo / "gate" / "ready.txt").write_text("x")
    _age(repo)
    kicked: list = []
    drain.held_tick([repo], kicked.append, now=1000.0)
    drain.held_tick([repo], kicked.append, now=1015.0)
    assert kicked == [repo]
    drain.held_tick([repo], kicked.append, now=1000.0 + drain.HELD_REVALIDATE_S)
    assert kicked == [repo, repo]


def test_an_unjudged_commit_blocker_is_bounded_and_a_cache_write_or_a_commit_reruns_it(repo: Path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import stage_wait

    waits = repo / "waits"
    monkeypatch.setattr(stage_wait, "_wait_dir", lambda root: waits)
    git = repo / ".git"
    git.mkdir(exist_ok=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    (git / "refs" / "heads").mkdir(parents=True)
    old = "a" * 40
    (git / "refs" / "heads" / "main").write_text(old + "\n")
    blocker = {"kind": "commit_landed", "ref": "b" * 40}
    _hold(repo, blocker)
    _age(repo)
    for path in [*git.rglob("*"), git]:
        os.utime(path, (time.time() - 60, time.time() - 60))
    calls: list = []
    real = held.watch_blockers
    monkeypatch.setattr(held, "watch_blockers", lambda *a: (calls.append(1), real(*a))[1])
    drain.held_tick([repo], lambda r: None, now=100.0)
    drain.held_tick([repo], lambda r: None, now=115.0)
    assert len(calls) == 1  # unjudged, but no file changed: left until the revalidate bound
    cache = blocker_cache_path(repo)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"sig": held.git_signature(repo), "checked_at": 1.0, "entries": {f"sha:{blocker['ref']}": {"state": "live", "at": 1.0}}}))
    stamp = time.time() - 60
    for path in (cache, cache.parent):
        os.utime(path, (stamp, stamp))
    drain.held_tick([repo], lambda r: None, now=130.0)
    before = len(calls)
    assert before == 2  # the cache write runs the leg
    drain.held_tick([repo], lambda r: None, now=145.0)
    assert len(calls) == before  # judged at the current HEAD: skipped
    (git / "refs" / "heads" / "main").write_text("c" * 40 + "\n")  # a commit lands 10 s after the refresh
    drain.held_tick([repo], lambda r: None, now=160.0)
    assert len(calls) == before + 1


def blocker_cache_path(repo: Path) -> Path:
    from coordinator_core.ops.dispatch_emit import blocker_check

    path = blocker_check.commit_cache_path(repo)
    assert path is not None
    return path


def _age_all(repo: Path) -> None:
    stamp = time.time() - 60
    for path in [*repo.rglob("*"), repo]:
        try:
            os.utime(path, (stamp, stamp))
        except OSError:
            pass


CHILD = textwrap.dedent(
    """
    import os, sys, json, time
    from pathlib import Path
    from coordinator_core.ask_spool import drain, held, record
    repo = Path(sys.argv[1])
    drain._refresh_commits_in_background = lambda root: None
    payload = {"session_id": "s", "tool_use_id": "t", "tool_input": {"name": "ask", "args": {"ask": "a"}}}
    held.hold(repo, payload, [{"kind": "file_state", "ref": "gate/ready.txt"}], session_id="s", tool_use_id="t")
    stamp = time.time() - 60
    spool = Path(record.spool_dir(str(repo)))
    for p in [*spool.rglob("*"), spool]:
        os.utime(p, (stamp, stamp))
    assert drain.held_tick([repo], lambda r: None) is True
    seen = []
    real_stat, real_lstat = os.stat, os.lstat
    prefix = str(repo)
    def watch_stat(p, *a, **k):
        if str(p).startswith(prefix):
            seen.append(("stat", str(p)))
        return real_stat(p, *a, **k)
    os.stat = watch_stat
    def hook(event, args):
        if event in ("open", "os.listdir", "os.scandir") and str(args[0]).startswith(prefix):
            seen.append((event, str(args[0])))
    sys.addaudithook(hook)
    assert drain.held_tick([repo], lambda r: None) is True
    print(json.dumps(seen))
    """
)


def test_settled_tick_opens_and_lists_nothing_under_the_repo(repo: Path) -> None:
    root = Path(__file__).resolve().parents[3]
    env = {**os.environ, "PYTHONPATH": str(root)}
    out = subprocess.run(
        [sys.executable, "-c", CHILD, str(repo)], capture_output=True, text=True, env=env, cwd=str(root), timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert out.returncode == 0, out.stderr
    seen = json.loads(out.stdout.strip().splitlines()[-1])
    reads = [e for e in seen if e[0] in ("open", "os.listdir", "os.scandir")]
    assert reads == []
