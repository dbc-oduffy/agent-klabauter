"""A drain pass never refires or resumes an owed run whose declared work already landed; it retires or withdraws the entry with one notice and no fire."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, notice, record
from coordinator_core.testing import git_setup
from coordinator_core.ask_spool.tests.test_drain_one_listing import _plain_owed_entry
from coordinator_core.ask_spool.tests.test_drain_refire_spool_fires_once import RUN as RESUME_RUN, _resume_child
from coordinator_core.benchmarks import predecessor_never_cleared_replay as pending_replay
from coordinator_core.benchmarks import unclearable_recovery_replay as replay
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PLAIN_RUN = "ask-20261130T100000-000000"
KINDS = ("pending_recovery", "minted_recovery", "own_mint_recovery", "plain_fire", "resume_launcher")
NOTICE_STATUSES = (notice.LANDED_NOT_REFIRED, "withdrawn")


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(drain, "_gem_session", lambda: None)
    monkeypatch.setattr(drain, "_drain_remote_failover", lambda *args: None)


def _git(root: Path, *args: str) -> str:
    out = git_setup.run(["git", *args], cwd=str(root), check=True, capture_output=True, text=True, **no_console_creationflags())
    return out.stdout.strip()


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _real_repo(root: Path) -> str:
    """Turn the fixture's bare `.git` marker into a repository holding `src/a.py` at its base commit; returns the base sha."""
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _write(root, "src/a.py", "a1\n")
    _git(root, "add", "src/a.py")
    _git(root, "commit", "-q", "-m", "base")
    return _git(root, "rev-parse", "HEAD")


def _declare(root: Path, run_id: str, base: str, status: str) -> None:
    """The run's halt record naming `run_base_sha`, and a manifest declaring `src/a.py` as its product write."""
    rd = record_dir(root, run_id)
    marker = rd / "halted.json"
    prior = json.loads(marker.read_text(encoding="utf-8")) if marker.exists() else {}
    _write(root, marker.relative_to(root).as_posix(), json.dumps({"halted": "ledger-check", **prior, "status": status, "run_base_sha": base}))
    _write(root, (rd / "manifest.json").relative_to(root).as_posix(), json.dumps({"rows": [{"id": "C1", "writes": ["src/a.py"]}]}))
    os.utime(marker, (5.0, 5.0))  # older than the spooled ask, so only the landing decides


def _land(root: Path, how: str) -> None:
    """`hand`: commit the declared write after the base. `record_only`: commit only the run's own halt record."""
    if how == "hand":
        _write(root, "src/a.py", "a2\n")
        _git(root, "add", "src/a.py")
        _git(root, "commit", "-q", "-m", "land by hand")
    else:
        _git(root, "add", "state")
        _git(root, "commit", "-q", "-m", "halt record")


class _Fire:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, repo, run_id, *, script=None, expected=None):
        self.calls += 1
        return {"fire_id": f"fire-{self.calls}", "state": "running", "execution_started": True}


def _build(kind: str, tmp_path: Path, mp: pytest.MonkeyPatch, *, declare: bool = True) -> dict:
    """An owed entry of `kind` in a real repository, its run's halt record declaring `src/a.py`.

    A plain owed fire carries no halt record while it is launchable (any `halted.json` makes it a halted run), so
    `declare=False` builds the launchable one."""
    fire = _Fire()
    if kind == "pending_recovery":
        fx = pending_replay.build(tmp_path / "repo", mp)
        base = _real_repo(fx.root)
        _declare(fx.root, pending_replay.PREDECESSOR, base, "halted")
        return {"root": fx.root, "run": pending_replay.PREDECESSOR, "base": base, "fire": fx.fire, "evaluate": fx.engine,
                "session": pending_replay.NOTICE_SESSION, "minted": lambda: fx.engine.calls, "fires": lambda: fx.fire.calls,
                "sid": fx.sid}
    if kind == "minted_recovery":
        root = replay.make_root(tmp_path / "repo", mp)
        fx = replay.mint_entry(root, mp, witness_kind="run_landed", predecessor=replay.PREDECESSOR)
        base = _real_repo(root)
        _declare(root, replay.PREDECESSOR, base, "halted")
        return {"root": root, "run": replay.PREDECESSOR, "base": base, "fire": fx.fire, "evaluate": None,
                "session": replay.OWNER_SESSION, "minted": lambda: 0, "fires": lambda: fx.fire.calls, "sid": fx.sid}
    if kind == "own_mint_recovery":
        root = replay.make_root(tmp_path / "repo", mp)
        fx = replay.mint_entry(root, mp, witness_kind="run_landed")
        base = _real_repo(root)
        _declare(root, replay.RUN, base, "resumed")
        path = record.entry_path(str(root), fx.sid, record.MINTED_SUFFIX)
        header, payload = record.read_entry(path)
        sealed = hashlib.sha256((record_dir(root, replay.RUN) / "halted.json").read_bytes()).hexdigest()
        drain._rewrite(path, {**header, "recovery_resumed_sha256": sealed}, payload)
        return {"root": root, "run": replay.RUN, "base": base, "fire": fx.fire, "evaluate": None,
                "session": replay.OWNER_SESSION, "minted": lambda: 0, "fires": lambda: fx.fire.calls, "sid": fx.sid}
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    if kind == "plain_fire":
        sid = _plain_owed_entry(root, 0)
        base = _real_repo(root)
        if declare:
            _declare(root, PLAIN_RUN, base, "halted")
        return {"root": root, "run": PLAIN_RUN, "base": base, "fire": fire, "evaluate": None, "session": "sess-plain",
                "minted": lambda: 0, "fires": lambda: fire.calls, "sid": sid}
    _resume_child(root)
    base = _real_repo(root)
    _declare(root, RESUME_RUN, base, "resumed")
    return {"root": root, "run": RESUME_RUN, "base": base, "fire": fire, "evaluate": None, "session": "sess1",
            "minted": lambda: 0, "fires": lambda: fire.calls, "sid": "a1b2c3d4e5f60718"}


