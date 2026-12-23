"""Readers and writers that must handle a record in a `<YYYY-MM>/` folder as well as a flat one."""

from __future__ import annotations

import datetime as _dt
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

from coordinator_core import dag
from coordinator_core.ops import plan_capture_persist as pcp
from coordinator_core.ops.dispatch_emit import verdict_supersession as vs
from coordinator_core.session import scratch_citations as sc
from coordinator_core.updatedocs.plan_prune import compute_plan_prune_candidates
from coordinator_core.workstream_complete import _evaluate_session_handoff_leg_a
from coordinator_core.workstream_complete import close_residue as cr

_BIN = Path(__file__).resolve().parents[3] / "coordinator" / "bin"
_BATON = "2026-05-01-a-baton.md"


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, _BIN / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_open_month_baton_is_reported_unstamped(tmp_path):
    state = sorted(cr._OPEN_BATON_STATES)[0]
    _write(tmp_path / "state" / "handoffs" / "2026-05" / _BATON, f"---\ndeployment_state: {state}\n---\n")

    payload = cr.unstamped_run_batons_payload(tmp_path, cr.ResidueSnapshot((), (_BATON,), False))

    assert _BATON in json.dumps(payload)


def test_referenced_month_plans_are_retained_and_an_unreferenced_one_is_prunable(tmp_path):
    month = tmp_path / "docs" / "plans" / "2026-05"
    names = ("2026-05-01-by-path.md", "2026-05-02-by-id.md", "2026-05-03-unused.md")
    for i, name in enumerate(names):
        path = _write(month / name, f"---\nstatus: superseded\nplan_id: pln-{i}\n---\n")
        os.utime(path, (1_000_000, 1_000_000))
    _write(tmp_path / "state" / "handoffs" / "a.md", f"---\ngoverning_plan: docs/plans/2026-05/{names[0]}\n---\n")
    _write(tmp_path / "state" / "handoffs" / "b.md", "---\norigin_plan_id: pln-1\n---\n")

    result = compute_plan_prune_candidates(tmp_path)

    assert result.retained == [f"docs/plans/2026-05/{n}" for n in names[:2]]
    assert result.prunable == [f"docs/plans/2026-05/{names[2]}"]


def test_stale_flat_cite_resolves_to_the_month_folder(tmp_path):
    handoffs = tmp_path / "state" / "handoffs"
    target = _write(handoffs / "2026-05" / _BATON, "x")

    got = dag.resolve_target_on_disk(f"state/handoffs/{_BATON}", str(handoffs), str(tmp_path))
    foreign = dag.resolve_target_on_disk(f"cross-repo/inbox/{_BATON}", str(handoffs), str(tmp_path))

    assert got == os.path.normpath(str(target))
    assert foreign is None


@pytest.mark.parametrize("held", [f"state/handoffs/2026-05/{_BATON}", f"state/handoffs/{_BATON}", ""])
def test_reversal_restores_the_form_held_before_the_edge(monkeypatch, held):
    def fake_git(_root, args):
        return "abc123\n" if args[0] == "log" else held

    monkeypatch.setattr(dag, "_git_out", fake_git)

    text = dag._successor_edge_reversal("/repo", f"archive/handoffs/2026-05/{_BATON}")

    expected = held or f"state/handoffs/{_BATON}"
    assert f"--source=abc123^ --staged --worktree -- {expected}" in text


def test_fidelity_report_names_month_plan_and_sizing(tmp_path, monkeypatch):
    launcher = _load("coordinator_subsession_month", "coordinator-subsession.py")
    monkeypatch.setattr(launcher, "_git_snapshot", lambda _root: None)
    monkeypatch.setattr(launcher, "_load_mise_prep_gate", lambda: None)
    monkeypatch.setattr(launcher, "_terminal_gate_verdict", lambda *a: {})

    class _DocNew:
        def _default_output_path(self, *_a):
            return "state/sizings/2026-05/2026-05-01-probe.yaml"

    monkeypatch.setattr(launcher, "_load_coordinator_doc_new", lambda _root: _DocNew())
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    snapshot = launcher._FidelitySnapshot(tmp_path, tmp_path)
    assert snapshot.sizing_dir == tmp_path / "state" / "sizings"
    _write(tmp_path / "docs" / "plans" / "2026-05" / "2026-05-01-p.md", "x")
    _write(tmp_path / "state" / "sizings" / "2026-05" / "2026-05-01-s.yaml", "x")

    report = launcher._build_fidelity_report(snapshot)

    assert report["sizing_fired"] is True
    assert [p["path"] for p in report["plans"]] == ["docs/plans/2026-05/2026-05-01-p.md"]


