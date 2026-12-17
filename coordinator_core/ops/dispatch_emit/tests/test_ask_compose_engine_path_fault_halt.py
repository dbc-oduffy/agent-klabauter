"""A zero-test verdict with cause engine-path-fault halts engine_path_fault, never test_infra_failure."""

from __future__ import annotations

import shutil

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_review_reverify import _review_halt_for
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_test_leg_verdict import _ZERO, _run

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
    pytest.mark.skipif(shutil.which("node") is None, reason="node absent"),
]


def test_constants_mirror_the_landing_cause_and_the_halt_remedy_key() -> None:
    from coordinator_core.ops.dispatch_emit import halt_remedy_class as hrc

    assert ask_compose.ENGINE_PATH_FAULT_CAUSE == ltt.ZERO_RUN_ENGINE_PATH_FAULT
    assert ask_compose.ENGINE_PATH_FAULT_HALT in hrc.HALT_REMEDY


def test_test_leg_path_fault_halts_engine_path_fault_and_other_causes_stay_test_infra() -> None:
    assert _run(_ZERO % ("engine-path-fault", ""), owed=True)["halted"] == "engine_path_fault"
    assert _run(_ZERO % ("collection-failure", ""), owed=True)["halted"] == "test_infra_failure"


def test_review_reverify_path_fault_halts_engine_path_fault_and_other_causes_stay_test_infra() -> None:
    halted = _review_halt_for({"tests_run": 0, "status_before": "indeterminate", "zero_run_cause": "engine-path-fault"})
    assert halted["halted"] == "engine_path_fault"
    assert "engine-path-fault" in halted["detail"]
    other = _review_halt_for({"tests_run": 0, "status_before": "indeterminate", "zero_run_cause": "import-error"})
    assert other["halted"] == "test_infra_failure"


def test_path_fault_is_never_recoverable_or_rerun() -> None:
    assert ask_compose.ENGINE_PATH_FAULT_CAUSE not in ask_compose._INFRA_RECOVERABLE_JS
    assert ask_compose.ENGINE_PATH_FAULT_CAUSE not in ask_compose._HOST_RERUN_CAUSES
