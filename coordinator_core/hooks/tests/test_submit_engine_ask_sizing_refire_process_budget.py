"""A `{sizing, resume_run_id}` refire of a revised halted run through the default hook entry
`submit_engine_ask.evaluate` (no launch stub): the run-start rewrite answers inside the 500ms process-time bar
with the spawns pinned at two detached children: `halt_resume_build` and the emit. The figures print.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from coordinator_core.benchmarks import fixture_settings_home
from coordinator_core.benchmarks import submit_engine_ask_process_budget as B
from coordinator_core.benchmarks.spawn_counter import _count_spawns_attributed
from coordinator_core.hooks import submit_engine_ask as mod

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

BAR_S = 0.5
CHILD_SCRIPTS = ["detached_emit.py", "halt_resume_build.py"]


@pytest.fixture
def refire_repo():
    from coordinator_core.temp_layout import make_managed_temp_dir

    scratch = make_managed_temp_dir(prefix="sizing-refire-budget-")
    root = scratch / "repo"
    root.mkdir()
    B.build_fixture(root)
    try:
        with pytest.MonkeyPatch.context() as mp, fixture_settings_home(scratch):
            mp.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
            mp.setenv("COORDINATOR_SESSION_ID", B._SESSION_ID)
            mp.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
            mp.delenv("DELIVERABLE_ID", raising=False)
            B.seed_sizing_refire(root)
            mp.chdir(root)
            yield root
    finally:
        B._teardown_after_detached_children(scratch)


def _refire(root: Path, shape: str = B.SIZING_REFIRE_SHAPE):
    payload = B.shape_payload(root, shape)
    with _count_spawns_attributed(pytest.MonkeyPatch()) as spawns:
        start = time.process_time()
        env = mod.evaluate(payload)
        spent = time.process_time() - start
    print(f"sizing refire: {spent * 1000:.0f}ms process time, {len(spawns)} spawns")
    return env, spent, spawns


@pytest.fixture
def crowded_repo():
    from coordinator_core.temp_layout import make_managed_temp_dir

    scratch = make_managed_temp_dir(prefix="sizing-refire-crowded-")
    root = scratch / "repo"
    root.mkdir()
    B.build_fixture(root)
    try:
        with pytest.MonkeyPatch.context() as mp, fixture_settings_home(scratch):
            mp.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
            mp.setenv("COORDINATOR_SESSION_ID", B._SESSION_ID)
            mp.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
            mp.delenv("DELIVERABLE_ID", raising=False)
            B.seed_sizing_refire_crowded(root)
            mp.chdir(root)
            yield root
    finally:
        B._teardown_after_detached_children(scratch)


def _child_scripts(spawns) -> list[str]:
    """The Python script each spawn runs, sorted; a spawn of anything else reads as its program."""
    return sorted(next((Path(str(a)).name for a in s.argv if str(a).endswith(".py")), str(s.argv[0])) for s in spawns)


def _leg_figures(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Wrap the runner_less leg and the token-dir listing so the leg's process time, calls and listings are read off."""
    from coordinator_core.ops.dispatch_emit import run_token

    seen = {"ms": 0.0, "calls": 0, "listings": 0, "in_leg": False}
    real_leg, real_list = mod._runner_less_run, run_token._cached_records

    def leg(*a, **k):
        seen["calls"] += 1
        seen["in_leg"] = True
        start = time.process_time()
        try:
            return real_leg(*a, **k)
        finally:
            seen["ms"] += (time.process_time() - start) * 1000.0
            seen["in_leg"] = False

    def listing(*a, **k):
        seen["listings"] += seen["in_leg"]
        return real_list(*a, **k)

    monkeypatch.setattr(mod, "_runner_less_run", leg)
    monkeypatch.setattr(run_token, "_cached_records", listing)
    return seen


LEG_LISTINGS_BOUND = 3  # live_records lists the token dir once; the loop never lists it again per record


def test_sizing_refire_answers_the_run_start_rewrite_under_the_bar(refire_repo):
    env, spent, _ = _refire(refire_repo)
    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow", hso
    assert hso["updatedInput"], hso
    assert "SPOOLED as" not in (hso.get("permissionDecisionReason") or "")
    assert spent < BAR_S, f"sizing refire took {spent:.3f}s process time (bar {BAR_S}s)"


def test_runner_less_leg_of_a_crowded_sizing_refire_is_under_the_bar_and_lists_tokens_once(crowded_repo, monkeypatch):
    seen = _leg_figures(monkeypatch)
    env, _, spawns = _refire(crowded_repo, B.CROWDED_SHAPE)
    hso = env["hookSpecificOutput"]
    print(f"runner_less leg: {seen['ms']:.0f}ms process time, {seen['listings']} token listings, {len(spawns)} spawns")
    assert hso["permissionDecision"] == "allow", hso
    assert "SPOOLED as" not in (hso.get("permissionDecisionReason") or "")
    assert seen["calls"] >= 1
    assert seen["listings"] <= LEG_LISTINGS_BOUND, seen
    assert seen["ms"] / 1000.0 < BAR_S, seen
    assert _child_scripts(spawns) == CHILD_SCRIPTS, [s.argv for s in spawns]


def test_runner_less_loop_still_adopts_the_runner_less_run_among_crowded_records(crowded_repo):
    B.seed_runner_less(crowded_repo, tokens=0)
    assert mod._runner_less_run(crowded_repo, B.SIZING_REL, None) == B.RUNNER_LESS_RUN


def test_sizing_refire_spawns_stay_within_the_pinned_bound(refire_repo):
    _, _, spawns = _refire(refire_repo)
    assert _child_scripts(spawns) == CHILD_SCRIPTS, [s.argv for s in spawns]
