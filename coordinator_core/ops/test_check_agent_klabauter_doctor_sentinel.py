
"""Unit tests for `coordinator_core.ops.check_agent_klabauter_doctor_sentinel`: the agent-klabauter-doctor last-run sentinel staleness check."""

from __future__ import annotations

import json
import time

import pytest

from coordinator_core.ops import check_agent_klabauter_doctor_sentinel as mod
from pathlib import Path


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COORDINATOR_AGENT_KLABAUTER_DOCTOR_STALE_SEC", raising=False)


def _write_sentinel(tmp_path, payload):
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    sentinel = state_dir / "doctor-last-run.json"
    if isinstance(payload, str):
        sentinel.write_text(payload, encoding="utf-8")
    else:
        sentinel.write_text(json.dumps(payload), encoding="utf-8")
    return sentinel


def test_sentinel_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(mod, "_agent_klabauter_root", lambda: tmp_path)
    rc = mod.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert "sentinel absent (doctor never run on this machine)" in out


def test_green_fresh_is_silent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _write_sentinel(tmp_path, {"verdict": "GREEN", "red_probes": [], "hint": "", "ts": int(time.time())})
    monkeypatch.setattr(mod, "_agent_klabauter_root", lambda: tmp_path)
    rc = mod.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert out == ""


def test_green_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _write_sentinel(
        tmp_path,
        {"verdict": "GREEN", "red_probes": [], "hint": "", "ts": int(time.time()) - 999999},
    )
    monkeypatch.setattr(mod, "_agent_klabauter_root", lambda: tmp_path)
    rc = mod.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert "stale (last run 11d ago). Run python bin/agent-klabauter-doctor-probe.py --triage." in out


