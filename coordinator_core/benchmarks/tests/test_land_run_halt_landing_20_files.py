"""`--halt-landing-files` lands both halt kinds through the commit and gates on commit plus whole-op time."""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest

from coordinator_core import temp_layout
from coordinator_core.benchmarks import land_run_leg_budget_profile as prof
from coordinator_core.benchmarks import record_corpus
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags


pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _shared_under(monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
    """Point `shared_corpus` at `folder`: its managed dir lives until exit and counts as a leak."""
    real = temp_layout.make_managed_temp_dir
    numbers = itertools.count()

    def fake(prefix, repo_root=None):
        if prefix != "record-corpus":
            return real(prefix, repo_root)
        path = folder / f"record-corpus-{next(numbers)}"
        path.mkdir(parents=True)
        return path

    monkeypatch.setattr(record_corpus, "_SHARED", {})
    monkeypatch.setattr(temp_layout, "make_managed_temp_dir", fake)


def _source_repo(source: Path) -> Path:
    """`source` as a repository: a working copy may only be made inside one."""
    source.mkdir(parents=True)
    git_setup.run(["git", "init", "-q", str(source)], check=True, **no_console_creationflags())
    return source


def _whole(case: str, ms: float, committed: bool) -> prof.AxisRow:
    return prof.AxisRow(prof.WHOLE_OP, ms, attribution={"halt_case": case, "committed": committed, "outcome": "x"})


def test_verdict_passes_only_committed_cases_under_the_bar() -> None:
    under = [_whole(case, prof.BAR_MS - 1, True) for case in prof.HALT_CASES]
    assert prof.halt_landing_breaches(under) == []
    over = [_whole(prof.HALT_CASES[0], prof.BAR_MS, True), _whole(prof.HALT_CASES[1], 1.0, False)]
    breaches = prof.halt_landing_breaches(over)
    assert len(breaches) == 2 and "bar" in breaches[0] and "no halt commit" in breaches[1]
    assert prof.halt_landing_breaches(under[:1]) == [f"{prof.HALT_CASES[1]}: no {prof.WHOLE_OP} row"]


def test_the_fixture_names_twenty_files_split_between_products_and_tests() -> None:
    products, tests = prof.halt_landing_paths(20)
    assert len(products) == len(tests) == 10
    with pytest.raises(ValueError):
        prof.halt_landing_paths(1)


def _second_case_copies(monkeypatch: pytest.MonkeyPatch, root: Path, runs: int) -> int:
    from coordinator_core.ops.dispatch_emit.halted_withheld_index import INDEX_DIR

    source = _source_repo(root / "source")
    for i in range(runs):
        run = source / "state" / "warp" / f"peer-{i:04d}"
        run.mkdir(parents=True)
        (run / "run.json").write_text("{}\n", encoding="utf-8")
    (source / INDEX_DIR / "other").mkdir(parents=True)
    (source / INDEX_DIR / "other" / "entry").write_text("1", encoding="utf-8")
    _shared_under(monkeypatch, root / "shared")

    build = prof.build_halt_landing_fixture
    at_entry: list = []
    peers_seen: list = []
    inodes: list = []

    def recording(source_root, files, case, stack, peers=None):
        at_entry.append(record_corpus.copy_count())
        made = build(source_root, files, case, stack, peers)
        peers_seen.append(len(list((made[0] / "state" / "warp").glob("peer-*"))))
        lent = (made[0] / "state" / "warp" / "peer-0000" / "run.json", made[0] / INDEX_DIR / "other" / "entry")
        inodes.append([path.stat().st_ino for path in lent])
        return made

    monkeypatch.setattr(prof, "build_halt_landing_fixture", recording)
    rows = prof.run_halt_landing(source, 4, attribute=False)
    monkeypatch.setattr(prof, "build_halt_landing_fixture", build)
    assert [r.attribution["committed"] for r in rows if r.axis == prof.WHOLE_OP] == [True, True]
    assert peers_seen == [runs, runs]
    assert inodes[0] == inodes[1]  # lent by rename: `copy_count` does not see a copy made outside the corpus
    return record_corpus.copy_count() - at_entry[1]


def test_the_second_case_copies_no_more_at_400_runs_than_at_40(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    small = _second_case_copies(monkeypatch, tmp_path / "small", 40)
    large = _second_case_copies(monkeypatch, tmp_path / "large", 400)
    assert small == large < 40


def test_a_small_halt_landing_commits_for_both_kinds_and_reaches_its_steps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _shared_under(monkeypatch, tmp_path / "shared")
    source = _source_repo(tmp_path / "source")
    rows = prof.run_halt_landing(source, 4, attribute=False)

    reached = {}
    for case in prof.HALT_CASES:
        case_rows = [r for r in rows if r.attribution["halt_case"] == case]
        whole = next(r for r in case_rows if r.axis == prof.WHOLE_OP)
        assert whole.attribution["committed"] is True, whole.attribution
        reached[case] = {r.attribution["leg"] for r in case_rows
                         if r.axis.startswith(prof.LEG_AXIS_PREFIX) and r.attribution["measured"]}
        assert prof.LEG_HALT_COMMIT in reached[case]
        assert {r.attribution["leg"] for r in case_rows if r.axis.startswith(prof.LEG_AXIS_PREFIX)} >= set(prof.HALT_STEP_LEGS)

    assert "halted_record_eviction.close_over" in reached["dependents_unstarted"]
    assert "land_run_halt._land.own_set" in reached["review_blocked"]
