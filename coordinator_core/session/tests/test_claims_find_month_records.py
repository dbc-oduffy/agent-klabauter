"""Claim readers resolve a claimed plan or handoff whether it is flat or in a `<YYYY-MM>/` folder."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops import handoff_transition
from coordinator_core.session import claim_neighbours, claimed_plan, claims, liveness, scope, touch_record
from coordinator_core.session_hub_path import hub_for_common

SLUG = "2026-01-03-topic"
OTHER = "2026-01-04-other"
FOLDERS = pytest.mark.parametrize("month", ["", "2026-01/"], ids=["flat", "month"])


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _claim(hub: Path, cls: str, name: str, sid: str) -> Path:
    claim_dir = hub / f"{cls}-claims" / name
    _write(claim_dir / "session_id", f"{sid}\n")
    return claim_dir


def _repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    hub = Path(hub_for_common(repo / ".git"))
    hub.mkdir(parents=True, exist_ok=True)
    return repo, hub


@FOLDERS
def test_concurrent_overlap_reads_own_and_peer_plan(tmp_path, monkeypatch, month):
    repo, hub = _repo(tmp_path)
    for slug in (SLUG, OTHER):
        _write(
            repo / f"docs/plans/{month}{slug}.md",
            "---\nstatus: executing\nscope:\n  - a/b.py\n---\n",
        )
    _claim(hub, "plan", OTHER, "peer")
    monkeypatch.setattr(claims.core, "sessions_dir", lambda cwd=None: str(hub))
    monkeypatch.setattr(claims.core, "resolve_session_id", lambda cwd=None: "me")
    monkeypatch.setattr(claims.liveness, "session_live", lambda sid, cwd=None: True)
    found = claims._concurrent_executing_plan_overlaps(SLUG, str(repo), str(repo))
    assert found == [(OTHER, "peer", ["a/b.py"])]


@FOLDERS
def test_dead_handoff_claim_reconcile_reaches_the_baton(tmp_path, monkeypatch, month):
    repo, hub = _repo(tmp_path)
    baton = _write(
        repo / f"state/handoffs/{month}{SLUG}.md",
        "---\nstatus: claimed\ndeployment_state: in_flight\n---\n",
    )
    _claim(hub, "handoff", baton.name, "dead")
    seen = []

    def _unclaim(path, *args, **kwargs):
        seen.append(Path(path).resolve())
        return {"exit_code": 0}

    monkeypatch.setattr(handoff_transition, "_unclaim", _unclaim)
    monkeypatch.setattr(claims, "_handoff_has_named_successor", lambda *a: False)
    claims.reconcile_dead_handoff_claim_frontmatter(baton.name, hub)
    assert seen == [baton.resolve()]


@FOLDERS
@pytest.mark.parametrize("cls", ["plan", "handoff"])
def test_claim_report_names_the_real_path(tmp_path, monkeypatch, month, cls):
    tree, name = {"plan": ("docs/plans", SLUG), "handoff": ("state/handoffs", f"{SLUG}.md")}[cls]
    _write(tmp_path / f"{tree}/{month}{SLUG}.md", "body\n")
    seen = []
    monkeypatch.setattr(claims.core, "git_root", lambda cwd=None: str(tmp_path))
    monkeypatch.setattr(
        claims.claim_neighbours,
        "find_neighbours",
        lambda path, cwd=None: seen.append(path),
    )
    claims._report_claim_neighbours(cls, name, str(tmp_path))
    assert seen == [f"{tree}/{month}{SLUG}.md"]


@FOLDERS
@pytest.mark.parametrize("cls", ["plan", "handoff"])
def test_neighbour_artifact_path_is_the_real_path(tmp_path, monkeypatch, month, cls):
    sessions = tmp_path / "sessions"
    repo = tmp_path / "repo"
    tree, name = {"plan": ("docs/plans", SLUG), "handoff": ("state/handoffs", f"{SLUG}.md")}[cls]
    _write(repo / f"{tree}/{month}{SLUG}.md", "body\n")
    _claim(sessions, cls, name, "peer")
    sink = sessions / "peer" / scope._TOUCH_RECORD_FILENAME
    sink.parent.mkdir(parents=True)
    touch_record.append_event(
        str(sink), session_id="peer", agent_id=None, verb="T", path="a/b.py", timestamp=None
    )
    monkeypatch.setattr(claim_neighbours.liveness, "session_live", lambda sid, cwd=None: True)
    result = claim_neighbours.find_neighbours_for_paths(
        ["a/b.py"], caller_sid="me", cwd=str(repo), sessions_dir=str(sessions)
    )
    assert [n.artifact_path for n in result.neighbours] == [f"{tree}/{month}{SLUG}.md"]


@FOLDERS
def test_plan_slug_path(tmp_path, month):
    _write(tmp_path / f"docs/plans/{month}{SLUG}.md", "body\n")
    assert claimed_plan._resolve_plan_slug_path(str(tmp_path), SLUG) == f"docs/plans/{month}{SLUG}.md"
    assert claimed_plan._resolve_plan_slug_path(str(tmp_path), OTHER) == f"docs/plans/{OTHER}.md"


@FOLDERS
def test_derived_evidence_and_its_recheck_accept_either_cite(tmp_path, monkeypatch, month):
    repo, hub = _repo(tmp_path)
    claim_dir = _claim(hub, "plan", SLUG, "holder")
    monkeypatch.setattr(liveness, "_handoff_landed", lambda *a: True)
    baton = repo / f"state/handoffs/{month}{SLUG}.md"
    for cite, ok in (
        (f"docs/plans/{month}{SLUG}.md", True),
        (f"docs/plans/{month}{OTHER}.md", False),
        (f"docs/plans/notes/{SLUG}.md", False),
    ):
        _write(baton, f"---\nauthoring_session: holder\ngoverning_plan: {cite}\n---\n")
        evidence = liveness._derived_relinquishment_evidence(claim_dir, "holder")
        assert (evidence is not None) is ok, cite
        held = liveness.RelinquishmentEvidence(
            kind="derived",
            holder_sid="holder",
            handoff=baton.relative_to(repo).as_posix(),
        )
        assert claims._evidence_still_holds(claim_dir, held, "holder") is ok, cite
