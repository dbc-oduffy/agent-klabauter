"""research.close tier spike: verdict.md validates against spike-result, commits with the trail, routes the exit."""

from __future__ import annotations

import asyncio
import datetime
import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
from coordinator_core.ops.research_close import _handler
from coordinator_core.ops.tests import test_research_close_releases_build_sibling as base
from coordinator_core.ops.tests.test_research_close_releases_build_sibling import _git, repo  # noqa: F401

pytestmark = base.pytestmark

_SPIKE_SIZING = "state/sizings/spike.yaml"
_SIZING_TEXT = "size: S\nroute: research  # note\nresearch:\n  class: spike\nnote: keep\n"
_RUN = "spike-run-1"
_VIABLE = (
    "---\ntitle: T\ncreated: 2026-12-04\nauthor: a\nmechanism: m\nverdict: {v}\ngated_route: null\n---\n\nbody\n"
)


@pytest.fixture
def spike_repo(repo: Path) -> Path:  # noqa: F811
    (repo / _SPIKE_SIZING).write_bytes(_SIZING_TEXT.encode("utf-8"))
    _git(repo, "add", _SPIKE_SIZING)
    _git(repo, "commit", "-q", "-m", "spike sizing")
    parent = contract.ParentRecord(
        parent_id=base._PARENT,
        runs=(
            contract.SiblingRun(_RUN, "research", (), _SPIKE_SIZING, contract.STATUS_RUNNING),
            contract.SiblingRun(base._BUILD, "build", (_RUN,), base._BUILD_SIZING, contract.STATUS_AFTER),
        ),
    )
    for rel, data in (
        (contract.parent_record_rel(base._PARENT), parent.to_json()),
        (contract.status_rel(_RUN), {"status": contract.STATUS_RUNNING, "parent_id": base._PARENT}),
        (contract.status_rel(base._BUILD), {"status": contract.STATUS_AFTER, "parent_id": base._PARENT}),
    ):
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data) + "\n", encoding="utf-8")
    return repo


def _close(repo: Path, tmp_path: Path, verdict_text: str | None, **extra) -> dict:
    scratch = tmp_path / "scratch-spike"
    scratch.mkdir(exist_ok=True)
    if verdict_text is not None:
        (scratch / "verdict.md").write_text(verdict_text, encoding="utf-8")
    params = {
        "scratch_dir": str(scratch), "tier": "spike", "run_id": _RUN,
        "topic_slug": "cpu-structural", "sizing": _SPIKE_SIZING,
    }
    params.update(extra)
    return asyncio.run(_handler(params, repo / ".git"))


def _run_dir() -> str:
    return f"docs/research/spikes/{datetime.date.today().isoformat()}-cpu-structural"


@pytest.mark.parametrize("text", [
    None,
    "no frontmatter\n",
    "---\ntitle: T\ncreated: 2026-12-04\nauthor: a\nmechanism: m\nverdict: maybe\ngated_route: null\n---\n",
    "---\ntitle: T\ncreated: 2026-12-04\nauthor: a\nmechanism: m\nverdict: viable\n---\n",
])
def test_invalid_verdict_is_refused_before_any_commit(spike_repo, tmp_path, text):
    head = _git(spike_repo, "rev-parse", "HEAD")
    out = _close(spike_repo, tmp_path, text)
    assert out["exit_code"] != 0 and out["deliverable"] is False, out
    assert _git(spike_repo, "rev-parse", "HEAD") == head
    assert not (spike_repo / "docs/research").exists()
    assert (spike_repo / _SPIKE_SIZING).read_text() == _SIZING_TEXT


def test_an_absent_verdict_carries_the_typed_reason_and_a_malformed_one_does_not(spike_repo, tmp_path):
    assert _close(spike_repo, tmp_path, None)["evidence_reason"] == "verdict_absent"
    assert "evidence_reason" not in _close(spike_repo, tmp_path, "no frontmatter\n")


