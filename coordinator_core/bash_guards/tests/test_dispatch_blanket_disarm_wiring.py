"""Wiring tests for the blanket-disarm marker's integration into
``dispatch.evaluate_payload_json`` (M-disarm-wiring, 2026-07-30).

``_blanket_disarm.py`` itself (39 tests in ``test_blanket_disarm.py``) was
built and tested in a prior dispatch but deliberately left UNWIRED --
nothing in ``dispatch.py`` consulted it. This file is the wiring's OWN
test coverage: does the marker actually suppress what the loop in
``evaluate_payload_json`` runs, band by band, with the same fail-closed
guarantees the marker module itself promises.

Two test classes:

  - ``TestControlledBandSuppression`` -- monkeypatches
    ``dispatch._build_guard_chain`` to return a small, fully-controlled
    three-entry chain (one guard per band, each returning a distinguishable
    envelope) so band suppression can be asserted deterministically without
    depending on interactions among the ~30 real guards (several of which
    overlap in what command shapes they match, which would make a
    real-guard-only test fragile and hard to reason about). Exercises the
    REAL ``evaluate_payload_json`` loop and the REAL ``_blanket_disarm``
    marker-evaluation code -- only the guard *registration* is swapped in.
  - ``TestRealGuardSuppression`` -- one positive control against an actual
    registered guard (``trailing-background-ampersand``, ADVISORY_REWRITE), proving
    the wiring holds against the real chain, not merely the synthetic one.

Spec backlink: coordinator_core/bash_guards/dispatch.py (guard_chain loop),
coordinator_core/bash_guards/_blanket_disarm.py.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from coordinator_core.bash_guards import _blanket_disarm as bd
from coordinator_core.bash_guards import dispatch
from coordinator_core.bash_guards.dispatch import GuardBand, GuardEntry
from coordinator_core.guard_messages.alternative_record import AlternativeRecord, ReadyCommand
from coordinator_core.guard_messages.testing import envelope_of
from pathlib import Path


@pytest.fixture(autouse=True)
def _isolated_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(bd, "settings_home", lambda: tmp_path)
    bd._cache.clear()
    yield
    bd._cache.clear()


def _write_marker(tmp_path, text: str) -> None:
    (tmp_path / bd.MARKER_BASENAME).write_text(text, encoding="utf-8")


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _payload(session_id: str = "sess-wire-1", agent_id=None, agent_type=None, cmd: str = "echo probe"):
    d = {
        "tool_name": "Bash",
        "tool_input": {"command": cmd},
        "session_id": session_id,
        "cwd": "/tmp",
    }
    if agent_id is not None:
        d["agent_id"] = agent_id
    if agent_type is not None:
        d["agent_type"] = agent_type
    return d


EM_PAYLOAD = _payload()
SUBAGENT_PAYLOAD = _payload(agent_id="agent-123", agent_type="executor")


def _run(payload, **kwargs):
    return dispatch.evaluate_payload_json(json.dumps(payload), **kwargs)


def _marker_record(kind, tag) -> AlternativeRecord:
    return AlternativeRecord(kind, tag, (ReadyCommand("true"),), "fake-" + tag, em_text=tag)


_ADV_REC = _marker_record("advisory", "advisory")
_PLAT_REC = _marker_record("deny", "platform")
_CONF_REC = _marker_record("deny", "confinement-deny-fired")
_ADV_ENV = envelope_of(_ADV_REC)


def _deny_reason(out):
    """The dispatcher stamps a guard footer on a deny, so a deny is matched by its reason prefix."""
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    return out["hookSpecificOutput"]["permissionDecisionReason"]


_FAKE_CHAIN = [
    GuardEntry("fake-confinement", lambda: None, True, GuardBand.CONFINEMENT_DENY),
    GuardEntry("fake-advisory", lambda: _ADV_REC, False, GuardBand.ADVISORY_REWRITE),
    GuardEntry("block-stash-destruction", lambda: _PLAT_REC, True, GuardBand.PLATFORM_CONDITIONED_DENY),
]


class TestControlledBandSuppression:
    @pytest.fixture(autouse=True)
    def _fake_guard_chain(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(dispatch, "_build_guard_chain", lambda *a, **k: list(_FAKE_CHAIN))

    def test_no_marker_runs_every_guard_first_non_none_wins(self) -> None:
        assert _run(EM_PAYLOAD) == _ADV_ENV

    def test_advisory_rewrite_suppressed_falls_through_to_platform(self, tmp_path: Path) -> None:
        now = datetime.now(timezone.utc)
        _write_marker(
            tmp_path,
            f"Scope: machine-total\nSince: {_iso(now)}\nBands: advisory-rewrite\nReason: x\n",
        )
        assert _deny_reason(_run(EM_PAYLOAD)).startswith("platform")

    def test_both_suppressible_bands_suppressed_yields_none(self, tmp_path: Path) -> None:
        now = datetime.now(timezone.utc)
        _write_marker(
            tmp_path,
            "Scope: machine-total\n"
            f"Since: {_iso(now)}\n"
            "Bands: advisory-rewrite,platform-conditioned-deny\nReason: x\n",
        )
        assert _run(EM_PAYLOAD) is None

    def test_confinement_deny_band_cannot_be_named_marker_rejected_whole(self, tmp_path: Path) -> None:
        now = datetime.now(timezone.utc)
        _write_marker(
            tmp_path,
            "Scope: machine-total\n"
            f"Since: {_iso(now)}\n"
            "Bands: advisory-rewrite,confinement-deny\nReason: x\n",
        )
        # The whole marker is malformed (see _blanket_disarm's own "BAND-
        # SCOPED SUPPRESSION" doctring) -- so NEITHER band is suppressed,
        # not even the otherwise-legitimate advisory-rewrite one. Proves
        # this at the dispatcher level: fake-advisory still fires.
        assert _run(EM_PAYLOAD) == _ADV_ENV

    def test_confinement_deny_never_suppressed_even_if_fake_confinement_denied(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """Belt-and-suspenders: even if a CONFINEMENT_DENY guard actually
        DENIES (rather than this suite's fake always-None one), a marker
        naming every band (rejected whole for naming confinement-deny)
        must not suppress it."""
        denying_chain = [
            GuardEntry("block-worktree-creation", lambda: _CONF_REC, True, GuardBand.CONFINEMENT_DENY),
            GuardEntry("fake-advisory", lambda: _ADV_REC, False, GuardBand.ADVISORY_REWRITE),
        ]
        monkeypatch.setattr(dispatch, "_build_guard_chain", lambda *a, **k: list(denying_chain))
        now = datetime.now(timezone.utc)
        _write_marker(
            tmp_path,
            "Scope: machine-total\n"
            f"Since: {_iso(now)}\n"
            "Bands: advisory-rewrite,confinement-deny\nReason: x\n",
        )
        assert _deny_reason(_run(EM_PAYLOAD)).startswith("confinement-deny-fired")

    def test_confinement_deny_advisory_is_held_and_a_later_hard_deny_still_fires(self, monkeypatch: pytest.MonkeyPatch) -> None:
        chain = [
            GuardEntry("block-worktree-creation", lambda: _marker_record("advisory", "held-advisory"), True, GuardBand.CONFINEMENT_DENY),
            GuardEntry("block-stash-destruction", lambda: _PLAT_REC, True, GuardBand.PLATFORM_CONDITIONED_DENY),
        ]
        monkeypatch.setattr(dispatch, "_build_guard_chain", lambda *a, **k: list(chain))
        assert _deny_reason(_run(EM_PAYLOAD)).startswith("platform")

    def test_session_scope_does_not_leak_to_dispatched_subagent(self, tmp_path: Path) -> None:
        now = datetime.now(timezone.utc)
        _write_marker(
            tmp_path,
            "Scope: session\nSession: sess-wire-1\n"
            f"Since: {_iso(now)}\nExpires: {_iso(now + timedelta(hours=1))}\n"
            "Bands: advisory-rewrite,platform-conditioned-deny\nReason: x\n",
        )
        assert _run(EM_PAYLOAD) is None
        assert _run(SUBAGENT_PAYLOAD) == _ADV_ENV

    def test_machine_total_scope_never_disarms_a_subagent(self, tmp_path: Path) -> None:
        now = datetime.now(timezone.utc)
        _write_marker(
            tmp_path,
            f"Scope: machine-total\nSince: {_iso(now)}\n"
            "Bands: advisory-rewrite,platform-conditioned-deny\nReason: x\n",
        )
        assert _run(EM_PAYLOAD) is None
        assert _run(SUBAGENT_PAYLOAD) == _ADV_ENV

    def test_absent_marker_stays_fully_armed(self) -> None:
        assert _run(EM_PAYLOAD) == _ADV_ENV

    def test_malformed_marker_stays_fully_armed(self, tmp_path: Path) -> None:
        _write_marker(tmp_path, "this is garbage, not Key: value shaped \x00")
        assert _run(EM_PAYLOAD) == _ADV_ENV

    def test_expired_marker_stays_fully_armed(self, tmp_path: Path) -> None:
        now = datetime.now(timezone.utc)
        _write_marker(
            tmp_path,
            "Scope: time\n"
            f"Since: {_iso(now - timedelta(hours=2))}\nExpires: {_iso(now - timedelta(hours=1))}\n"
            "Bands: advisory-rewrite,platform-conditioned-deny\nReason: x\n",
        )
        assert _run(EM_PAYLOAD) == _ADV_ENV


class TestRealGuardSuppression:

    def test_cwd_removal_warning_suppressed_by_machine_total_marker(self, tmp_path: Path) -> None:
        payload = _payload(cmd="rmdir .")

        baseline = _run(payload, host_is_windows=True)
        assert baseline is not None
        assert "The shell cwd" in baseline["hookSpecificOutput"]["additionalContext"]

        now = datetime.now(timezone.utc)
        _write_marker(
            tmp_path,
            f"Scope: machine-total\nSince: {_iso(now)}\nBands: advisory-rewrite\nReason: x\n",
        )
        bd._cache.clear()
        assert _run(payload, host_is_windows=True) is None
