"""workflow.revise never refuses an ordinary code or doc path outside a staged run's footprint when no plan row
can cover it: the path is recorded as a run widen and the call proceeds. Only an edit-guarded (doctrine) path
still refuses."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import in_run_widen
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

RUN = "warp-2026-12-01-x-75f803-20261201T101437-1e48f4"
INSIDE = "pkg/inside.py"
OUTSIDE = "scripts/lib/producer_box.py"
DOC = "docs/wiki/x.md"
GUARDED = "AGENTS.md"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A staged run with no sizing, hence no plan a W row could land in."""
    (tmp_path / ".git").mkdir()
    for rel in (INSIDE, OUTSIDE, DOC, GUARDED):
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x = 1\n", encoding="utf-8")
    rl.start(tmp_path, RUN)
    manifest = {"doc_writes": [], "rows": [{"id": "X1", "writes": [INSIDE], "writes_under": []}]}
    (rl.run_dir(tmp_path, RUN) / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


def _widened(repo: Path) -> list[str]:
    return in_run_widen.widened_paths(rl.run_dir(repo, RUN))


def test_verbatim_naming_an_outside_code_path_widens_and_never_refuses(repo: Path) -> None:
    outcome: dict = {}
    rl.revise(repo, RUN, verbatim=f"fix {OUTSIDE} so C8 can proceed", outcome=outcome)
    assert "verbatim_refused" not in outcome
    assert OUTSIDE in _widened(repo)


def test_verbatim_naming_an_outside_doc_path_widens_and_never_refuses(repo: Path) -> None:
    outcome: dict = {}
    rl.revise(repo, RUN, verbatim=f"update {DOC} with the new rule", outcome=outcome)
    assert "verbatim_refused" not in outcome
    assert DOC in _widened(repo)


def test_verbatim_without_an_outcome_does_not_raise_for_an_ordinary_path(repo: Path) -> None:
    rl.revise(repo, RUN, verbatim=f"fix {OUTSIDE}")
    assert OUTSIDE in _widened(repo)


def test_handler_reply_for_an_ordinary_outside_path_carries_no_refusal(repo: Path) -> None:
    reply = rl._handler({"run_id": RUN, "verbatim": f"fix {OUTSIDE}"}, repo_root=repo)
    assert [r for r in reply["refused"] if r.get("input") == "verbatim"] == []
    assert OUTSIDE in _widened(repo)


def test_verbatim_widening_to_a_doctrine_path_still_refuses(repo: Path) -> None:
    outcome: dict = {}
    rl.revise(repo, RUN, verbatim=f"widen the footprint to {GUARDED}", outcome=outcome)
    assert outcome["verbatim_refused"]["paths"] == [GUARDED]
    assert GUARDED not in _widened(repo)


def test_add_paths_naming_an_ordinary_path_widens_and_never_refuses(repo: Path) -> None:
    rl.revise(repo, RUN, add_paths=[OUTSIDE], note="also edit it")
    assert OUTSIDE in _widened(repo)


def test_add_paths_naming_a_doctrine_path_still_refuses(repo: Path) -> None:
    with pytest.raises(rl.LedgerRefused) as exc:
        rl.revise(repo, RUN, add_paths=[GUARDED], note="also edit it")
    assert GUARDED in str(exc.value)
    assert GUARDED not in _widened(repo)


def test_add_paths_mixed_records_the_ordinary_path_and_refuses_the_doctrine_one(repo: Path) -> None:
    with pytest.raises(rl.LedgerRefused) as exc:
        rl.revise(repo, RUN, add_paths=[OUTSIDE, GUARDED], note="n")
    assert GUARDED in str(exc.value) and OUTSIDE not in str(exc.value)


def test_withhold_paths_outside_an_ordinary_path_widens_and_never_refuses(repo: Path) -> None:
    rl.revise(repo, RUN, withhold_paths=[{"path": OUTSIDE, "reason": "peer hunks"}])
    assert OUTSIDE in _widened(repo)


def test_a_citation_without_an_edit_verb_widens_nothing(repo: Path) -> None:
    rl.revise(repo, RUN, verbatim=f"the premise was read from {OUTSIDE}")
    assert _widened(repo) == []
