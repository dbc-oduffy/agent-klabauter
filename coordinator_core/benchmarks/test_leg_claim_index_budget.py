"""Falsifier for the touched-set test leg's claim-index cost and its prep-versus-pytest deadline split.

Fixture: a tmp git repo (a base commit and a head commit touching `pkg/mod.py`) and N synthetic peer runs
(live run tokens with a staged footprint; every third one also carries a halted marker, which makes
`_claim_index` probe `holder_liveness`). `test_leg_run.run` is driven in-process at default arguments with a
touched set, through the real `_run_once`; only the clean-mirror prep (a fixed sleep) and the pytest spawn
(a recorder that answers a green summary) are patched. `co_tenant_owner._claim_index` and
`holder_liveness` are wrapped with a counter and a timer.

Reported keys:

  claim_index_calls                 `_claim_index` computes in one leg
  claim_index_ms_max                the slowest `_claim_index` compute, wall milliseconds
  holder_liveness_calls             `holder_liveness` probes in one leg
  pytest_clock_started_after_prep   true when two legs whose prep differs by `PREP_DELTA_S` hand pytest the same timeout
  importer_reserve_s                seconds the first pytest phase leaves for the importer phase (0.0 when the first phase has no timeout)

Run: `python coordinator_core/benchmarks/test_leg_claim_index_budget.py --json`; prints one JSON line.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional
from unittest import mock

DEFAULT_PEERS = 40
PREP_SHORT_S = 0.05
PREP_DELTA_S = 4.0
RUN_ID = "ask-20261214T100000-aaaaaa"
TOUCHED = "pkg/mod.py"
TARGET = "tests/test_mod.py"
IMPORTER = "tests/test_importer.py"


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=bench", "-c", "user.email=bench@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=root, capture_output=True, text=True, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return done.stdout.strip()


def build_fixture(base: Path, peers: int) -> dict:
    """The repo, the mirror stand-in and `peers` peer run records under `base`; `{root, dest, mroot, base_sha, head_sha}`."""
    from coordinator_core.ops.dispatch_emit import halted_withheld_index, live_run_index, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    root = base / "repo"
    for rel, text in ((TOUCHED, "X = 1\n"), (TARGET, "def test_ok():\n    assert True\n"), (IMPORTER, "def test_imp():\n    assert True\n")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    base_sha = _git(root, "rev-parse", "HEAD")
    (root / TOUCHED).write_text("X = 2\n", encoding="utf-8")
    _git(root, "commit", "-q", "-am", "head")
    head_sha = _git(root, "rev-parse", "HEAD")
    dest = base / "dest"
    for rel in (TOUCHED, TARGET, IMPORTER):
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / rel, dest / rel)
    mroot = base / "mirror"
    mroot.mkdir()
    for i in range(peers):
        rid = f"ask-20261214T1{i // 60:02d}{i % 60:02d}0-{i:06x}"
        footprint = [f"peer/{i}/mod.py", f"peer/{i}/tests/test_mod.py"]
        run_token.mint(root, rid, "s.mjs", marker=True, session_id=f"sess-{rid}")
        live_run_index.stage(root, rid, footprint, time.time())
        if i % 3 == 0:
            rd = record_dir(root, rid)
            rd.mkdir(parents=True, exist_ok=True)
            (rd / "halted.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
            halted_withheld_index.add_run(root, rid, footprint, sizing_rel=f"state/sizings/peer-{i}.yaml")
    return {"root": root, "dest": dest, "mroot": mroot, "base_sha": base_sha, "head_sha": head_sha}


def _one_leg(fx: dict, prep_s: float, budget_s: float) -> dict:
    """One `run()` with a fixed-sleep prep: `{claim_index_ms, holder_liveness_calls, spawns, status_after, summary}`."""
    from coordinator_core.ops import test_leg_run as tlr
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    real_claim_index, real_liveness, real_run = co_tenant_owner._claim_index, co_tenant_owner.holder_liveness, cov._run
    claim_ms: list = []
    liveness = [0]
    spawns: list = []

    def claim_index(root, exclude_run_id):
        start = time.perf_counter()
        try:
            return real_claim_index(root, exclude_run_id)
        finally:
            claim_ms.append((time.perf_counter() - start) * 1000.0)

    def holder_liveness(root, run_id):
        liveness[0] += 1
        return real_liveness(root, run_id)

    def fake_run(argv, cwd, timeout, *args: Any, **kwargs: Any):
        if len(argv) > 1 and argv[1] == "-c":
            spawns.append({"t": time.monotonic(), "timeout": timeout, "stall_s": kwargs.get("stall_s")})
            return subprocess.CompletedProcess(argv, 0, "1 passed in 0.01s\n", "")
        return real_run(argv, cwd, timeout, *args, **kwargs)

    def fake_prepare(*_args: Any, **_kwargs: Any) -> Path:
        time.sleep(prep_s)
        return fx["dest"]

    def fake_importers(dest, seeds, touched, *_rest: Any, skip=None, **_kw: Any):
        if skip is not None:
            skip([IMPORTER])
        return (*seeds, IMPORTER), ""

    @contextlib.contextmanager
    def fake_mirror_lock(*_args: Any, **_kwargs: Any):
        yield fx["mroot"]

    with contextlib.ExitStack() as stack:
        for target, new in (
            (co_tenant_owner, ("_claim_index", claim_index)), (co_tenant_owner, ("holder_liveness", holder_liveness)),
            (cov, ("_run", fake_run)), (cov, ("_prepare", fake_prepare)), (cov, ("_with_importers", fake_importers)),
            (cov, ("_mirror_lock", fake_mirror_lock)), (cov, ("narrow_touched_tests", lambda _r, _d, _b, _p, picked, _t: tuple(picked))),
            (tlr, ("_python", lambda _root: sys.executable)),
        ):
            stack.enter_context(mock.patch.object(target, new[0], new[1]))
        result = tlr.run(
            [TARGET], base_sha=fx["base_sha"], head_sha=fx["head_sha"], base_export_out=None, budget_s=budget_s,
            cwd=str(fx["root"]), touched=[TOUCHED], run_id=RUN_ID,
        )
    return {
        "claim_index_ms": claim_ms, "holder_liveness_calls": liveness[0], "spawns": spawns,
        "status_after": result.get("status_after"), "summary": str(result.get("summary") or "")[:200],
    }


def _importer_reserve_s(spawns: list) -> float:
    """Pytest-clock seconds the first phase leaves for the second: the second phase's timeout, plus the gap between
    the two spawns, minus the first phase's timeout; 0.0 when the first phase has none (it can consume the leg)."""
    if len(spawns) < 2 or spawns[0]["timeout"] is None or spawns[1]["timeout"] is None:
        return 0.0
    first, second = spawns[0], spawns[1]
    return round(max(0.0, second["timeout"] + (second["t"] - first["t"]) - first["timeout"]), 1)


