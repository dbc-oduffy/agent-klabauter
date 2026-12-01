"""baton_index: the stat-keyed index and the unfired-baton predicate, on `tmp_path` fixture repos."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from coordinator_core import baton_index
from coordinator_core.baton_index import PAGE_AFTER_S, INDEX_REL

NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
PLAN = "docs/plans/2026-11/p.md"
SIZING = "state/sizings/2026-11/s.yaml"


def _repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def _handoff(root: Path, name: str, *, folder: str = "2026-11", status: str = "open", state: str = "ready_to_fire",
             created: str = "2026-11-30", extra: str = "", body: str = "body\n") -> str:
    rel = f"state/handoffs/{folder}/{name}" if folder else f"state/handoffs/{name}"
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\ntitle: T {name}\nstatus: {status}\ndeployment_state: {state}\ncreated: {created}\n"
        f"deliverable_id: dlv-1\nsizing_object: {SIZING}\n{extra}---\n{body}",
        encoding="utf-8",
    )
    return rel


def _plan(root: Path, rel: str = PLAN, *, status: str = "reviewed", deliverable: str = "dlv-1") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ntitle: p\nstatus: {status}\ndeliverable_id: {deliverable}\n---\nbody\n", encoding="utf-8")


def _sizing(root: Path, *, status: str = "routed", plan: str = PLAN) -> None:
    path = root / SIZING
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"schema: sizing-object\nstatus: {status}\nplan: \"{plan}\"\nrows:\n  - status: open\n", encoding="utf-8")


def _outcome(root: Path, run_id: str, state: str, sizing: str = SIZING) -> None:
    path = root / "state" / "run-evidence" / run_id / "outcome.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"run_id": run_id, "state": state, "sizing_rel": sizing}), encoding="utf-8")


def _names(root: Path, now: datetime = NOW) -> list[str]:
    return [u.name for u in baton_index.unfired(root, baton_index.load(root), now)]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = _repo(tmp_path)
    _plan(root)
    _sizing(root)
    return root


def _claim(root: Path, name: str, holder: str, monkeypatch, live: bool) -> None:
    claim = root / ".coordinator-local" / "coordinator-sessions" / "handoff-claims" / name
    claim.mkdir(parents=True)
    (claim / "session_id").write_text(holder, encoding="utf-8")
    monkeypatch.setattr("coordinator_core.claim_state.cs_claim_holder_live", lambda _p: live)


def test_month_folder_and_flat_batons_both_list(repo):
    _handoff(repo, "a.md", folder="2026-11")
    _handoff(repo, "b.md", folder="")
    assert sorted(_names(repo)) == ["a.md", "b.md"]


def test_plan_in_month_folder_counts_and_flat_plan_counts(repo):
    _handoff(repo, "a.md")
    (repo / PLAN).unlink()
    _plan(repo, "docs/plans/flat.md")
    _sizing(repo, plan="docs/plans/flat.md")
    assert _names(repo) == ["a.md"]


@pytest.mark.parametrize("status,listed", [("reviewed", True), ("approved", True), ("draft", False), ("landed", False)])
def test_plan_status_gate(repo, status, listed):
    _handoff(repo, "a.md")
    _plan(repo, status=status)
    assert (_names(repo) == ["a.md"]) is listed


def test_plan_found_by_shared_deliverable_id_without_sizing_edge(repo):
    _handoff(repo, "a.md")
    (repo / SIZING).unlink()
    assert _names(repo) == ["a.md"]


def test_baton_with_no_plan_is_not_listed(repo):
    _handoff(repo, "a.md")
    (repo / PLAN).unlink()
    assert _names(repo) == []


@pytest.mark.parametrize(
    "kwargs",
    [{"status": "claimed"}, {"state": "awaiting_gate"}, {"extra": "blocked_by: [x]\n"},
     {"extra": "blocked_by:\n  - x\n"}, {"body": "<!-- consumed: 2026-11-30 -->\n"}, {"extra": "shipped_in: abc\n"}],
)
def test_ineligible_baton_states_do_not_list(repo, kwargs):
    _handoff(repo, "a.md", **kwargs)
    assert _names(repo) == []


def test_empty_blocked_by_is_ready(repo):
    _handoff(repo, "a.md", extra="blocked_by: []\n")
    assert _names(repo) == ["a.md"]


@pytest.mark.parametrize("state,listed", [("shipped", False), ("declined", False), ("routed", True)])
def test_sizing_terminal_status_gate(repo, state, listed):
    _handoff(repo, "a.md")
    _sizing(repo, status=state)
    assert (_names(repo) == ["a.md"]) is listed


def test_sizing_terminal_set_matches_deliverable_cascade():
    from coordinator_core.ops.deliverable_cascade import _SIZING_TERMINAL_STATUS

    assert baton_index._SIZING_TERMINAL_STATUS == _SIZING_TERMINAL_STATUS


@pytest.mark.parametrize("state", ["landed", "shipped"])
def test_landed_run_hides_baton(repo, state):
    _handoff(repo, "a.md")
    _outcome(repo, "warp-1", state)
    assert _names(repo) == []


def test_abandoned_run_does_not_hide_baton_and_relists_executing_plan(repo):
    _handoff(repo, "a.md")
    _plan(repo, status="executing")
    assert _names(repo) == []
    _outcome(repo, "warp-1", "abandoned")
    assert _names(repo) == ["a.md"]


def test_claim_held_by_ended_run_lists(repo, monkeypatch):
    _handoff(repo, "a.md")
    _outcome(repo, "warp-1", "abandoned")
    _claim(repo, "a.md", "warp-1", monkeypatch, live=True)
    assert _names(repo) == ["a.md"]


def test_claim_held_by_live_session_does_not_list(repo, monkeypatch):
    _handoff(repo, "a.md")
    _claim(repo, "a.md", "sess-live", monkeypatch, live=True)
    assert _names(repo) == []


def test_claim_held_by_dead_session_lists(repo, monkeypatch):
    _handoff(repo, "a.md")
    _claim(repo, "a.md", "sess-dead", monkeypatch, live=False)
    assert _names(repo) == ["a.md"]


def test_overdue_is_earlier_of_first_ready_and_created_day_end(repo):
    _handoff(repo, "a.md", created="2026-11-30")
    first = baton_index.refresh(repo, NOW - timedelta(hours=1))
    got = baton_index.unfired(repo, first, NOW)[0]
    assert got.first_ready_at == "2026-11-30T11:00:00Z"
    assert got.overdue_at == "2026-11-30T15:00:00Z" and not got.overdue
    later = NOW + timedelta(seconds=PAGE_AFTER_S)
    assert baton_index.unfired(repo, first, later)[0].overdue

    _handoff(repo, "old.md", created="2026-11-20")
    idx = baton_index.refresh(repo, NOW)
    old = {u.name: u for u in baton_index.unfired(repo, idx, NOW)}["old.md"]
    assert old.overdue_at == "2026-11-21T04:00:00Z" and old.overdue


def test_unfired_is_oldest_first_and_uncapped(repo):
    for i in range(40):
        _handoff(repo, f"n{i:02d}.md", created=f"2026-10-{(i % 28) + 1:02d}")
    got = baton_index.unfired(repo, baton_index.load(repo), NOW)
    assert len(got) == 40
    assert [u.overdue_at for u in got] == sorted(u.overdue_at for u in got)


def test_refresh_writes_index_and_first_ready_is_sticky(repo):
    _handoff(repo, "a.md")
    baton_index.refresh(repo, NOW)
    assert (repo / INDEX_REL).is_file()
    again = baton_index.refresh(repo, NOW + timedelta(hours=5))
    assert again.first_ready_at == {"a.md": "2026-11-30T12:00:00Z"}
    (repo / "state/handoffs/2026-11/a.md").unlink()
    assert baton_index.refresh(repo, NOW).first_ready_at == {}


def test_load_is_read_only(repo):
    _handoff(repo, "a.md")
    baton_index.load(repo)
    assert not (repo / INDEX_REL).exists()


@pytest.mark.parametrize("garbage", ["", "{", "[]", '{"v":99}', '{"v":2,"handoffs":{"x":[1]},"plans":{},"runs":{},"first_ready_at":{}}'])
def test_corrupt_index_means_direct_scan_not_empty(repo, garbage):
    _handoff(repo, "a.md")
    (repo / INDEX_REL).parent.mkdir(exist_ok=True)
    (repo / INDEX_REL).write_text(garbage, encoding="utf-8")
    assert _names(repo) == ["a.md"]
    assert baton_index.refresh(repo, NOW).handoffs
    assert json.loads((repo / INDEX_REL).read_text())["v"] == baton_index._VERSION


def test_unchanged_files_are_not_reread_and_changed_ones_are(repo, monkeypatch):
    rel = _handoff(repo, "a.md")
    baton_index.refresh(repo, NOW)
    reads: list[str] = []
    real = baton_index._handoff_row
    monkeypatch.setattr(baton_index, "_handoff_row", lambda path, *a: reads.append(path) or real(path, *a))
    baton_index.load(repo)
    assert reads == []
    path = repo / rel
    path.write_text(path.read_text().replace("status: open", "status: claimed"), encoding="utf-8")
    os.utime(path, ns=(1, 1))
    idx = baton_index.load(repo)
    assert len(reads) == 1 and idx.handoffs[rel].status == "claimed"


def test_stale_stored_row_with_matching_stat_is_trusted(repo):
    rel = _handoff(repo, "a.md")
    baton_index.refresh(repo, NOW)
    stored = json.loads((repo / INDEX_REL).read_text())
    stored["handoffs"][rel][2] = "claimed"
    (repo / INDEX_REL).write_text(json.dumps(stored), encoding="utf-8")
    assert baton_index.load(repo).handoffs[rel].status == "claimed"


def test_plan_sidecars_are_not_indexed(repo):
    _plan(repo, "docs/plans/2026-11/p.review.md", status="reviewed")
    assert "docs/plans/2026-11/p.review.md" not in baton_index.load(repo).plans


def test_title_rendered_for_listable_handoff_only(repo):
    rel = _handoff(repo, "a.md")
    other = _handoff(repo, "b.md", status="shipped", state="shipped")
    idx = baton_index.load(repo)
    assert idx.handoffs[rel].title == "T a.md" and idx.handoffs[other].title == ""


def test_linked_worktree_common_dir_resolves(tmp_path):
    main = tmp_path / "main" / ".git"
    gitdir = main / "worktrees" / "w"
    gitdir.mkdir(parents=True)
    (gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    assert os.path.samefile(baton_index._common_dir(wt), main)


@pytest.mark.parametrize("escape", ["../outside.yaml", "/abs/outside.yaml"])
def test_a_sizing_path_outside_the_repo_is_never_opened(repo, escape):
    _handoff(repo, "esc.md", extra="")
    rel = "state/handoffs/2026-11/esc.md"
    (repo / rel).write_text(
        (repo / rel).read_text(encoding="utf-8").replace(f"sizing_object: {SIZING}", f"sizing_object: {escape}"),
        encoding="utf-8",
    )
    index = baton_index.load(repo)

    assert escape not in index.sizings
