"""``met_by`` admits ``{sha, pytest_node, observed}``: credited only from the engine's stored ``test_leg_run`` verdict, never from a spawn."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from coordinator_core.ops import test_leg_run
from coordinator_core.ops.dispatch_emit import ask_gate
from coordinator_core.ops.dispatch_emit import halted_run_landed as op
from coordinator_core.ops.dispatch_emit import requirements_ledger, test_result_reuse
from coordinator_core.ops.dispatch_emit.tests.test_halted_run_landed_met_by_wired_close import (
    RUN,
    WIRED_COMMAND,
    _commit,
    _repo,
    _write,
)
from coordinator_core.ops.dispatch_emit.tests.test_halted_run_landed_met_by_wired_rejudge import _front, _records

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

NODE = "tests/test_pure.py::test_helper"


@pytest.fixture(autouse=True)
def _no_launch(monkeypatch):
    monkeypatch.setattr(op, "_launch", lambda root, run_id: True)
    monkeypatch.setattr(requirements_ledger, "WIRED_RERUN_BUDGET_S", 30.0)


@pytest.fixture
def spawned(monkeypatch):
    """Every argv ``subprocess.run``/``Popen`` is handed, so a test can assert no pytest started."""
    seen: list = []
    real_run, real_popen = subprocess.run, subprocess.Popen

    def run(args, *a, **kw):
        seen.append(args)
        return real_run(args, *a, **kw)

    class Popen(real_popen):
        def __init__(self, args, *a, **kw):
            seen.append(args)
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", Popen)
    return seen


def _fixture(tmp_path):
    root = tmp_path / "repo"
    _repo(root, "land the run")
    _write(root, "tests/test_pure.py", """import pytest
