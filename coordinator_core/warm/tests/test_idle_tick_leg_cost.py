"""Every `_ServerContext._idle_tick` leg opens and lists nothing on a settled pass over unchanged records."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from coordinator_core.group_em import low_disk
from coordinator_core.ops.dispatch_emit.tests._git_fixture import seed_repo
from coordinator_core.warm import breadcrumb, idle, lifecycle, server

#: The legs `_idle_tick` runs: (name, module or class path, attribute). Mirrors `LEGS` in
#: coordinator/bin/warm-idle-cpu-measure.py; a leg added there is added here.
LEGS = (
    ("maintain_fire_owners", "coordinator_core.warm.server:_DrainTrigger", "maintain_fire_owners"),
    ("completion", "coordinator_core.ops.workflow_fire.completion", "on_idle_tick"),
    ("atlas_catchup", "coordinator_core.cartography.atlas_catchup", "on_idle_tick"),
    ("land_resume", "coordinator_core.warm.server:_ServerContext", "_land_resume_tick"),
    ("staged_stall", "coordinator_core.ops.dispatch_emit.staged_stall", "on_idle_tick"),
    ("stranded_wait", "coordinator_core.ops.dispatch_emit.stranded_wait", "on_idle_tick"),
    ("held_tick", "coordinator_core.ask_spool.drain", "held_tick"),
    ("pending_tick", "coordinator_core.warm.server:_DrainTrigger", "pending_tick"),
    ("pending_oracle", "coordinator_core.ops.dispatch_emit.pending_oracle", "on_idle_tick"),
    ("maintenance_tick", "coordinator_core.git.maintenance_tick", "on_idle_tick"),
    ("retry_pending_notifications", "coordinator_core.session_ceremonies", "retry_pending_notifications"),
    ("low_disk", "coordinator_core.group_em.low_disk", "on_idle_tick"),
)
LEG_NAMES = [name for name, _path, _attr in LEGS] + ["push_cadence"]
TICK_ADVANCE = 60.0
SETTLE_PASSES = 4
MAX_PASSES = 40
RUN_DIRS = 40
_WATCHED_EVENTS = ("open", "os.listdir", "os.scandir")


class _Audit:
    """Opens and listings the tick thread makes, attributed to the leg it is inside."""

    def __init__(self) -> None:
        self.local = threading.local()
        self.counts: dict = {}
        self.active = False

    def hook(self, event: str, args: tuple) -> None:
        if not self.active or event not in _WATCHED_EVENTS:
            return
        leg = getattr(self.local, "leg", None)
        if leg is None:
            return
        row = self.counts.setdefault(leg, {"opens": 0, "listings": 0})
        row["opens" if event == "open" else "listings"] += 1


_AUDIT = _Audit()
sys.addaudithook(_AUDIT.hook)


class _Version:
    server_sha = "leg-cost"

    def is_skewed(self, token: str) -> bool:
        return False

    def is_token_skewed(self, token: str) -> bool:
        return False


def _resolve(path: str) -> Any:
    if ":" in path:
        module, _, cls = path.partition(":")
        return getattr(importlib.import_module(module), cls)
    return importlib.import_module(path)


def _age(path: Path) -> None:
    aged = time.time() - 3600
    os.utime(path, (aged, aged))


def _write_records(repo: Path, settings: Path) -> None:
    """Records shaped like the measure's `REPO_RECORD_DIRS` and `SETTINGS_RECORD_DIRS`, all aged."""
    for index in range(RUN_DIRS):
        run_id = f"ask-20261101T0000{index:02d}-{index:06x}"
        for rel in ("state/warp", "scratch/warp"):
            run = repo / rel / run_id
            (run / "briefs").mkdir(parents=True)
            (run / "ask.md").write_text("ask\n", encoding="utf-8")
            (run / "briefs" / "C1.md").write_text("brief\n", encoding="utf-8")
            (run / "run.json").write_text(
                json.dumps({"run_id": run_id, "state": "landed", "landed": True}), encoding="utf-8"
            )
    spool = repo / ".coordinator-local" / "ask-spool"
    spool.mkdir(parents=True)
    (spool / "held-note.json").write_text(json.dumps({"state": "done"}), encoding="utf-8")
    (repo / ".coordinator-local" / "unlanded-ask").mkdir(parents=True)
    fires = repo / ".coordinator-local" / "coordinator-sessions" / "workflow-fires"
    fires.mkdir(parents=True)
    for index in range(RUN_DIRS):
        (fires / f"fire-{index:04d}.json").write_text(
            json.dumps({"fire_id": f"fire-{index:04d}", "state": "done", "pid": 99999}), encoding="utf-8"
        )
    sessions = settings / "host-sessions" / "codex"
    sessions.mkdir(parents=True)
    for index in range(RUN_DIRS):
        (sessions / f"dead{index:04d}.json").write_text(
            json.dumps({"provider": "codex", "session_id": f"dead{index:04d}", "pid": 99999, "ended_at": 1.0}),
            encoding="utf-8",
        )
    (settings / "ceremony-runs" / "pending-notifications").mkdir(parents=True)
    for root, _dirs, files in os.walk(repo):
        for name in files:
            _age(Path(root) / name)
    for root, _dirs, files in os.walk(settings):
        for name in files:
            _age(Path(root) / name)


