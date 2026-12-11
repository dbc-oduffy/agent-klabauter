"""An overlaid file importing a module a live peer holds untracked is classified `peer_untracked_dependency`
(foreign-dependency), never a red and never a zero-test reverify; any other red stays tallied."""

from __future__ import annotations

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt

IMPORTER = "t/test_importer.py"
PEER_MOD = "t/peer_mod.py"
NODE = f"{IMPORTER}::test_a"
OWNER = "ask-20261211T000000-aaaaaa"


@pytest.fixture(autouse=True)
def _no_raw_frames(monkeypatch):
    monkeypatch.setattr(tlr, "_RAW", [])


def _result(message: str, *, tests_run: int = 0, overlaid=(IMPORTER,), foreign=(PEER_MOD,)) -> dict:
    return {
        "status_after": "fail",
        "tests_run": tests_run,
        "failing": [NODE],
        "new_red": [NODE],
        "failing_detail": [{"node_id": NODE, "message": message}],
        "foreign_untracked": list(foreign),
        "foreign_untracked_owners": {PEER_MOD: OWNER},
        "own_tree": {"overlaid": list(overlaid)},
    }


def test_a_zero_test_leg_naming_a_peer_untracked_module_is_foreign_dependency_not_a_red():
    result = _result("ModuleNotFoundError: No module named 't.peer_mod'")

    tlr._name_peer_untracked_dependency(result)

    assert result["peer_untracked_dependency"] == [{"path": IMPORTER, "module": PEER_MOD, "owner_run": OWNER}]
    assert result[ltt.ZERO_RUN_CAUSE_KEY] == ltt.ZERO_RUN_FOREIGN_DEPENDENCY
    assert result["failing"] == [] and result["failing_detail"] == [] and result["new_red"] == []
    assert result["status_after"] == "fail"


def test_a_leg_that_ran_other_tests_passes_once_the_peer_import_red_is_cleared():
    result = _result("ModuleNotFoundError: No module named 't.peer_mod'", tests_run=3)

    tlr._name_peer_untracked_dependency(result)

    assert result["status_after"] == "pass"
    assert ltt.ZERO_RUN_CAUSE_KEY not in result


def test_a_missing_module_no_peer_holds_untracked_stays_a_red():
    result = _result("ModuleNotFoundError: No module named 't.absent'")

    tlr._name_peer_untracked_dependency(result)

    assert "peer_untracked_dependency" not in result
    assert result["failing"] == [NODE] and result["status_after"] == "fail"


def test_an_importer_the_run_did_not_overlay_stays_a_red():
    result = _result("ModuleNotFoundError: No module named 't.peer_mod'", overlaid=())

    tlr._name_peer_untracked_dependency(result)

    assert "peer_untracked_dependency" not in result
    assert result["failing"] == [NODE]


def test_a_non_import_red_is_left_as_tallied():
    result = _result("AssertionError: 1 != 2")

    tlr._name_peer_untracked_dependency(result)

    assert "peer_untracked_dependency" not in result
    assert result["failing"] == [NODE]
