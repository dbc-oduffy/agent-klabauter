"""Named readers of handoffs, plans and sizings find a record that only a `<YYYY-MM>/` folder holds."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core import baton_assemble
from coordinator_core.ops import (
    assert_no_dangling_plan_backlinks,
    commit_anchors,
    cruft_sweep,
    handoff_close_origin_stub,
    handoff_normalize,
    handoff_transition,
    plan_capture_persist,
    plan_status_transition,
    promote_shipped_in_flight_stubs,
)

MONTH = "2026-01"
NAME = "2026-01-03-topic-shard"
PLAN_REL = f"docs/plans/{MONTH}/{NAME}.md"
_GATES_SCRIPT = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "expired-plan-gates.py"


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _baton(root: Path, extra: str, folder: str = f"state/handoffs/{MONTH}") -> Path:
    return _write(root, f"{folder}/{NAME}.md", f"---\n{extra}---\nbody\n")


def _plan(root: Path, extra: str) -> Path:
    return _write(root, PLAN_REL, f"---\n{extra}---\nbody\n")


def test_uuid_blocklist_protects_a_uuid_only_a_month_baton_names(tmp_path):
    flat_id = "11111111-1111-1111-1111-111111111111"
    month_id = "22222222-2222-2222-2222-222222222222"
    _baton(tmp_path, f"predecessor: {flat_id}\n", "state/handoffs")
    _write(tmp_path, f"state/handoffs/{MONTH}/other.md", f"---\npredecessor: {month_id}\n---\n")
    blocklist, complete = cruft_sweep.build_uuid_blocklist(tmp_path / "state/handoffs")
    assert complete and {flat_id, month_id} <= blocklist


def test_close_origin_stub_pair_and_matches(tmp_path):
    path = _baton(
        tmp_path,
        "kind: spinoff-roadmap\ndeliverable_id: dlv-x\nroadmap_id: r1\nstub_id: s1\n"
        "deployment_state: ready_to_fire\n",
    )
    handoffs = tmp_path / "state/handoffs"
    assert handoff_close_origin_stub._deliverable_id_pair("dlv-x", handoffs) == ("r1", "s1")
    matches, _ = asyncio.run(
        handoff_close_origin_stub._scan_matches(handoffs, "r1", "s1", tmp_path / ".git")
    )
    assert matches == [path]


def test_promote_shipped_reaches_a_month_stub(tmp_path, monkeypatch):
    _baton(
        tmp_path,
        "kind: spinoff\nstatus: claimed\ndeployment_state: in_flight\ndeliverable_id: dlv-x\n",
    )
    seen = []

    def _derive(deliverable_id):
        seen.append(deliverable_id)
        return "no-resolving-commits", []

    monkeypatch.setattr(promote_shipped_in_flight_stubs, "_rollup_derive", _derive)
    result = asyncio.run(
        promote_shipped_in_flight_stubs._run_promotions(tmp_path / "state/handoffs", tmp_path)
    )
    assert seen == ["dlv-x"] and result.norc_count == 1


@pytest.mark.parametrize("cite", [PLAN_REL, f"docs/plans/{NAME}.md"])
def test_plan_status_finds_a_month_baton_governing_a_month_plan(tmp_path, cite):
    plan = _plan(tmp_path, "status: draft\n")
    baton = _baton(tmp_path, f"governing_plan: {cite}\n")
    assert plan_status_transition._find_governing_handoff_paths(tmp_path, plan, None) == [baton]


def test_handoff_normalize_reads_month_batons_and_not_the_archive(tmp_path):
    _baton(tmp_path, "status: consumed\n")
    archived = _baton(tmp_path, "status: consumed\n", "state/handoffs/.archive")
    before = archived.read_bytes()
    reply = asyncio.run(handoff_normalize._handler({"write": False}, tmp_path / ".git"))
    named = [row["file"] for row in [*reply["changed"], *reply["errors"]]]
    assert named == [f"state/handoffs/{MONTH}/{NAME}.md"]
    assert archived.read_bytes() == before


def test_handoff_transition_finds_an_implemented_month_plan(tmp_path):
    plan = _plan(tmp_path, "deliverable_id: dlv-x\nstatus: implemented\n")
    index = handoff_transition.build_implemented_plan_index(tmp_path)
    assert index["dlv-x"]["path"] == str(plan)
    hit = handoff_transition._find_implemented_governing_plan(tmp_path, "dlv-x")
    assert hit and hit["path"] == str(plan)


def test_plan_capture_finds_a_frontmatterless_month_duplicate(tmp_path):
    plan = _write(tmp_path, PLAN_REL, "# A distinct plan title\n\nbody\n")
    found = plan_capture_persist.find_frontmatterless_duplicate(
        tmp_path / "docs/plans", "A distinct plan title"
    )
    assert found == plan


def test_commit_anchor_resolves_a_month_baton(tmp_path):
    _baton(tmp_path, "status: open\npicked_up_by: sid-1\n")
    assert commit_anchors._resolve_anchor(tmp_path, "sid-1") == f"handoff/{NAME}"


def test_dangling_pointer_scan_reads_month_batons(tmp_path):
    _baton(tmp_path, "governing_plan: docs/plans/absent.md\n")
    found = assert_no_dangling_plan_backlinks.scan_handoff_governing_plan_pointers(tmp_path)
    assert found == [(f"state/handoffs/{MONTH}/{NAME}.md", "docs/plans/absent.md")]


def test_session_sizing_slug_reads_a_month_sizing(tmp_path, monkeypatch):
    rel = f"state/sizings/{MONTH}/{NAME}.yaml"
    _write(tmp_path, rel, "status: sized\n")
    monkeypatch.setattr(baton_assemble, "_resolve_current_session_id", lambda: "sid-1")
    monkeypatch.setattr(
        baton_assemble,
        "_sizing_add_commits_by_relpath",
        lambda root, sizings_dir: {rel: ("2026-01-03T00:00:00+00:00", "sid-1")},
    )
    slug = baton_assemble._resolve_session_sizing_slug(tmp_path)
    assert slug and "topic-shard" in slug


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_expired_plan_gates_reports_a_month_plan(tmp_path):
    _write(
        tmp_path,
        PLAN_REL,
        "---\nstatus: draft\n---\n\n```yaml plan-tasks\n- id: C1\n  external_gate:\n"
        "  - owner_repo: me\n    condition: waiting on a month gate\n```\n",
    )
    result = subprocess.run(
        [sys.executable, str(_GATES_SCRIPT), str(tmp_path)],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    assert f"{NAME}.md" in result.stdout and "waiting on a month gate" in result.stdout