@pytest.fixture
def ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    settings = tmp_path / "settings"
    (settings / "machine-local").mkdir(parents=True)
    repo = seed_repo(tmp_path / "repo")
    (settings / "machine-local" / "registry.toml").write_text(
        "schema = 1\n\n[repos]\nleg_cost_r0 = '" + str(repo) + "'\n\n[engine.warm]\nidle_minutes = 60\n",
        encoding="utf-8",
        newline="\n",
    )
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(settings / "machine-local"))
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(tmp_path / "runtime"))
    _write_records(repo, settings)

    real_init = subprocess.Popen.__init__

    def git_only(self, args, *a, **k):
        first = os.fsdecode(args[0]) if isinstance(args, (list, tuple)) and args else str(args).split()[0]
        if os.path.basename(first).lower() not in ("git", "git.exe"):
            raise OSError(1, "spawn refused by test_idle_tick_leg_cost: " + first)
        return real_init(self, args, *a, **k)

    monkeypatch.setattr(subprocess.Popen, "__init__", git_only)
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()
    monkeypatch.setattr(idle, "should_demote", lambda **kwargs: False)
    monkeypatch.setattr(idle, "demote_if_idle", lambda **kwargs: None)

    def wrap(owner: Any, attr: str, name: str) -> None:
        orig = getattr(owner, attr)

        def wrapper(*a: Any, **k: Any) -> Any:
            previous = getattr(_AUDIT.local, "leg", None)
            _AUDIT.local.leg = name
            try:
                return orig(*a, **k)
            finally:
                _AUDIT.local.leg = previous

        monkeypatch.setattr(owner, attr, wrapper)

    # A low box with no live recipient lists the session registry every tick; the cost pinned here is the code's.
    plenty = SimpleNamespace(disk_usage=lambda path: SimpleNamespace(free=1 << 60))
    monkeypatch.setattr(low_disk, "shutil", plenty)

    for name, path, attr in LEGS:
        wrap(_resolve(path), attr, name)
    wrap(server._push_cadence(), "on_idle_tick", "push_cadence")

    context = server._ServerContext(
        name="leg-cost", sid="leg-cost", version_state=_Version(), engine_root=tmp_path / "engine"
    )
    context._served_repos[Path(repo)] = None
    real_time, real_monotonic, real_time_ns = time.time, time.monotonic, time.time_ns
    offset = [0.0]
    monkeypatch.setattr(time, "time", lambda: real_time() + offset[0])
    monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + offset[0])
    monkeypatch.setattr(time, "time_ns", lambda: real_time_ns() + int(offset[0] * 1e9))
    context._advance = lambda: offset.__setitem__(0, offset[0] + TICK_ADVANCE)  # type: ignore[attr-defined]
    yield context
    _AUDIT.active = False
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()


def _settled_pass(ctx: Any) -> dict:
    """Run `_idle_tick` until each leg's opens and listings repeat for `SETTLE_PASSES` passes; the last pass's counts."""
    previous: Any = None
    stable = 0
    counts: dict = {}
    for _ in range(MAX_PASSES):
        ctx._advance()
        threads_before = set(threading.enumerate())
        _AUDIT.counts = {}
        _AUDIT.active = True
        _AUDIT.local.leg = "_tick_other"
        try:
            ctx._idle_tick()
        finally:
            _AUDIT.local.leg = None
            _AUDIT.active = False
        for thread in set(threading.enumerate()) - threads_before:
            thread.join(timeout=2.0)
        counts = {name: dict(_AUDIT.counts.get(name, {})) for name in LEG_NAMES}
        signature = tuple(
            (name, row.get("opens", 0), row.get("listings", 0)) for name, row in sorted(counts.items())
        )
        stable = stable + 1 if signature == previous else 1
        previous = signature
        if stable >= SETTLE_PASSES:
            break
    return counts


@pytest.fixture
def settled(ctx: Any) -> dict:
    return _settled_pass(ctx)


@pytest.mark.parametrize("leg", LEG_NAMES)
def test_a_settled_pass_over_unchanged_records_reads_nothing(settled: dict, leg: str) -> None:
    row = settled[leg]
    assert (row.get("opens", 0), row.get("listings", 0)) == (0, 0), f"{leg}: {row}"
