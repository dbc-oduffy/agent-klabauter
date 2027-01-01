"""Tests for `groupem.enter` -- the composed MUTATING entry op.

Spec backlink: docs/plans/2026-08-30-group-em-entry-fires-one-warm-op.md § C5
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
from coordinator_core.ops import _registry_map
from coordinator_core.ops import group_em_enter as gee
from coordinator_core.op_scopes import OP_KEY_SCOPE
from coordinator_core.session import machinery_paths


@pytest.fixture(autouse=True)
def _human_entered(monkeypatch):
    """Legs under test assume the hook supplied a prompt_id; the claim gate has its own tests."""
    real = gee._group_em_enter

    def _with_prompt_id(params, repo_root=None):
        return real({"prompt_id": "p-1", **params}, repo_root)

    monkeypatch.setattr(gee, "_group_em_enter", _with_prompt_id)


def test_payload_has_exactly_ten_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: "caller-sid-1")
    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", lambda *a, **k: [])
    monkeypatch.setattr(
        gee.group_em_read_pass, "build_roster", lambda *a, **k: []
    )
    monkeypatch.setattr(
        gee.group_em_send_pass,
        "build_send_digest",
        lambda *a, **k: {"entries": []},
    )
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {"claimed": True, "holder": "caller-sid-1", "superseded_incumbent": None},
    )
    monkeypatch.setattr(
        gee.group_em_baseline,
        "diff_and_persist",
        lambda *a, **k: {"spawned": [], "exited": [], "changed": [], "first_tick": True},
    )

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert set(result.keys()) == {
        "as_of", "nomination", "standing", "roster", "roster_excluded", "roster_considered",
        "digest", "baseline", "teammates", "watch_liveness"
    }


def test_mutating_classification_registered():
    assert OP_CLASSIFICATION["groupem.enter"] is OpClass.MUTATING


def test_all_four_registration_points_resolve():
    assert "groupem.enter" in _registry_map.OP_MODULE_MAP
    assert _registry_map.OP_MODULE_MAP["groupem.enter"] == "coordinator_core.ops.group_em_enter"
    assert OP_KEY_SCOPE["groupem.enter"] == "none"
    assert OP_CLASSIFICATION["groupem.enter"] is OpClass.MUTATING
    assert ipc._REGISTRY.get("groupem.enter") is not None


def test_each_leg_degrades_independently(tmp_path, monkeypatch):
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: "caller-sid-2")
    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", lambda *a, **k: [])
    monkeypatch.setattr(
        gee.group_em_read_pass, "build_roster", lambda *a, **k: []
    )
    monkeypatch.setattr(
        gee.group_em_send_pass,
        "build_send_digest",
        lambda *a, **k: {"entries": []},
    )
    monkeypatch.setattr(
        gee.group_em_baseline,
        "diff_and_persist",
        lambda *a, **k: {"spawned": [], "exited": [], "changed": [], "first_tick": True},
    )

    def _boom(*a, **k):
        raise RuntimeError("nomination boom")

    monkeypatch.setattr(gee.group_em_nomination, "claim", _boom)

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert result["nomination"] is None
    assert "nomination_error" in result
    assert result["roster"] == []
    assert result["roster_excluded"] == []
    assert result["digest"] == {"entries": []}
    assert result["baseline"] == {
        "spawned": [],
        "exited": [],
        "changed": [],
        "first_tick": True,
    }
    assert result.get("as_of")


def test_roster_failure_degrades_digest_but_not_baseline(tmp_path, monkeypatch):
    """Digest cascades from the roster; baseline does NOT.

    Baseline consumes the peer ENUMERATION, not the classified roster, so a
    classifier failure must not blind the spawn/exit diff. Until 2026-08-30
    baseline was fed the roster and this test asserted it cascaded too --
    which is what let a roster that oscillated 0 -> 3 -> 0 be reported as
    three spawns followed by three exits when only one session had left.
    """
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: "caller-sid-3")
    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", lambda *a, **k: [])

    def _boom(*a, **k):
        raise RuntimeError("roster boom")

    monkeypatch.setattr(gee.group_em_read_pass, "build_roster", _boom)
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {"claimed": True, "holder": "caller-sid-3", "superseded_incumbent": None},
    )

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert result["roster"] is None
    assert "roster_error" in result
    assert result["roster_excluded"] is None
    assert result["roster_excluded_error"] == result["roster_error"]
    assert result["digest"] is None
    assert result["digest_error"] == "roster-leg-failed"
    assert result["baseline"] is not None
    assert "baseline_error" not in result
    assert result["nomination"]["claimed"] is True
    assert result.get("as_of")


def test_registry_outage_reports_roster_unknown_not_an_empty_fleet(tmp_path, monkeypatch):
    sid = "aaaaaaaa-bbbb-cccc-dddd-222222222222"
    repo_root = _group_em_with_teammates(
        tmp_path, monkeypatch, [{"agentType": "coordinator:fleet-watch"}], sid
    )
    monkeypatch.setenv("CODEX_THREAD_ID", sid)
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: sid)

    def _outage_aware_fetch(*a, raise_on_empty_snapshot=False, **k):
        if raise_on_empty_snapshot:
            raise gee.group_em_read_pass.peer_roster.EmptySnapshotError(
                "registry snapshot is empty box-wide"
            )
        return []

    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", _outage_aware_fetch)
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {"claimed": True, "holder": sid, "superseded_incumbent": None},
    )

    result = gee._group_em_enter({"repo_root": repo_root})

    assert result["roster"] is None
    assert result["roster_error"] == "enumeration-leg-failed"
    assert result["roster_excluded"] is None
    assert result["roster_excluded_error"] == "enumeration-leg-failed"
    assert result["roster_considered"] is None
    assert result["roster_considered_error"] == "enumeration-leg-failed"
    assert result["digest"] is None
    assert result["digest_error"] == "roster-leg-failed"
    assert result["baseline"] is None
    assert result["baseline_error"] == "enumeration-leg-failed"
    assert result["teammates"]["probe"] == "box-session-inventory"
    assert result["teammates"]["unreadable"] is True
    assert result["teammates"]["missing"] == ["fleet_watch", "group_em_assistant"]
    assert result["watch_liveness"]["verdict"] == "armed"


def test_baseline_tracks_the_peer_set_not_the_candidate_roster(tmp_path, monkeypatch):
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: "caller-sid-4")
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {"claimed": True, "holder": "caller-sid-4", "superseded_incumbent": None},
    )

    agents = [
        {"sessionId": "peer-busy", "status": "busy", "cwd": str(tmp_path)},
        {"sessionId": "peer-idle", "status": "idle", "cwd": str(tmp_path)},
    ]
    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", lambda *a, **k: agents)
    monkeypatch.setattr(
        gee.group_em_read_pass,
        "build_roster",
        lambda *a, **k: [{"session_id": "peer-idle", "state": "PAUSED", "candidate": True}],
    )

    first = gee._group_em_enter({"repo_root": str(tmp_path)})
    assert first["baseline"]["first_tick"] is True

    agents[1]["status"] = "busy"
    monkeypatch.setattr(gee.group_em_read_pass, "build_roster", lambda *a, **k: [])

    second = gee._group_em_enter({"repo_root": str(tmp_path)})
    assert second["baseline"]["exited"] == []
    assert second["baseline"]["spawned"] == []
    assert second["baseline"]["changed"] == ["peer-idle"]


def test_live_incumbent_refusal_stops_before_digest(tmp_path, monkeypatch):
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: "caller-sid-7")

    roster_spy_calls: list = []
    digest_spy_calls: list = []
    baseline_spy_calls: list = []

    monkeypatch.setattr(
        gee.group_em_read_pass,
        "build_roster",
        lambda *a, **k: roster_spy_calls.append((a, k)) or [],
    )
    monkeypatch.setattr(
        gee.group_em_send_pass,
        "build_send_digest",
        lambda *a, **k: digest_spy_calls.append((a, k)) or {"entries": []},
    )
    monkeypatch.setattr(
        gee.group_em_baseline,
        "diff_and_persist",
        lambda *a, **k: baseline_spy_calls.append((a, k)) or {"first_tick": True},
    )
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {
            "claimed": False,
            "holder": "incumbent-sid",
            "already_held": False,
            "superseded_incumbent": {
                "session_id": "incumbent-sid",
                "peer_name": "peer",
                "nominated_at": "2026-08-30T00:00:00Z",
                "nominated_by": "someone",
                "live": True,
                "live_reason": "live",
            },
        },
    )

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert digest_spy_calls == [], "build_send_digest must NEVER be called on a refused Group-EM"
    assert roster_spy_calls == [], "roster leg must not be built on a refused Group-EM either"
    assert baseline_spy_calls == []

    assert result["nomination"]["claimed"] is False
    assert result["nomination"]["already_held"] is False
    assert result["nomination"]["superseded_incumbent"]["live"] is True
    assert result["nomination"]["superseded_incumbent"]["live_reason"] == "live"

    assert "roster" not in result
    assert "roster_excluded" not in result
    assert "digest" not in result
    assert "baseline" not in result
    assert "roster_error" not in result
    assert "roster_excluded_error" not in result
    assert "digest_error" not in result
    assert "baseline_error" not in result
    assert result.get("as_of")


def test_unaccounted_incumbent_refusal_also_stops_before_digest(tmp_path, monkeypatch):
    """An incumbent with only ABSENCE of registry evidence (`no_registry_record`) is
    still a refusal -- this fleet is multi-machine, so no registry row for that
    session_id does not mean it is gone, only that we cannot see it from here. Same
    refusal shape as a live incumbent: roster/digest/baseline absent, no digest call.
    (Contrast `test_pid_not_running_incumbent_is_auto_replaced_not_refused` below --
    `pid_not_running` is POSITIVE evidence of death and is NOT this case.)"""
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: "caller-sid-8")

    digest_spy_calls: list = []
    monkeypatch.setattr(
        gee.group_em_send_pass,
        "build_send_digest",
        lambda *a, **k: digest_spy_calls.append((a, k)) or {"entries": []},
    )
    monkeypatch.setattr(
        gee.group_em_read_pass, "build_roster", lambda *a, **k: []
    )
    monkeypatch.setattr(
        gee.group_em_baseline, "diff_and_persist", lambda *a, **k: {"first_tick": True}
    )
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {
            "claimed": False,
            "holder": "unaccounted-incumbent-sid",
            "already_held": False,
            "superseded_incumbent": {
                "session_id": "unaccounted-incumbent-sid",
                "peer_name": "peer",
                "nominated_at": "2026-08-29T00:00:00Z",
                "nominated_by": "someone",
                "live": False,
                "live_reason": "no_registry_record",
            },
            "replaced_holder": None,
        },
    )

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert digest_spy_calls == [], "absence of registry evidence must not auto-yield the Group-EM"
    assert result["nomination"]["claimed"] is False
    assert result["nomination"]["already_held"] is False
    assert result["nomination"]["superseded_incumbent"]["live"] is False
    assert result["nomination"]["superseded_incumbent"]["live_reason"] == "no_registry_record"
    assert result["nomination"]["replaced_holder"] is None
    assert "roster" not in result
    assert "roster_excluded" not in result
    assert "digest" not in result
    assert "baseline" not in result
    assert "roster_error" not in result
    assert "roster_excluded_error" not in result
    assert "digest_error" not in result
    assert "baseline_error" not in result
    assert result.get("as_of")


def test_pid_not_running_incumbent_is_auto_replaced_not_refused(tmp_path, monkeypatch):
    """AUTO-REPLACE: `live_reason == "pid_not_running"` is POSITIVE evidence of death
    (a registry row exists for the incumbent and its pid is confirmed not running).
    `claimed` is True, roster/digest/baseline all run, and the replaced holder is named
    in its OWN `replaced_holder` field -- never folded into `superseded_incumbent`,
    whose presence would wrongly signal a refusal. A test that only checked
    `claimed is True` would pass a silent replacement; assert `replaced_holder` is
    populated and distinct from `superseded_incumbent` (which must be None here)."""
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: "caller-sid-11")
    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", lambda *a, **k: [])

    digest_spy_calls: list = []
    monkeypatch.setattr(gee.group_em_read_pass, "build_roster", lambda *a, **k: [])
    monkeypatch.setattr(
        gee.group_em_send_pass,
        "build_send_digest",
        lambda *a, **k: digest_spy_calls.append((a, k))
        or {"entries": []},
    )
    monkeypatch.setattr(
        gee.group_em_baseline,
        "diff_and_persist",
        lambda *a, **k: {"spawned": [], "exited": [], "changed": [], "first_tick": False},
    )
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {
            "claimed": True,
            "holder": "caller-sid-11",
            "already_held": False,
            "superseded_incumbent": None,
            "replaced_holder": {
                "session_id": "dead-incumbent-sid",
                "peer_name": "peer",
                "nominated_at": "2026-08-29T00:00:00Z",
                "nominated_by": "someone",
                "live": False,
                "live_reason": "pid_not_running",
            },
        },
    )

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert result["nomination"]["claimed"] is True
    assert result["nomination"]["already_held"] is False
    assert result["nomination"]["superseded_incumbent"] is None
    replaced = result["nomination"]["replaced_holder"]
    assert replaced is not None, "a silent replacement must not pass this test"
    assert replaced != result["nomination"]["superseded_incumbent"]
    assert replaced["session_id"] == "dead-incumbent-sid"
    assert replaced["live_reason"] == "pid_not_running"

    assert digest_spy_calls != [], "an auto-replace must proceed to build the digest"
    assert result["roster"] == []
    assert result["roster_excluded"] == []
    assert result["digest"] == {"entries": []}
    assert result["baseline"]["first_tick"] is False
    assert "roster_error" not in result
    assert "roster_excluded_error" not in result
    assert "digest_error" not in result
    assert "baseline_error" not in result


def test_successful_claim_still_returns_all_expected_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: "caller-sid-9")
    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", lambda *a, **k: [])
    monkeypatch.setattr(gee.group_em_read_pass, "build_roster", lambda *a, **k: [])
    monkeypatch.setattr(
        gee.group_em_send_pass,
        "build_send_digest",
        lambda *a, **k: {"entries": []},
    )
    monkeypatch.setattr(
        gee.group_em_baseline,
        "diff_and_persist",
        lambda *a, **k: {"spawned": [], "exited": [], "changed": [], "first_tick": True},
    )
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {
            "claimed": True,
            "holder": "caller-sid-9",
            "already_held": False,
            "superseded_incumbent": None,
        },
    )

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert set(result.keys()) >= {
        "nomination", "roster", "roster_excluded", "roster_considered", "digest", "baseline",
        "teammates", "watch_liveness"
    }
    assert result["nomination"]["claimed"] is True
    assert result["nomination"]["already_held"] is False
    assert result["roster"] == []
    assert result["roster_excluded"] == []
    assert result["digest"] == {"entries": []}
    assert result["baseline"]["first_tick"] is True


def test_reentry_by_holder_is_distinguishable_from_fresh_claim(tmp_path, monkeypatch):
    """CONSTRAINT A: `already_held` must be surfaced verbatim, not collapsed. A fresh
    claim and a refreshed re-entry by the same holder are two different lines to a
    human operator and must be distinguishable from the payload alone."""
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: "caller-sid-10")
    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", lambda *a, **k: [])
    monkeypatch.setattr(gee.group_em_read_pass, "build_roster", lambda *a, **k: [])
    monkeypatch.setattr(
        gee.group_em_send_pass,
        "build_send_digest",
        lambda *a, **k: {"entries": []},
    )
    monkeypatch.setattr(
        gee.group_em_baseline,
        "diff_and_persist",
        lambda *a, **k: {"spawned": [], "exited": [], "changed": [], "first_tick": False},
    )
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {
            "claimed": True,
            "holder": "caller-sid-10",
            "already_held": True,
            "superseded_incumbent": None,
        },
    )

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert result["nomination"]["claimed"] is True
    assert result["nomination"]["already_held"] is True
    assert result["nomination"]["superseded_incumbent"] is None
    assert result["roster"] == []
    assert result["roster_excluded"] == []


def test_auto_replace_group_em_is_not_a_refusal_and_runs_roster(tmp_path, monkeypatch):
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: "caller-sid-11")
    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", lambda *a, **k: [])
    monkeypatch.setattr(gee.group_em_read_pass, "build_roster", lambda *a, **k: [])
    monkeypatch.setattr(
        gee.group_em_send_pass,
        "build_send_digest",
        lambda *a, **k: {"entries": []},
    )
    monkeypatch.setattr(
        gee.group_em_baseline,
        "diff_and_persist",
        lambda *a, **k: {"spawned": [], "exited": [], "changed": [], "first_tick": True},
    )
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {
            "claimed": True,
            "holder": "caller-sid-11",
            "already_held": False,
            "superseded_incumbent": None,
            "replaced_holder": {
                "session_id": "dead-incumbent-sid",
                "peer_name": "peer",
                "nominated_at": "2026-08-29T00:00:00Z",
                "nominated_by": "someone",
                "live": False,
                "live_reason": "pid_not_running",
            },
        },
    )

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert result["nomination"]["claimed"] is True
    assert result["nomination"]["already_held"] is False
    assert result["nomination"]["replaced_holder"]["session_id"] == "dead-incumbent-sid"
    assert result["nomination"]["replaced_holder"]["live_reason"] == "pid_not_running"
    assert result["roster"] == []
    assert result["roster_excluded"] == []
    assert result["digest"] == {"entries": []}
    assert result["baseline"]["first_tick"] is True


def test_baseline_leg_writes_under_the_acted_on_repo_root_not_agent_klabauter(tmp_path, monkeypatch):
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: "caller-sid-6")
    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", lambda *a, **k: [])
    monkeypatch.setattr(gee.group_em_read_pass, "build_roster", lambda *a, **k: [])
    monkeypatch.setattr(
        gee.group_em_send_pass,
        "build_send_digest",
        lambda *a, **k: {"entries": []},
    )
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {"claimed": True, "holder": "caller-sid-6", "superseded_incumbent": None},
    )

    agent_klabauter_root = Path(__file__).resolve().parents[3]
    agent_klabauter_store_glob = list(
        (Path(machinery_paths.share_dir(str(agent_klabauter_root), "caller-sid-6"))).glob(
            "group-em-baseline-*.json"
        )
    )
    assert not agent_klabauter_store_glob, "pre-existing stray fixture would corrupt this assertion"

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert result["baseline"] is not None
    assert result.get("baseline_error") is None
    assert result["baseline"]["first_tick"] is True

    target_dir = Path(machinery_paths.share_dir(str(tmp_path), "caller-sid-6"))
    written = list(target_dir.glob("group-em-baseline-*.json"))
    assert len(written) == 1, "baseline snapshot must land under the acted-on repo_root"

    agent_klabauter_store_after = list(
        (Path(machinery_paths.share_dir(str(agent_klabauter_root), "caller-sid-6"))).glob(
            "group-em-baseline-*.json"
        )
    )
    assert not agent_klabauter_store_after, "baseline snapshot must NOT land under the agent-klabauter checkout"


def _group_em_with_teammates(tmp_path, monkeypatch, metas, session_id):
    import json

    home = tmp_path / "home"
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    repo_root = str(tmp_path / "repo")
    Path(repo_root).mkdir(parents=True, exist_ok=True)
    directory = Path(gee.group_em_teammates.subagents_dir(repo_root, session_id))
    directory.mkdir(parents=True, exist_ok=True)
    for index, meta in enumerate(metas):
        (directory / f"agent-astub{index}.meta.json").write_text(
            json.dumps(meta), encoding="utf-8"
        )
    return repo_root


def _stub_legs(monkeypatch, session_id, claimed=True):
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: session_id)
    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", lambda *a, **k: [])
    monkeypatch.setattr(gee.group_em_read_pass, "build_roster", lambda *a, **k: [])
    monkeypatch.setattr(
        gee.group_em_send_pass,
        "build_send_digest",
        lambda *a, **k: {"entries": []},
    )
    monkeypatch.setattr(
        gee.group_em_baseline,
        "diff_and_persist",
        lambda *a, **k: {"spawned": [], "exited": [], "changed": [], "first_tick": True},
    )
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {
            "claimed": claimed,
            "holder": session_id if claimed else "someone-else",
            "already_held": False,
            "superseded_incumbent": None if claimed else {"live_reason": "live"},
        },
    )


def test_teammates_leg_reports_both_agents_present(tmp_path, monkeypatch):
    session_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    _stub_legs(monkeypatch, session_id)
    repo_root = _group_em_with_teammates(
        tmp_path,
        monkeypatch,
        [
            {"agentType": "coordinator:group-em-assistant", "name": "gem-assistant"},
            {"agentType": "general-purpose", "name": "fleet-watch"},
        ],
        session_id,
    )

    result = gee._group_em_enter({"repo_root": repo_root})

    assert result["teammates"]["dispatch_required"] is False
    assert result["teammates"]["missing"] == []
    assert "teammates_error" not in result


def test_teammates_leg_reports_a_group_em_holding_neither_agent(tmp_path, monkeypatch):
    session_id = "aaaaaaaa-bbbb-cccc-dddd-ffffffffffff"
    _stub_legs(monkeypatch, session_id)
    repo_root = _group_em_with_teammates(
        tmp_path, monkeypatch, [{"agentType": "coordinator:staff-eng"}], session_id
    )

    result = gee._group_em_enter({"repo_root": repo_root})

    assert result["teammates"]["dispatch_required"] is True
    assert result["teammates"]["missing"] == ["fleet_watch", "group_em_assistant"]
    assert result["teammates"]["agents"]["fleet_watch"]["present"] is False
    assert result["teammates"]["agents"]["group_em_assistant"]["present"] is False


def test_teammates_leg_reports_the_watcher_missing_on_its_own(tmp_path, monkeypatch):
    session_id = "aaaaaaaa-bbbb-cccc-dddd-999999999999"
    _stub_legs(monkeypatch, session_id)
    repo_root = _group_em_with_teammates(
        tmp_path,
        monkeypatch,
        [{"agentType": "coordinator:group-em-assistant", "name": "gem-assistant"}],
        session_id,
    )

    result = gee._group_em_enter({"repo_root": repo_root})

    assert result["teammates"]["missing"] == ["fleet_watch"]
    assert result["teammates"]["agents"]["group_em_assistant"]["present"] is True


def test_teammates_absent_entirely_on_a_refused_group_em(tmp_path, monkeypatch):
    session_id = "aaaaaaaa-bbbb-cccc-dddd-777777777777"
    _stub_legs(monkeypatch, session_id, claimed=False)

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert "teammates" not in result
    assert "teammates_error" not in result


def test_teammates_leg_reports_could_not_establish_when_unreadable(tmp_path, monkeypatch):
    session_id = "aaaaaaaa-bbbb-cccc-dddd-c8c8c8c8c8c8"
    _stub_legs(monkeypatch, session_id)

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert result["teammates"] is not None
    assert result["teammates"]["unreadable"] is True
    assert result["teammates"]["agents"]["group_em_assistant"]["present"] is False
    assert result["teammates"]["agents"]["group_em_assistant"]["dispatch_records"] == []


def test_teammates_leg_degrades_without_taking_the_others(tmp_path, monkeypatch):
    session_id = "aaaaaaaa-bbbb-cccc-dddd-888888888888"
    _stub_legs(monkeypatch, session_id)

    def _boom(*_a, **_k):
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(gee.group_em_teammates, "presence", _boom)

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert result["teammates"] is None
    assert result["teammates_error"] == "RuntimeError: probe exploded"
    assert result["roster"] == []
    assert result["roster_excluded"] == []
    assert result["digest"] == {"entries": []}
    assert result.get("as_of")


def test_watch_liveness_reports_absent_when_nothing_ever_stamped(tmp_path, monkeypatch):
    session_id = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
    _stub_legs(monkeypatch, session_id)
    repo_root = _group_em_with_teammates(
        tmp_path,
        monkeypatch,
        [
            {"agentType": "coordinator:group-em-assistant", "name": "gem-assistant"},
            {"agentType": "general-purpose", "name": "fleet-watch"},
        ],
        session_id,
    )

    monkeypatch.setattr(gee, "_stamp_entry_heartbeat", lambda *a, **k: None)

    result = gee._group_em_enter({"repo_root": repo_root})

    assert result["teammates"]["dispatch_required"] is False
    assert result["watch_liveness"]["verdict"] == "absent"
    assert "group-em-watch" in result["watch_liveness"]["remedy"]
    assert "watch_liveness_error" not in result


def test_watch_liveness_reports_armed_on_a_fresh_stamp(tmp_path, monkeypatch):
    session_id = "aaaaaaaa-bbbb-cccc-dddd-222222222222"
    _stub_legs(monkeypatch, session_id)
    repo_root = _group_em_with_teammates(tmp_path, monkeypatch, [], session_id)
    gee.group_em_watch_heartbeat.stamp(
        repo_root,
        holder_session_id=session_id,
        declinations=[],
        interval_seconds=1380.0,
        writer_session_id=session_id,
    )

    result = gee._group_em_enter({"repo_root": repo_root})

    assert result["watch_liveness"]["verdict"] == "armed"
    assert result["watch_liveness"]["holder_session_id"] == session_id
    assert "remedy" not in result["watch_liveness"]


def test_watch_liveness_reports_stale_past_the_deadline_the_tick_set_itself(tmp_path, monkeypatch):
    session_id = "aaaaaaaa-bbbb-cccc-dddd-333333333333"
    _stub_legs(monkeypatch, session_id)
    repo_root = _group_em_with_teammates(tmp_path, monkeypatch, [], session_id)
    gee.group_em_watch_heartbeat.stamp(
        repo_root,
        holder_session_id=session_id,
        declinations=[],
        interval_seconds=5.0,
        writer_session_id=session_id,
        now_epoch=time.time() - 3600,
    )

    result = gee._group_em_enter({"repo_root": repo_root})

    assert result["watch_liveness"]["verdict"] == "stale"
    assert result["watch_liveness"]["seconds_overdue"] > 0


def test_roster_considered_separates_looked_from_found(tmp_path, monkeypatch):
    """An EMPTY roster over a POPULATED enumeration is not a quiet fleet.

    The defect this closes (measured 2026-09-01, 11 peers enumerated / 2 kept):
    `roster` is candidates UNION unclassifiable, so a consumer reading its
    length as the peer population reports a busy repo as empty. The count of
    what was classified has to be in the payload, or the two states are
    indistinguishable from it.
    """
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: "caller-sid-rc")
    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", lambda *a, **k: [
        {"sessionId": "peer-a", "cwd": str(tmp_path), "status": "busy"},
        {"sessionId": "peer-b", "cwd": str(tmp_path), "status": "busy"},
        {"sessionId": "peer-c", "cwd": str(tmp_path), "status": "idle"},
    ])
    monkeypatch.setattr(gee.group_em_read_pass, "build_roster", lambda *a, **k: [])
    monkeypatch.setattr(
        gee.group_em_send_pass,
        "build_send_digest",
        lambda *a, **k: {"entries": []},
    )
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {"claimed": True, "holder": "caller-sid-rc", "superseded_incumbent": None},
    )
    monkeypatch.setattr(
        gee.group_em_baseline,
        "diff_and_persist",
        lambda *a, **k: {"spawned": [], "exited": [], "changed": [], "first_tick": True},
    )

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert result["roster"] == []
    assert result["roster_excluded"] == []
    assert result["roster_considered"] == 3


def test_roster_considered_survives_a_raising_roster_leg(tmp_path, monkeypatch):
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: "caller-sid-rc2")
    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", lambda *a, **k: [
        {"sessionId": "peer-a", "cwd": str(tmp_path), "status": "busy"},
    ])

    def _boom(*a, **k):
        raise RuntimeError("roster leg blew up")

    monkeypatch.setattr(gee.group_em_read_pass, "build_roster", _boom)
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {"claimed": True, "holder": "caller-sid-rc2", "superseded_incumbent": None},
    )
    monkeypatch.setattr(
        gee.group_em_baseline,
        "diff_and_persist",
        lambda *a, **k: {"spawned": [], "exited": [], "changed": [], "first_tick": True},
    )

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert result["roster"] is None
    assert "roster_error" in result
    assert result["roster_excluded"] is None
    assert result["roster_excluded_error"] == result["roster_error"]
    assert result["roster_considered"] == 1


def test_roster_considered_is_absent_on_a_refused_group_em(tmp_path, monkeypatch):
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: "caller-sid-rc3")
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {
            "claimed": False,
            "superseded_incumbent": {"session_id": "other", "live_reason": "live"},
        },
    )

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert "roster_considered" not in result
    assert "roster" not in result
    assert "roster_excluded" not in result


def test_roster_excluded_is_the_strict_complement_of_the_admitted_population(tmp_path, monkeypatch):
    """AC 3/5: a peer weighed and dropped (plain PRODUCING/UNKNOWN, none of
    `candidate`/`unclassifiable`/`contradicted`) lands in `roster_excluded`,
    never `roster` -- while `candidate`/`unclassifiable`/`contradicted` rows
    stay in `roster` (AC 6's own population, and the C4 close that keeps
    `contradicted` INSIDE `roster`)."""
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: "caller-sid-rx1")
    classified = [
        {"session_id": "peer-candidate", "state": "PAUSED", "candidate": True,
         "unclassifiable": False, "contradicted": False, "reason": "tail-paused"},
        {"session_id": "peer-unclassifiable", "state": "UNKNOWN", "candidate": False,
         "unclassifiable": True, "contradicted": False, "reason": "stale-producing-unresolved"},
        {"session_id": "peer-contradicted", "state": "PAUSED", "candidate": False,
         "unclassifiable": False, "contradicted": True, "reason": "live-busy-contradicts-paused"},
        {"session_id": "peer-excluded", "state": "PRODUCING", "candidate": False,
         "unclassifiable": False, "contradicted": False, "reason": "status-busy"},
    ]
    monkeypatch.setattr(gee.group_em_read_pass, "build_roster", lambda *a, **k: classified)
    monkeypatch.setattr(
        gee.group_em_read_pass,
        "fetch_live_agents",
        lambda *a, **k: [{"sessionId": v["session_id"], "cwd": str(tmp_path), "status": "idle"} for v in classified],
    )
    monkeypatch.setattr(
        gee.group_em_send_pass,
        "build_send_digest",
        lambda *a, **k: {"entries": []},
    )
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {"claimed": True, "holder": "caller-sid-rx1", "superseded_incumbent": None},
    )
    monkeypatch.setattr(
        gee.group_em_baseline,
        "diff_and_persist",
        lambda *a, **k: {"spawned": [], "exited": [], "changed": [], "first_tick": True},
    )

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    roster_ids = {v["session_id"] for v in result["roster"]}
    excluded_ids = {v["session_id"] for v in result["roster_excluded"]}
    assert roster_ids == {"peer-candidate", "peer-unclassifiable", "peer-contradicted"}
    assert excluded_ids == {"peer-excluded"}
    assert len(result["roster"]) + len(result["roster_excluded"]) == result["roster_considered"]
    assert result["roster_excluded"][0]["reason"] == "status-busy"


def test_roster_excluded_absent_on_a_refused_group_em(tmp_path, monkeypatch):
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: "caller-sid-rx2")
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {
            "claimed": False,
            "superseded_incumbent": {"session_id": "other", "live_reason": "live"},
        },
    )

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert "roster_excluded" not in result
    assert "roster_excluded_error" not in result


def test_shared_roster_call_feeds_both_roster_and_digest_admitted_population(tmp_path, monkeypatch):
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: "caller-sid-rx3")
    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", lambda *a, **k: [])
    classified = [
        {"session_id": "peer-candidate", "state": "PAUSED", "candidate": True,
         "unclassifiable": False, "contradicted": False, "reason": "tail-paused"},
        {"session_id": "peer-excluded", "state": "PRODUCING", "candidate": False,
         "unclassifiable": False, "contradicted": False, "reason": "status-busy"},
    ]
    monkeypatch.setattr(gee.group_em_read_pass, "build_roster", lambda *a, **k: classified)

    digest_calls: list = []
    monkeypatch.setattr(
        gee.group_em_send_pass,
        "build_send_digest",
        lambda repo_root, roster, session_id: digest_calls.append(roster)
        or {"entries": []},
    )
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {"claimed": True, "holder": "caller-sid-rx3", "superseded_incumbent": None},
    )
    monkeypatch.setattr(
        gee.group_em_baseline,
        "diff_and_persist",
        lambda *a, **k: {"spawned": [], "exited": [], "changed": [], "first_tick": True},
    )

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert len(digest_calls) == 1
    assert digest_calls[0] == result["roster"]
    assert digest_calls[0] == [classified[0]]


def test_one_shared_build_roster_call_per_invocation(tmp_path, monkeypatch):
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: "caller-sid-rx4")
    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", lambda *a, **k: [])
    call_count = {"n": 0}

    def _build_roster(*a, **k):
        call_count["n"] += 1
        return []

    monkeypatch.setattr(gee.group_em_read_pass, "build_roster", _build_roster)
    monkeypatch.setattr(
        gee.group_em_send_pass,
        "build_send_digest",
        lambda *a, **k: {"entries": []},
    )
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {"claimed": True, "holder": "caller-sid-rx4", "superseded_incumbent": None},
    )
    monkeypatch.setattr(
        gee.group_em_baseline,
        "diff_and_persist",
        lambda *a, **k: {"spawned": [], "exited": [], "changed": [], "first_tick": True},
    )

    gee._group_em_enter({"repo_root": str(tmp_path)})

    assert call_count["n"] == 1


def test_classify_peer_runs_exactly_once_per_peer_per_invocation(tmp_path, monkeypatch):
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: "caller-sid-rx5")
    agents = [
        {"sessionId": "peer-a", "cwd": str(tmp_path), "status": "busy", "name": "a"},
        {"sessionId": "peer-b", "cwd": str(tmp_path), "status": "busy", "name": "b"},
        {"sessionId": "peer-c", "cwd": str(tmp_path), "status": "busy", "name": "c"},
    ]
    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", lambda *a, **k: agents)

    calls: list = []
    real_classify_peer = gee.group_em_read_pass.classify_peer

    def _counting_classify_peer(*args, **kwargs):
        calls.append(args[1].get("sessionId") if len(args) > 1 else kwargs.get("peer", {}).get("sessionId"))
        return real_classify_peer(*args, **kwargs)

    monkeypatch.setattr(gee.group_em_read_pass, "classify_peer", _counting_classify_peer)
    monkeypatch.setattr(
        gee.group_em_send_pass,
        "build_send_digest",
        lambda *a, **k: {"entries": []},
    )
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {"claimed": True, "holder": "caller-sid-rx5", "superseded_incumbent": None},
    )
    monkeypatch.setattr(
        gee.group_em_baseline,
        "diff_and_persist",
        lambda *a, **k: {"spawned": [], "exited": [], "changed": [], "first_tick": True},
    )

    gee._group_em_enter({"repo_root": str(tmp_path)})

    assert sorted(calls) == ["peer-a", "peer-b", "peer-c"]


def test_entry_drains_every_peer_intake_before_the_digest(monkeypatch):
    """An idle peer never Stops again to fold its own obligations-inbound rows,
    so entry folds them before the digest ranks on them."""
    from coordinator_core.ops import group_em_enter as op

    order = []
    monkeypatch.setattr(op.next_move_ledger, "drain_all_intakes", lambda root: order.append(("drain", root)))
    monkeypatch.setattr(
        op.group_em_send_pass, "build_send_digest",
        lambda root, roster, sid: order.append(("digest", root)) or {"entries": []},
    )
    digest, err = op._run_digest("R", [], "sid")
    assert err is None and order == [("drain", "R"), ("digest", "R")]


def test_a_failing_intake_drain_never_blocks_entry(monkeypatch):
    from coordinator_core.ops import group_em_enter as op

    def boom(root):
        raise OSError("ledger unreachable")

    monkeypatch.setattr(op.next_move_ledger, "drain_all_intakes", boom)
    monkeypatch.setattr(op.group_em_send_pass, "build_send_digest", lambda *a: {"entries": []})
    assert op._run_digest("R", [], "sid") == ({"entries": []}, None)


def _arm_entry(monkeypatch, sid, claimed):
    monkeypatch.setattr(gee.group_em_read_pass, "caller_session_id", lambda: sid)
    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", lambda *a, **k: [])
    monkeypatch.setattr(gee.group_em_read_pass, "build_roster", lambda *a, **k: [])
    monkeypatch.setattr(
        gee.group_em_send_pass,
        "build_send_digest",
        lambda *a, **k: {
            "entries": [],
            "suppressed": [{"session_id": "peer-1", "why": "cooldown", "reason": "armed"}],
        },
    )
    monkeypatch.setattr(
        gee.group_em_baseline,
        "diff_and_persist",
        lambda *a, **k: {"spawned": [], "exited": [], "changed": [], "first_tick": True},
    )
    monkeypatch.setattr(
        gee.group_em_nomination,
        "claim",
        lambda *a, **k: {
            "claimed": claimed,
            "holder": sid if claimed else "incumbent-sid",
            "already_held": False,
            "superseded_incumbent": None,
        },
    )


def test_claimed_entry_stamps_the_watch_heartbeat(tmp_path, monkeypatch):
    _arm_entry(monkeypatch, "caller-sid-hb1", claimed=True)

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    record = gee.group_em_watch_heartbeat._read_record(
        gee.group_em_watch_heartbeat.watch_path(str(tmp_path))
    )
    assert record is not None
    assert record["holder_session_id"] == "caller-sid-hb1"
    assert record["tick_source"] == "entry"
    assert record["declinations"] == [
        {"session_id": "peer-1", "gate": "cooldown", "reason": "armed"}
    ]
    assert "heartbeat_error" not in result
    assert result["watch_liveness"]["verdict"] == "armed"


def test_refused_entry_does_not_stamp_the_watch_heartbeat(tmp_path, monkeypatch):
    _arm_entry(monkeypatch, "caller-sid-hb2", claimed=False)

    gee._group_em_enter({"repo_root": str(tmp_path)})

    assert not Path(gee.group_em_watch_heartbeat.watch_path(str(tmp_path))).exists()


def test_stamp_failure_does_not_block_entry(tmp_path, monkeypatch):
    _arm_entry(monkeypatch, "caller-sid-hb3", claimed=True)

    def _boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(gee.group_em_watch_heartbeat, "stamp", _boom)

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert result["nomination"]["claimed"] is True
    assert result["roster"] == []
    assert result["baseline"]["first_tick"] is True
    assert result["heartbeat_error"] == "OSError: disk full"


def test_standing_leg_carries_takeover_and_the_exact_shape(tmp_path, monkeypatch):
    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", lambda *a, **k: [])
    monkeypatch.setattr(gee.group_em_read_pass, "build_roster", lambda *a, **k: [])
    monkeypatch.setattr(
        gee.group_em_send_pass, "build_send_digest", lambda *a, **k: {"entries": []}
    )
    verdict = {
        "claimed": True, "holder": "sid-new", "already_held": False,
        "superseded_incumbent": None, "replaced_holder": None,
        "displaced_holder": "sid-old", "displaced_holder_live": True,
    }
    monkeypatch.setattr(gee.group_em_nomination, "claim", lambda *a, **k: verdict)
    monkeypatch.setattr(
        gee.group_em_baseline, "diff_and_persist",
        lambda *a, **k: {"spawned": [], "exited": [], "changed": [], "first_tick": True},
    )

    standing = gee._group_em_enter(
        {"repo_root": str(tmp_path), "caller_session_id": "sid-new"}
    )["standing"]

    assert set(standing) == {
        "claimed", "message", "session_id", "record", "source",
        "displaced_holder", "displaced_holder_live",
    }
    assert standing["claimed"] is True and standing["source"] == "engine"
    assert standing["session_id"] == "sid-new" and standing["record"] == verdict
    assert standing["displaced_holder"] == "sid-old"
    assert standing["displaced_holder_live"] is True
    assert "sid-old" in standing["message"]


def test_unclaimed_standing_names_no_pm_decision(tmp_path, monkeypatch):
    monkeypatch.setattr(gee.group_em_nomination, "claim", lambda *a, **k: {"claimed": False})
    result = gee._group_em_enter({"repo_root": str(tmp_path), "caller_session_id": "s"})
    assert result["standing"]["claimed"] is False
    assert "needs_pm_decision" not in result["standing"]


def test_digest_drops_gate_declaration_required(tmp_path, monkeypatch):
    monkeypatch.setattr(
        gee.group_em_send_pass,
        "build_send_digest",
        lambda *a, **k: {"entries": [], "gate_declaration_required": True},
    )
    digest, error = gee._run_digest(str(tmp_path), [], "sid")
    assert error is None
    assert digest == {"entries": []}


def test_codex_entry_shares_box_snapshot_between_peers_and_teammates(tmp_path, monkeypatch):
    sid = "aaaaaaaa-bbbb-cccc-dddd-123456789abc"
    build_roster = gee.group_em_read_pass.build_roster
    _stub_legs(monkeypatch, sid)
    calls = []
    peer_sid = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
    other_root = str(tmp_path / "other-repo")
    inventory = [
        {"sessionId": sid, "provider": "codex", "role": "em", "cwd": str(tmp_path)},
        {"sessionId": peer_sid, "provider": "codex", "role": "em", "cwd": other_root,
         "status": "busy", "name": "peer"},
        {"sessionId": "watch-id", "provider": "codex", "role": "worker_leg",
         "parentSessionId": sid, "cwd": other_root, "name": "fleet-watch"},
        {"sessionId": "assistant-id", "provider": "codex", "role": "worker_leg",
         "parentSessionId": sid, "cwd": other_root, "name": "gem-assistant"},
        {"sessionId": "orphan-id", "provider": "codex", "role": "subagent",
         "cwd": other_root, "name": "gem-assistant"},
        {"sessionId": "codex:run-id", "provider": "codex", "role": "worker_leg",
         "cwd": other_root, "name": "codex-exec"},
    ]

    def fetch(*_args, box_wide=False, **_kwargs):
        calls.append(box_wide)
        return inventory if box_wide else inventory[:1]

    monkeypatch.setattr(gee.group_em_read_pass, "fetch_live_agents", fetch)
    monkeypatch.setattr(gee.group_em_read_pass, "build_roster", build_roster)
    monkeypatch.setattr(gee, "_stamp_entry_heartbeat", lambda *a, **k: None)

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert calls == [True]
    assert result["roster_considered"] == 1
    assert [row["session_id"] for row in result["roster"] + result["roster_excluded"]] == [peer_sid]
    assert result["teammates"]["missing"] == []
    assert result["watch_liveness"]["verdict"] == "absent"


CALLER = "aaaaaaaa-bbbb-cccc-dddd-000000000001"
LOCAL_HOLDER = "aaaaaaaa-bbbb-cccc-dddd-000000000002"
REMOTE_HOLDER = "aaaaaaaa-bbbb-cccc-dddd-000000000003"


def _notice_env(monkeypatch, tmp_path, claim, local_send=None, remote_send=None):
    """Stub entry down to the release-notice leg; return (local_calls, remote_calls, log_path)."""
    _stub_legs(monkeypatch, CALLER)
    monkeypatch.setattr(gee, "_stamp_entry_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(gee.group_em_nomination, "claim", lambda *a, **k: claim)
    log_path = tmp_path / "send-log.jsonl"
    monkeypatch.setattr(gee.group_em_send_pass, "send_log_path", lambda *a, **k: str(log_path))
    monkeypatch.setattr(gee.group_em_box_registry, "local_box_id", lambda *a, **k: "box-a")
    monkeypatch.setattr(
        gee.group_em_box_registry, "read_boxes", lambda *a, **k: [{"box_id": "box-b"}]
    )
    local_calls: list[dict] = []
    remote_calls: list[tuple] = []

    from coordinator_core.ops import group_em_box_federation

    def _local(params, repo_root=None):
        local_calls.append(params)
        return (local_send or (lambda p: {"sent": True, "box_id": "box-a", "handoff": "mailbox"}))(params)

    def _remote(box, sid, text, **kwargs):
        remote_calls.append((box, sid, text, kwargs))
        return (remote_send or (lambda *a: {"ok": True, "reply": {"sent": True}}))(box, sid, text)

    monkeypatch.setattr(group_em_box_federation, "_groupem_box_send", _local)
    monkeypatch.setattr(gee.group_em_box_transport, "send", _remote)
    return local_calls, remote_calls, log_path


def _join_remote_sends():
    for thread in list(gee._remote_send_threads):
        thread.join(5)


def _log_rows(log_path):
    import json

    if not log_path.exists():
        return []
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]


def _claim(displaced=None, others=None, already_held=False, claimed=True):
    claim = {
        "claimed": claimed,
        "holder": CALLER,
        "already_held": already_held,
        "superseded_incumbent": None,
        "replaced_holder": None,
    }
    if displaced is not None:
        claim["displaced_holder"] = displaced["session_id"]
        claim["displaced_holder_live"] = displaced["live"]
        claim["displaced"] = displaced
    if others is not None:
        claim["displaced_others"] = others
    return claim


def test_local_live_holder_gets_release_notice_reported_beside_displaced_holder(tmp_path, monkeypatch):
    row = {"session_id": LOCAL_HOLDER, "box_id": "box-a", "live": True}
    local_calls, remote_calls, log_path = _notice_env(monkeypatch, tmp_path, _claim(row))

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert result["standing"]["displaced_holder"] == LOCAL_HOLDER
    notice = result["standing"]["displaced_holder_notice"]
    assert notice["status"] == "delivered"
    assert notice["session_id"] == LOCAL_HOLDER
    assert [c["to_session"] for c in local_calls] == [LOCAL_HOLDER]
    assert local_calls[0]["local"] is True
    assert "Release your watch" in local_calls[0]["text"]
    assert CALLER in local_calls[0]["text"]
    assert remote_calls == []
    assert _log_rows(log_path) == []


def test_failed_local_send_is_owed_never_delivered(tmp_path, monkeypatch):
    row = {"session_id": LOCAL_HOLDER, "box_id": "box-a", "live": True}
    _notice_env(
        monkeypatch, tmp_path, _claim(row),
        local_send=lambda p: {"sent": False, "reason": "write_failed:OSError:disk"},
    )

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    notice = result["standing"]["displaced_holder_notice"]
    assert notice["status"] == "owed"
    assert notice["reason"] == "write_failed:OSError:disk"


def test_remote_live_holder_is_queued_and_outcome_lands_in_send_log(tmp_path, monkeypatch):
    row = {"session_id": REMOTE_HOLDER, "box_id": "box-b", "live": True}
    local_calls, remote_calls, log_path = _notice_env(monkeypatch, tmp_path, _claim(row))

    result = gee._group_em_enter({"repo_root": str(tmp_path)})
    _join_remote_sends()

    notice = result["standing"]["displaced_holder_notice"]
    assert notice == {"session_id": REMOTE_HOLDER, "box_id": "box-b", "status": "queued"}
    assert local_calls == []
    box, sid, text, kwargs = remote_calls[0]
    assert box == {"box_id": "box-b"} and sid == REMOTE_HOLDER
    assert "Release your watch" in text
    assert (kwargs["from_session"], kwargs["from_box"]) == (CALLER, "box-a")
    (logged,) = _log_rows(log_path)
    assert logged["outcome"] == "release_notice"
    assert (logged["to_session"], logged["box_id"], logged["status"]) == (REMOTE_HOLDER, "box-b", "delivered")


@pytest.mark.parametrize(
    "remote_send",
    [
        lambda *a: {"ok": False, "reason": "ssh_timeout"},
        lambda *a: {"ok": True, "reply": {"sent": False, "reason": "unknown_box"}},
        lambda *a: (_ for _ in ()).throw(RuntimeError("boom")),
    ],
)
def test_failed_remote_send_is_logged_owed_and_reply_still_says_queued(tmp_path, monkeypatch, remote_send):
    row = {"session_id": REMOTE_HOLDER, "box_id": "box-b", "live": True}
    _, _, log_path = _notice_env(monkeypatch, tmp_path, _claim(row), remote_send=remote_send)

    result = gee._group_em_enter({"repo_root": str(tmp_path)})
    _join_remote_sends()

    assert result["standing"]["displaced_holder_notice"]["status"] == "queued"
    (logged,) = _log_rows(log_path)
    assert logged["status"] == "owed"
    assert logged["reason"]


@pytest.mark.deliberate_wall_clock(reason="the remote send stands still; the reply must not wait for it")
def test_stalled_remote_send_does_not_delay_the_reply(tmp_path, monkeypatch):
    import threading

    release = threading.Event()
    row = {"session_id": REMOTE_HOLDER, "box_id": "box-b", "live": True}

    def _stalled(box, sid, text):
        release.wait(10)
        return {"ok": True, "reply": {"sent": True}}

    _, remote_calls, log_path = _notice_env(monkeypatch, tmp_path, _claim(row), remote_send=_stalled)
    started = time.monotonic()
    try:
        result = gee._group_em_enter({"repo_root": str(tmp_path)})
        elapsed = time.monotonic() - started
        assert result["standing"]["displaced_holder_notice"]["status"] == "queued"
        assert elapsed < 2.0
        assert _log_rows(log_path) == []
    finally:
        release.set()
        _join_remote_sends()
    assert [r["status"] for r in _log_rows(log_path)] == ["delivered"]


def test_unknown_remote_box_is_owed_without_a_send(tmp_path, monkeypatch):
    row = {"session_id": REMOTE_HOLDER, "box_id": "box-z", "live": True}
    _, remote_calls, _ = _notice_env(monkeypatch, tmp_path, _claim(row))

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    notice = result["standing"]["displaced_holder_notice"]
    assert (notice["status"], notice["reason"]) == ("owed", "unknown_box")
    assert remote_calls == []


def test_displaced_others_each_get_a_notice_by_box(tmp_path, monkeypatch):
    remote = {"session_id": REMOTE_HOLDER, "box_id": "box-b", "live": True}
    local = {"session_id": LOCAL_HOLDER, "box_id": "box-a", "live": True}
    dead = {"session_id": "aaaaaaaa-bbbb-cccc-dddd-000000000004", "box_id": "box-a", "live": False}
    local_calls, remote_calls, log_path = _notice_env(
        monkeypatch, tmp_path, _claim(remote, others=[local, dead])
    )

    result = gee._group_em_enter({"repo_root": str(tmp_path)})
    _join_remote_sends()

    standing = result["standing"]
    assert standing["displaced_holder_notice"]["status"] == "queued"
    assert [n["session_id"] for n in standing["displaced_others_notices"]] == [LOCAL_HOLDER]
    assert standing["displaced_others_notices"][0]["status"] == "delivered"
    assert [c["to_session"] for c in local_calls] == [LOCAL_HOLDER]
    assert [c[1] for c in remote_calls] == [REMOTE_HOLDER]
    assert len(_log_rows(log_path)) == 1


@pytest.mark.parametrize(
    "claim",
    [
        _claim({"session_id": LOCAL_HOLDER, "box_id": "box-a", "live": False}),
        _claim(already_held=True),
        _claim(),
        _claim(claimed=False),
    ],
)
def test_no_notice_without_a_live_displaced_holder(tmp_path, monkeypatch, claim):
    local_calls, remote_calls, _ = _notice_env(monkeypatch, tmp_path, claim)

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert local_calls == [] and remote_calls == []
    assert "displaced_holder_notice" not in result["standing"]


def test_row_without_box_id_is_delivered_locally(tmp_path, monkeypatch):
    local_calls, _, _ = _notice_env(
        monkeypatch, tmp_path, _claim({"session_id": LOCAL_HOLDER, "live": True})
    )

    result = gee._group_em_enter({"repo_root": str(tmp_path)})

    assert result["standing"]["displaced_holder_notice"]["status"] == "delivered"
    assert [c["to_session"] for c in local_calls] == [LOCAL_HOLDER]
