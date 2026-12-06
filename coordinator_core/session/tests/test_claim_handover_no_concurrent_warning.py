"""cs_claim prints no concurrent-pickup warning for a handover the claim grant
already granted, names session recency for a recency-live holder, and still
warns for a truly concurrent live holder."""

import json
from pathlib import Path

import pytest

from coordinator_core.session import claims, core
from coordinator_core.tests.git_seed import seeded_repo

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

BASENAME = "2026-12-01_000000_handover-fixture.md"
HOLDER = "01a2319b-a30f-7a43-a818-c99de536e249"


def _setup(tmp_path, monkeypatch, authoring_session):
    repo = seeded_repo(tmp_path, readme="x")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "me-sid")
    for var in ("CLAUDE_SESSION_ID", "MUSE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    hdir = Path(repo) / "state" / "handoffs"
    hdir.mkdir(parents=True, exist_ok=True)
    (hdir / BASENAME).write_text(
        "---\n"
        "title: t\n"
        "created: 2026-12-01\n"
        "branch: work/t/2026-12-01\n"
        "predecessor: none\n"
        "category: infra\n"
        "summary: fixture\n"
        "status: ready\n"
        "deployment_state: in_flight\n"
        f"authoring_session: {authoring_session}\n"
        "---\n"
        "body\n",
        encoding="utf-8",
    )
    sessions = Path(repo) / ".coordinator-local" / "coordinator-sessions"
    sdir = sessions / HOLDER
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "meta.json").write_text(
        json.dumps({"pid": "219918", "last_activity": core.now_iso()}) + "\n",
        encoding="utf-8",
    )
    cdir = sessions / "handoff-claims" / BASENAME
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / "session_id").write_text(HOLDER)
    (cdir / "pid").write_text("219918")
    (cdir / "claimed_at").write_text(core.now_iso())
    return repo


def _recency_live(monkeypatch):
    from coordinator_core.session import liveness

    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: True)
    monkeypatch.setattr(
        liveness, "session_verdict", lambda sid, cwd=None: (True, "recency-window", 5)
    )


def test_granted_handover_prints_no_concurrent_warning(tmp_path, monkeypatch, capsys):
    repo = _setup(tmp_path, monkeypatch, authoring_session=HOLDER)
    _recency_live(monkeypatch)
    assert claims.claim_artifact("handoff", BASENAME, cwd=str(repo)) is False
    err = capsys.readouterr().err
    assert "concurrent /pickup detected" not in err
    assert "PID 219918" not in err


def test_concurrent_live_holder_still_warns_naming_recency(tmp_path, monkeypatch, capsys):
    repo = _setup(tmp_path, monkeypatch, authoring_session="someone-else")
    _recency_live(monkeypatch)
    assert claims.claim_artifact("handoff", BASENAME, cwd=str(repo)) is False
    err = capsys.readouterr().err
    assert "concurrent /pickup detected" in err
    assert "live by session recency (recency-window)" in err
    assert "not confirmed live" not in err
