"""The `COORDINATOR_EXPORT_TIMEOUT_S` override only narrows the export step budget and never raises the in-flight marker's lifetime."""
from __future__ import annotations

import os

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.delenv(cov.EXPORT_TIMEOUT_ENV, raising=False)


@pytest.mark.parametrize("env,expected", [("900", None), ("3", 3.0), ("  7.5 ", 7.5)])
def test_the_env_override_only_narrows(monkeypatch, env, expected):
    computed = cov.export_step_timeout_s(5000)
    monkeypatch.setenv(cov.EXPORT_TIMEOUT_ENV, env)

    got = cov.export_step_timeout_s(5000)

    assert got == (computed if expected is None else expected)
    assert got <= computed


def test_the_env_cannot_raise_the_inflight_ttl(tmp_path, monkeypatch):
    monkeypatch.setenv(cov.EXPORT_TIMEOUT_ENV, str(10 * cov.INFLIGHT_TTL_S))
    marker = tmp_path / "overlay-inflight"
    marker.write_text(str(os.getpid()), encoding="ascii")
    old = marker.stat().st_mtime - cov.INFLIGHT_TTL_S - 5
    os.utime(marker, (old, old))

    assert not cov._inflight_held(marker)
