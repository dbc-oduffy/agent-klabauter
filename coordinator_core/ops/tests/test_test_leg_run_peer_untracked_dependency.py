"""An overlaid file importing a module a live peer holds untracked is classified `co-tenant-wait` on the owner with the
real collection error, whether or not other tests ran; any other red stays tallied and still halts."""

from __future__ import annotations

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt

IMPORTER = "t/test_importer.py"
PEER_MOD = "t/peer_mod.py"
NODE = f"{IMPORTER}::test_a"
OTHER_NODE = f"{IMPORTER}::test_b"
OWNER = "ask-20261211T000000-aaaaaa"
ERROR_LINE = "ModuleNotFoundError: No module named 't.peer_mod'"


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


def _collecting(path: str, exc: str) -> str:
    return (
        "============ ERRORS ============\n"
        f"____ ERROR collecting {path} ____\n"
        "ImportError while importing test module\n"
        "Traceback:\n"
        f"E   {exc}\n"
        "============ short test summary info ============\n"
    )


def test_a_zero_test_leg_naming_a_peer_untracked_module_is_co_tenant_wait():
    result = _result(ERROR_LINE)

    tlr._name_peer_untracked_dependency(result)

    assert result["peer_untracked_dependency"] == [{"path": IMPORTER, "module": PEER_MOD, "owner_run": OWNER}]
    assert result[ltt.ZERO_RUN_CAUSE_KEY] == "co-tenant-wait"
    assert result["co_tenant"]["owner"] == OWNER
    assert result["co_tenant"]["owners"] == [OWNER]
    assert result["co_tenant"]["module"] == PEER_MOD and result["co_tenant"]["importer"] == IMPORTER
    assert result["co_tenant"]["collection_error"] == ERROR_LINE
    assert result["failing"] == [] and result["failing_detail"] == [] and result["new_red"] == []
    assert result["status_after"] == "fail"


def test_a_leg_that_ran_other_tests_is_co_tenant_wait_not_a_pass():
    result = _result(ERROR_LINE, tests_run=3)

    tlr._name_peer_untracked_dependency(result)

    assert result["status_after"] == "fail"
    assert result[ltt.ZERO_RUN_CAUSE_KEY] == "co-tenant-wait"
    assert result["co_tenant"]["owner"] == OWNER and result["co_tenant"]["collection_error"] == ERROR_LINE
    assert result["new_red"] == []


def test_a_collecting_section_alone_names_the_module(monkeypatch):
    monkeypatch.setattr(tlr, "_RAW", [("", _collecting(IMPORTER, ERROR_LINE))])
    result = _result("FAILED; pytest printed no exception or assertion detail")

    tlr._name_peer_untracked_dependency(result)

    assert result[ltt.ZERO_RUN_CAUSE_KEY] == "co-tenant-wait"
    assert result["co_tenant"]["collection_error"] == ERROR_LINE


def test_a_peer_import_red_beside_an_assertion_red_leaves_no_cause():
    result = _result(ERROR_LINE, tests_run=3)
    result["failing"] = [NODE, OTHER_NODE]
    result["new_red"] = [NODE, OTHER_NODE]
    result["failing_detail"].append({"node_id": OTHER_NODE, "message": "AssertionError: 1 != 2"})

    tlr._name_peer_untracked_dependency(result)

    assert len(result["peer_untracked_dependency"]) == 1
    assert ltt.ZERO_RUN_CAUSE_KEY not in result and "co_tenant" not in result
    assert result["new_red"] == [OTHER_NODE] and result["failing"] == [OTHER_NODE]
    assert [d["node_id"] for d in result["failing_detail"]] == [OTHER_NODE]
    assert result["status_after"] == "fail"


def test_an_owner_that_is_not_live_stays_a_red():
    result = _result(ERROR_LINE, foreign=())
    result["foreign_untracked_parked"] = [PEER_MOD]

    tlr._name_peer_untracked_dependency(result)

    assert "peer_untracked_dependency" not in result and ltt.ZERO_RUN_CAUSE_KEY not in result
    assert result["failing"] == [NODE]


def test_a_missing_module_no_peer_holds_untracked_stays_a_red():
    result = _result("ModuleNotFoundError: No module named 't.absent'")

    tlr._name_peer_untracked_dependency(result)

    assert "peer_untracked_dependency" not in result and ltt.ZERO_RUN_CAUSE_KEY not in result
    assert result["failing"] == [NODE] and result["status_after"] == "fail"


def test_an_importer_the_run_did_not_overlay_stays_a_red():
    result = _result(ERROR_LINE, overlaid=())

    tlr._name_peer_untracked_dependency(result)

    assert "peer_untracked_dependency" not in result and ltt.ZERO_RUN_CAUSE_KEY not in result
    assert result["failing"] == [NODE]


def test_a_non_import_red_is_left_as_tallied():
    result = _result("AssertionError: 1 != 2")

    tlr._name_peer_untracked_dependency(result)

    assert "peer_untracked_dependency" not in result and ltt.ZERO_RUN_CAUSE_KEY not in result
    assert result["failing"] == [NODE]


def test_detail_holds_the_collecting_sections_exception_line_not_the_no_detail_fallback():
    text = _collecting(IMPORTER, ERROR_LINE)

    assert tlr._collection_error(text, IMPORTER) == ERROR_LINE
    assert tlr._collection_error(text, "t/other.py") == ""
    assert tlr._detail(text, [NODE])[NODE] == ERROR_LINE