def test_amber(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _write_sentinel(
        tmp_path,
        {"verdict": "AMBER", "red_probes": ["p1"], "hint": "fix p1", "ts": int(time.time())},
    )
    monkeypatch.setattr(mod, "_agent_klabauter_root", lambda: tmp_path)
    rc = mod.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip() == "[health] agent-klabauter-doctor: AMBER — fix p1. Run python bin/agent-klabauter-doctor-probe.py --triage to re-probe."


def test_red(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _write_sentinel(
        tmp_path,
        {"verdict": "RED", "red_probes": ["p1", "p2"], "hint": "run doctor", "ts": int(time.time())},
    )
    monkeypatch.setattr(mod, "_agent_klabauter_root", lambda: tmp_path)
    rc = mod.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip() == "[health] agent-klabauter-doctor: RED (p1,p2) — run doctor. Run python bin/agent-klabauter-doctor-probe.py --triage for details."


def test_malformed_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _write_sentinel(tmp_path, "not json")
    monkeypatch.setattr(mod, "_agent_klabauter_root", lambda: tmp_path)
    rc = mod.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert "sentinel unreadable" in out
    assert "malformed JSON?" in out


def test_unknown_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _write_sentinel(tmp_path, {"verdict": "PURPLE", "red_probes": [], "hint": "", "ts": int(time.time())})
    monkeypatch.setattr(mod, "_agent_klabauter_root", lambda: tmp_path)
    rc = mod.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip() == "[health] agent-klabauter-doctor: unknown verdict 'PURPLE'. Run python bin/agent-klabauter-doctor-probe.py --triage."


def test_missing_ts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _write_sentinel(tmp_path, {"verdict": "GREEN", "red_probes": [], "hint": ""})
    monkeypatch.setattr(mod, "_agent_klabauter_root", lambda: tmp_path)
    rc = mod.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip() == "[health] agent-klabauter-doctor: sentinel ts unparseable. Run python bin/agent-klabauter-doctor-probe.py --triage."


def test_custom_stale_sec_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _write_sentinel(
        tmp_path,
        {"verdict": "GREEN", "red_probes": [], "hint": "", "ts": int(time.time()) - 999999},
    )
    monkeypatch.setattr(mod, "_agent_klabauter_root", lambda: tmp_path)
    monkeypatch.setenv("COORDINATOR_AGENT_KLABAUTER_DOCTOR_STALE_SEC", "99999999")
    rc = mod.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert out == ""


def test_non_dict_json_is_treated_as_malformed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _write_sentinel(tmp_path, [1, 2, 3])
    monkeypatch.setattr(mod, "_agent_klabauter_root", lambda: tmp_path)
    rc = mod.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert "sentinel unreadable" in out


def test_tolerant_of_sentinel_lacking_vendor_drift_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _write_sentinel(
        tmp_path,
        {
            "verdict": "GREEN",
            "red_probes": [],
            "hint": "",
            "ts": int(time.time()),
            "schema_version": 1,
            "plugin": "agent-klabauter",
        },
    )
    monkeypatch.setattr(mod, "_agent_klabauter_root", lambda: tmp_path)
    rc = mod.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert out == ""


def test_tolerant_of_sentinel_carrying_vendor_drift_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _write_sentinel(
        tmp_path,
        {
            "verdict": "AMBER",
            "red_probes": [],
            "hint": "re-vendor improvement-queue.schema.json",
            "ts": int(time.time()),
            "schema_version": 1,
            "plugin": "agent-klabauter",
            "vendor_drift": {
                "status": "DRIFT",
                "checked": 12,
                "drifted": [
                    {
                        "schema": "improvement-queue.schema.json",
                        "direction": "we-are-behind",
                        "local_version": "1.0.0",
                        "doe_version": "1.1.0",
                    }
                ],
                "indeterminate": [],
            },
        },
    )
    monkeypatch.setattr(mod, "_agent_klabauter_root", lambda: tmp_path)
    rc = mod.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip() == (
        "[health] agent-klabauter-doctor: AMBER — re-vendor improvement-queue.schema.json. "
        "Run python bin/agent-klabauter-doctor-probe.py --triage to re-probe."
    )


def test_amber_advisory_only_renders_advisory_not_amber(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A non-required-only degradation (advisory_only=True) must render as
    ADVISORY, not the bare AMBER band a real prerequisite failure gets.

    Root-cause regression case: agent-klabauter.schema.vendor_drift is required=False,
    but `_local_reduce_overall`/`reduce_overall` drag `envelope.overall` to
    DEGRADED regardless of `required`, so the sentinel's AMBER verdict was
    visually identical to a required-probe failure until `advisory_only` was
    threaded through.
    """
    _write_sentinel(
        tmp_path,
        {
            "verdict": "AMBER",
            "red_probes": [],
            "hint": "agent-klabauter.schema.vendor_drift — verify the DoE clone",
            "ts": int(time.time()),
            "schema_version": 1,
            "plugin": "agent-klabauter",
            "advisory_only": True,
        },
    )
    monkeypatch.setattr(mod, "_agent_klabauter_root", lambda: tmp_path)
    rc = mod.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip() == (
        "[health] agent-klabauter-doctor: ADVISORY (non-gating) — agent-klabauter.schema.vendor_drift — "
        "verify the DoE clone. Run python bin/agent-klabauter-doctor-probe.py --triage to re-probe."
    )
    assert "AMBER" not in out


def test_red_advisory_only_renders_advisory_not_red(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _write_sentinel(
        tmp_path,
        {
            "verdict": "RED",
            "red_probes": ["agent-klabauter.invoke.smoke"],
            "hint": "re-run the smoke probe",
            "ts": int(time.time()),
            "schema_version": 1,
            "plugin": "agent-klabauter",
            "advisory_only": True,
        },
    )
    monkeypatch.setattr(mod, "_agent_klabauter_root", lambda: tmp_path)
    rc = mod.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip() == (
        "[health] agent-klabauter-doctor: ADVISORY (non-gating) (agent-klabauter.invoke.smoke) — "
        "re-run the smoke probe. Run python bin/agent-klabauter-doctor-probe.py --triage for details."
    )
    assert "RED" not in out


def test_amber_required_failure_still_renders_amber(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _write_sentinel(
        tmp_path,
        {"verdict": "AMBER", "red_probes": ["p1"], "hint": "fix p1", "ts": int(time.time())},
    )
    monkeypatch.setattr(mod, "_agent_klabauter_root", lambda: tmp_path)
    rc = mod.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip() == "[health] agent-klabauter-doctor: AMBER — fix p1. Run python bin/agent-klabauter-doctor-probe.py --triage to re-probe."
    assert "ADVISORY" not in out


def test_red_required_failure_still_renders_red(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _write_sentinel(
        tmp_path,
        {
            "verdict": "RED",
            "red_probes": ["p1", "p2"],
            "hint": "run doctor",
            "ts": int(time.time()),
            "advisory_only": False,
        },
    )
    monkeypatch.setattr(mod, "_agent_klabauter_root", lambda: tmp_path)
    rc = mod.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip() == "[health] agent-klabauter-doctor: RED (p1,p2) — run doctor. Run python bin/agent-klabauter-doctor-probe.py --triage for details."
    assert "ADVISORY" not in out


def test_old_sentinel_lacking_advisory_only_key_renders_as_before(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """An OLD sentinel written before `advisory_only` existed (key wholly
    absent) must behave identically to today's pre-change behavior — no
    crash, no new ADVISORY band, plain AMBER."""
    _write_sentinel(
        tmp_path,
        {
            "verdict": "AMBER",
            "red_probes": [],
            "hint": "agent-klabauter.schema.vendor_drift — verify the DoE clone",
            "ts": int(time.time()),
            "schema_version": 1,
            "plugin": "agent-klabauter",
            "vendor_drift": {"status": "INDETERMINATE", "checked": 12, "drifted": [], "indeterminate": ["x.schema.json"]},
        },
    )
    monkeypatch.setattr(mod, "_agent_klabauter_root", lambda: tmp_path)
    rc = mod.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip() == (
        "[health] agent-klabauter-doctor: AMBER — agent-klabauter.schema.vendor_drift — verify the DoE clone. "
        "Run python bin/agent-klabauter-doctor-probe.py --triage to re-probe."
    )
    assert "ADVISORY" not in out
