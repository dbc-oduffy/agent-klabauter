"""A reverify node that failed with no detail is test_verdict_indeterminate (infrastructure) and never blocks review; a real longrepr stays a failing test."""
from __future__ import annotations

import pytest

from coordinator_core.ops import review_reverify as rr
from coordinator_core.ops import review_test_blocker
from coordinator_core.ops.tests.test_review_reverify import _revert, world  # noqa: F401 -- `world` is the shared fixture

PLAIN = "tests/test_plain.py::test_p"
MOD = "tests/test_mod.py::test_v"
CONTEXT = {
    "argv": ["python", "-m", "pytest", "--basetemp=/scratch/bt", PLAIN, MOD],
    "cwd": "/overlay/mirror",
    "pythonpath": "/overlay/mirror:/overlay/mirror/lib",
    "overlay_root": "/overlay/mirror",
}


@pytest.fixture(autouse=True)
def _tree_reruns_nothing_green(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rr, "_rerun_alone", lambda _root, _ids: [])


def _blockers(out: dict, failing: list) -> list:
    return [b.node_id for b in review_test_blocker.from_reverify({"failing": failing, **out})]


def test_871cca_shape_empty_message_nodes_are_indeterminate_with_the_invocation_recorded(world) -> None:
    root, _orig, _declared = world
    out = _revert(root, [PLAIN, MOD], failing_output={PLAIN: "", MOD: ""}, verdict_context=CONTEXT)

    assert out["error"] is None
    assert sorted(out["test_verdict_indeterminate"]) == sorted([PLAIN, MOD])
    for node in (PLAIN, MOD):
        record = out["test_verdict_indeterminate"][node]
        assert {k: record[k] for k in CONTEXT} == CONTEXT
        assert record["detail"] == ""
        assert node in out["foreign_red"]
        assert node not in out["unattributed"]
    assert _blockers(out, [PLAIN, MOD]) == []
    assert sorted(out["failing_output"]) == sorted([PLAIN, MOD])
    assert all(out["failing_output"].values())


def test_4675fc_shape_a_bare_failed_node_with_a_setup_error_carries_that_text(world) -> None:
    root, _orig, _declared = world
    setup = "KeyError: 'follow_up' at test_session_ceremonies.py:592"
    out = _revert(root, [PLAIN], failing_output={PLAIN: "FAILED"}, setup_errors={PLAIN: setup}, verdict_context=CONTEXT)

    assert out["test_verdict_indeterminate"][PLAIN]["detail"] == setup
    assert _blockers(out, [PLAIN]) == []


def test_a_node_with_a_real_assertion_longrepr_stays_a_failing_test(world) -> None:
    root, _orig, _declared = world
    out = _revert(root, [PLAIN, MOD], failing_output={PLAIN: "AssertionError: 1 == 2", MOD: ""}, verdict_context=CONTEXT)

    assert list(out["test_verdict_indeterminate"]) == [MOD]
    assert PLAIN not in out["foreign_red"]
    assert _blockers(out, [PLAIN, MOD]) == [PLAIN]
    assert list(out["failing_output"]) == [MOD]


def test_a_caller_that_supplied_no_failure_text_classes_nothing_indeterminate(world) -> None:
    root, _orig, _declared = world
    out = _revert(root, [PLAIN])

    assert out["test_verdict_indeterminate"] == {}


def test_the_invocation_defaults_to_the_repo_root_and_the_process_pythonpath(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _declared = world
    monkeypatch.setenv("PYTHONPATH", "/from/env")
    out = _revert(root, [PLAIN], failing_output={PLAIN: ""})

    record = out["test_verdict_indeterminate"][PLAIN]
    assert (record["cwd"], record["pythonpath"], record["argv"], record["overlay_root"]) == (str(root), "/from/env", [], "")


def test_the_indeterminate_verdict_is_recorded_across_calls(world) -> None:
    root, _orig, _declared = world
    _revert(root, [PLAIN], failing_output={PLAIN: ""}, verdict_context=CONTEXT)
    out = _revert(root, [MOD], failing_output={MOD: ""}, verdict_context=CONTEXT)

    import json

    record = json.loads((root / out["record"]).read_text(encoding="utf-8"))
    assert sorted(record["test_verdict_indeterminate"]) == sorted([PLAIN, MOD])
