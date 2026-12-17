"""A land whose end-of-run research belt did not deliver refuses as ``research-belt`` and commits nothing."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _call, repo  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def test_a_belt_verdict_other_than_ok_refuses_the_landing_as_research_belt(repo, monkeypatch):  # noqa: F811
    monkeypatch.setattr(land_run, "_end_belt", lambda *a, **k: {"verdict": "refused", "message": "belt did not deliver"})

    out = _call(repo)

    assert out.get("refused") == "research-belt" and not out.get("committed"), out


def test_a_belt_verdict_ok_does_not_refuse_the_landing(repo, monkeypatch):  # noqa: F811
    monkeypatch.setattr(land_run, "_end_belt", lambda *a, **k: {"verdict": "ok"})

    out = _call(repo)

    assert out.get("refused") != "research-belt", out
