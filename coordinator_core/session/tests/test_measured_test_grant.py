from __future__ import annotations

import pytest

from coordinator_core.session import core
from coordinator_core.session import grant as grant_mod
from coordinator_core.session import grant_scope as gs
from coordinator_core.session import measured_test_grant as mtg
from coordinator_core.session import suite_authority


@pytest.fixture
def session(tmp_path, monkeypatch):
    # A cloud box holds suite authority with no grant file; these tests are of the grant file.
    monkeypatch.setattr(suite_authority, "cloud_box_basis", lambda env=None: None)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    sid = "11111111-2222-3333-4444-555555555555"
    sdir = repo / ".coordinator-local" / "coordinator-sessions" / sid
    sdir.mkdir(parents=True)
    monkeypatch.setattr(core, "resolve_session_id", lambda cwd=None: sid)
    monkeypatch.setattr(core, "session_dir", lambda s, cwd=None: str(sdir))
    monkeypatch.setattr(core, "ensure_session", lambda s, cwd=None: str(sdir))
    monkeypatch.setattr(grant_mod.liveness, "session_live", lambda s, cwd=None: True)
    return repo, sid


def test_mints_a_scoped_ceremony_grant(session) -> None:
    repo, sid = session
    out = mtg.carry_measured_test_grant(
        ["coordinator_core/session"], "measured leg", session_id=sid, cwd=str(repo)
    )
    assert out == {"granted": True, "carried": False}
    granted, record = grant_mod.check_tier_u_grant(str(repo), session_id=sid)
    assert granted and record["granted_by"] == "ceremony"
    assert record["ceremony"] == "measured-test-leg"
    ok, _, _ = gs.check_tier_u_grant_scoped(
        ["coordinator_core/session/tests/x.py"], str(repo), session_id=sid
    )
    assert ok is True
    ok, _, reason = gs.check_tier_u_grant_scoped(
        ["coordinator_core/bash_guards"], str(repo), session_id=sid
    )
    assert ok is False and reason == gs.REASON_OUT_OF_SCOPE
    ok, _, reason = gs.check_tier_u_grant_scoped([], str(repo), session_id=sid)
    assert ok is False and reason == gs.REASON_UNSCOPED_INVOCATION


def test_a_cloud_box_carries_its_own_authority_and_writes_no_grant(session, monkeypatch) -> None:
    repo, sid = session
    monkeypatch.setattr(suite_authority, "cloud_box_basis", lambda env=None: "cloud")
    out = mtg.carry_measured_test_grant(["a"], "measured leg", session_id=sid, cwd=str(repo))
    assert out == {"granted": True, "carried": True}
    assert grant_mod.check_tier_u_grant(str(repo), session_id=sid)[0] is False


def test_a_live_pm_grant_is_carried_and_never_narrowed(session) -> None:
    repo, sid = session
    assert grant_mod.write_tier_u_grant("pm", "pm ask", session_id=sid, cwd=str(repo))
    out = mtg.carry_measured_test_grant(
        ["coordinator_core/session"], "measured leg", session_id=sid, cwd=str(repo)
    )
    assert out == {"granted": True, "carried": True}
    assert gs.read_tier_u_grant_scope(str(repo), session_id=sid) is None
    _, record = grant_mod.check_tier_u_grant(str(repo), session_id=sid)
    assert record["granted_by"] == "pm"


def test_release_removes_the_scope_sidecar_so_a_later_pm_grant_is_unnarrowed(session) -> None:
    from coordinator_core.session import grant_scope

    repo, sid = session
    mtg.carry_measured_test_grant(["a"], "measured leg", session_id=sid, cwd=str(repo))
    assert grant_scope.read_tier_u_grant_scope(str(repo), session_id=sid)
    assert mtg.release_measured_test_grant(session_id=sid, cwd=str(repo)) is True
    assert grant_scope.read_tier_u_grant_scope(str(repo), session_id=sid) is None
    assert grant_mod.write_tier_u_grant("pm", "pm ask", session_id=sid, cwd=str(repo))
    assert mtg.release_measured_test_grant(session_id=sid, cwd=str(repo)) is False
    assert grant_mod.check_tier_u_grant(str(repo), session_id=sid)[0] is True


def test_release_hands_back_only_the_minted_grant(session) -> None:
    repo, sid = session
    mtg.carry_measured_test_grant(["a"], "measured leg", session_id=sid, cwd=str(repo))
    assert mtg.release_measured_test_grant(session_id=sid, cwd=str(repo)) is True
    assert grant_mod.check_tier_u_grant(str(repo), session_id=sid)[0] is False
    assert grant_mod.write_tier_u_grant("pm", "pm ask", session_id=sid, cwd=str(repo))
    assert mtg.release_measured_test_grant(session_id=sid, cwd=str(repo)) is False
    assert grant_mod.check_tier_u_grant(str(repo), session_id=sid)[0] is True


def test_bad_scope_refuses_and_leaves_no_grant(session) -> None:
    repo, sid = session
    for bad in ([], ["/abs/path"], ["../up"]):
        out = mtg.carry_measured_test_grant(
            bad, "measured leg", session_id=sid, cwd=str(repo)
        )
        assert out["granted"] is False and out["reason"]
        granted, _ = grant_mod.check_tier_u_grant(str(repo), session_id=sid)
        assert granted is False


def test_empty_note_refuses_without_raising(session) -> None:
    repo, sid = session
    out = mtg.carry_measured_test_grant(["a"], "", session_id=sid, cwd=str(repo))
    assert out["granted"] is False
    granted, _ = grant_mod.check_tier_u_grant(str(repo), session_id=sid)
    assert granted is False