def test_hook_capture_path_prefers_the_month_dump_over_a_flat_one(tmp_path):
    body = "# A Title\n\nbody\n"
    sharded = pcp.predict_hook_capture_path(tmp_path, body)
    assert sharded.parent == tmp_path / "docs" / "plans" / sharded.name[:7]

    flat = _write(tmp_path / "docs" / "plans" / sharded.name, "x")
    assert pcp.predict_hook_capture_path(tmp_path, body) == flat

    _write(sharded, "x")
    assert pcp.predict_hook_capture_path(tmp_path, body) == sharded


def test_leg_a_detail_shows_the_month_path_of_the_plan(tmp_path):
    _write(
        tmp_path / "docs" / "plans" / "2026-05" / "2026-05-01-p.md",
        "---\ndeliverable_id: dlv-month-1\nstatus: executing\n---\n",
    )

    result = _evaluate_session_handoff_leg_a(tmp_path, {"deliverable_id": "dlv-month-1"})

    assert "docs/plans/2026-05/2026-05-01-p.md" in result["detail"]


def test_sidecar_scaffold_cites_the_month_plan(tmp_path, monkeypatch):
    doc_new = _load("coordinator_doc_new_month", "coordinator-doc-new.py")
    _write(tmp_path / "docs" / "plans" / "2026-05" / "2026-05-01-p.md", "x")
    monkeypatch.setattr(doc_new, "_current_repo_root", lambda: str(tmp_path))

    text = doc_new._scaffold_sidecar("review", "2026-05-01-p")

    assert "docs/plans/2026-05/2026-05-01-p.md" in text


def test_scratch_advisory_reuses_the_month_evidence_folder(tmp_path):
    _write(tmp_path / "scratch" / "n.md", "x")
    (tmp_path / "state" / "run-evidence" / "2026-05" / "2026-05-01-d").mkdir(parents=True)

    out = sc.advisory("docs/decisions/2026-05-01-d.md", "scratch/n.md", tmp_path)

    assert '"state/run-evidence/2026-05/2026-05-01-d/n.md"' in out


def _publish(root: Path, monkeypatch, month: int, recorded_at: str) -> None:
    class _Clock(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, month, 15, tzinfo=tz)

    monkeypatch.setattr(vs, "datetime", _Clock)
    binding = vs.review_image(root, "state/review-runs/r.md")
    vs.record_final_tree_criterion(
        root, binding, {"criterion": {"status": "met"}, "plan_id": "pln-1", "recorded_at": recorded_at}
    )


def _records(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in (root / vs.VERDICT_DIR).rglob("*.json"))


def test_final_tree_record_written_in_a_later_month_replaces_the_first(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    _write(tmp_path / ".git" / "HEAD", "ref: refs/heads/main\n")
    _write(tmp_path / "state" / "review-runs" / "r.md", "review")

    _publish(tmp_path, monkeypatch, 5, "2026-05-15T00:00:00+00:00")
    _publish(tmp_path, monkeypatch, 7, "2026-07-15T00:00:00+00:00")

    records = _records(tmp_path)
    assert len(records) == 1
    assert records[0].startswith("state/delivery-verdicts/2026-05/by-review-")
    assert "2026-07-15" in (tmp_path / records[0]).read_text(encoding="utf-8")


def test_old_by_review_record_is_found_after_a_move(tmp_path):
    _write(tmp_path / "state" / "review-runs" / "r.md", "review")
    current = vs._final_tree_path(tmp_path, "state/review-runs/r.md")
    key = current.stem.removeprefix("by-review-")
    moved = _write(tmp_path / vs.VERDICT_DIR / "2026-04" / "by-review" / f"{key}.json", "{}")
    _write(
        tmp_path / vs.VERDICT_DIR / "REDIRECTS.md",
        "| old | new |\n|---|---|\n| state/delivery-verdicts/by-review | state/delivery-verdicts/2026-04/by-review |\n",
    )

    assert vs._final_tree_path(tmp_path, "state/review-runs/r.md") == moved
