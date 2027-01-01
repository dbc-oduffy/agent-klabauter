"""Standing gate: `judge_reach_claims` under the 500ms bar, by process time, with at most one spawn.

Measures the judge in-process on a tmp_path git repo with CENSUS_FILES production code files, one
withheld path (HeadView read), two unreachable claims and a reachable claim on the common names
`main` and `run`, each defined in thousands of files and named in all of them. Each reading is the min of
`time.process_time()` deltas over SAMPLES (process time, never wall clock). Spawns are counted by
wrapping `subprocess.Popen` around the measured calls only.

THRESHOLD: 500ms is the brightline bar itself (DR-344), not a derived ratchet. 100ms (LAND_BOUND_MS)
is the 0.10s bound the d85f09 landing halt named for the judge inside the land scope, also not derived.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.benchmarks import reach_judge_land_measure
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import land_deadline
from coordinator_core.ops.dispatch_emit.reach_claims import REACH_OWED, ReachClaim
from coordinator_core.ops.dispatch_emit.reach_claims_tree import GREP_STEP, judge_reach_claims
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

CENSUS_FILES = 25000
SAMPLES = 5
BUDGET_MS = 500.0
SPAWN_CEILING = 1
LAND_BOUND_MS = 100.0
SHARE_SECS = 0.10
SMALL_FILES = 60
JUDGE_LEG = GREP_STEP

_BODY = "def helper_{i}(x):\n    return x + {i}\n\n\nclass Thing{i}:\n    value = {i}\n" * 5
_COMMON = "\n\ndef run(x):\n    return x\n\n\ndef main():\n    run(1)\n    return main\n"


def _git(repo: Path, *args: str) -> str:
    res = git_setup.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
        **no_console_creationflags(),
    )
    return res.stdout.strip()


def _build_repo(root: Path) -> Path:
    repo = root / "repo"
    for i in range(CENSUS_FILES):
        d = repo / "pkg" / f"mod{i % 40}"
        d.mkdir(parents=True, exist_ok=True)
        imp = f"from pkg.mod{i % 40} import file_{i - 40}\n" if i >= 40 and i % 7 == 0 else ""
        common = _COMMON if i % 3 == 0 else "\n\ndef caller():\n    run(1)\n    main()\n"
        (d / f"file_{i}.py").write_text(imp + _BODY.format(i=i) + common, encoding="utf-8")
    (repo / "pkg" / "wired.py").write_text("from pkg.mod1.file_1 import helper_1\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "budget@example.invalid")
    _git(repo, "config", "user.name", "budget")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "pkg" / "landing_new.py").write_text("def landing_new_fn():\n    return 1\n", encoding="utf-8")
    return repo


_CLAIMS = [
    ReachClaim("helper_5", "helper_9", "`helper_5` reaches `helper_9`"),
    ReachClaim("landing_new_fn", "helper_1", "`landing_new_fn` reaches `helper_1`"),
    ReachClaim("main", "run", "`main` reaches `run`"),
]


@pytest.fixture(scope="module")
def census_repo(tmp_path_factory):
    return _build_repo(tmp_path_factory.mktemp("reach_claims_budget"))


@pytest.fixture(scope="module")
def judge_measurement(census_repo, request):
    repo = census_repo
    claims = _CLAIMS
    spawns = []
    real_popen = subprocess.Popen

    class _Counting(real_popen):
        def __init__(self, *a, **k):
            spawns.append(a)
            super().__init__(*a, **k)

    subprocess.Popen = _Counting
    try:
        best_ms, verdicts, max_spawns = float("inf"), (), 0
        for _ in range(SAMPLES):
            spawns.clear()
            t0 = time.process_time()
            verdicts = judge_reach_claims(
                repo, claims, landing_paths=["pkg/landing_new.py"],
                withheld_paths=["pkg/wired.py"],
            )
            best_ms = min(best_ms, (time.process_time() - t0) * 1000)
            max_spawns = max(max_spawns, len(spawns))
    finally:
        subprocess.Popen = real_popen
    detail = (
        f"judge_reach_claims, {CENSUS_FILES} files, process_ms: {best_ms:.1f}, "
        f"spawns per call: {max_spawns} (min ms / max spawns of {SAMPLES})"
    )
    print(f"REACH-CLAIMS-BUDGET {detail}")
    return {"ms": best_ms, "spawns": max_spawns, "verdicts": verdicts, "detail": detail}


def test_judge_reach_claims_is_under_the_500ms_bar_with_at_most_one_spawn(judge_measurement):
    m = judge_measurement
    assert [v.verdict for v in m["verdicts"]] == ["unreachable", "unreachable", "reachable"], m["detail"]
    assert m["spawns"] <= SPAWN_CEILING, f"spawn on the scan path: {m['detail']}"
    assert 0 < m["ms"] < BUDGET_MS, f"over the {BUDGET_MS}ms bar: {m['detail']}"


def test_replayed_real_landing_is_under_the_100ms_land_bound_with_at_most_one_spawn():
    m = reach_judge_land_measure.measure(samples=SAMPLES)
    detail = f"process_ms={m['ms']:.1f} spawns={m['spawns']} argvs={m['argvs']} leg={m['judge_leg']}"
    print(f"REACH-CLAIMS-LAND-REPLAY {detail}")
    assert m["spawns"] <= SPAWN_CEILING, f"spawn on the judge path: {detail}"
    assert m["ms"] < LAND_BOUND_MS, f"over the {LAND_BOUND_MS}ms land bound: {detail}"
    reply = m["reply"]
    assert reply.get("checked") == 3, detail
    assert reply["undecidable"] == [] and REACH_OWED not in reply and m["refusal"] is None, (
        f"a replay that decided nothing reads the same as a fast one: {reply}"
    )


def _build_small_repo(root: Path) -> Path:
    repo = root / "small"
    (repo / "pkg").mkdir(parents=True)
    for i in range(SMALL_FILES):
        (repo / "pkg" / f"file_{i}.py").write_text(_BODY.format(i=i), encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "budget@example.invalid")
    _git(repo, "config", "user.name", "budget")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "pkg" / "landing_new.py").write_text("def landing_new_fn():\n    return 1\n", encoding="utf-8")
    return repo


# THRESHOLD: 100ms is the 0.10s bound the d85f09 halt named. This case pins the index path: the target
# `helper_7` is defined only in an indexed, non-landing file, so the judge reads the index paths and runs
# the one git grep, on a SMALL_FILES fixture where 100ms is a cut target (the 25000-file case holds the 500ms bar).
def test_judge_leg_under_a_0_10s_land_share_costs_under_100ms_process_time_and_one_spawn(tmp_path):
    from coordinator_core.ops.dispatch_emit.clean_overlay_verify import REVERIFY_STEP_SECS

    repo = _build_small_repo(tmp_path)
    claims = [ReachClaim("landing_new_fn", "helper_7", "`landing_new_fn` reaches `helper_7`")]
    best, spawns, verdicts, popens = None, 0, (), []
    real_popen = subprocess.Popen

    class _Counting(real_popen):
        def __init__(self, *a, **k):
            popens.append(a)
            super().__init__(*a, **k)

    subprocess.Popen = _Counting
    try:
        for _ in range(SAMPLES):
            popens.clear()
            with land_deadline.scope(REVERIFY_STEP_SECS + SHARE_SECS):
                try:
                    verdicts = judge_reach_claims(repo, claims, landing_paths=["pkg/landing_new.py"])
                except land_deadline.LandDeadlineExceeded:
                    pass
                leg = next(r for r in land_deadline.leg_receipt() if r["leg"] == JUDGE_LEG)
            best = leg if best is None or leg["process_time_ms"] < best["process_time_ms"] else best
            spawns = max(spawns, leg["spawns"], len(popens))
    finally:
        subprocess.Popen = real_popen
    detail = f"judge leg under a {SHARE_SECS}s share: best={best} max spawns={spawns} verdicts={verdicts}"
    print(f"REACH-CLAIMS-SHARE {detail}")
    assert [v.verdict for v in verdicts] == ["unreachable"], detail
    assert spawns == SPAWN_CEILING, f"the index grep path did not run exactly once: {detail}"
    assert best["process_time_ms"] < LAND_BOUND_MS, f"over the {LAND_BOUND_MS}ms land bound: {detail}"


NOISE_FILES = 6000


def test_index_dominated_by_test_and_non_code_files_stays_under_the_land_bound(tmp_path):
    """The live tree's shape: a large index of which few paths are production code. The judge filters
    it by extension before any test-path regex, so the land bound holds without raising it."""
    repo = _build_small_repo(tmp_path)
    for i in range(NOISE_FILES):
        d = repo / "noise" / f"d{i % 30}"
        d.mkdir(parents=True, exist_ok=True)
        (d / (f"test_n{i}.py" if i % 2 else f"n{i}.md")).write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    claims = [ReachClaim("landing_new_fn", "helper_7", "`landing_new_fn` reaches `helper_7`")]
    popens = []
    real_popen = subprocess.Popen

    class _Counting(real_popen):
        def __init__(self, *a, **k):
            popens.append(a)
            super().__init__(*a, **k)

    subprocess.Popen = _Counting
    try:
        best, spawns, verdicts = float("inf"), 0, ()
        for _ in range(SAMPLES):
            popens.clear()
            t0 = time.process_time()
            verdicts = judge_reach_claims(repo, claims, landing_paths=["pkg/landing_new.py"])
            best = min(best, (time.process_time() - t0) * 1000)
            spawns = max(spawns, len(popens))
    finally:
        subprocess.Popen = real_popen
    detail = f"{NOISE_FILES} noise files: process_ms={best:.1f} spawns={spawns} verdicts={verdicts}"
    print(f"REACH-CLAIMS-NOISY-INDEX {detail}")
    assert [v.verdict for v in verdicts] == ["unreachable"], detail
    assert spawns == SPAWN_CEILING, detail
    assert best < LAND_BOUND_MS, f"over the {LAND_BOUND_MS}ms land bound: {detail}"
