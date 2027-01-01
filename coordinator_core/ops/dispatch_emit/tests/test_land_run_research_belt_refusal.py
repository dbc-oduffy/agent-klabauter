"""A land whose end-of-run research belt did not deliver refuses as ``research-belt`` and commits nothing."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import land_run, research_belts, ue_mandatory_belt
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


@pytest.mark.parametrize("ue, refused", [(True, True), (False, False)])
def test_a_ue_repo_with_no_declared_belt_provider_cannot_land(repo, monkeypatch, ue, refused):  # noqa: F811
    """The second check: `dispatch.emit` refuses such a repo first, but a provider can go missing while the run works."""
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [])
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    monkeypatch.setattr(ue_mandatory_belt, "is_ue_repo", lambda _root: ue)
    monkeypatch.setattr(ue_mandatory_belt, "mandatory_slots",
                        lambda root, tshirt=None, writes=None: (research_belts.SLOT_END_OF_RUN,) if ue else ())

    out = _call(repo)

    assert (out.get("refused") == "research-belt") is refused, out
    if refused:
        assert not out.get("committed") and "end-of-run" in out["error"], out
