"""An identical `apply handoff` rerun after a d6 `successor-fill-owed` degrade
resumes at d6 on the successor the first attempt minted; it never mints a second.

Driven through the whole-ceremony `_ReplayHarness` (real `apply()`, real
generator scaffolder, real d6), faking only the subprocess-shaped directives.
The degrade leaves the predecessor untouched, so the only evidence the rerun has
is the scaffold's own `predecessor:` pointer (`_adopt_prior_attempt_scaffold_path`).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from coordinator_core import baton_assemble as ba
from coordinator_core.baton_assemble import apply as ba_apply
from coordinator_core.test_baton_assemble import (
    _FAKE_OPERATOR_CONFIG,
    _PREDECESSOR_FM,
    _REPO_AGENT_KLABAUTER_BIN,
    _ReplayHarness,
)

pytestmark = pytest.mark.complete


@pytest.fixture(autouse=True)
def _stub_operator_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ba, "resolve_operator_config", lambda: dict(_FAKE_OPERATOR_CONFIG))
    monkeypatch.setattr(ba_apply, "_resolve_agent_klabauter_bin", lambda: _REPO_AGENT_KLABAUTER_BIN)


_CLAIMED = list(_PREDECESSOR_FM)
_UNCLAIMED = [
    line for line in _PREDECESSOR_FM if not line.startswith(("claimed_at:", "claimed_by:"))
]


def _successors(harness: _ReplayHarness) -> list[str]:
    return [n for n in harness.live_handoffs() if n != "predecessor.md"]


def _owed(report: dict) -> list[dict]:
    return [d for d in report["degraded"] if d["reason"] == "successor-fill-owed"]


def _degraded_first_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fm: list[str]):
    harness = _ReplayHarness(tmp_path, monkeypatch, predecessor_fm=fm)
    harness.fill_scaffold = False
    exit_code, report = harness.run()
    assert exit_code == ba_apply.APPLY_EXIT_OK, report
    assert len(_owed(report)) == 1, report["degraded"]
    assert len(_successors(harness)) == 1
    return harness


@pytest.mark.parametrize("fm", [_CLAIMED, _UNCLAIMED], ids=["claimed", "unclaimed"])
def test_identical_rerun_reuses_the_successor_and_stays_at_d6(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fm: list[str]
) -> None:
    harness = _degraded_first_run(tmp_path, monkeypatch, fm)
    first = _successors(harness)

    exit_code, report = harness.run()

    assert exit_code == ba_apply.APPLY_EXIT_OK, report
    assert _successors(harness) == first, "the rerun minted a second successor"
    assert [e["directive_id"] for e in report["replayed"]] == ["d1"]
    assert len(_owed(report)) == 1


@pytest.mark.parametrize("fm", [_CLAIMED, _UNCLAIMED], ids=["claimed", "unclaimed"])
def test_fill_then_rerun_lands_d6_on_the_first_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fm: list[str]
) -> None:
    harness = _degraded_first_run(tmp_path, monkeypatch, fm)
    (successor,) = _successors(harness)
    harness.fill_successor(successor)

    exit_code, report = harness.run()

    assert exit_code == ba_apply.APPLY_EXIT_OK, report
    assert _successors(harness) == [successor], "the rerun minted a second successor"
    assert [e["directive_id"] for e in report["replayed"]] == ["d1"]
    assert report["degraded"] == []
    recorded = harness.continued_into()
    assert recorded and Path(recorded).name == successor


def test_a_scaffold_authored_by_another_session_is_still_not_adopted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal side: dropping the claim requirement must not loosen the
    authorship check that keeps a peer's in-progress baton from being adopted."""
    harness = _degraded_first_run(tmp_path, monkeypatch, _UNCLAIMED)
    (peer,) = _successors(harness)
    peer_path = next((harness.repo / "state" / "handoffs").rglob(peer))
    text = peer_path.read_text(encoding="utf-8")
    foreign = re.sub(r"(?m)^authoring_session:.*$", 'authoring_session: "some-other-session"', text)
    assert foreign != text, "fixture must carry an authoring_session to rewrite"
    peer_path.write_text(foreign, encoding="utf-8")

    harness.run()

    assert peer in _successors(harness)
    assert len(_successors(harness)) == 2
