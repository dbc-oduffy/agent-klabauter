"""``met_by`` admits ``{sha, pytest_node, observed}``: credited only from the engine's stored ``test_leg_run`` verdict, never from a spawn."""

from __future__ import annotations

import os
import subprocess

import pytest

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
    _write(root, "tests/test_pure.py", "def test_helper():\n    assert True\n")
    _write(root, "tests/untracked_pure.py", "def test_helper():\n    assert True\n")
    sha = _commit(root, "add the pure helper test", "tests/test_pure.py")
    return root, sha


def _store(root, sha, node=NODE, status="pass", **extra):
    key = test_result_reuse.key_for(root, RUN, [node], head_sha=sha)
    assert key is not None
    assert test_result_reuse.record(root, RUN, key, {"status": status, "tests_run": 1, **extra})


def _params(sha, node=NODE, **proof):
    return {"run_id": RUN, "sha": sha, "met_by": {"R1": {"sha": sha, "pytest_node": node, "observed": "1 passed", **proof}}}


def _no_pytest(spawned):
    def starts_pytest(args) -> bool:
        tokens = args.split() if isinstance(args, str) else [str(t) for t in args]
        return any(os.path.basename(t) in ("pytest", "pytest.exe", "py.test") for t in tokens)

    assert not [a for a in spawned if starts_pytest(a)], spawned


def test_stored_pass_credits_the_row_and_reaches_the_rejudge_record_and_the_refire_gate(tmp_path, spawned):
    root, sha = _fixture(tmp_path)
    _store(root, sha)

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


@pytest.mark.parametrize("status", ["fail"])
def test_a_stored_fail_credits_nothing(tmp_path, spawned, status):
    root, sha = _fixture(tmp_path)
    _store(root, sha, status=status)

    reply = op._handler(_params(sha), root)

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
    _store(root, sha, tests_run=0)

    reply = op._handler(_params(sha), root)

    assert reply["ok"] is False and reply["met_by_unwired"]["R1"].startswith(op.PYTEST_NODE_UNMEASURED)


def test_a_stored_pass_with_no_test_count_does_not_credit(tmp_path, spawned):
    root, sha = _fixture(tmp_path)
    key = test_result_reuse.key_for(root, RUN, [NODE], head_sha=sha)
    assert test_result_reuse.record(root, RUN, key, {"status": "pass"})

    reply = op._handler(_params(sha), root)

    assert reply["ok"] is False and reply["met_by_unwired"]["R1"].startswith(op.PYTEST_NODE_UNMEASURED)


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