def _pytest_timeout(spawns: list) -> Optional[float]:
    """The second phase's timeout: the one both the base and the fixed code hand the importer phase."""
    return spawns[1]["timeout"] if len(spawns) > 1 else None


def run_benchmark(peers: int = DEFAULT_PEERS, base: Optional[Path] = None) -> dict:
    """The falsifier report; `ok` is false (and the figures inadmissible) unless both legs ran two green pytest phases."""
    from coordinator_core.benchmarks import fixture_settings_home
    from coordinator_core.ops import test_leg_run as tlr
    from coordinator_core.temp_layout import make_managed_temp_dir

    owned = base is None
    base = make_managed_temp_dir(prefix="test-leg-claim-index-") if owned else Path(base)
    budget_s = tlr.TEST_LEG_MINUTES_BUDGET * 60.0
    try:
        with fixture_settings_home(base):
            fx = build_fixture(base, peers)
            short = _one_leg(fx, PREP_SHORT_S, budget_s)
            long = _one_leg(fx, PREP_SHORT_S + PREP_DELTA_S, budget_s)
    finally:
        if owned:
            shutil.rmtree(base, ignore_errors=True)
    legs = (short, long)
    ok = all(leg["status_after"] == "pass" and len(leg["spawns"]) == 2 for leg in legs)
    t_short, t_long = _pytest_timeout(short["spawns"]), _pytest_timeout(long["spawns"])
    drift = None if t_short is None or t_long is None else abs(t_short - t_long)
    claim_ms = short["claim_index_ms"]
    return {
        "ok": ok,
        "peers": peers,
        "budget_s": budget_s,
        "claim_index_calls": len(claim_ms),
        "claim_index_ms_max": round(max(claim_ms), 1) if claim_ms else 0.0,
        "holder_liveness_calls": short["holder_liveness_calls"],
        "pytest_clock_started_after_prep": bool(ok and drift is not None and drift < PREP_DELTA_S / 2),
        "importer_reserve_s": _importer_reserve_s(short["spawns"]),
        "second_phase_timeout_s": {"prep_short": t_short, "prep_long": t_long},
        "first_phase_timeout_s": short["spawns"][0]["timeout"] if short["spawns"] else None,
        "first_phase_stall_s": short["spawns"][0]["stall_s"] if short["spawns"] else None,
        "status_after": [leg["status_after"] for leg in legs],
        "summary": [leg["summary"] for leg in legs if leg["summary"]],
    }


def main(argv: Optional[list] = None) -> int:
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="print the report as one JSON line")
    parser.add_argument("--peers", type=int, default=DEFAULT_PEERS)
    args = parser.parse_args(argv)
    report = run_benchmark(peers=args.peers)
    if args.json:
        print(json.dumps(report, separators=(",", ":")))
    else:
        for key, value in report.items():
            print(f"{key}: {value}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    sys.exit(main())
