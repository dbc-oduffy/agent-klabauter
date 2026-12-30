"""`ceremony.commit_v2` closing-leg brightline pins (DR-344 unit, 2026-12-03 diagnosis).

Diagnosis record these pins carry: the 2026-11-30/12-01 XS compare (arm A, Vibe thread
077d8768-356f-6d9d-2840-9e90ebeaf84e) charged this op with a 725.6s "ceremony leg". The
engine's own op-latency row for that dispatch (workspace-a `.coordinator-local`
op-latency.jsonl, `t_start` 1796251737.99 = 22:48:57.99) measured **84.4ms process /
139.9ms wall / 2 spawns / `blocked_leg` null**; the harness dispatched the closing model
call at 22:48:58.37 and the provider produced no output for 720s
(`StreamStalledError` logged 23:00:58.368, retry succeeded 23:01:03.926 with
`cached_input_tokens=0` because the stall outlived the provider prompt-cache TTL). The
ceremony's share of the gap was 0.14s; the remaining 725s is provider-side stream stall
plus the harness first-output timeout — external to the engine, not fixable here.

Pins, so a real regression in this op is never confused with (or hidden behind) that
external stall again:

1. warm-engine landing: total phase process time under `BUDGET_MS` (500.0, DR-344's
   process-time unit), `blocked_leg` null (no wait leg at or above budget), zero child
   spawns on the plain tracked-file shape;
2. lock scoping: a landing leaves NO lock file anywhere under the repo — the commit path
   holds no cross-session lock (the `ceremony_lock` excision, 2026-08-07, pinned at the
   seam where a regression would reappear);
3. no unbounded wait: the shared lock-retry schedule is fixed-length with a bounded
   total, and the CLI's overlap-gate lock default timeout is finite.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core import git_lock_retry
from coordinator_core.testing import git_setup
from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.ops.ceremony.commit_v2_phases import BUDGET_MS
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.telemetry import spawn_counter
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOWIN = no_console_creationflags()


def _git(repo, *args):
    return git_setup.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True, **_NOWIN
    ).stdout


def _w(path: Path, text) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q", "-b", "work/p")
    _git(r, "config", "user.email", "t@local")
    _git(r, "config", "user.name", "t")
    _git(r, "config", "commit.gpgsign", "false")
    _w(r / "pkg" / "a.py", "v = 1\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "seed")
    monkeypatch.delenv("COORDINATOR_OP_LATENCY_DISABLE", raising=False)
    return r


def _land(repo: Path, rel: str, text: str, message: str) -> dict:
    _w(repo / rel, text)
    return commit_v2._handler({"paths": [rel], "message": message}, repo_root=repo / ".git")


def _phase_rows(repo: Path) -> list:
    sink = hub_for_common(repo / ".git") / "logs" / "op-latency.jsonl"
    if not sink.exists():
        return []
    return [
        json.loads(x)
        for x in sink.read_text(encoding="utf-8").splitlines()
        if x and json.loads(x).get("kind") == "phase_time"
    ]


def test_warm_landing_under_brightline_zero_spawns_no_wait_leg(repo: Path) -> None:
    """Landing 1 warms the engine (imports, object cache, index parse); landing 2 is the
    measured warm shape: process time under BUDGET_MS, no blocked leg, zero spawns."""
    _w(repo / "pkg" / "a.py", "v = 2\n")
    commit_v2._handler({"paths": ["pkg/a.py"], "message": "warm up"}, repo_root=repo / ".git")

    _w(repo / "pkg" / "a.py", "v = 3\n")
    token = spawn_counter.bind_scope()
    warm = commit_v2._handler(
        {"paths": ["pkg/a.py"], "message": "brightline: warm landing"}, repo_root=repo / ".git"
    )
    warm_spawns = spawn_counter.scope_spawns()
    spawn_counter.reset_scope(token)
    assert warm.get("sha"), warm
    assert warm_spawns == 0, warm_spawns

    rows = _phase_rows(repo)
    assert len(rows) == 2, rows
    warm_row = rows[-1]
    assert warm_row["op"] == "ceremony.commit_v2"
    assert warm_row["total_ms"] < BUDGET_MS, warm_row
    assert warm_row["blocked_leg"] is None, warm_row


def test_landing_leaves_no_lock_file(repo: Path) -> None:
    """The commit path takes no cross-session lock: after a landing, no `*.lock` path
    exists anywhere under the fixture root (git's own transient `index.lock` included --
    a landing that leaked one is holding a lock, not just a file)."""
    result = _land(repo, "pkg/a.py", "v = 4\n", "brightline: lock probe")
    assert result.get("sha"), result
    leaked = [str(p) for p in repo.rglob("*") if p.name.endswith(".lock")]
    assert leaked == [], leaked


def test_lock_retry_wait_is_bounded() -> None:
    """The shared `.git/index.lock` retry policy is a fixed-length schedule, never an
    open-ended spin: attempts match the schedule length and its total sleep stays at the
    documented 4.5s worst case."""
    schedule = git_lock_retry.DEFAULT_BACKOFF_SCHEDULE_S
    assert git_lock_retry.DEFAULT_MAX_ATTEMPTS == len(schedule) + 1
    assert 0 < sum(schedule) <= 4.5, schedule


def test_overlap_gate_lock_timeout_is_finite() -> None:
    """The safe-commit CLI's overlap-gate lock (scope-from/include-orphans modes only)
    fails closed on a bounded wait, never spins forever: its default timeout is finite."""
    import importlib.util
    import inspect

    bin_path = (
        Path(__file__).resolve().parents[4] / "coordinator" / "bin" / "coordinator-safe-commit.py"
    )
    spec = importlib.util.spec_from_file_location("coordinator_safe_commit_bounds", bin_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    default_timeout = inspect.signature(module.with_overlap_lock).parameters["timeout_s"].default
    assert isinstance(default_timeout, int) and 0 < default_timeout <= 60, default_timeout