def test_viable_commits_verdict_and_trail_and_releases_build(spike_repo, tmp_path):
    out = _close(spike_repo, tmp_path, _VIABLE.format(v="viable"))
    assert out["exit_code"] == 0 and out["committed"] is True, out
    assert out["exit_route"] == {"verdict": "viable", "next": "coordinator:plan"}
    assert out["released_runs"] == [base._BUILD]
    files = _git(spike_repo, "show", "--name-only", "--format=", out["sha"]).splitlines()
    assert f"{_run_dir()}/verdict.md" in files and f"{_run_dir()}/trail.yaml" in files
    assert "route: research" in (spike_repo / _SPIKE_SIZING).read_text()


def test_not_viable_releases_nothing_and_routes_the_sizing_to_shape_in_the_same_commit(spike_repo, tmp_path):
    out = _close(spike_repo, tmp_path, _VIABLE.format(v="not-viable"))
    assert out["exit_code"] == 0 and out["committed"] is True, out
    assert out["exit_route"] == {"verdict": "not-viable", "next": "coordinator:shape"}
    assert "released_runs" not in out
    status = json.loads((spike_repo / contract.status_rel(base._BUILD)).read_text())
    assert status["status"] == contract.STATUS_AFTER
    files = _git(spike_repo, "show", "--name-only", "--format=", out["sha"]).splitlines()
    assert {f"{_run_dir()}/verdict.md", f"{_run_dir()}/trail.yaml", _SPIKE_SIZING} <= set(files)
    text = (spike_repo / _SPIKE_SIZING).read_text()
    assert "route: shape" in text and "research:" not in text and "note: keep" in text


def test_a_non_spike_tier_still_needs_no_verdict(spike_repo, tmp_path):
    scratch = tmp_path / "s"
    scratch.mkdir()
    (scratch / "final.md").write_text("x\n")
    out = asyncio.run(_handler({
        "scratch_dir": str(scratch), "tier": "corpus", "run_id": "other", "topic_slug": "other",
        "outputs": ["final.md"],
    }, spike_repo / ".git"))
    assert out["exit_code"] == 0 and "exit_route" not in out, out


def _inconclusive(spike_repo, tmp_path, reason="evidence is split", synthesis=True, verdict=None, **extra):
    scratch = tmp_path / "scratch-spike"
    scratch.mkdir(exist_ok=True)
    if synthesis:
        (scratch / "synthesis.md").write_text("# Synthesis\n\nno verdict supported\n", encoding="utf-8")
    return _close(spike_repo, tmp_path, verdict, inconclusive=reason, **extra)


def test_inconclusive_archives_the_reports_keeps_the_research_block_and_routes_nowhere(spike_repo, tmp_path):
    out = _inconclusive(spike_repo, tmp_path)
    assert out["exit_code"] == 0 and out["committed"] is True, out
    assert out["inconclusive"] == {"reason": "evidence is split", "question_open": True}
    assert "exit_route" not in out and "released_runs" not in out and out["research_block_dropped"] is False
    files = _git(spike_repo, "show", "--name-only", "--format=", out["sha"]).splitlines()
    assert {f"{_run_dir()}/synthesis.md", f"{_run_dir()}/outputs/inconclusive.md", f"{_run_dir()}/trail.yaml"} <= set(files)
    assert f"{_run_dir()}/verdict.md" not in files
    assert (spike_repo / _SPIKE_SIZING).read_text() == _SIZING_TEXT
    status = json.loads((spike_repo / contract.status_rel(base._BUILD)).read_text())
    assert status["status"] == contract.STATUS_AFTER


@pytest.mark.parametrize("kwargs", [
    {"reason": "  "}, {"reason": 5}, {"synthesis": False}, {"verdict": _VIABLE.format(v="viable")},
])
def test_inconclusive_is_gated(spike_repo, tmp_path, kwargs):
    head = _git(spike_repo, "rev-parse", "HEAD")
    out = _inconclusive(spike_repo, tmp_path, **kwargs)
    assert out["exit_code"] != 0 and out["deliverable"] is False, out
    assert _git(spike_repo, "rev-parse", "HEAD") == head


def test_a_plain_missing_verdict_is_still_refused_with_synthesis_present(spike_repo, tmp_path):
    scratch = tmp_path / "scratch-spike"
    scratch.mkdir(exist_ok=True)
    (scratch / "synthesis.md").write_text("# Synthesis\n", encoding="utf-8")
    out = _close(spike_repo, tmp_path, None)
    assert out["exit_code"] != 0 and out["evidence_reason"] == "verdict_absent"
