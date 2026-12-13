"""Seam `test-leg-receipt:co-tenant-wait`: a review receipt stamped `zero_run_cause: co-tenant-wait` halts `co_tenant_wait`.

The halt names the owner and the collection error, at tests_run 0 and above 0; genuine reds do not take it.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import _test_verdict_empty_halt_js
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SIZING = "state/sizings/x.yaml"
WAITER = "ask-20261213T100000-aaaaaa"
OWNER = "ask-20261213T101000-bbbbbb"
ERROR = "ModuleNotFoundError: No module named 'coordinator_core.ops.peer_mod'"

_PROGRAM = """
const _TEST_GUARD = true;
let _halted = null, _runId = %s, _testResult = %s;
let _reviewReverify = null;
%s
console.log(JSON.stringify(_halted));
"""


def _run(test_result: dict):
    decl = f"const {ask_compose._TEST_RAN_FN} = () => {ask_compose._TEST_RAN_JS};\n"
    body = decl + _test_verdict_empty_halt_js(_SIZING).replace("TEST_GUARD", "_TEST_GUARD")
    out = subprocess.run(
        [shutil.which("node"), "-"], input=_PROGRAM % (json.dumps(WAITER), json.dumps(test_result), body),
        capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout.strip()
    return json.loads(out)


def _receipt(tests_run: int, **over) -> dict:
    base = {
        "status": "error", "sidecar_path": "a.md", "tests_run": tests_run, "zero_run_cause": "co-tenant-wait",
        "co_tenant": {"owner": OWNER, "module": "coordinator_core/ops/peer_mod.py", "importer": "t.py", "collection_error": ERROR},
    }
    base.update(over)
    return base


def test_cause_mirrors_the_halt_constants() -> None:
    assert ask_compose.CO_TENANT_WAIT_CAUSE == "co-tenant-wait" and ask_compose.CO_TENANT_WAIT_HALT == "co_tenant_wait"


@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
@pytest.mark.parametrize("tests_run", [0, 3])
def test_wait_receipt_halts_co_tenant_wait_naming_owner_and_error(tests_run: int) -> None:
    halted = _run(_receipt(tests_run))
    assert halted["halted"] == "co_tenant_wait"
    assert halted["halted"] not in ("review_blocked", "test_verdict_empty", "test_infra_failure")
    assert OWNER in halted["detail"] and ERROR in halted["detail"]
    assert OWNER in halted["next_action"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
def test_wait_receipt_that_looks_passed_still_halts() -> None:
    halted = _run(_receipt(3, status="pass", failing_ids=[]))
    assert halted is not None and halted["halted"] == "co_tenant_wait"


@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
def test_wait_receipt_without_collection_error_omits_the_clause() -> None:
    receipt = _receipt(3)
    del receipt["co_tenant"]["collection_error"]
    halted = _run(receipt)
    assert halted["halted"] == "co_tenant_wait" and "collection error" not in halted["detail"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
def test_assertion_red_receipt_never_takes_the_wait_halt() -> None:
    halted = _run({
        "status": "fail", "sidecar_path": "a.md", "tests_run": 3, "failing_ids": ["t.py::test_x"],
        "failing_detail": [{"id": "t.py::test_x", "message": "AssertionError: 1 != 2"}],
    })
    assert halted is None or halted["halted"] != "co_tenant_wait"


@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
def test_unowned_import_error_receipt_never_takes_the_wait_halt() -> None:
    halted = _run({
        "status": "error", "sidecar_path": "a.md", "tests_run": 0, "zero_run_cause": "co_tenant_dependency",
        "co_tenant": {"owner": None, "module": "m"},
    })
    assert halted["halted"] == "co_tenant_dependency"
