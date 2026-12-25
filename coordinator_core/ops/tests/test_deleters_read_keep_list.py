"""Every function that deletes or moves files is registered; every run deleter asks the keep list and is tested with one."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops import deleter_census

_ROOT = Path(__file__).resolve().parents[3]
_LIST = "kept-runs.json"
_OPS = "coordinator_core/ops"
_JOINT = f"{_OPS}/tests/test_kept_runs_every_deleter.py"

#: run-deleter module -> the test file that runs it over a listed and an unlisted run.
_TESTED_IN = {
    "coordinator/bin/reap-integrated-review-findings.py": "coordinator/tests/test_reap_integrated_review_findings.py",
    "coordinator/lib/disk_budget_projects.py": _JOINT,
    "coordinator_core/run_scratch.py": _JOINT,
    "coordinator_core/session/scope.py": _JOINT,
    f"{_OPS}/cache_caps.py": _JOINT,
    f"{_OPS}/ceremony/tail_ops.py": _JOINT,
    f"{_OPS}/dispatch_emit/launcher_staged_twin.py": _JOINT,
    f"{_OPS}/dispatch_emit/run_token.py": _JOINT,
    f"{_OPS}/dispatch_emit/land_run.py": f"{_OPS}/dispatch_emit/tests/test_land_run.py",
    f"{_OPS}/dispatch_emit/minted_parent.py": f"{_OPS}/dispatch_emit/tests/test_minted_parent.py",
    f"{_OPS}/dispatch_emit/run_scratch_reap.py": f"{_OPS}/dispatch_emit/tests/test_run_scratch_reap.py",
    f"{_OPS}/fleet/_findings_reap.py": f"{_OPS}/fleet/tests/test_reap_unintegrated_findings.py",
    f"{_OPS}/fleet/prune_emitted.py": f"{_OPS}/fleet/tests/test_prune_emitted.py",
    f"{_OPS}/fleet/scratch_hygiene_apply.py": f"{_OPS}/fleet/tests/test_scratch_hygiene_plan.py",
    f"{_OPS}/prune_claude_temp.py": f"{_OPS}/tests/test_prune_claude_temp.py",
    f"{_OPS}/reap_orphaned_agent_dirs.py": f"{_OPS}/tests/test_reap_orphaned_agent_dirs.py",
    f"{_OPS}/repo_byproduct_prune.py": f"{_OPS}/tests/test_repo_byproduct_prune.py",
    f"{_OPS}/repo_scratch_sweep.py": f"{_OPS}/tests/test_repo_scratch_sweep.py",
    f"{_OPS}/scratchpad_sweep.py": f"{_OPS}/test_scratchpad_sweep.py",
    f"{_OPS}/session/reap.py": f"{_OPS}/session/tests/test_reap.py",
    f"{_OPS}/state_run_prune.py": f"{_OPS}/test_state_run_prune.py",
    f"{_OPS}/warp_consumed_cleanup.py": f"{_OPS}/tests/test_warp_consumed_cleanup.py",
    f"{_OPS}/cruft_sweep.py": f"{_OPS}/test_cruft_sweep.py",
    "coordinator_core/sidecar_reap.py": "coordinator_core/tests/test_sidecar_reap_all_files.py",
}
#: The purge asks through the planner it re-runs right before each delete; the caps delete through cruft_sweep's helper.
_ASKS_THROUGH = {
    f"{_OPS}/fleet/scratch_hygiene_apply.py": f"{_OPS}/fleet/scratch_hygiene_plan.py",
    f"{_OPS}/cache_caps.py": f"{_OPS}/cruft_sweep.py",
}


def _registry() -> dict:
    return json.loads((_ROOT / deleter_census.REGISTRY_REL).read_text(encoding="utf-8"))


def test_every_deleting_function_is_registered() -> None:
    faults = deleter_census.check(deleter_census.census(_ROOT), _registry())
    assert not faults, "\n".join(faults[:20])


def test_every_run_deleter_module_has_a_keep_list_test() -> None:
    modules = {name.split("::")[0] for name, entry in _registry().items() if entry["class"] == "run-deleter"}
    assert modules == set(_TESTED_IN)


@pytest.mark.parametrize("module", sorted(_TESTED_IN))
def test_the_run_deleter_asks_the_list_and_its_test_writes_one(module: str) -> None:
    source = (_ROOT / _ASKS_THROUGH.get(module, module)).read_text(encoding="utf-8")
    assert "kept_runs" in source, f"{module} deletes run files without asking kept_runs"
    test = (_ROOT / _TESTED_IN[module]).read_text(encoding="utf-8")
    assert _LIST in test or "kept_runs" in test, f"{_TESTED_IN[module]} has no keep-list case for {module}"