def _notices(case: dict) -> list:
    path = Path(record.spool_dir(str(case["root"]))) / drain.NOTICES_DIR / f"{case['session']}.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line] if path.exists() else []
    return [row for row in rows if row.get("status") in NOTICE_STATUSES]


def _drain(case: dict, mp: pytest.MonkeyPatch, *, spawns: list, check: bool = True) -> dict:
    """One `drain.run`; every `_landed_evidence` call is counted and any process it starts is recorded in `spawns`."""
    real, started = drain._landed_evidence, []

    def watched(root, run_id):
        before = len(spawns)
        real_popen = subprocess.Popen

        class Counting(real_popen):
            def __init__(self, *args, **kwargs):
                spawns.append(args[0] if args else kwargs.get("args"))
                super().__init__(*args, **kwargs)

        mp.setattr(subprocess, "Popen", Counting)
        try:
            return real(root, run_id)
        finally:
            mp.setattr(subprocess, "Popen", real_popen)
            started.append(len(spawns) - before)

    mp.setattr(drain, "_landed_evidence", watched)
    counts = drain.run(str(case["root"]), evaluate=case["evaluate"], fire=case["fire"], now=time.time() + 5)
    mp.setattr(drain, "_landed_evidence", real)
    assert started or not check, f"the landed check never ran on this path: {counts} {_entry(case)}"
    return counts


def _entry(case: dict) -> tuple:
    for suffix in (record.WITHDRAWN_SUFFIX, record.MINTED_SUFFIX, record.PENDING_SUFFIX):
        path = record.entry_path(str(case["root"]), case["sid"], suffix)
        if os.path.exists(path):
            return suffix, record.read_entry(path)[0]
    return None, {}


@pytest.mark.parametrize("kind", KINDS)
def test_landed_work_is_retired_with_one_notice_and_never_launched(tmp_path, monkeypatch, kind):
    case = _build(kind, tmp_path, monkeypatch)
    _land(case["root"], "hand")
    spawns: list = []
    for n in range(3):
        _drain(case, monkeypatch, spawns=spawns, check=n == 0)
    suffix, header = _entry(case)
    assert case["fires"]() == 0 and case["minted"]() == 0
    assert len(_notices(case)) == 1
    assert suffix == record.WITHDRAWN_SUFFIX if kind == "pending_recovery" else str(header.get("recovery_retired")).startswith("landed: landed@")
    assert not os.path.exists(drain._retry_path(str(case["root"]), case["sid"]))
    assert spawns == []


@pytest.mark.parametrize("kind", KINDS)
def test_unlanded_work_still_launches(tmp_path, monkeypatch, kind):
    case = _build(kind, tmp_path, monkeypatch, declare=kind != "plain_fire")
    _drain(case, monkeypatch, spawns=[])
    assert case["fires"]() + case["minted"]() >= 1, json.dumps(_entry(case)[1])
    assert not [n for n in _notices(case) if n["status"] == notice.LANDED_NOT_REFIRED]
    assert not str(_entry(case)[1].get("recovery_retired") or "").startswith("landed")


@pytest.mark.parametrize("kind", [k for k in KINDS if k != "plain_fire"])
def test_a_halted_run_whose_only_commit_is_its_own_halt_record_still_launches(tmp_path, monkeypatch, kind):
    case = _build(kind, tmp_path, monkeypatch)
    _land(case["root"], "record_only")
    _drain(case, monkeypatch, spawns=[])
    assert case["fires"]() + case["minted"]() >= 1, json.dumps(_entry(case)[1])
    assert not str(_entry(case)[1].get("recovery_retired") or "").startswith("landed")


def test_a_landed_run_with_fire_indeterminate_is_kept(tmp_path, monkeypatch):
    case = _build("minted_recovery", tmp_path, monkeypatch)
    _land(case["root"], "hand")
    replay.mark_fire_indeterminate(replay.Fixture(case["root"], case["sid"], case["fire"], monkeypatch, run_id=replay.RUN))
    _drain(case, monkeypatch, spawns=[], check=False)
    _, header = _entry(case)
    assert header.get("fire_indeterminate") and not header.get("recovery_retired")
    assert not [n for n in _notices(case) if n["status"] == notice.LANDED_NOT_REFIRED]


def test_the_landed_notice_names_the_run_and_the_evidence(tmp_path, monkeypatch):
    case = _build("plain_fire", tmp_path, monkeypatch)
    _land(case["root"], "hand")
    _drain(case, monkeypatch, spawns=[])
    (sent,) = _notices(case)
    line = notice._line(sent)
    assert PLAIN_RUN in line and sent["evidence"] in line and sent["evidence"].startswith("landed@")