def test_helper(): assert True
def test_fail(): assert False
@pytest.mark.skip(reason="fixture")
def test_skip(): assert False
@pytest.mark.xfail(reason="fixture")
def test_xfail(): assert False
@pytest.mark.xfail(reason="fixture", strict=False)
def test_xpass(): assert True
@pytest.mark.xfail(reason="fixture", strict=True)
def test_strict_xpass(): assert True
@pytest.mark.parametrize("value", [True, pytest.param(False, marks=pytest.mark.skip)])
def test_mixed_skip(value): assert value
@pytest.mark.parametrize("value", [True, pytest.param(False, marks=pytest.mark.xfail)])
def test_mixed_xfail(value): assert value
@pytest.mark.parametrize("value", [True, True])
def test_all_pass(value): assert value
""")
    _write(root, "pytest.ini", "[pytest]\n")
    _write(root, "coordinator.local.md", f'---\ntargeted_test_python: {json.dumps(sys.executable)}\n---\n')
    _write(root, f"state/warp/{RUN}/manifest.json", json.dumps({
        "run_id": RUN, "review_declared_paths": ["tests/test_pure.py"],
        "test_targets": ["tests/test_pure.py"], "declared_test_targets": ["tests/test_pure.py"],
        "rows": [{"id": "C1", "writes": ["tests/test_pure.py"]}],
    }))
    _write(root, "tests/untracked_pure.py", "def test_helper():\n    assert True\n")
    sha = _commit(root, "add the pure helper test", "tests/test_pure.py", "pytest.ini", "coordinator.local.md")
    return root, sha


def _record(root, sha, targets, nodes, result):
    key = test_result_reuse.key_for(root, RUN, targets, head_sha=sha)
    assert key is not None
    assert test_result_reuse.record(root, RUN, key, result, targets=targets, nodes=nodes)


def _store(root, sha, node=NODE, status="pass"):
    outcome = "passed" if status == "pass" else "failed"
    _record(root, sha, [node], {node: outcome}, {"status": status, "tests_run": 1})


def _measure(root, sha, *targets):
    out = root / "state" / "warp" / RUN / "test-leg.json"
    assert test_leg_run.main(["--repo-root", str(root), "--head-sha", sha, "--run-id", RUN,
                              "--out", str(out), "--", *(targets or (NODE,))]) == 0
    return json.loads(out.read_text(encoding="utf-8"))


def _params(sha, node=NODE, **proof):
    return {"run_id": RUN, "sha": sha, "met_by": {"R1": {"sha": sha, "pytest_node": node, "observed": "1 passed", **proof}}}


def _no_pytest(spawned):
    def starts_pytest(args) -> bool:
        tokens = args.split() if isinstance(args, str) else [str(t) for t in args]
        return any(os.path.basename(t) in ("pytest", "pytest.exe", "py.test") or "pytest.main(" in t for t in tokens)

    assert not [a for a in spawned if starts_pytest(a)], spawned


def test_stored_pass_credits_the_row_and_reaches_the_rejudge_record_and_the_refire_gate(tmp_path, spawned):
    root, sha = _fixture(tmp_path)
    measured = _measure(root, sha)
    assert measured["status"] == "pass" and measured["tests_run"] == 1 and not measured.get("reused")
    spawned.clear()

    reply = op._handler(_params(sha), root)

    assert reply.get("ok") is True, reply
    entry = reply["met_by_wired"]["R1"]
    assert entry["pytest_node"] == NODE
    assert entry["command"] == f"python -m pytest {NODE}"
    assert "pass" in entry["output"] and NODE in entry["output"]
    records = _records(root)
    assert len(records) == 1
    assert NODE in _front(records[0])["criterion"]["observation"]
    carried = ask_gate._landed_met_by_wired(root, RUN)
    assert carried["R1"]["pytest_node"] == NODE and carried["R1"]["command"] == entry["command"]
    _no_pytest(spawned)


def test_a_stored_fail_credits_nothing(tmp_path, spawned):
    root, sha = _fixture(tmp_path)
    node = "tests/test_pure.py::test_fail"
    assert _measure(root, sha, node)["status"] == "fail"
    spawned.clear()

    reply = op._handler(_params(sha, node), root)

    assert reply["ok"] is False and "halt reason stands" in reply["error"]
    assert reply["met_by_unwired"]["R1"].startswith(op.PYTEST_NODE_FAILED)
    _no_pytest(spawned)


def test_an_unmeasured_node_names_the_pasteable_test_leg_command(tmp_path, spawned):
    root, sha = _fixture(tmp_path)

    reply = op._handler(_params(sha), root)

    assert reply["ok"] is False and "halt reason stands" in reply["error"]
    reason = reply["met_by_unwired"]["R1"]
    assert reason.startswith(op.PYTEST_NODE_UNMEASURED)
    assert f"test_leg_run --head-sha {sha}" in reason and f"--run-id {RUN}" in reason and NODE in reason
    _no_pytest(spawned)


def test_a_stored_pass_for_another_sha_does_not_credit(tmp_path, spawned):
    root, sha = _fixture(tmp_path)
    _store(root, "b" * 40)

    reply = op._handler(_params(sha), root)

    assert reply["ok"] is False and reply["met_by_unwired"]["R1"].startswith(op.PYTEST_NODE_UNMEASURED)


def test_a_stored_pass_that_ran_no_test_does_not_credit(tmp_path, spawned):
    root, sha = _fixture(tmp_path)
    _record(root, sha, [NODE], {}, {"status": "pass", "tests_run": 0})

    reply = op._handler(_params(sha), root)

    assert reply["ok"] is False and reply["met_by_unwired"]["R1"].startswith(op.PYTEST_NODE_UNMEASURED)


def test_a_stored_pass_with_no_test_count_does_not_credit(tmp_path, spawned):
    root, sha = _fixture(tmp_path)
    _record(root, sha, [NODE], {}, {"status": "pass"})

    reply = op._handler(_params(sha), root)

    assert reply["ok"] is False and reply["met_by_unwired"]["R1"].startswith(op.PYTEST_NODE_UNMEASURED)


def _combined(tmp_path, outcomes, status, **leg):
    root, sha = _fixture(tmp_path)
    names = ("test_helper", "test_other")
    _write(root, "tests/test_pure.py", "".join(f"def {n}():\n    assert True\n" for n in names))
    marker = f"state/warp/{RUN}/halted.json"
    held = json.loads((root / marker).read_text(encoding="utf-8"))
    _write(root, marker, json.dumps({**held, "blocking": ["R1", "R2"]}))
    sha = _commit(root, "add a second test", "tests/test_pure.py", marker)
    nodes = [f"tests/test_pure.py::{n}" for n in names]
    stored = {node: outcome for node, outcome in zip(nodes, outcomes) if outcome}
    _record(root, sha, nodes, stored, {"status": status, "tests_run": len(stored), **leg})
    met_by = {f"R{i}": {"sha": sha, "pytest_node": node, "observed": "passed"} for i, node in enumerate(nodes, 1)}
    return op._handler({"run_id": RUN, "sha": sha, "keep_open": True, "met_by": met_by}, root)


def test_a_combined_leg_credits_each_passed_node(tmp_path, spawned):
    reply = _combined(tmp_path, ("passed", "passed"), "pass")

    assert reply.get("ok") is True, reply
    assert set(reply["met_by_wired"]) == {"R1", "R2"}
    _no_pytest(spawned)


@pytest.mark.parametrize("outcome,status,code", [
    ("failed", "fail", "PYTEST_NODE_FAILED"),
    ("skipped", "pass", "PYTEST_NODE_UNMEASURED"),
    ("not-run", "pass", "PYTEST_NODE_UNMEASURED"),
    (None, "pass", "PYTEST_NODE_UNMEASURED"),
])
def test_a_combined_leg_refuses_only_the_node_it_did_not_pass(tmp_path, spawned, outcome, status, code):
    reply = _combined(tmp_path, ("passed", outcome), status)

    assert reply.get("ok") is True, reply
    assert set(reply["met_by_wired"]) == {"R1"}
    reason = reply["met_by_unwired"]["R2"]
    assert reason.startswith(getattr(op, code))
    assert ("test_leg_run --head-sha" in reason) is (outcome is None)
    _no_pytest(spawned)


@pytest.mark.parametrize("leg", [
    {"peer_edits_verdict": "unproven"}, {"peer_edits": ["src/x.py"]}, {"peer_edits_unread": "x"},
    {"peer_edits_shared": ["src/x.py"]}, {"revision_check_skipped": "x"}, {"head_sha": "b" * 40},
])
def test_a_combined_leg_a_peer_may_have_made_green_credits_no_node(tmp_path, spawned, leg):
    reply = _combined(tmp_path, ("passed", "failed"), "fail", **leg)

    assert reply["ok"] is False, reply
    assert reply["met_by_unwired"]["R1"].startswith(op.PYTEST_NODE_UNMEASURED)
    assert reply["met_by_unwired"]["R2"].startswith(op.PYTEST_NODE_FAILED)
    _no_pytest(spawned)


def test_a_node_in_an_untracked_file_is_refused(tmp_path, spawned):
    root, sha = _fixture(tmp_path)
    node = "tests/untracked_pure.py::test_helper"
    _store(root, sha, node=node)

    reply = op._handler(_params(sha, node=node), root)

    assert reply["ok"] is False and reply["met_by_unwired"]["R1"].startswith(op.PYTEST_NODE_UNTRACKED)
    _no_pytest(spawned)


@pytest.mark.parametrize("node", [
    "tests", "tests/test_pure.py", "-k test_helper", "tests/test_pure.py -k x", "tests/test_pure.py::test_*",
    "--pyargs tests/test_pure.py::test_helper", "../x/test_pure.py::test_helper", "/abs/test_pure.py::test_helper",
    "tests/test_pure.py::test_helper tests/test_pure.py::other", "",
])
def test_a_string_that_is_not_one_node_is_refused(tmp_path, spawned, node):
    root, sha = _fixture(tmp_path)

    reply = op._handler(_params(sha, node=node), root)

    assert reply["ok"] is False
    assert reply["met_by_unwired"]["R1"].startswith(op.PYTEST_NODE_MALFORMED)
    _no_pytest(spawned)


def test_a_caller_supplied_receipt_never_credits(tmp_path, spawned):
    root, sha = _fixture(tmp_path)

    reply = op._handler(_params(sha, status="pass", receipt={"status": "pass"}, output="passed"), root)

    assert reply["ok"] is False and reply["met_by_unwired"]["R1"].startswith(op.PYTEST_NODE_UNMEASURED)


def test_a_proof_with_both_command_and_node_is_refused(tmp_path, spawned):
    root, sha = _fixture(tmp_path)
    _store(root, sha)

    reply = op._handler(_params(sha, command=WIRED_COMMAND), root)

    assert reply["ok"] is False and reply["met_by_unwired"]["R1"] == op.TWO_PROOF_FORMS


def test_the_halt_reason_stands_refusal_names_the_node_form(tmp_path):
    root, sha = _fixture(tmp_path)

    reply = op._handler({"run_id": RUN, "sha": sha}, root)

    assert reply["ok"] is False and "pytest_node" in reply["error"] and "<file>::<test>" in reply["error"]


def test_the_command_form_still_credits(tmp_path):
    root = tmp_path / "repo"
    sha = _repo(root, "land the run")

    reply = op._handler({"run_id": RUN, "sha": sha, "met_by": {"R1": {"sha": sha, "command": WIRED_COMMAND, "observed": "1"}}}, root)

    assert reply.get("ok") is True and "pytest_node" not in reply["met_by_wired"]["R1"]


@pytest.mark.parametrize("command", [f"python -m pytest {NODE}", f"pytest {NODE}"])
def test_a_pytest_command_is_refused_with_the_pytest_node_route(tmp_path, spawned, command):
    root, sha = _fixture(tmp_path)

    reply = op._handler({"run_id": RUN, "sha": sha, "met_by": {"R1": {"sha": sha, "command": command, "observed": "1 passed"}}}, root)

    said = reply["met_by_unwired"]["R1"]
    assert f"{{sha, {op.PYTEST_NODE_FIELD}, observed}}" in said
    assert f"test_leg_run --head-sha {sha}" in said and f"--run-id {RUN}" in said
    _no_pytest(spawned)


@pytest.mark.parametrize(("name", "ran", "status", "credited"), [
    ("xfail", 1, "pass", False),
    ("xpass", 1, "pass", False),
    ("strict_xpass", 1, "fail", False),
    ("mixed_skip", 1, "pass", False),
    ("mixed_xfail", 2, "pass", False),
    ("all_pass", 2, "pass", True),
    ("all_pass[True0]", 1, "pass", True),
])
def test_actual_node_outcomes(tmp_path, spawned, name, ran, status, credited):
    root, sha = _fixture(tmp_path)
    node = "tests/test_pure.py::test_" + name
    measured = _measure(root, sha, node)
    assert measured["tests_run"] == ran and measured["status"] == status
    assert not measured.get("reused")
    spawned.clear()
    reply = op._handler(_params(sha, node), root)
    assert bool(reply.get("met_by_wired", {}).get("R1")) is credited, reply
    if not credited:
        assert reply["ok"] is False and "halt reason stands" in reply["error"]
    _no_pytest(spawned)


def test_legacy_pass_is_refused_and_ordinary_retry_remeasures(tmp_path, spawned):
    root, sha = _fixture(tmp_path)
    _store(root, sha)
    reply = op._handler(_params(sha), root)
    assert reply["ok"] is False
    reason = reply["met_by_unwired"]["R1"]
    assert reason.startswith(op.PYTEST_NODE_UNMEASURED)
    assert f"--head-sha {sha}" in reason and f"--run-id {RUN}" in reason and f"-- {NODE}" in reason
    _no_pytest(spawned)
    fresh = _measure(root, sha)
    assert not fresh.get("reused") and fresh["pytest_node_evidence"]["counts"]["passed"] == 1
    assert _measure(root, sha)["reused"] is True
    spawned.clear()
    assert op._handler(_params(sha), root)["met_by_wired"]["R1"]["pytest_node"] == NODE
    _no_pytest(spawned)


def test_head_drift_leaves_no_node_credit_and_retry_measures_again(tmp_path, spawned):
    root, sha = _fixture(tmp_path)
    run = test_leg_run.run

    def drift(*args, **kwargs):
        result = run(*args, **kwargs)
        patch.setattr(test_leg_run.git_state, "head_sha", lambda *a, **kw: "f" * 40)
        return result

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(test_leg_run, "run", drift)
        first = _measure(root, sha)
    assert first["status"] == "pass" and first["pytest_node_evidence"] is None
    assert not op._handler(_params(sha), root)["ok"]
    fresh = _measure(root, sha)
    assert not fresh.get("reused") and fresh["pytest_node_evidence"]["passed_nodes"] == [NODE]
    spawned.clear()
    assert op._handler(_params(sha), root)["met_by_wired"]["R1"]["pytest_node"] == NODE
    _no_pytest(spawned)


@pytest.mark.parametrize(("suffix", "valid"), [(" (0:01:02)", True), (" (1:00:00)", True),
                                           (" (unexpected)", False), (" (0:01:02) 1 skipped", False)])
def test_slow_pytest_node_summary_accepts_only_a_duration_suffix(monkeypatch, suffix, valid):
    output = f"=== short test summary info ===\nPASSED {NODE}\n=== 1 passed in 62.00s{suffix} ===\n"
    monkeypatch.setattr(test_leg_run, "_RAW", [("", output)])
    evidence = test_leg_run._node_measurement([NODE], 0, output, [])
    if valid:
        assert evidence["passed_nodes"] == [NODE] and evidence["counts"]["passed"] == 1
    else:
        assert evidence is None


def test_skipped_node_reselected_to_wider_file_cannot_credit(tmp_path, spawned):
    root, sha = _fixture(tmp_path)
    # The wider fixture must be green for the normal test leg.
    _write(root, "tests/test_pure.py", """import pytest
