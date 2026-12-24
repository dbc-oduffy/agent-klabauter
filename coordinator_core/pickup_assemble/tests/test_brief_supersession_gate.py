from __future__ import annotations

import os

from coordinator_core.session_hub_path import hub_for_common
import subprocess
from pathlib import Path

import pytest

import coordinator_core.pickup_brief as pa
from coordinator_core.win_portability import no_console_creationflags

# Declared, not excused: this file spawns a real process (git) because
# `brief()` reads real git state (tree quiescence, claim resolution) that no
# fixture stands in for. The spawn ratchet's `_BASELINE` is shrink-only
# pre-existing residue and is explicitly not the route for a new file —
# coordinator_core/tests/test_no_new_spawning_tests.py Rule 2.
pytestmark = [
    pytest.mark.cadence,
    pytest.mark.spawns_process,
]


from coordinator_core.session.record_homes import record_path
from coordinator_core.pickup_assemble.tests._git_harness import (
    git as _git,
    init_repo as _init_repo,
)


def _write_handoff(repo: Path, name: str, fm_extra: str) -> Path:
    path = Path(record_path(str(repo), "handoffs", name))
    path.parent.mkdir(parents=True, exist_ok=True)
    fm = (
        f'title: "Test Handoff {name}"\n'
        "created: 2026-01-01\n"
        "branch: work/test/2026-01-01\n"
        "status: claimed\n"
        'predecessor: "none"\n'
        f"{fm_extra}"
    )
    path.write_text(f"---\n{fm}---\n\n# Handoff\n\nBody.\n", encoding="utf-8")
    _git(repo, "add", str(path.relative_to(repo)))
    _git(repo, "commit", "-m", f"add {name}")
    return path


def test_continued_with_resolving_successor_blocks_coast_and_names_it(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    successor = _write_handoff(
        repo,
        "successor.md",
        "deployment_state: in_flight\n",
    )
    successor_rel = successor.relative_to(repo).as_posix()
    _write_handoff(
        repo,
        "predecessor.md",
        "deployment_state: continued\n"
        "continued_into: state/handoffs/successor.md\n",
    )

    result = pa.brief("state/handoffs/predecessor.md", repo_root=repo)
    d = result.decision_object

    assert d["gates"]["coast"]["verdict"] == "blocked"
    jp_ids = [jp["id"] for jp in d["judgment_points"]]
    assert "j-supersession" in jp_ids
    assert d["directives"] == []
    assert d["gates"]["supersession"]["successor_resolves"] is True
    # The flat cite in `continued_into` resolves to where the record was filed.
    assert d["gates"]["supersession"]["successor_path"] == successor_rel
    assert successor_rel in d["narration"]


def test_continued_with_dangling_continued_into_still_blocks_and_states_it(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write_handoff(
        repo,
        "predecessor.md",
        "deployment_state: continued\n"
        "continued_into: state/handoffs/does-not-exist.md\n",
    )

    result = pa.brief("state/handoffs/predecessor.md", repo_root=repo)
    d = result.decision_object

    assert d["gates"]["coast"]["verdict"] == "blocked"
    jp_ids = [jp["id"] for jp in d["judgment_points"]]
    assert "j-supersession" in jp_ids
    assert d["directives"] == []
    assert d["gates"]["supersession"]["successor_resolves"] is False
    assert d["gates"]["supersession"]["successor_path"] is None
    assert "dangling" in d["narration"].lower()


def test_continued_with_missing_continued_into_still_blocks_and_states_it(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write_handoff(
        repo,
        "predecessor.md",
        "deployment_state: continued\n",
    )

    result = pa.brief("state/handoffs/predecessor.md", repo_root=repo)
    d = result.decision_object

    assert d["gates"]["coast"]["verdict"] == "blocked"
    jp_ids = [jp["id"] for jp in d["judgment_points"]]
    assert "j-supersession" in jp_ids
    assert d["directives"] == []
    assert d["gates"]["supersession"]["successor_resolves"] is False
    assert d["gates"]["supersession"]["successor_path"] is None
    assert "missing" in d["narration"].lower() or "blank" in d["narration"].lower()


def test_no_claim_acquired_when_gate_fires_with_claim_at_brief(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write_handoff(
        repo,
        "successor.md",
        "deployment_state: in_flight\n",
    )
    _write_handoff(
        repo,
        "predecessor.md",
        "deployment_state: continued\n"
        "continued_into: state/handoffs/successor.md\n",
    )

    result = pa.brief(
        "state/handoffs/predecessor.md", repo_root=repo, claim_at_brief=True
    )
    d = result.decision_object

    assert d["gates"]["coast"]["verdict"] == "blocked"
    claim_dir = hub_for_common(repo / ".git")
    if claim_dir.exists():
        stamped = list(claim_dir.rglob("*predecessor*"))
        assert stamped == []
    status = _git(repo, "status", "--porcelain")
    assert status.stdout.strip() == ""


def test_ordinary_in_flight_baton_is_unaffected_by_the_gate(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write_handoff(
        repo,
        "plain.md",
        "deployment_state: in_flight\n",
    )

    result = pa.brief("state/handoffs/plain.md", repo_root=repo)
    d = result.decision_object

    jp_ids = [jp["id"] for jp in d["judgment_points"]]
    assert "j-supersession" not in jp_ids
    assert "supersession" not in d["gates"]
    assert d["directives"] != []


@pytest.mark.parametrize("terminal_state", ["closed", "abandoned"])
def test_a_successorless_terminal_baton_blocks_coast_and_takes_no_claim(tmp_path: Path, terminal_state: str):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write_handoff(repo, "finished.md", f"deployment_state: {terminal_state}\n")

    result = pa.brief("state/handoffs/finished.md", repo_root=repo, claim_at_brief=True)
    d = result.decision_object

    assert d["gates"]["coast"]["verdict"] == "blocked"
    assert "j-terminal" in [jp["id"] for jp in d["judgment_points"]]
    assert d["directives"] == []
    claim_dir = hub_for_common(repo / ".git")
    if claim_dir.exists():
        assert list(claim_dir.rglob("*finished*")) == []
