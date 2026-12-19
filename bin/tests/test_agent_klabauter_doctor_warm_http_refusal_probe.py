"""agent-klabauter.warm.http_refusal: a refusing warm HTTP listener is reported with its cause."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

from coordinator_core.warm import breadcrumb, supervisor

_PROBE = Path(__file__).resolve().parents[1] / "agent-klabauter-doctor-probe.py"


@pytest.fixture
def mod(tmp_path, monkeypatch):
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(tmp_path / "rt"))
    spec = importlib.util.spec_from_file_location("agent_klabauter_doctor_probe_http_refusal", _PROBE)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def _refuse(root: Path, reason: str, at: float = 1000.0) -> None:
    svc = breadcrumb.svc_dir(root)
    svc.mkdir(parents=True, exist_ok=True)
    (svc / supervisor.LAST_REFUSAL_FILENAME).write_text(
        json.dumps({"reason": reason, "detail": "DACL grants X", "pid": 1, "at": at}), encoding="utf-8"
    )


def test_no_refusal_passes(mod, tmp_path):
    assert mod._run_probe_warm_http_refusal(tmp_path).status == mod._PASS


def test_a_refusing_listener_is_degraded_and_names_the_cause(mod, tmp_path):
    _refuse(tmp_path, "credential")
    result = mod._run_probe_warm_http_refusal(tmp_path)
    assert result.status == mod._DEGRADED
    assert "DACL grants X" in result.detail


def test_a_benign_exit_passes(mod, tmp_path):
    _refuse(tmp_path, "election_lost")
    assert mod._run_probe_warm_http_refusal(tmp_path).status == mod._PASS


@pytest.mark.parametrize("started_at, degraded", [(2000.0, False), (500.0, True)])
def test_only_a_listener_started_after_the_refusal_clears_it(mod, tmp_path, started_at, degraded):
    _refuse(tmp_path, "credential")
    record = supervisor.discovery_path(tmp_path)
    record.write_text("{}", encoding="utf-8")
    os.utime(record, (started_at, started_at))
    result = mod._run_probe_warm_http_refusal(tmp_path)
    assert (result.status == mod._DEGRADED) is degraded


def test_an_unresolved_root_is_skipped(mod):
    assert mod._run_probe_warm_http_refusal(None).skipped