@pytest.mark.skip(reason="fixture")
def test_skip(): assert False
def test_helper(): assert True
""")
    sha = _commit(root, "green sibling", "tests/test_pure.py")
    node = "tests/test_pure.py::test_skip"
    measured = _measure(root, sha, node)
    assert measured["status"] == "pass" and measured["tests_run"] == 1
    assert measured["reselected_from_manifest"] == ["tests/test_pure.py"]
    assert measured["pytest_node_evidence"] is None
    retry = _measure(root, sha, node)
    assert not retry.get("reused") and retry["reselected_from_manifest"] == ["tests/test_pure.py"]
    spawned.clear()
    reply = op._handler(_params(sha, node), root)
    assert reply["ok"] is False and "halt reason stands" in reply["error"]
    _no_pytest(spawned)


def test_a_mixed_selection_credits_the_node_it_passed(tmp_path, spawned):
    root, sha = _fixture(tmp_path)
    measured = _measure(root, sha, NODE, "tests/test_pure.py::test_all_pass")
    assert measured["status"] == "pass" and measured["tests_run"] == 3
    spawned.clear()
    reply = op._handler(_params(sha), root)
    assert reply.get("ok") is True and set(reply["met_by_wired"]) == {"R1"}, reply
    _no_pytest(spawned)


@pytest.mark.parametrize("mutation", ["unrelated", "unknown", "peer", "indeterminate", "revision", "failed_count", "exit_code"])
def test_incomplete_real_record_cannot_credit(tmp_path, spawned, mutation):
    root, sha = _fixture(tmp_path)
    measured = _measure(root, sha)
    assert measured["pytest_node_evidence"]["counts"]["passed"] == 1
    if mutation == "unrelated":
        measured["pytest_node_evidence"]["passed_nodes"] = ["tests/test_pure.py::test_other"]
    elif mutation == "unknown":
        measured["pytest_node_evidence"]["counts"].pop("skipped")
    elif mutation == "peer":
        measured["peer_edits_verdict"] = "unproven"
    elif mutation == "indeterminate":
        measured["status_after"] = "indeterminate"
    elif mutation == "revision":
        measured["head_sha"] = "b" * 40
    elif mutation == "failed_count":
        measured["tests_failed"] = 1
    else:
        measured["pytest_node_evidence"]["exit_code"] = False
    key = test_result_reuse.key_for(root, RUN, [NODE], head_sha=sha)
    assert test_result_reuse.record(root, RUN, key, measured)
    spawned.clear()
    assert op._handler(_params(sha), root)["ok"] is False
    _no_pytest(spawned)


def test_already_stamped_node_credit_survives_legacy_store(tmp_path):
    root, sha = _fixture(tmp_path)
    _measure(root, sha)
    prior = op._handler({**_params(sha), "keep_open": True}, root)
    assert prior["ok"] is True, prior
    entry = prior["met_by_wired"]["R1"]
    _store(root, sha)
    reply = op._handler({"run_id": RUN, "sha": sha}, root)
    assert reply["ok"] is True, reply
    assert json.loads((root / "state" / "warp" / RUN / "halted.json").read_text(encoding="utf-8"))["met_by_wired"]["R1"] == entry


def test_tracked_test_symlink_outside_repo_cannot_be_proved(tmp_path, spawned):
    root, sha = _fixture(tmp_path)
    outside = tmp_path / "outside.py"
    outside.write_text("def test_helper(): assert True\n", encoding="utf-8")
    link = root / "tests" / "test_link.py"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlink creation unavailable")
    sha = _commit(root, "track link", "tests/test_link.py")
    node = "tests/test_link.py::test_helper"
    reply = op._handler(_params(sha, node), root)
    assert reply["ok"] is False and reply["met_by_unwired"]["R1"].startswith(op.PYTEST_NODE_MALFORMED)
    _no_pytest(spawned)
