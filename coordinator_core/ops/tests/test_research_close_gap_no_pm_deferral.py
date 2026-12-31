"""research.close: specialist and coverage gaps are recorded and the synthesis kept; only a PM-named decision_required defers."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.research_close import _handler, _synthesis_notes
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_GAPS = """\
# Synthesis

Findings.

## Coverage gaps

- specialist rust-reviewer returned no result
- the Windows build path was not covered

decision_required: the specialist rerun is an EM call

## Next
done
"""

_PM_ITEM = "decision_required: PM: pick storage model A or B?\n"


def _git(repo: Path, *args: str) -> str:
    r = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=repo, capture_output=True, text=True, check=True, creationflags=_NOWIN,
    )
    return r.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    (r / "seed.txt").write_text("seed\n")
    _git(r, "add", "seed.txt")
    _git(r, "commit", "-q", "-m", "seed")
    return r


def _close(repo: Path, tmp_path: Path, synthesis: str) -> dict:
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    (scratch / "synthesis.md").write_text(synthesis, encoding="utf-8")
    params = {"scratch_dir": str(scratch), "tier": "corpus", "run_id": "r1", "topic_slug": "topic"}
    return asyncio.run(_handler(params, repo / ".git"))


def test_coverage_gaps_keep_the_synthesis_and_defer_nothing(repo, tmp_path):
    out = _close(repo, tmp_path, _GAPS)
    assert out["exit_code"] == 0 and out["committed"] is True and out["deliverable"] is True, out
    assert not out.get("halted") and "pm_decisions" not in out
    assert any("rust-reviewer" in g for g in out["gaps"])
    assert any("EM call" in g for g in out["gaps"])
    kept = [p for p in out["paths"] if p.endswith("synthesis.md")]
    assert kept and (repo / kept[0]).read_text(encoding="utf-8") == _GAPS


def test_explicit_pm_decision_still_defers(repo, tmp_path):
    out = _close(repo, tmp_path, _GAPS + _PM_ITEM)
    assert out["committed"] is True and out["exit_code"] == 1 and out["deliverable"] is False, out
    assert out["halted"] == "pm_decision_required"
    assert out["pm_decisions"] == ["PM: pick storage model A or B?"]
    assert any("rust-reviewer" in g for g in out["gaps"])


def test_no_gaps_no_notes():
    assert _synthesis_notes([]) == ([], [])


def test_a_heading_saying_no_gaps_or_gaps_closed_records_nothing(tmp_path):
    src = tmp_path / "s.md"
    src.write_text("# Synthesis\n\n## No gaps\n\n- all covered\n\n## Gaps closed\n\n- rust pass done\n\n## Coverage gaps\n\n- real gap\n", encoding="utf-8")
    gaps, _ = _synthesis_notes([src])
    assert gaps == ["real gap"]
