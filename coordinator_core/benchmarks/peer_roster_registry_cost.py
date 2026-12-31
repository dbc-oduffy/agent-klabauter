"""Process time of `session.peer_roster` and `peer_hunk_gate.co_declared_peer_holds` over a large host-session registry.

One fixture, built under a temporary COORDINATOR_SETTINGS_HOME, CLAUDE_CONFIG_DIR and git repo (never the box's own
registry): ended rows spread over the five providers (some dated past the archive window), live sessions each bound to
its own sleeper process (half Claude records with no host-session row, half host-session rows, one Codex row with a
local router face), live sibling runs owned by those sessions (half carry a manifest, half only a plan spine), and
un-ended rows with dead pids.

Measured in one interpreter after one warm-up call, the worst of `--repeats` calls, in process time (own plus waited-for
children), never wall clock:

* `peer_roster`: `session.peer_roster` through `ipc.dispatch_message`; every live session must be in the reply.
* `co_declared_peer_holds`: the exact hold `[(path, claimer_run)]` is asserted, so a fast `unreadable-peer-claims`
  failure never reads as a pass. `legs` is the per-leg split (inclusive process ms and calls) of its worst call.
* `idle`: `host_session_registry.snapshot()` on an unchanged registry at 0 and at `--ended` ended rows;
  `idle_growth.within_bound` is true when the per-call difference is at most `IDLE_GROWTH_BOUND_MS`.
* one `snapshot()` after a row changed, one `unregister()` at `--ended` ended rows (last: it may move rows), and
  `live_rows_removed`.

`--enforce-bar` exits 2, naming each figure, when a call or `unregister` reaches `BAR_MS`, idle growth is out of bound,
or a live row file is missing afterwards.

Run: `python -m coordinator_core.benchmarks.peer_roster_registry_cost [--ended N] [--live N] [--siblings N]
[--dead N] [--old-ended N] [--repeats N] [--enforce-bar]`. Scratch is a throwaway folder this script removes.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

#: The ask's per-call process-time bar.
BAR_MS = 200.0
#: Largest per-call idle snapshot difference between 0 and N ended rows that still counts as not growing.
IDLE_GROWTH_BOUND_MS = 2.0
DEFAULT_ENDED = 10_000
DEFAULT_LIVE = 100
DEFAULT_SIBLINGS = 100
DEFAULT_DEAD = 200
DEFAULT_OLD_ENDED = 500
DEFAULT_REPEATS = 5
PROVIDERS = ("codex", "agy", "grok", "mistral", "muse")
PATH = "pkg/execute_review.py"
_DAY = 86400.0
_DEAD_PID_BASE = 2_000_000_000
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def process_ms() -> float:
    """Own plus waited-for-children CPU in ms (user + system), the figure every measurement here bills."""
    try:
        import resource

        kids = resource.getrusage(resource.RUSAGE_CHILDREN)
        children = kids.ru_utime + kids.ru_stime
    except ImportError:  # Windows: os.times reports waited-for children
        t = os.times()
        children = t.children_user + t.children_system
    return (time.process_time() + children) * 1000.0


def bar_failures(report: dict, bar_ms: float = BAR_MS) -> list:
    """Reasons `report` fails the bar, each naming its figure; empty when it passes."""
    out = []
    for key, label in (("peer_roster", "session.peer_roster"), ("co_declared_peer_holds", "co_declared_peer_holds")):
        ms = report[key]["worst_process_ms"]
        if ms >= bar_ms:
            out.append(f"{label} worst warm process_ms {ms} >= {bar_ms:.0f}")
    unreg = report["unregister"]["process_ms"]
    if unreg >= bar_ms:
        out.append(f"unregister process_ms {unreg} >= {bar_ms:.0f}")
    if not report["idle_growth"]["within_bound"]:
        out.append(f"idle_growth {report['idle_growth']['growth_ms']} ms exceeds {IDLE_GROWTH_BOUND_MS} ms")
    if report["live_rows_removed"]:
        out.append(f"live_rows_removed {report['live_rows_removed']} > 0")
    return out


def _sid(prefix: str, n: int) -> str:
    return f"{prefix}-0000-4000-8000-{n:012d}"


def _write_json(path: Path, data: dict, mtime: float | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def _host_row(sid: str, provider: str, pid: int, start_epoch: float, cwd: str, now: float, **extra) -> dict:
    return {
        "schema_version": 1, "session_id": sid, "provider": provider, "pid": pid, "start_epoch": int(start_epoch),
        "cwd": cwd, "name": f"{provider}-bench-{sid[-6:]}", "observed_at": now, "role": "worker", **extra,
    }


def _spawn_sleepers(count: int) -> list:
    return [
        subprocess.Popen(
            [sys.executable, "-S", "-c", "import time; time.sleep(3600)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW,
        )
        for _ in range(count)
    ]


def _stop(procs: list) -> None:
    for proc in procs:
        with contextlib.suppress(Exception):
            proc.terminate()
    for proc in procs:
        with contextlib.suppress(Exception):
            proc.wait(timeout=10)


def _plan_text(row_id: str, path: str) -> str:
    return f"# P\n\n## Tasks\n\n```yaml plan-tasks\n- id: {row_id}\n  title: row {row_id}\n  writes:\n    - {path}\n```\n"


def build_fixture(
    scratch: Path, root: Path, sleepers: list, *, ended: int, old_ended: int, dead: int, live: int, siblings: int,
    home: Path | None = None, sibling_runs: bool = True,
) -> dict:
    """Write the registries and sibling runs; returns the fixture facts. Engine modules are imported here, after the env is set."""
    import psutil

    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.session import core as session_core

    now = time.time()
    home = home or (scratch / "settings-home")
    claude = scratch / "claude"
    hs = home / "host-sessions"
    cwd = str(root)
    host = socket.gethostname()
    old_ended = min(old_ended, ended)
    for n in range(ended):
        provider = PROVIDERS[n % len(PROVIDERS)]
        age = (15 + n % 20) * _DAY if n < old_ended else (n % 10) * 3600.0
        stamp = now - age
        row = _host_row(_sid("e0d00000", n), provider, 900_000 + n, stamp - 60, cwd, stamp - 60, ended_at=stamp)
        _write_json(hs / provider / f"{row['session_id']}.json", row, mtime=stamp)
    for n in range(dead):
        provider = PROVIDERS[n % len(PROVIDERS)]
        row = _host_row(_sid("dea00000", n), provider, _DEAD_PID_BASE + n, now - 3600, cwd, now - 3600)
        _write_json(hs / provider / f"{row['session_id']}.json", row)
    sids, claude_sids, host_sids = [], [], []
    face_sid = None
    for n in range(live):
        sid = _sid("5e1f0000", n)
        sids.append(sid)
        proc = sleepers[n]
        created = psutil.Process(proc.pid).create_time()
        if n % 2 == 0:
            claude_sids.append(sid)
            iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(created))
            _write_json(claude / "sessions" / f"{proc.pid}.json", {
                "sessionId": sid, "cwd": cwd, "pid": proc.pid, "procStart": iso, "name": f"bench-claude-{n}",
                "messagingSocketPath": f"/tmp/bench-{os.getpid()}-{n}.sock", "status": "idle", "kind": "interactive",
            })
        else:
            host_sids.append(sid)
            provider = "codex" if face_sid is None else PROVIDERS[n % len(PROVIDERS)]
            extra = {}
            if provider == "codex" and face_sid is None:
                face_sid = sid
                extra = {"address_version": 1, "box": host, "role": "em"}
            row = _host_row(sid, provider, proc.pid, created, cwd, now, **extra)
            if extra:
                row["name"] = f"bench-codex-{host.split('.')[0].lower()}-1"
            _write_json(hs / provider / f"{sid}.json", row)
        session_core.init(sid, cwd=cwd)
    if face_sid is not None:
        created = psutil.Process(sleepers[0].pid).create_time()
        name = json.loads((hs / "codex" / f"{face_sid}.json").read_text(encoding="utf-8"))["name"]
        _write_json(claude / "sessions" / "codex-face.json", {
            "sessionId": f"codex-face-{face_sid}", "cwd": cwd, "pid": sleepers[0].pid,
            "procStart": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(created)), "name": name, "vendor": "codex",
            "nameSource": "engine", "target": face_sid, "box": host, "role": "em", "address_version": 1,
            "schema_version": 1, "provider": "codex", "session_id": face_sid,
            "messagingSocketPath": f"/tmp/bench-{os.getpid()}-codex-face.sock",
        })
    runs, claimer = [], None
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    for n in range(siblings if sibling_runs else 0):
        run_id = f"ask-{stamp}-{n:06x}"
        rdir = root / "state" / "warp" / run_id
        rdir.mkdir(parents=True, exist_ok=True)
        sizing_rel, plan_rel = f"state/sizings/{run_id}.yaml", f"docs/plans/p{n}.md"
        (rdir / "run.json").write_text(json.dumps({"sizing_rel": sizing_rel}), encoding="utf-8")
        (root / "state" / "sizings").mkdir(parents=True, exist_ok=True)
        (root / sizing_rel).write_text(f'plan: "{plan_rel}"\n', encoding="utf-8")
        claims = n == 1
        target = PATH if claims else f"pkg/own{n}.py"
        if n % 2 == 0:
            (rdir / "manifest.json").write_text(json.dumps({"rows": [{"writes": [target]}]}), encoding="utf-8")
        else:
            (root / plan_rel).parent.mkdir(parents=True, exist_ok=True)
            (root / plan_rel).write_bytes(_plan_text("C0", target).encode("utf-8"))
        if claims:
            claimer = run_id
        run_token.mint(root, run_id, "b.mjs", session_id=sids[n])
        runs.append(run_id)
    return {
        "home": home, "claude": claude, "sids": sids, "claude_sids": claude_sids, "host_sids": host_sids,
        "runs": runs, "claimer": claimer, "dead_sids": [_sid("dea00000", n) for n in range(dead)],
        "live_files": [hs / p / f"{s}.json" for s in host_sids for p in PROVIDERS if (hs / p / f"{s}.json").exists()]
        + sorted((claude / "sessions").glob("*.json")),
    }


@contextlib.contextmanager
def _timed_legs(legs: dict) -> "contextlib.AbstractContextManager[None]":
    """Wrap named module attributes so each call adds its inclusive process ms and a call count to `legs[name]`."""
    import importlib

    targets = (
        ("coordinator_core.session.harness_registry", "snapshot", "harness_registry.snapshot"),
        ("coordinator_core.session.harness_registry", "_project_codex_faces", "harness_registry.project_codex_faces"),
        ("coordinator_core.session.host_session_registry", "snapshot", "host_session_registry.snapshot"),
        ("coordinator_core.session.peer_roster", "_external_rows", "peer_roster.external_rows"),
        ("coordinator_core.session.peer_roster", "_cmdline_of", "peer_roster.cmdline_of"),
        ("coordinator_core.session.peer_roster", "_join_vendor_faces", "peer_roster.join_vendor_faces"),
        ("coordinator_core.session.peer_roster", "_repo_of", "peer_roster.repo_of"),
        ("coordinator_core.session.peer_roster", "_normalize_path", "peer_roster.normalize_path"),
        ("coordinator_core.session.peer_roster", "_local_box", "peer_roster.local_box"),
        ("coordinator_core.session.reachability", "resolve_candidates", "reachability.resolve_candidates"),
        ("coordinator_core.session.liveness", "session_live_with_basis", "liveness.session_live_with_basis"),
        ("coordinator_core.ops.dispatch_emit.halted_hold_release", "blob_scope", "halted_hold_release.blob_scope"),
        ("coordinator_core.ops.dispatch_emit.halted_hold_release", "prefetch_kept_blobs", "halted_hold_release.prefetch_kept_blobs"),
        ("coordinator_core.ops.dispatch_emit.sibling_claims", "halted_records", "sibling_claims.halted_records"),
        ("coordinator_core.ops.dispatch_emit.sibling_claims", "_unlanded_run_ids", "sibling_claims.unlanded_run_ids"),
        ("coordinator_core.ops.dispatch_emit.sibling_claims", "sibling_run_claims", "sibling_claims.sibling_run_claims"),
        ("coordinator_core.ops.dispatch_emit.peer_hunk_gate", "_indexed_declared", "peer_hunk_gate.indexed_declared"),
        ("coordinator_core.ops.dispatch_emit.peer_hunk_gate", "_index_live_sibling", "peer_hunk_gate.index_live_sibling"),
        ("coordinator_core.ops.dispatch_emit.peer_hunk_gate", "_sibling_spines", "peer_hunk_gate.sibling_spines"),
        ("coordinator_core.ops.dispatch_emit.peer_hunk_gate", "_also_claims_many", "peer_hunk_gate.also_claims_many"),
        ("coordinator_core.ops.dispatch_emit.peer_hunk_gate", "_mutual_halted_holds", "peer_hunk_gate.mutual_halted_holds"),
        ("coordinator_core.ops.dispatch_emit.peer_hunk_gate", "_drop_settled_holders", "peer_hunk_gate.drop_settled_holders"),
        ("coordinator_core.ops.dispatch_emit.peer_hunk_gate", "_release_criterion_met", "peer_hunk_gate.release_criterion_met"),
        ("coordinator_core.ops.warp_run_deliverable", "_halted", "warp_run_deliverable.halted"),
        ("coordinator_core.ops.warp_run_deliverable", "_manifest_declared", "warp_run_deliverable.manifest_declared"),
        ("coordinator_core.ops.warp_run_deliverable", "_live_peer_run", "warp_run_deliverable.live_peer_run"),
        ("coordinator_core.ops.dispatch_emit.ask_contract", "read_run_stage", "ask_contract.read_run_stage"),
    )
    patched = []
    for module_name, attr, leg in targets:
        try:
            module = importlib.import_module(module_name)
            real = getattr(module, attr)
        except Exception:
            continue

        def wrapper(*a, _real=real, _leg=leg, **k) -> object:
            start = process_ms()
            try:
                return _real(*a, **k)
            finally:
                slot = legs.setdefault(_leg, [0.0, 0])
                slot[0] += process_ms() - start
                slot[1] += 1

        setattr(module, attr, wrapper)
        patched.append((module, attr, real))
    try:
        yield
    finally:
        for module, attr, real in reversed(patched):
            setattr(module, attr, real)


def _expire_caches() -> None:
    from coordinator_core.session import liveness

    liveness._registry_snapshot_cache = None
    liveness._registry_snapshot_cache_at = None


def _roster_call(repo: str) -> list:
    from coordinator_core import ipc

    msg = {"jsonrpc": "2.0", "id": 1, "method": "session.peer_roster", "params": {}, ipc._ORIGIN_WORKTREE_FIELD: repo}
    envelope = asyncio.run(ipc.dispatch_message(msg))
    if not isinstance(envelope.get("result"), dict):
        raise AssertionError(f"session.peer_roster did not answer: {str(envelope)[:300]}")
    return envelope["result"]["rows"]


def _holds_call(root: Path) -> list:
    from coordinator_core.ops.dispatch_emit import peer_hunk_gate

    return peer_hunk_gate.co_declared_peer_holds(root, "ask-own", [PATH], [PATH])


def _measure_call(fn, check, legs_on: bool = True) -> dict:
    _expire_caches()
    legs: dict = {}
    with _timed_legs(legs) if legs_on else contextlib.nullcontext():
        start = process_ms()
        result = fn()
        ms = process_ms() - start
    check(result)
    return {"process_ms": round(ms, 1), "legs": {k: {"process_ms": round(v[0], 1), "calls": v[1]} for k, v in sorted(legs.items())}}


def _series(fn, check, repeats: int) -> dict:
    first = _measure_call(fn, check, legs_on=False)
    time.sleep(0.15)  # past any settle window on the registry folders
    calls = [_measure_call(fn, check) for _ in range(repeats)]
    top = max(calls, key=lambda c: c["process_ms"])
    return {
        "first_call_process_ms": first["process_ms"],
        "warm_process_ms": [c["process_ms"] for c in calls],
        "worst_process_ms": top["process_ms"],
        "legs": top["legs"],
    }


def idle_snapshot_ms() -> float:
    """Per-call process ms of `host_session_registry.snapshot()` on an unchanged registry, over enough repeats to exceed timer resolution."""
    from coordinator_core.session import host_session_registry

    host_session_registry.snapshot()
    time.sleep(0.15)
    reps, total = 5, 0.0
    while True:
        start = process_ms()
        for _ in range(reps):
            host_session_registry.snapshot()
        total = process_ms() - start
        if total >= 50.0 or reps >= 320:
            return total / reps
        reps *= 4


def _count_live_missing(live_files: list) -> int:
    return sum(1 for p in live_files if not p.is_file())


def measure(
    *, ended: int = DEFAULT_ENDED, live: int = DEFAULT_LIVE, siblings: int = DEFAULT_SIBLINGS, dead: int = DEFAULT_DEAD,
    old_ended: int = DEFAULT_OLD_ENDED, repeats: int = DEFAULT_REPEATS,
) -> dict:
    """Build the fixture under temporary homes, measure, and remove it. Every live sleeper is stopped in a `finally`."""
    from unittest import mock

    if siblings > live or live < 2:
        raise ValueError("--siblings must not exceed --live, and --live must be at least 2")
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone

    scratch = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="peer-roster-cost-").resolve()
    sleepers: list = []
    env = {
        "COORDINATOR_SETTINGS_HOME": str(scratch / "settings-home"),
        "CLAUDE_CONFIG_DIR": str(scratch / "claude"),
        "CLAUDE_HOME": str(scratch / "home"),
    }
    try:
        with mock.patch.dict(os.environ, env):
            from coordinator_core import ipc
            from coordinator_core.benchmarks import declare_benchmark_origin

            declare_benchmark_origin()
            ipc.allow_unstamped_dispatch()
            root = scratch / "repo"
            root.mkdir()
            subprocess.run(
                ["git", "init", "-q", str(root)], check=True, creationflags=_NO_WINDOW, stdout=subprocess.DEVNULL
            )
            sleepers = _spawn_sleepers(live)
            time.sleep(0.3)
            fx = build_fixture(
                scratch, root, sleepers, ended=ended, old_ended=old_ended, dead=dead, live=live, siblings=siblings,
            )
            import coordinator_core
            from coordinator_core.session import host_session_registry

            def roster_ok(rows: list) -> None:
                got = {r["session_id"] for r in rows}
                missing = [s for s in fx["sids"] if s not in got]
                if missing:
                    raise AssertionError(f"{len(missing)} live sessions absent from session.peer_roster, e.g. {missing[0]}")

            def holds_ok(holds: list) -> None:
                if holds != [(PATH, fx["claimer"])]:
                    raise AssertionError(f"co_declared_peer_holds returned {holds!r}, expected [({PATH!r}, {fx['claimer']!r})]")

            report: dict = {
                "tree": {"coordinator_core_file": coordinator_core.__file__},
                "params": {"ended": ended, "old_ended": min(old_ended, ended), "live": live, "siblings": siblings,
                           "dead": dead, "repeats": repeats, "bar_ms": BAR_MS},
            }
            report["peer_roster"] = _series(lambda: _roster_call(str(root)), roster_ok, repeats)
            report["co_declared_peer_holds"] = _series(lambda: _holds_call(root), holds_ok, repeats) if siblings else {}
            host_session_registry._REJECTED.clear()
            report["after_rejected_ttl_expiry"] = {
                "peer_roster_process_ms": _measure_call(lambda: _roster_call(str(root)), roster_ok, False)["process_ms"],
            }
            host_session_registry._REJECTED.clear()
            if siblings:
                report["after_rejected_ttl_expiry"]["co_declared_peer_holds_process_ms"] = _measure_call(
                    lambda: _holds_call(root), holds_ok, False)["process_ms"]
            report["idle"] = {"ended_rows": round(idle_snapshot_ms(), 3)}
            host_session_registry._REJECTED.clear()
            start = process_ms()
            host_session_registry.snapshot()
            report["dead_row_recheck_snapshot_process_ms"] = round(process_ms() - start, 1)
            changed = next((p for p in fx["live_files"] if p.parent.parent.name == "host-sessions"), None)
            if changed is not None:
                from coordinator_core.atomic_replace import atomic_write_bytes

                row = json.loads(changed.read_text(encoding="utf-8"))
                row["observed_at"] = time.time()
                atomic_write_bytes(changed, (json.dumps(row) + "\n").encode("utf-8"))
            start = process_ms()
            host_session_registry.snapshot()
            report["snapshot_after_row_change_process_ms"] = round(process_ms() - start, 1)
            zero = scratch / "settings-home-0"
            fx0 = build_fixture(
                scratch, root, sleepers, ended=0, old_ended=0, dead=dead, live=live, siblings=0, home=zero,
                sibling_runs=False,
            )
            with mock.patch.dict(os.environ, {"COORDINATOR_SETTINGS_HOME": str(zero)}):
                report["idle"]["zero_ended_rows"] = round(idle_snapshot_ms(), 3)
            del fx0
            growth = report["idle"]["ended_rows"] - report["idle"]["zero_ended_rows"]
            report["idle_growth"] = {
                "growth_ms": round(growth, 3), "bound_ms": IDLE_GROWTH_BOUND_MS, "within_bound": growth <= IDLE_GROWTH_BOUND_MS,
            }
            victim = fx["dead_sids"][0] if fx["dead_sids"] else None
            start = process_ms()
            if victim:
                host_session_registry.unregister(victim)
            report["unregister"] = {"process_ms": round(process_ms() - start, 1), "sid": victim}
            archive = fx["home"] / "host-sessions" / "ended"
            report["archived_rows"] = len(list(archive.glob("*.json"))) if archive.is_dir() else 0
            report["live_rows_removed"] = _count_live_missing(fx["live_files"])
            report["failures"] = bar_failures(report)
            return report
    finally:
        _stop(sleepers)
        import shutil

        shutil.rmtree(scratch, ignore_errors=True)


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ended", type=int, default=DEFAULT_ENDED, help="ended host-session rows")
    ap.add_argument("--live", type=int, default=DEFAULT_LIVE, help="live sessions, each bound to its own sleeper")
    ap.add_argument("--siblings", type=int, default=DEFAULT_SIBLINGS, help="live sibling runs, owned by the first sessions")
    ap.add_argument("--dead", type=int, default=DEFAULT_DEAD, help="un-ended rows with dead pids")
    ap.add_argument("--old-ended", type=int, default=DEFAULT_OLD_ENDED, help="ended rows dated past the archive window")
    ap.add_argument("--repeats", type=int, default=DEFAULT_REPEATS)
    ap.add_argument("--enforce-bar", action="store_true", help=f"exit 2, naming the figure, when the bar ({BAR_MS:.0f} ms) is not met")
    args = ap.parse_args(argv)
    report = measure(
        ended=args.ended, live=args.live, siblings=args.siblings, dead=args.dead, old_ended=args.old_ended,
        repeats=args.repeats,
    )
    print(json.dumps(report, indent=2, default=str))
    if args.enforce_bar and report["failures"]:
        for reason in report["failures"]:
            print(f"BAR NOT MET: {reason}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
