"""review_prep's stat scan costs the declared and dirty paths, never the tracked count, on a synthetic index."""

from __future__ import annotations

from coordinator_core.benchmarks import stat_dirty_index_parse_scale as bench

SIZES = (1_000, 8_000, 32_000)
BOUND = len(bench.DECLARED) + 1


def _rows(measure, tmp_path):
    rows = []
    for n in SIZES:
        sub = tmp_path / f"n{n}"
        sub.mkdir()
        rows.append(measure(sub, n))
    return rows


def test_undeclared_edits_for_run_stats_within_declared_plus_dirty_as_the_index_grows(tmp_path):
    rows = _rows(bench.measure_undeclared_edits, tmp_path)
    assert [r.n for r in rows] == list(SIZES)
    assert all(0 < r.stats <= BOUND and r.listings <= BOUND for r in rows), [(r.n, r.stats, r.listings) for r in rows]
    assert len({r.stats for r in rows}) == 1


def test_with_no_delta_bases_stats_within_declared_plus_dirty_as_the_index_grows(tmp_path):
    rows = _rows(bench.measure_no_delta_bases, tmp_path)
    assert [r.n for r in rows] == list(SIZES)
    assert all(r.stats <= BOUND and r.listings <= BOUND for r in rows), [(r.n, r.stats, r.listings) for r in rows]
    assert all(r.full_index_parses == 0 for r in rows), [(r.n, r.parse_sites) for r in rows]


def test_undeclared_edits_for_run_candidates_are_recorded_touches_plus_declared_only(tmp_path, monkeypatch):
    from coordinator_core.ops import review_prep
    from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot

    bench.build_review_fixture(tmp_path, 1_000)
    seen = {}

    def fake(repo, record, declared, touched=None):
        seen["touched"] = list(touched)
        return []

    monkeypatch.setattr(stage_dirt_snapshot, "undeclared_edits", fake)
    monkeypatch.setattr(review_prep, "run_touched_paths", lambda *a, **k: ["recorded/touch.py"])
    review_prep.undeclared_edits_for_run(tmp_path, bench.RUN_ID, list(bench.DECLARED), bench.SESSION)
    assert seen["touched"] == sorted({"recorded/touch.py", *bench.DECLARED})
    assert bench.DIRTY not in seen["touched"]
