"""The single-commit batch must be a pure cost change: same segments, fewer spawns.

`build_segments` resolved one `git log --format=%H --name-only <range>` per
distinct range. Measured 2026-08-28 on a 1252-record week that was 1043
spawns and 32.6s process time against a 500ms bar
(state/bug-backlog/2026-08-28-the-weekly-reviewer-scope-costs-1043-spawns-to-narrow-nothing).

98.6% of those ranges are `<sha>~1..<sha>`, which denotes exactly `{sha}` on a
single-parent commit and needs no reachability walk at all. The batch resolves
all of them in one `git log --no-walk --stdin` pass.

What these tests exist to stop is not the speed regressing -- it is the batch
QUIETLY DIVERGING from the path it replaces. The negative spec it must never
violate is the one already written above `build_segments`: git evaluates a
range as one set expression, so ranges must never be combined. These assert
the fast path agrees with the slow path commit-for-commit, and that the three
shapes where `X~1..X` is NOT `{X}` fall back rather than answering wrong.
"""

from __future__ import annotations

import json
import subprocess

import pytest
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

import coordinator_core.ops.review_coverage_core as rcc
from coordinator_core.testing import git_setup


def _git(*args, cwd) -> None:
    git_setup.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        **rcc._CREATIONFLAGS,
    )


def _head(cwd) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        **rcc._CREATIONFLAGS,
    ).stdout.strip()


def _commit(cwd, name: str) -> str:
    (cwd / name).write_text(name, encoding="utf-8")
    _git("add", "--", name, cwd=cwd)
    _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", name, cwd=cwd)
    return _head(cwd)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    _git("init", "-q", str(tmp_path), cwd=tmp_path.parent)
    _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty",
         "-m", "root", cwd=tmp_path)
    return tmp_path


def _records(ranges):
    return [(f"rec{i}.json", {"kind": "diff", "sha_range": r, "verdict": "ok"})
            for i, r in enumerate(ranges)]


def _both_ways(records, cwd, monkeypatch):
    pristine = subprocess.run
    counts = {"batched": 0, "unbatched": 0}

    def _counter(label):
        def _counted(*a, **k):
            counts[label] += 1
            return pristine(*a, **k)

        return _counted

    monkeypatch.setattr(rcc.subprocess, "run", _counter("batched"))
    batched = rcc.build_segments(records, "skip", cwd=str(cwd))

    monkeypatch.setattr(rcc.subprocess, "run", _counter("unbatched"))
    monkeypatch.setattr(rcc, "_batch_single_commit_segments", lambda *a, **k: {})
    unbatched = rcc.build_segments(records, "skip", cwd=str(cwd))

    monkeypatch.setattr(rcc.subprocess, "run", pristine)
    return batched, unbatched, counts["batched"], counts["unbatched"]


def test_batched_and_unbatched_agree_and_the_batch_spawns_less(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    shas = [_commit(repo, f"f{i}.txt") for i in range(6)]
    records = _records([f"{s}~1..{s}" for s in shas])

    batched, unbatched, n_batched, n_unbatched = _both_ways(records, repo, monkeypatch)

    assert json.dumps(batched, sort_keys=True) == json.dumps(unbatched, sort_keys=True), (
        "the batch changed the answer, which is the only thing it must never do"
    )
    assert n_batched < n_unbatched, (
        f"batch spawned {n_batched}, per-range spawned {n_unbatched} — no saving"
    )


def test_a_merge_commit_falls_back_rather_than_over_crediting(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    base = _head(repo)
    _git("checkout", "-q", "-b", "side", cwd=repo)
    side = _commit(repo, "side.txt")
    _git("checkout", "-q", base, cwd=repo)
    _git("checkout", "-q", "-B", "main2", cwd=repo)
    _commit(repo, "main.txt")
    _git("-c", "user.name=t", "-c", "user.email=t@t", "merge", "--no-ff", "-q",
         "-m", "merge", "side", cwd=repo)
    merge = _head(repo)

    records = _records([f"{merge}~1..{merge}"])
    batched, unbatched, _nb, _nu = _both_ways(records, repo, monkeypatch)

    assert json.dumps(batched, sort_keys=True) == json.dumps(unbatched, sort_keys=True)
    assert side in set(batched[0]["shas"]), (
        "the merge's second-parent commit must still be credited — the fast path "
        "answered {X} for a range that means more than X"
    )


def test_a_root_commit_range_falls_back(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _head(repo)
    records = _records([f"{root}~1..{root}"])

    batched, unbatched, _nb, _nu = _both_ways(records, repo, monkeypatch)

    assert json.dumps(batched, sort_keys=True) == json.dumps(unbatched, sort_keys=True)


def test_a_multi_commit_range_is_untouched_by_the_batch(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    first = _commit(repo, "a.txt")
    _commit(repo, "b.txt")
    last = _commit(repo, "c.txt")
    records = _records([f"{first}..{last}"])

    assert rcc._batch_single_commit_segments([f"{first}..{last}"], cwd=str(repo)) == {}

    batched, unbatched, _nb, _nu = _both_ways(records, repo, monkeypatch)
    assert json.dumps(batched, sort_keys=True) == json.dumps(unbatched, sort_keys=True)
    assert len(list(batched[0]["shas"])) == 2, "a..c credits b and c, not a"


def test_only_the_single_commit_shape_is_recognised() -> None:
    m = rcc._SINGLE_COMMIT_RANGE_RE
    assert m.match("abc1234~1..abc1234")
    assert m.match("abc1234^..abc1234")
    assert not m.match("abc1234~1..def5678"), "different endpoints are a real range"
    assert not m.match("abc1234..abc1234")
    assert not m.match("abc1234~2..abc1234")
    assert not m.match("origin/main..HEAD")


def test_an_abbreviated_sha_resolves_to_the_full_sha_in_the_mapping(repo) -> None:
    sha = _commit(repo, "abbr.txt")
    short = sha[:9]
    rng = f"{short}~1..{short}"

    memo = rcc._batch_single_commit_segments([rng], cwd=str(repo))

    assert memo[rng][0] == {sha}, "the mapping must carry %H, never the abbreviation"


def test_an_ambiguous_abbreviation_falls_back_to_the_per_range_path(monkeypatch: pytest.MonkeyPatch) -> None:
    a = "abcdef1" + "0" * 33
    b = "abcdef1" + "1" * 33
    lone = "1234567" + "2" * 33

    def _fake_run(cmd, cwd=None, stdin_text=None):
        if cmd[1] == "cat-file":
            return 0, "\n".join(f"{s} commit" for s in (a, b, lone)), ""
        return 0, "\n".join(f"{s}\x1f{'9' * 40}" for s in (a, b, lone)), ""

    monkeypatch.setattr(rcc, "_run", _fake_run)
    ambiguous = "abcdef1~1..abcdef1"
    exact = f"{a}~1..{a}"
    unique = "1234567~1..1234567"

    memo = rcc._batch_single_commit_segments([ambiguous, exact, unique], cwd=".")

    assert ambiguous not in memo, "git rejects an ambiguous abbreviation; the batch must not pick one"
    assert memo[exact][0] == {a}
    assert memo[unique][0] == {lone}


def test_each_record_is_classified_once(repo, capsys: pytest.CaptureFixture[str]) -> None:
    records = [("p.json", {"scope_kind": "diff", "sha_range": "abc..def;x", "verdict": "ok"})]

    rcc.build_segments(records, "skip", cwd=str(repo))

    assert capsys.readouterr().err.count("unsafe sha_range") == 1
