"""
coordinator_core.ops.tests.test_group_em_standing_op -- veneer tests for
"groupem.standing" (registration, read-only behaviour, degrade-never-raise).

Spec: docs/plans/2026-10-01-groupem-standing-op.md (C1).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from coordinator_core import ipc
from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
from coordinator_core.group_em import nomination, watch_heartbeat
from coordinator_core.op_scopes import OP_KEY_SCOPE
from coordinator_core.ops import _registry_map
from coordinator_core.ops import group_em_standing as ges
import pytest


def test_registration_quad() -> None:
    assert ipc._REGISTRY.get("groupem.standing") is not None
    assert _registry_map.OP_MODULE_MAP["groupem.standing"] == "coordinator_core.ops.group_em_standing"
    assert OP_KEY_SCOPE["groupem.standing"] == "none"
    assert OP_CLASSIFICATION["groupem.standing"] is OpClass.COMPUTE_ONLY


def test_read_only_over_fixture_record_and_heartbeat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setattr(
        nomination, "is_live", lambda record: nomination.LivenessResult(True, "live")
    )
    monkeypatch.setattr(
        nomination, "entry_status", lambda record, *a, **k: {"status": "verified"}
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    repo_root = str(repo.resolve())

    record_path = nomination._record_path(repo_root)
    nomination._write_json_atomic(
        record_path, {"repo_root": repo_root, "session_id": "sid-holder"}
    )
    hb_path = Path(watch_heartbeat.watch_path(repo_root))
    hb_path.parent.mkdir(parents=True, exist_ok=True)
    hb_path.write_text(json.dumps({"holder_session_id": "sid-holder"}), encoding="utf-8")

    before = {
        p: (p.read_bytes(), os.stat(p).st_mtime_ns) for p in (record_path, hb_path)
    }
    result = ges._groupem_standing({"repo_root": repo_root, "peer": "sid-holder"})

    assert result["nomination"]["standing"] == "live"
    assert result["nomination"]["live"] is True
    assert "watch_liveness" in result
    after = {p: (p.read_bytes(), os.stat(p).st_mtime_ns) for p in (record_path, hb_path)}
    assert after == before


def test_no_peer_uses_who(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}
    monkeypatch.setattr(ges.nomination, "who", lambda root: seen.setdefault("who", root) and None)
    monkeypatch.setattr(ges.nomination, "identify", lambda root: {"state": "vacant"})
    monkeypatch.setattr(ges.watch_heartbeat, "read_liveness", lambda root, now: {"verdict": "absent"})
    result = ges._groupem_standing({"repo_root": str(tmp_path)})
    assert seen["who"] == str(tmp_path)
    assert result == {
        "nomination": None,
        "identity": {"state": "vacant", "box_id": None, "nominated_at": None, "entry_status": None},
        "watch_liveness": {"verdict": "absent"},
    }


def _identity_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: dict, status: str) -> str:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(nomination, "is_live", lambda r: nomination.LivenessResult(True, "live"))
    monkeypatch.setattr(nomination, "entry_status", lambda r, *a, **k: {"status": status})
    repo = tmp_path / "repo"
    repo.mkdir()
    repo_root = str(repo.resolve())
    nomination._write_json_atomic(
        nomination._record_path(repo_root), {"repo_root": repo_root, "session_id": "sid-holder", **record}
    )
    return repo_root


def test_identity_carries_box_id_nominated_at_and_entry_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = _identity_fixture(
        tmp_path, monkeypatch, {"nominated_at": "2026-11-30T10:00:00Z", "box_id": "box-far"}, "verified"
    )
    identity = ges._groupem_standing({"repo_root": repo_root})["identity"]
    assert identity["state"] == "live"
    assert (identity["box_id"], identity["nominated_at"], identity["entry_status"]) == (
        "box-far", "2026-11-30T10:00:00Z", "verified",
    )


def test_identity_box_id_defaults_to_this_box_and_pending_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = _identity_fixture(tmp_path, monkeypatch, {"nominated_at": "2026-11-30T10:00:00Z"}, "pending")
    identity = ges._groupem_standing({"repo_root": repo_root})["identity"]
    assert identity["state"] == "pending"
    assert identity["box_id"] == ges.box_registry.local_box_id()
    assert identity["entry_status"] == "pending"


def test_identity_of_a_fleet_holder_carries_the_holders_box_and_is_never_verified_here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    group_em = tmp_path / "settings" / "state" / "group-em"
    nomination.remote_roster._write_snapshot(
        group_em, "box-win", True,
        [{"session_id": "sid-far", "name": "group-em-56", "cwd": "/x", "status": "busy", "address": "a"}],
        1_800_000_000.0,
    )
    monkeypatch.setattr(nomination.time, "time", lambda: 1_800_000_000.0)
    repo = tmp_path / "repo"
    repo.mkdir()
    identity = ges._groupem_standing({"repo_root": str(repo)})["identity"]
    assert identity["state"] == "live" and identity["source"] == "fleet"
    assert identity["holder"]["session_id"] == "sid-far" and identity["holder"]["name"] == "group-em-56"
    assert identity["box_id"] == "box-win"
    assert identity["nominated_at"] is None and identity["entry_status"] not in (None, "verified")


def test_identity_unknown_when_the_fleet_cannot_be_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))

    def broken(*a, **k):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(nomination.remote_roster, "read_snapshot", broken)
    identity = ges._groupem_standing({"repo_root": str(tmp_path)})["identity"]
    assert identity["state"] == "unknown" and identity["box_id"] is None


def test_identity_leg_stays_read_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_root = _identity_fixture(tmp_path, monkeypatch, {"nominated_at": "2026-11-30T10:00:00Z"}, "verified")
    path = nomination._record_path(repo_root)
    before = (path.read_bytes(), os.stat(path).st_mtime_ns)
    ges._groupem_standing({"repo_root": repo_root})
    assert (path.read_bytes(), os.stat(path).st_mtime_ns) == before


def test_raising_legs_degrade_without_raising(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(ges.nomination, "who", _boom)
    monkeypatch.setattr(ges.watch_heartbeat, "read_liveness", _boom)
    result = ges._groupem_standing({"repo_root": str(tmp_path)})
    assert result["nomination"] is None
    assert result["watch_liveness"] is None
    assert result["nomination_error"] == "RuntimeError: boom"
    assert result["watch_liveness_error"] == "RuntimeError: boom"
