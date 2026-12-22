"""Pins the guard's timeout-row phase detail: which phase the worker was in at expiry, and how long each took."""
import importlib.util
import json
import threading
import types
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

REPO = Path(__file__).resolve().parents[3]
GUARD = REPO / "coordinator" / "bin" / "unimatrix-host-guard.py"


def _load_guard(name):
    spec = importlib.util.spec_from_file_location(name, GUARD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_timeout_detail_names_the_phase_the_worker_was_in():
    guard = _load_guard("unimatrix_host_guard_under_test")

    never_started = guard._timeout_detail({}, 10.0, 10.5)
    assert never_started == {"phase": "thread_start", "thread_start_ms": 500.0}

    in_import = guard._timeout_detail({"phase": "import", "marks": {"thread_started": 10.1}}, 10.0, 10.5)
    assert in_import == {"phase": "import", "thread_start_ms": 100.0, "import_ms": 400.0}

    in_run = guard._timeout_detail(
        {"phase": "run", "marks": {"thread_started": 10.0, "imported": 10.2}}, 10.0, 10.5)
    assert in_run == {"phase": "run", "thread_start_ms": 0.0, "import_ms": 200.0, "run_ms": 300.0}


def test_guard_timeout_row_carries_the_phase_through_guard(monkeypatch):
    guard = _load_guard("unimatrix_host_guard_under_test_guard")

    release = threading.Event()
    stub = types.SimpleNamespace(run=lambda host, text: release.wait(5) or {})
    recorded = []
    monkeypatch.setattr(guard, "_load_shim", lambda engine_root: stub)
    monkeypatch.setattr(guard, "_record_degrade", lambda *args, **kwargs: recorded.append((args, kwargs)))
    payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "write_file", "tool_input": {}})
    try:
        _answer, state = guard.guard("muse", payload, str(REPO), budget_secs=0.05)
    finally:
        release.set()
    assert state == "degraded"
    assert len(recorded) == 1
    args, kwargs = recorded[0]
    assert "timeout" in args
    assert kwargs["detail"]["phase"] == "run"
    assert set(kwargs["detail"]) == {"phase", "thread_start_ms", "import_ms", "run_ms", "running", "running_ms", "steps"}
