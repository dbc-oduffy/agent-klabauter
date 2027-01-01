"""coordinator/bin/tests/test_coordinator_invoke_trampoline_exit_codes.py

Agent-klabauter#31: a caller checking "is an engine reachable at all" needs a
fast, cheap, distinguishable answer — this pins `coordinator-invoke.py`'s own
exit-code contract for the case the resolver bottoms out.

Loaded via `spec_from_file_location`, matching `coordinator/bin`'s ad-hoc
script-loading convention (see `bin_git_free_seam.py`'s own docstring):
`coordinator-invoke.py`'s hyphenated stem is not an importable module name.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

BIN_DIR = Path(__file__).resolve().parents[1]
_SCRIPT = BIN_DIR / "coordinator-invoke.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("_coordinator_invoke_under_test", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))


def test_resolution_failure_exits_2_and_names_a_runnable_fix(monkeypatch, capsys):
    module = _load_module()
    monkeypatch.setattr(
        module,
        "_import_main",
        lambda: (_ for _ in ()).throw(RuntimeError("every rung missed")),
    )

    rc = module.main([])

    assert rc == 2
    err = capsys.readouterr().err
    assert "agent-klabauter cloud-setup" in err
    assert "agent-klabauter install" in err
    assert "/coordinator:" not in err, "cold-path remediation must never name a slash command"
    assert "coordinator-invoke did not run" in err and "was not found" in err
    assert "every rung missed" not in err


def test_import_error_still_exits_1_distinct_from_resolution_failure(monkeypatch, capsys):
    module = _load_module()
    monkeypatch.setattr(
        module,
        "_import_main",
        lambda: (_ for _ in ()).throw(ImportError("coordinator_core.invoke.__main__ missing")),
    )

    rc = module.main([])

    assert rc == 1
    err = capsys.readouterr().err
    assert "coordinator-invoke did not run" in err and "broken or too old" in err
    assert "coordinator_core.invoke.__main__ missing" not in err


def test_unrelated_exception_from_import_main_is_not_silently_coerced(monkeypatch):
    """The except clauses above are narrowly scoped to RuntimeError/ImportError
    by name -- a third, unrelated exception type (e.g. a bug inside
    `_import_main` itself) must propagate rather than falling through to some
    other exit code, since the exit-code contract this file pins is now
    load-bearing for callers using `ping` as a reachability probe."""
    module = _load_module()
    monkeypatch.setattr(
        module,
        "_import_main",
        lambda: (_ for _ in ()).throw(AttributeError("unrelated bug")),
    )

    with pytest.raises(AttributeError):
        module.main([])


def test_ping_is_the_cheapest_reachability_probe_and_needs_no_new_flag():
    """agent-klabauter#31 Q2: `ping` (coordinator_core.ops.ping) is already the
    cheapest registered op, and this trampoline resolves the engine root on
    EVERY invocation before any op-specific code runs — so `coordinator-invoke
    ping '{}'`'s exit code already answers "is an engine reachable at all"
    with no new flag, no new file, and no provisioning side effect (project-
    agent-klabauter#31 Q1, PM-ruled: provisioning stays scripts/cloud_setup.py's job).
    """
    module = _load_module()
    import inspect

    src = inspect.getsource(module.main)
    assert "op_main = _import_main()" in src


@pytest.mark.parametrize(
    ("method", "result", "expected"),
    [
        ("memo.send", {"exit_code": 2}, 1),
        ("memo.send", {"exit_code": 1}, 1),
        ("memo.send", {"exit_code": 0}, 0),
        ("memo.send", {"exit_code": True}, 0),
        ("memo.send", {}, 0),
        ("plan.status", {"exit_code": 1}, 0),
    ],
)
def test_refused_memo_send_exits_the_process_nonzero(method, result, expected):
    from coordinator_core.invoke.__main__ import _exit_code_for_response

    response = {"jsonrpc": "2.0", "id": 1, "result": result}

    assert _exit_code_for_response(response, 99, method) == expected


def test_refused_memo_send_rc1_surfaces_the_result_reason_through_cc_invoke(tmp_path, monkeypatch):
    import json

    monkeypatch.syspath_prepend(str(BIN_DIR / "lib"))
    import cc_invoke

    monkeypatch.setattr(
        cc_invoke, "_route_unreachable_ledger_path", lambda: str(tmp_path / "ledger.jsonl")
    )
    stdout = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "result": {"exit_code": 1, "error": "addressee refused"}}
    )

    with pytest.raises(RuntimeError) as excinfo:
        cc_invoke._raise_on_process_failure(1, stdout, "", "memo.send", "/engine")

    assert "addressee refused" in str(excinfo.value)
