"""
Pytest for coordinator_core.ops.workday_complete_backfill_scan.

Port of: workday-complete-backfill-scan.test.sh (DoE 3a561713, 2026-07-22) —
mirrors the load-bearing subset of that bash fixture suite. This pytest exercises
the SAME logic paths natively in-process via `main()` so the port has its own
fast, agent-klabauter-resident regression net.

De-machined 2026-07-19 (docs/plans/2026-07-19-de-machine-backfill-scan-per-day.md
§ C2): the per-machine apparatus (TM1 per-machine-row, TM5 reconcile-only
exclusivity suppression, TM7/TM9 merge-before-wrap escape hatch, TD1/TD2
dangling-defer) was retired wholesale in lockstep with the module rewrite —
those tests asserted on row/stderr shapes (`<day>\\t<machine>\\t...`,
`NO-EXCLUSIVE-WORK`, `DANGLING-DEFER`) that no longer exist. This file now
covers the per-day predicate (AC1/AC2), the full-day union span (AC3/DEC-3),
and the DEC-5 semantic-shift case explicitly.

Spec backlink: coordinator-content-repo:pln-bash-polyglot-clean-slate-full-5c71ee
Spec backlink: pln-de-machine-workday-complete-ba-f1b7e6 § C2
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import List, Optional

import pytest

from coordinator_core.ops.workday_complete_backfill_scan import (
    TSV_COLUMNS,
    GapRow,
    gap_summary_lines,
    main,
    scan,
)
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

# Declared, not excused: this file's `main()` calls genuinely shell out to
# `git log --after/--before` (see `_window_args` below) to build per-day commit
# windows -- the property under test IS git's own date-window resolution and
# local-timezone interpretation, which no mock stands in for. The module port's
# own oracle-parity contract requires this. The spawn ratchet's `_BASELINE` is
# shrink-only pre-existing residue and is explicitly not the route for this
# file -- coordinator_core/tests/test_no_new_spawning_tests.py Rule 2.
pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

# `_window_args` passes bare (offset-less) date-times to `git log --after/--before`,
# which git's date parser interprets in the INVOKING PROCESS's local system timezone
# (documented git behavior) — a faithfully-reproduced oracle seam, not a bug (see the
# module docstring's negative-spec list). Every commit fixture in this file is stamped
# with an explicit `Z` (UTC) offset, so the window computation and the fixture commit
# instants only agree deterministically when the test process itself runs in UTC. Pin
# it here so results are host/CI-timezone-independent regardless of the local operator's
# or CI runner's `TZ`. Confirmed empirically (2026-07-19 review): without this pin,
# `TZ=Pacific/Auckland` flips 5 of 11 tests in this file (window-boundary and
# root-commit-fallback both drift with the host offset).
os.environ["TZ"] = "UTC"
if hasattr(time, "tzset"):
    time.tzset()


def _git(repo: Path, *args: str, env: Optional[dict] = None) -> str:
    result = git_setup.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=20,
        stdin=subprocess.DEVNULL,
        env=env,
    **no_console_creationflags())
    assert result.returncode == 0, f"git {args} failed: {result.stderr}"
    return result.stdout.strip()


def _make_repo(tmp_path_factory) -> Path:
    repo = tmp_path_factory.mktemp("backfill-repo")
    _git(repo, "init", "-q")
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(repo, "config", "user.email", "test@test.com")
    _git(repo, "config", "user.name", "test")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "archive" / "daily-summaries").mkdir(parents=True)
    return repo


def _commit_on(repo: Path, day: str, msg: str, fname: Optional[str] = None, time_: str = "12:00:00Z") -> str:
    fname = fname or f"f-{day}-{msg.replace(' ', '_')}.txt"
    (repo / fname).write_text(msg + "\n")
    _git(repo, "add", "--", fname)
    env = dict(os.environ)
    env["GIT_AUTHOR_DATE"] = f"{day}T{time_}"
    env["GIT_COMMITTER_DATE"] = f"{day}T{time_}"
    result = git_setup.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", msg],
        capture_output=True,
        text=True,
        timeout=20,
        stdin=subprocess.DEVNULL,
        env=env,
    **no_console_creationflags())
    assert result.returncode == 0, result.stderr
    return _git(repo, "rev-parse", "HEAD")


def _branch_commit_from(repo: Path, branch: str, start_sha: str, day: str, time_: str, msg: str, fname: str) -> str:
    result = git_setup.run(
        ["git", "-C", str(repo), "checkout", "-b", branch, start_sha, "-q"],
        capture_output=True,
        text=True,
        timeout=20,
        stdin=subprocess.DEVNULL,
    **no_console_creationflags())
    if result.returncode != 0:
        _git(repo, "checkout", branch, "-q")
    (repo / fname).write_text(msg + "\n")
    _git(repo, "add", "--", fname)
    env = dict(os.environ)
    env["GIT_AUTHOR_DATE"] = f"{day}T{time_}"
    env["GIT_COMMITTER_DATE"] = f"{day}T{time_}"
    result = git_setup.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", msg],
        capture_output=True,
        text=True,
        timeout=20,
        stdin=subprocess.DEVNULL,
        env=env,
    **no_console_creationflags())
    assert result.returncode == 0, result.stderr
    return _git(repo, "rev-parse", "HEAD")


def _run_scan(repo: Path, monkeypatch, capsys, lookback: int = 14, today: str = "2026-03-15",
              extra_env: Optional[dict] = None) -> int:
    monkeypatch.setenv("COORDINATOR_ROOT", str(repo))
    monkeypatch.setenv("COORDINATOR_ROOT_WARN_SUPPRESS", "1")
    if extra_env:
        for k, v in extra_env.items():
            monkeypatch.setenv(k, v)
    rc = main(["--lookback", str(lookback), "--today", today])
    return rc


@pytest.fixture
def repo(tmp_path_factory):
    return _make_repo(tmp_path_factory)


def test_commit_no_summary_emitted_and_summary_present_excluded(repo, monkeypatch, capsys):
    _commit_on(repo, "2026-02-20", "old (out of lookback)")
    _commit_on(repo, "2026-03-10", "missed day A")
    _commit_on(repo, "2026-03-10", "missed day A second commit")
    _commit_on(repo, "2026-03-12", "covered day")
    (repo / "archive" / "daily-summaries" / "2026-03-12.md").write_text("summary\n")
    (repo / "state" / "week-changelog").mkdir(parents=True)
    (repo / "state" / "week-changelog" / "2026-03-12.md").write_text("changelog\n")

    rc = _run_scan(repo, monkeypatch, capsys)
    out = capsys.readouterr().out

    assert rc == 0
    assert "\n2026-03-10\t" in "\n" + out
    assert "2026-03-12\t" not in out
    assert "2026-03-11\t" not in out
    assert "2026-02-20\t" not in out

    row = next(ln for ln in out.splitlines() if ln.startswith("2026-03-10\t"))
    fields = row.split("\t")
    assert len(fields) == 4 == len(TSV_COLUMNS)
    assert fields[1] == "2"
    assert fields[2] != fields[3]
    assert len(fields[2]) >= 7


def test_scan_returns_the_rows_main_prints(repo, monkeypatch, capsys):
    _commit_on(repo, "2026-03-10", "a")
    _commit_on(repo, "2026-03-10", "b")
    _commit_on(repo, "2026-03-11", "c")
    monkeypatch.setenv("COORDINATOR_ROOT_WARN_SUPPRESS", "1")
    result = scan(str(repo), 14, today="2026-03-15")
    rc = _run_scan(repo, monkeypatch, capsys)
    printed = [ln for ln in capsys.readouterr().out.splitlines() if ln]
    assert rc == 0
    assert [r.tsv() for r in result.rows] == printed
    assert [r.date for r in result.rows] == ["2026-03-10", "2026-03-11"]
    assert result.older_gaps == []


def test_gap_summary_lines_verbatim_and_capped():
    rows = [
        GapRow("2026-03-10", 2, "a" * 7, "b" * 7),
        GapRow("2026-03-11", 1, "c" * 7, "d" * 7),
        GapRow("2026-03-12", 5, "e" * 7, "f" * 7),
    ]
    assert gap_summary_lines(rows) == [
        "2026-03-10  2 commits",
        "2026-03-11  1 commits",
        "2026-03-12  5 commits",
    ]
    assert gap_summary_lines(rows, cap=2) == [
        "2026-03-10  2 commits",
        "2026-03-11  1 commits",
        "+1 more",
    ]


def test_bad_lookback_rejected(repo, monkeypatch, capsys):
    _commit_on(repo, "2026-03-10", "x")
    monkeypatch.setenv("COORDINATOR_ROOT", str(repo))
    rc = main(["--lookback", "0", "--today", "2026-03-15"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "positive integer" in err


def test_lookback_signed_value_rejected(repo, monkeypatch, capsys):
    monkeypatch.setenv("COORDINATOR_ROOT", str(repo))
    rc = main(["--lookback", "+5", "--today", "2026-03-15"])
    assert rc == 1
    assert "got '+5'" in capsys.readouterr().err


def test_bad_today_rejected(repo, monkeypatch, capsys):
    monkeypatch.setenv("COORDINATOR_ROOT", str(repo))
    rc = main(["--lookback", "5", "--today", "not-a-date"])
    assert rc == 1
    assert "got 'not-a-date'" in capsys.readouterr().err


def test_today_invalid_calendar_date_rejected(repo, monkeypatch, capsys):
    monkeypatch.setenv("COORDINATOR_ROOT", str(repo))
    rc = main(["--lookback", "5", "--today", "2026-13-40"])
    assert rc == 1
    assert "got '2026-13-40'" in capsys.readouterr().err


def test_today_valid_date_accepted(repo, monkeypatch, capsys):
    _commit_on(repo, "2026-03-14", "missed day for valid --today test")
    rc = _run_scan(repo, monkeypatch, capsys, lookback=1)
    out = capsys.readouterr().out
    assert rc == 0
    assert "2026-03-14\t" in out


def test_date_minus_end_to_end(repo, monkeypatch, capsys):
    _commit_on(repo, "2026-03-14", "missed day for date-minus test")
    rc = _run_scan(repo, monkeypatch, capsys, lookback=1)
    out = capsys.readouterr().out
    assert rc == 0
    assert "2026-03-14\t" in out


def test_ac1_one_uncovered_day_emits_exactly_one_row(repo, monkeypatch, capsys):
    _commit_on(repo, "2026-03-10", "solo missed-day commit")

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11")
    out = capsys.readouterr().out

    assert rc == 0
    lines = [ln for ln in out.splitlines() if ln]
    assert len(lines) == 1
    fields = lines[0].split("\t")
    assert len(fields) == 4
    day, count, base, tip = fields
    assert day == "2026-03-10"
    assert count == "1"
    assert len(base) >= 7 and len(tip) >= 7
    assert fields[2] == fields[3]


@pytest.mark.parametrize(
    "changelog_fname,summary_fname",
    [
        ("2026-03-10.md", "2026-03-10.md"),
        ("2026-03-10-somemachine.md", "2026-03-10-somemachine.md"),
    ],
)
def test_ac2_transition_tolerant_coverage_suppresses_row(repo, monkeypatch, capsys, changelog_fname, summary_fname):
    _commit_on(repo, "2026-03-10", "covered-by-either-shape commit")
    (repo / "archive" / "daily-summaries" / summary_fname).write_text("covered\n")
    week_changelog_dir = repo / "state" / "week-changelog"
    week_changelog_dir.mkdir(parents=True)
    (week_changelog_dir / changelog_fname).write_text("covered\n")

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11")
    out = capsys.readouterr().out

    assert rc == 0
    assert "2026-03-10\t" not in out


def test_ac2_summary_only_no_longer_suppresses_row(repo, monkeypatch, capsys):
    _commit_on(repo, "2026-03-10", "summary written before changelog step ran")
    (repo / "archive" / "daily-summaries" / "2026-03-10.md").write_text("summary only\n")

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11")
    out = capsys.readouterr().out

    assert rc == 0
    assert "2026-03-10\t" in out


def test_ac2_changelog_only_dangling_link_no_longer_suppresses_row(repo, monkeypatch, capsys):
    _commit_on(repo, "2026-03-10", "changelog block written, summary never written")
    week_changelog_dir = repo / "state" / "week-changelog"
    week_changelog_dir.mkdir(parents=True)
    (week_changelog_dir / "2026-03-10.md").write_text(
        "## 2026-03-10 — some-machine\n\n"
        "**Links:** archive/daily-summaries/2026-03-10-some-machine.md (never written)\n"
    )

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11")
    out = capsys.readouterr().out

    assert rc == 0
    assert "2026-03-10\t" in out


def _write_synthesized_stub(path, day: str, host: str = "some-machine") -> None:
    path.write_text(
        f"## {day} — {host} (synthesized backfill)\n"
        "\n"
        "**Commits:** 1 (oldest: abc1234, newest: abc1234)\n"
        "**Scope:** (synthesized — daily ceremony skipped, no human-curated narrative)\n"
        "\n"
        "### Commit log\n"
        "\n"
        "```\n"
        "abc1234 a commit\n"
        "```\n"
    )


def test_synthesized_backfill_stub_does_not_suppress_row(repo, monkeypatch, capsys):
    _commit_on(repo, "2026-03-10", "day only covered by a synthesized stub")
    (repo / "archive" / "daily-summaries" / "2026-03-10.md").write_text("summary\n")
    week_changelog_dir = repo / "state" / "week-changelog"
    week_changelog_dir.mkdir(parents=True)
    _write_synthesized_stub(week_changelog_dir / "2026-03-10-some-machine-backfill.md", "2026-03-10")

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11")
    captured = capsys.readouterr()

    assert rc == 0
    assert "2026-03-10\t" in captured.out
    assert "synthesized backfill stub" in captured.err
    assert "2026-03-10-some-machine-backfill.md" in captured.err


def test_archived_synthesized_backfill_stub_does_not_suppress_row(repo, monkeypatch, capsys):
    _commit_on(repo, "2026-03-10", "day only covered by an archived synthesized stub")
    (repo / "archive" / "daily-summaries" / "2026-03-10.md").write_text("summary\n")
    archived_week = repo / "archive" / "week-changelogs" / "2026-03-09"
    archived_week.mkdir(parents=True)
    _write_synthesized_stub(archived_week / "2026-03-10-some-machine-backfill.md", "2026-03-10")

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11")
    out = capsys.readouterr().out

    assert rc == 0
    assert "2026-03-10\t" in out


def test_synthesized_backfill_stub_alongside_real_block_still_covers(repo, monkeypatch, capsys):
    _commit_on(repo, "2026-03-10", "day with both a stub and a real block")
    (repo / "archive" / "daily-summaries" / "2026-03-10.md").write_text("summary\n")
    week_changelog_dir = repo / "state" / "week-changelog"
    week_changelog_dir.mkdir(parents=True)
    _write_synthesized_stub(week_changelog_dir / "2026-03-10-some-machine-backfill.md", "2026-03-10")
    (week_changelog_dir / "2026-03-10.md").write_text("## 2026-03-10 — real curated narrative\n")

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11")
    out = capsys.readouterr().out

    assert rc == 0
    assert "2026-03-10\t" not in out


def test_archived_week_changelog_block_still_counts_as_covered(repo, monkeypatch, capsys):
    _commit_on(repo, "2026-03-10", "day whose week has since been archived")
    (repo / "archive" / "daily-summaries" / "2026-03-10.md").write_text("summary\n")
    archived_week = repo / "archive" / "week-changelogs" / "2026-03-09"
    archived_week.mkdir(parents=True)
    (archived_week / "2026-03-10.md").write_text("archived block\n")

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11")
    out = capsys.readouterr().out

    assert rc == 0
    assert "2026-03-10\t" not in out


def test_archived_week_changelog_block_alone_still_reports_gap(repo, monkeypatch, capsys):
    """The archive lookup is a live-vs-archived LOCATION tolerance for one artifact
    type, never a re-entry point for the retired cross-artifact-type OR: an
    archived changelog block with no daily summary is still a gap."""
    _commit_on(repo, "2026-03-10", "archived block, summary never written")
    archived_week = repo / "archive" / "week-changelogs" / "2026-03-09"
    archived_week.mkdir(parents=True)
    (archived_week / "2026-03-10.md").write_text("archived block\n")

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11")
    out = capsys.readouterr().out

    assert rc == 0
    assert "2026-03-10\t" in out


def test_state_root_unresolvable_with_commits_reports_gap_even_if_summary_present(repo, monkeypatch, capsys):
    """`state_root=None` (unresolvable seam, see `_resolve_state_root_seam`) must
    fail toward flagging a gap, not toward silently treating the changelog side as
    satisfied. Simulated here by pointing COORDINATOR_ROOT at the repo but exercising
    `_day_covered` directly with state_root=None, mirroring what the seam returns
    when it cannot resolve."""
    from coordinator_core.ops.workday_complete_backfill_scan import _day_covered

    (repo / "archive" / "daily-summaries" / "2026-03-10.md").write_text("summary\n")
    assert _day_covered(str(repo), None, "2026-03-10") is False


def test_ac3_full_day_union_span_picks_global_base_and_tip(repo, monkeypatch, capsys):
    day = "2026-03-14"

    root_sha = _commit_on(repo, "2026-03-12", "shared root", fname="root.txt")

    m1_early = _branch_commit_from(repo, f"work/m1/{day}", root_sha, day, "08:00:00Z", "m1 early", "m1.txt")

    _git(repo, "checkout", "main", "-q")
    main_mid = _commit_on(repo, day, "main mid-day commit", fname="main-mid.txt", time_="12:00:00Z")

    m2_late = _branch_commit_from(repo, f"work/m2/{day}", root_sha, day, "20:00:00Z", "m2 late", "m2.txt")

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-15")
    out = capsys.readouterr().out

    assert rc == 0
    lines = [ln for ln in out.splitlines() if ln.startswith(f"{day}\t")]
    assert len(lines) == 1
    fields = lines[0].split("\t")
    assert len(fields) == 4
    _, count, base, tip = fields

    assert count == "3"
    assert base == root_sha
    assert tip == m2_late
    assert tip != m1_early
    assert tip != main_mid


def test_ac3_union_reads_owner_prefixed_and_legacy_branches(repo, monkeypatch, capsys):
    monkeypatch.setenv("COORDINATOR_BRANCH_OWNER", "alice")
    day = "2026-03-14"
    root_sha = _commit_on(repo, "2026-03-12", "shared root", fname="root.txt")
    _branch_commit_from(repo, f"work/m1/{day}", root_sha, day, "08:00:00Z", "legacy early", "m1.txt")
    _git(repo, "checkout", "main", "-q")
    owned_late = _branch_commit_from(
        repo, f"alice/m2/{day}", root_sha, day, "20:00:00Z", "owned late", "m2.txt"
    )
    _git(repo, "checkout", "main", "-q")
    _branch_commit_from(repo, f"bob/m3/{day}", root_sha, day, "22:00:00Z", "other owner", "m3.txt")
    _git(repo, "checkout", "main", "-q")

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-15")
    out = capsys.readouterr().out

    assert rc == 0
    line = next(ln for ln in out.splitlines() if ln.startswith(f"{day}\t"))
    _, count, base, tip = line.split("\t")
    assert (count, base, tip) == ("2", root_sha, owned_late)


def test_ac3_count_exceeds_the_base_tip_range_it_is_reported_beside(
    repo, monkeypatch, capsys
):
    day = "2026-03-16"
    root_sha = _commit_on(repo, "2026-03-13", "shared root", fname="rootc.txt")
    m1_early = _branch_commit_from(repo, f"work/m1/{day}", root_sha, day, "08:00:00Z", "m1 early", "c1.txt")
    _git(repo, "checkout", "main", "-q")
    main_mid = _commit_on(repo, day, "main mid", fname="c2.txt", time_="12:00:00Z")
    m2_late = _branch_commit_from(repo, f"work/m2/{day}", root_sha, day, "20:00:00Z", "m2 late", "c3.txt")

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-17")
    out = capsys.readouterr().out
    assert rc == 0

    line = next(ln for ln in out.splitlines() if ln.startswith(f"{day}\t"))
    _, count, base, tip = line.split("\t")

    in_range = _git(repo, "rev-list", f"{base}..{tip}").split()
    assert len(in_range) == 1 and in_range[0] == m2_late
    assert int(count) == 3
    assert len(in_range) != int(count)
    assert m1_early not in in_range and main_mid not in in_range


def test_empty_output_when_all_covered(repo, monkeypatch, capsys):
    _commit_on(repo, "2026-03-13", "covered")
    (repo / "archive" / "daily-summaries" / "2026-03-13.md").write_text("s\n")
    (repo / "state" / "week-changelog").mkdir(parents=True)
    (repo / "state" / "week-changelog" / "2026-03-13.md").write_text("c\n")
    rc = _run_scan(repo, monkeypatch, capsys)
    out = capsys.readouterr().out
    assert rc == 0
    assert out == ""


def test_empty_output_when_no_commit_window(repo, monkeypatch, capsys):
    rc = _run_scan(repo, monkeypatch, capsys, lookback=3, today="2026-03-11")
    out = capsys.readouterr().out
    assert rc == 0
    assert out == ""


# ---------------------------------------------------------------------------
# DEC-5: per-day predicate semantics — a day carrying BOTH artifact types
# (changelog block + daily summary, per the 2026-08-06 AND fix) is "covered,"
# even if they belong to one machine (M1) and a DIFFERENT machine (M2) has
# genuinely older, unrecorded co-committed work on that same day. This is the
# INTENTIONAL semantic shift from the pre-de-machining behavior: retiring
# per-machine EXCLUSIVITY ATTRIBUTION wholesale (2026-07-19 PM ruling) means
# the prior TM5/TM6 "reconcile-only machine" false-negative guard rail, and
# the finer-grained per-machine coverage check it protected against, are BOTH
# gone — coverage is now day-level, full stop. See DEC-5
# (docs/plans/2026-07-19-de-machine-backfill-scan-per-day.md) and the
# 2026-07-01 multi-machine-coverage blind-spot-1 plan
# (docs/plans/2026-07-01-workday-complete-multi-machine-coverage.md) /
# 2026-06-30 machine-a incident it documents, whose per-machine coverage check
# this scanner deliberately no longer performs.
# ---------------------------------------------------------------------------


def test_dec5_any_block_covers_the_day_even_with_older_unrecorded_peer_work(repo, monkeypatch, capsys):
    day = "2026-03-20"
    root_sha = _commit_on(repo, "2026-03-18", "shared root", fname="root2.txt")

    _branch_commit_from(repo, f"work/m2/{day}", root_sha, day, "08:00:00Z", "m2 older unrecorded work", "m2older.txt")

    (repo / "archive" / "daily-summaries" / f"{day}.md").write_text("m1's summary\n")
    week_changelog_dir = repo / "state" / "week-changelog"
    week_changelog_dir.mkdir(parents=True)
    (week_changelog_dir / f"{day}.md").write_text("m1's block\n")

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-21")
    out = capsys.readouterr().out

    assert rc == 0
    assert f"{day}\t" not in out


def _cover_day(repo: Path, day: str, anchor_line: Optional[str]) -> None:
    body = "summary\n" if anchor_line is None else f"summary\n{anchor_line}\n"
    (repo / "archive" / "daily-summaries" / f"{day}.md").write_text(body)
    wc = repo / "state" / "week-changelog"
    wc.mkdir(parents=True, exist_ok=True)
    (wc / f"{day}.md").write_text("changelog block\n")


def _rows(out: str, day: str) -> List[List[str]]:
    return [ln.split("\t") for ln in out.splitlines() if ln.startswith(f"{day}\t")]


def test_tip_align_anchor_before_later_same_day_commit_emits_row(repo, monkeypatch, capsys):
    day = "2026-03-10"
    early = _commit_on(repo, day, "early", fname="e.txt", time_="08:00:00Z")
    later = _commit_on(repo, day, "later", fname="l.txt", time_="18:00:00Z")
    _cover_day(repo, day, f"covered_tip_sha: {early}")

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11")
    out = capsys.readouterr().out

    assert rc == 0
    rows = _rows(out, day)
    assert len(rows) == 1
    assert rows[0][3] == later


def test_tip_align_anchor_at_day_tip_emits_no_row(repo, monkeypatch, capsys):
    day = "2026-03-10"
    _commit_on(repo, day, "early", fname="e.txt", time_="08:00:00Z")
    tip = _commit_on(repo, day, "later", fname="l.txt", time_="18:00:00Z")
    _cover_day(repo, day, f"covered_tip_sha: {tip}")

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11")

    assert rc == 0
    assert _rows(capsys.readouterr().out, day) == []


def test_tip_align_anchor_descending_from_tip_emits_no_row(repo, monkeypatch, capsys):
    day, next_day = "2026-03-10", "2026-03-11"
    _commit_on(repo, day, "day tip", fname="d.txt")
    nxt = _commit_on(repo, next_day, "next day tip", fname="n.txt")
    _cover_day(repo, day, f"covered_tip_sha: {nxt}")
    _cover_day(repo, next_day, f"covered_tip_sha: {nxt}")

    rc = _run_scan(repo, monkeypatch, capsys, lookback=2, today="2026-03-12")
    out = capsys.readouterr().out

    assert rc == 0
    assert _rows(out, day) == []
    assert _rows(out, next_day) == []


@pytest.mark.parametrize("anchor_newest", [False, True])
def test_tip_align_reuses_summary_coverage_across_divergent_branches(repo, monkeypatch, capsys, anchor_newest):
    day = "2026-03-10"
    root = _commit_on(repo, "2026-03-08", "shared root", fname="root.txt")
    m2 = _branch_commit_from(repo, f"work/m2/{day}", root, day, "08:00:00Z", "m2 work", "m2.txt")
    _git(repo, "checkout", "main", "-q")
    newest = _commit_on(repo, day, "main tip", fname="mt.txt", time_="20:00:00Z")
    first, peer = (newest, m2) if anchor_newest else (m2, newest)
    _cover_day(repo, day, f"covered_tip_sha: {first}")

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11")
    assert rc == 0
    assert len(_rows(capsys.readouterr().out, day)) == 1

    (repo / "archive" / "daily-summaries" / f"{day}-peer.md").write_text(
        f"peer summary\ncovered_tip_sha: {peer}\n", encoding="utf-8",
    )

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11")

    assert rc == 0
    assert _rows(capsys.readouterr().out, day) == []


def test_rollup_frontmatter_covers_each_pinned_ref(repo, monkeypatch, capsys):
    day = "2026-03-10"
    root = _commit_on(repo, "2026-03-08", "shared root", fname="root.txt")
    peer = _branch_commit_from(repo, f"work/m2/{day}", root, day, "08:00:00Z", "peer work", "peer.txt")
    _git(repo, "checkout", "main", "-q")
    local = _commit_on(repo, day, "local work", fname="local.txt", time_="20:00:00Z")
    _cover_day(repo, day, f"covered_tip_sha: {local}\ncovered_ref_tips: [{local}, {peer}]")
    assert _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11") == 0
    assert len(_rows(capsys.readouterr().out, day)) == 1

    summary = repo / "archive" / "daily-summaries" / f"{day}.md"
    summary.write_text(f"---\ncovered_tip_sha: {local}\ncovered_ref_tips: [{local}, {peer}]\n---\n", encoding="utf-8")
    assert _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11") == 0
    assert _rows(capsys.readouterr().out, day) == []


def test_tip_align_anchor_none_emits_no_row_and_warns(repo, monkeypatch, capsys):
    day = "2026-03-10"
    _commit_on(repo, day, "a commit", fname="a.txt")
    _cover_day(repo, day, "covered_tip_sha: none")

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11")
    captured = capsys.readouterr()

    assert rc == 0
    assert _rows(captured.out, day) == []
    assert any(day in ln and "WARN" in ln for ln in captured.err.splitlines())


def _anchored_day_files(repo: Path, day: str, sha_line: str, with_block: bool) -> None:
    summaries = repo / "archive" / "daily-summaries"
    summaries.mkdir(parents=True, exist_ok=True)
    (summaries / f"{day}-machine-a.md").write_text(
        f"---\ncovered_machine: null\n---\nsummary\n{sha_line}\n"
    )
    if with_block:
        wc = repo / "state" / "week-changelog"
        wc.mkdir(parents=True, exist_ok=True)
        (wc / f"{day}.md").write_text("changelog block\n")


def test_short_tip_prefix_anchor_with_null_machine_covers_day(repo, monkeypatch, capsys):
    day = "2026-03-10"
    _commit_on(repo, day, "early", fname="e.txt", time_="08:00:00Z")
    tip = _commit_on(repo, day, "later", fname="l.txt", time_="18:00:00Z")
    _anchored_day_files(repo, day, f"covered_tip_sha: {tip[:8]}", with_block=True)

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11")
    captured = capsys.readouterr()

    assert rc == 0
    assert _rows(captured.out, day) == []
    assert not any("WARN" in ln for ln in captured.err.splitlines())


def test_short_anchor_before_later_commit_is_still_a_gap(repo, monkeypatch, capsys):
    day = "2026-03-10"
    early = _commit_on(repo, day, "early", fname="e.txt", time_="08:00:00Z")
    later = _commit_on(repo, day, "later", fname="l.txt", time_="18:00:00Z")
    _anchored_day_files(repo, day, f"covered_tip_sha: {early[:8]}", with_block=True)

    _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11")

    rows = _rows(capsys.readouterr().out, day)
    assert len(rows) == 1 and rows[0][3] == later


def test_unmatched_short_anchor_stays_covered_with_warn(repo, monkeypatch, capsys):
    day = "2026-03-10"
    _commit_on(repo, day, "a commit", fname="a.txt")
    _anchored_day_files(repo, day, "covered_tip_sha: deadbee", with_block=True)

    _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11")
    captured = capsys.readouterr()

    assert _rows(captured.out, day) == []
    assert any(day in ln and "WARN" in ln for ln in captured.err.splitlines())


def test_anchored_day_without_changelog_block_is_flagged_by_changelog_leg(
    repo, monkeypatch, capsys
):
    day = "2026-03-10"
    tip = _commit_on(repo, day, "a commit", fname="a.txt")
    _anchored_day_files(repo, day, f"covered_tip_sha: {tip[:8]}", with_block=False)

    _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11")

    assert len(_rows(capsys.readouterr().out, day)) == 1


def test_tip_align_anchor_only_inside_fence_is_treated_as_missing(repo, monkeypatch, capsys):
    day = "2026-03-10"
    sha = _commit_on(repo, day, "a commit", fname="a.txt")
    _cover_day(repo, day, f"```\ncovered_tip_sha: {sha}\n```")

    rc = _run_scan(repo, monkeypatch, capsys, lookback=1, today="2026-03-11")
    captured = capsys.readouterr()

    assert rc == 0
    assert _rows(captured.out, day) == []
    assert any(day in ln and "WARN" in ln for ln in captured.err.splitlines())


def _day_back(n: int, today: str = "2026-03-15") -> str:
    from datetime import date, timedelta

    return (date.fromisoformat(today) - timedelta(days=n)).isoformat()


def test_older_gaps_report_uncovered_commit_days_before_window(repo, monkeypatch, capsys):
    for n in range(20, 26):
        _commit_on(repo, _day_back(n), f"old {n}")
    monkeypatch.setenv("COORDINATOR_ROOT", str(repo))
    result = scan(str(repo), 14, "2026-03-15")
    assert result.older_gaps == [_day_back(n) for n in range(25, 19, -1)]
    assert result.rows == []


def test_older_gaps_stop_at_coverage_frontier(repo, monkeypatch, capsys):
    from coordinator_core.session import record_homes

    _commit_on(repo, _day_back(40), "beyond frontier")
    frontier = _day_back(30)
    sha = _commit_on(repo, frontier, "frontier")
    (repo / "archive" / "daily-summaries" / f"{frontier}.md").write_text(f"s\ncovered_tip_sha: {sha}\n")
    changelog = Path(record_homes.home_dir(str(repo), "week-changelog"))
    changelog.mkdir(parents=True)
    (changelog / f"{frontier}.md").write_text("block\n")
    _commit_on(repo, _day_back(22), "inside")
    result = scan(str(repo), 14, "2026-03-15")
    assert result.older_gaps == [_day_back(22)]


def test_older_gaps_bounded_by_ceiling_without_covered_day(repo):
    from coordinator_core.ops.workday_complete_backfill_scan import OLDER_GAPS_CEILING_DAYS

    _commit_on(repo, _day_back(OLDER_GAPS_CEILING_DAYS + 10), "past ceiling")
    _commit_on(repo, _day_back(OLDER_GAPS_CEILING_DAYS - 5), "inside ceiling")
    result = scan(str(repo), 14, "2026-03-15")
    assert result.older_gaps == [_day_back(OLDER_GAPS_CEILING_DAYS - 5)]


def test_main_writes_older_gaps_stderr_line_and_keeps_tsv_four_columns(repo, monkeypatch, capsys):
    from coordinator_core.ops.workday_complete_backfill_scan import OLDER_GAPS_PREFIX

    _commit_on(repo, _day_back(21), "a")
    _commit_on(repo, _day_back(20), "b")
    _commit_on(repo, _day_back(3), "recent")
    assert _run_scan(repo, monkeypatch, capsys) == 0
    cap = capsys.readouterr()
    assert f"{OLDER_GAPS_PREFIX} 2 day(s), {_day_back(21)}..{_day_back(20)}" in cap.err
    assert cap.out.splitlines(), "recent gap row expected on stdout"
    for line in cap.out.splitlines():
        assert len(line.split("\t")) == len(TSV_COLUMNS)


def _three_commit_day(repo: Path, day: str) -> List[str]:
    return [
        _commit_on(repo, day, f"c{i}", fname=f"{day}-{i}.txt", time_=f"{8 + i:02d}:00:00Z")
        for i in range(3)
    ]


def _thin_vs_full_repo(repo: Path):
    thin_day, full_day = "2026-03-10", "2026-03-11"
    thin = _three_commit_day(repo, thin_day)
    full = _three_commit_day(repo, full_day)
    _cover_day(repo, thin_day, f"covered_tip_sha: {thin[-1]}")
    _cover_day(repo, full_day, "covered_tip_sha: {}\ncites {} {}".format(full[-1], full[0], full[1]))
    return thin_day, full_day


def test_thin_covered_day_is_emitted_and_full_standard_day_is_not(repo, monkeypatch, capsys):
    from coordinator_core.ops.workday_complete_backfill_scan import THIN_SUMMARY_PREFIX

    thin_day, full_day = _thin_vs_full_repo(repo)
    monkeypatch.setenv("COORDINATOR_ROOT", str(repo))
    monkeypatch.setenv("COORDINATOR_ROOT_WARN_SUPPRESS", "1")
    assert main(["--today", "2026-03-15"]) == 0
    cap = capsys.readouterr()
    assert [ln.split("\t")[0] for ln in cap.out.splitlines()] == [thin_day]
    assert f"{THIN_SUMMARY_PREFIX} {thin_day}: summary cites 1 in-range commit SHAs vs 3" in cap.err
    assert full_day not in cap.out


def test_scan_library_entry_reports_thin_reason_only_for_the_emitted_day(repo, monkeypatch):
    thin_day, _full = _thin_vs_full_repo(repo)
    result = scan(str(repo), 14, "2026-03-15")
    assert [r.date for r in result.rows] == [thin_day]
    assert list(result.thin) == [thin_day]


def _completion_records(repo: Path, day: str, n: int) -> None:
    base = repo / "archive" / "completed" / day[:7]
    base.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        (base / f"{day}-entry-{i}.md").write_text(
            f"---\ntitle: entry {i}\ncreated: {day}\n---\nbody\n", encoding="utf-8"
        )


def test_completion_entries_at_least_twice_the_bullets_make_a_day_thin(repo, monkeypatch, capsys):
    day = "2026-03-10"
    shas = _three_commit_day(repo, day)
    _cover_day(repo, day, f"covered_tip_sha: {shas[-1]}\n## Work Completed\n- one\n")
    _completion_records(repo, day, 3)
    monkeypatch.setenv("COORDINATOR_ROOT", str(repo))
    monkeypatch.setenv("COORDINATOR_ROOT_WARN_SUPPRESS", "1")
    assert main(["--today", "2026-03-15"]) == 0
    cap = capsys.readouterr()
    assert [ln.split("\t")[0] for ln in cap.out.splitlines()] == [day]
    assert "3 completion entries vs 1 Work Completed bullets" in cap.err


def test_completion_entries_below_twice_the_bullets_leave_the_day_covered(repo, monkeypatch, capsys):
    day = "2026-03-10"
    shas = _three_commit_day(repo, day)
    _cover_day(
        repo,
        day,
        f"covered_tip_sha: {shas[-1]}\n## Work Completed\n- {shas[0]}\n- {shas[1]}\n- three\n",
    )
    _completion_records(repo, day, 3)
    monkeypatch.setenv("COORDINATOR_ROOT", str(repo))
    monkeypatch.setenv("COORDINATOR_ROOT_WARN_SUPPRESS", "1")
    assert main(["--today", "2026-03-15"]) == 0
    assert capsys.readouterr().out == ""


def test_explicit_repo_root_other_than_cwd_scans_that_repo(repo, tmp_path, monkeypatch, capsys):
    thin_day, full_day = _thin_vs_full_repo(repo)
    elsewhere = tmp_path / "not-the-repo"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.delenv("COORDINATOR_ROOT", raising=False)
    assert main(["--repo-root", str(repo), "--today", "2026-03-15"]) == 0
    assert [ln.split("\t")[0] for ln in capsys.readouterr().out.splitlines()] == [thin_day]
    assert [r.date for r in scan(str(repo), 14, "2026-03-15").rows] == [thin_day]
