"""Tests for the distill run cost model and the benchmark's fates fixture."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.benchmarks.distill_run_cost import build_fates, disposal_manifest_for
from coordinator_core.distill import manifest_schema as schema
from coordinator_core.distill.run_cost import project_run_cost, scoped_files_sha256
from coordinator_core.ops.distill_scope import record_synthesis_cost
import pytest

_G1 = "docs" + "/wiki/g1.md"
_G2 = "docs" + "/wiki/g2.md"


def _write(root: Path, rel: str, size: int) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * size)


def _payload(batches: list[list[str]], guides: dict[str, str], batch_extra: dict | None = None) -> dict:
    batch_extra = batch_extra or {}
    return {
        "runId": "r",
        "repoRoot": "/r",
        "wikiDirs": ["docs/wiki"],
        "wikiSlugs": guides,
        "wikiSlugCount": len(guides),
        "batch_count": len(batches),
        "total_file_count": sum(len(b) for b in batches),
        "batches": [
            {"batchId": f"batch-{i}", "files": b, "description": "d", "formatHints": {}, **batch_extra.get(i, {})}
            for i, b in enumerate(batches, start=1)
        ],
    }


def test_dispatches_and_bytes_default_lists_every_guide_to_every_agent(tmp_path: Path) -> None:
    for name, size in (("a.md", 100), ("b.md", 200), ("c.md", 300)):
        _write(tmp_path, name, size)
    _write(tmp_path, _G1, 1000)
    _write(tmp_path, _G2, 2000)
    payload = _payload([["a.md", "b.md"], ["c.md"]], {"g1": _G1, "g2": _G2})

    cost = project_run_cost(payload, tmp_path)

    phases = cost["dispatches_by_phase"]
    assert {k: phases[k] for k in ("load", "scan")} == {"load": 1 + 2 + 1, "scan": 2}
    assert phases["synthesis"] > 0
    assert cost["scan_bytes_split"] == {"files": 600, "guides": 2 * 3000}
    assert cost["input_bytes_by_phase"]["scan"] == 600 + 6000
    assert cost["input_bytes_by_phase"]["load"] > 0
    assert cost["unreadable_files"] == []


def test_digests_and_relevant_guides_shrink_scan_bytes_but_not_the_scoped_set(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", 5000)
    _write(tmp_path, "d/a.digest", 50)
    _write(tmp_path, _G1, 1000)
    _write(tmp_path, _G2, 2000)
    guides = {"g1": _G1, "g2": _G2}
    before = project_run_cost(_payload([["a.md"]], guides), tmp_path)
    after = project_run_cost(
        _payload([["a.md"]], guides, {1: {"digests": {"a.md": "d/a.digest"}, "relevantGuides": [_G1]}}),
        tmp_path,
    )

    assert before["input_bytes_by_phase"]["scan"] == 5000 + 3000
    assert after["input_bytes_by_phase"]["scan"] == 50 + 1000
    assert after["scoped_files_sha256"] == before["scoped_files_sha256"]


def test_relevant_guides_as_emitted_entry_dicts_are_costed_by_path(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", 10)
    _write(tmp_path, _G1, 1000)
    guides = {"g1": _G1}
    entry = {"slug": "g1", "path": _G1, "outline": ["# G"]}
    cost = project_run_cost(_payload([["a.md"]], guides, {1: {"relevantGuides": [entry]}}), tmp_path)
    assert cost["scan_bytes_split"]["guides"] == 1000


def test_scan_prompt_tokens_are_per_batch_files_plus_guides(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", 40_000)
    _write(tmp_path, "b.md", 80_000)
    _write(tmp_path, _G1, 4_000)
    payload = _payload([["a.md"], ["b.md"]], {"g1": _G1})

    cost = project_run_cost(payload, tmp_path)

    assert cost["scan_prompt_tokens_by_batch"] == [11_000, 21_000]
    assert cost["max_scan_prompt_tokens"] == 21_000


def test_scan_prompt_tokens_price_the_digest_not_the_file(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", 800_000)
    _write(tmp_path, "d/a.digest", 4_000)
    payload = _payload([["a.md"]], {}, {1: {"digests": {"a.md": "d/a.digest"}}})
    assert project_run_cost(payload, tmp_path)["max_scan_prompt_tokens"] == 1_000
    assert project_run_cost(_payload([["a.md"]], {}), tmp_path)["max_scan_prompt_tokens"] == 200_000


def test_slug_shards_add_load_dispatches(tmp_path: Path) -> None:
    guides = {f"slug-{i:04d}": f"docs/wiki/{'p' * 200}-{i}.md" for i in range(200)}
    cost = project_run_cost(_payload([["a.md"]], guides), tmp_path)
    shards = cost["dispatches_by_phase"]["load"] - 1 - 1
    assert shards > 1


def test_synthesis_phase_is_priced_from_topics(tmp_path: Path) -> None:
    from coordinator_core.ops.distill_scope import projected_topics, synthesis_cost

    one = project_run_cost(_payload([["a.md"]], {}), tmp_path)
    many = project_run_cost(_payload([[f"f{i}.md" for i in range(44)]], {}), tmp_path)
    per = synthesis_cost(projected_topics(44))

    assert one["dispatches_by_phase"]["synthesis"] == schema.SYNTHESIS_FIXED_AGENTS + synthesis_cost(1).agents
    assert many["dispatches_by_phase"]["synthesis"] == schema.SYNTHESIS_FIXED_AGENTS + per.agents
    assert many["synthesis_tokens"] == schema.SYNTHESIS_FIXED_TOKENS + per.tokens
    assert many["synthesis_minutes"] == schema.SYNTHESIS_FIXED_MINUTES + per.minutes
    assert "synthesis" not in many["input_bytes_by_phase"]

    topical = project_run_cost(
        _payload([[f"f{i}.md" for i in range(44)]], {}, {1: {"topic": "t1"}}), tmp_path
    )
    assert topical["synthesis_tokens"] == schema.SYNTHESIS_FIXED_TOKENS + synthesis_cost(1).tokens


def test_projection_is_the_shared_scope_projection_over_the_measured_shape(tmp_path):
    from coordinator_core.ops.distill_scope import projected_cost, projected_topics, run_fixed_cost

    guides = {"g1": _G1}
    _write(tmp_path, "a.md", 4_000)
    _write(tmp_path, "b.md", 8_000)
    _write(tmp_path, _G1, 2_000)
    payload = {**_payload([["a.md"], ["b.md"]], guides), "argsInlined": True}
    cost = project_run_cost(payload, tmp_path)

    shared = projected_cost(run_fixed_cost(), topics=projected_topics(2), batches=2, scan_bytes=12_000 + 2 * 2_000)
    assert cost["projected"] == {"agents": shared.agents, "tokens": shared.tokens, "minutes": shared.minutes}
    assert cost["projected"]["agents"] == sum(cost["dispatches_by_phase"].values())


def test_run_records_add_no_scan_agent_and_add_to_the_price_of_other_files(tmp_path: Path) -> None:
    records = ["state/warp/r1/run.json", "state/warp/r2/halted.json"]
    for rel in ["a.md", *records]:
        _write(tmp_path, rel, 4_000)
    plain = project_run_cost(_payload([["a.md"]], {}), tmp_path)
    mixed = project_run_cost(_payload([["a.md", records[0]], [records[1]]], {}), tmp_path)
    lifted = record_synthesis_cost(2)

    assert mixed["dispatches_by_phase"]["scan"] == 1
    assert mixed["input_bytes_by_phase"]["scan"] == 4_000
    assert mixed["scan_prompt_tokens_by_batch"] == [1_000]
    assert mixed["projected"] == {
        "agents": plain["projected"]["agents"] + lifted.agents,
        "tokens": plain["projected"]["tokens"] + lifted.tokens,
        "minutes": plain["projected"]["minutes"] + lifted.minutes,
    }


def test_bench_bar_counts_synthesis_tokens_and_minutes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.benchmarks import distill_run_cost as bench

    payload = _payload([[f"f{i}.md" for i in range(44)]], {})
    monkeypatch.setattr(bench, "run_scope", lambda repo: {"workflow_input_path": "x", "counts": {}})
    monkeypatch.setattr(bench, "load_workflow_input", lambda repo, path: payload)
    monkeypatch.setattr(bench.backlog_pass_ledger, "summary", lambda *a: {})
    monkeypatch.setattr(bench, "_drop_bench_ledger_rows", lambda repo: None)

    report = bench.measure(tmp_path)

    assert report["dispatches_by_phase"]["synthesis"] > 0
    assert report["input_tokens_est_total"] >= report["synthesis_tokens"] > 0
    assert report["minutes_total"] > bench.modeled_minutes(1)
    assert report["bar"]["met"] is True
    assert report["bar"]["projected"]["agents"] == report["dispatches_total"]

    monkeypatch.setattr(bench, "load_workflow_input", lambda repo, path: _payload([[f"f{i}.md" for i in range(400)]], {}))
    assert bench.measure(tmp_path)["bar"]["met"] is False


def test_missing_file_is_listed_not_silently_zero(tmp_path: Path) -> None:
    cost = project_run_cost(_payload([["gone.md"]], {}), tmp_path)
    assert cost["unreadable_files"] == ["gone.md"]


def test_scoped_files_sha_ignores_batch_layout() -> None:
    one = _payload([["b.md", "a.md", "c.md"]], {})
    two = _payload([["c.md"], ["a.md"], ["b.md"]], {})
    assert scoped_files_sha256(one) == scoped_files_sha256(two)
    assert scoped_files_sha256(one) != scoped_files_sha256(_payload([["a.md", "b.md"]], {}))


def test_fates_fixture_gives_every_file_exactly_one_fate_and_is_deterministic() -> None:
    files = [f"archive/handoffs/h-{i}.md" for i in range(10)]
    fates = build_fates(files)
    assert sorted(fates) == sorted(files)
    assert fates == build_fates(list(reversed(files)))
    assert set(fates.values()) <= {"NEW_GUIDE", "ALREADY_CAPTURED", "EPHEMERAL"}


def test_bar_verdict_pins_both_sides_of_every_axis() -> None:
    from coordinator_core.benchmarks.distill_run_cost import bar_verdict
    from coordinator_core.contract import run_budget

    cap = run_budget.load("distill")
    at = bar_verdict(cap.agents, cap.tokens, cap.minutes)
    assert at["met"] is True and at["refused"] is False
    assert at["cap"] == {"agents": cap.agents, "tokens": cap.tokens, "minutes": cap.minutes}
    assert bar_verdict(cap.agents + 1, 1_000, 1)["met"] is False
    assert bar_verdict(1, cap.tokens + 1, 1)["met"] is False
    assert bar_verdict(1, 1_000, cap.minutes + 1)["met"] is False
    assert bar_verdict(1, 1_000, 1)["within"] == {"agents": True, "tokens": True, "minutes": True}


def test_before_after_reports_each_axis_against_the_cap_from_either_report_shape() -> None:
    from coordinator_core.benchmarks.distill_run_cost import before_after, modeled_minutes

    old = {"dispatches_total": 15, "input_tokens_est_total": 577_000, "batch_count": 6}
    new = {
        "dispatches_total": 5, "input_tokens_est_total": 120_000, "batch_count": 1,
        "bar": {"cap": {"agents": 10, "tokens": 200_000, "minutes": 15}},
    }
    got = before_after(old, new)
    assert got["agents"] == {"before": 15, "after": 5, "cap": 10}
    assert got["tokens"] == {"before": 577_000, "after": 120_000, "cap": 200_000}
    assert got["minutes"] == {"before": modeled_minutes(6), "after": modeled_minutes(1), "cap": 15}


def test_disposal_manifest_is_schema_valid_and_byte_stable() -> None:
    fates = build_fates([f"archive/handoffs/h-{i}.md" for i in range(9)])
    manifest = disposal_manifest_for(fates)
    assert schema.validate_disposal_manifest(manifest) == []
    assert manifest["scan_stats"] == {"total_scanned": 9, "eligible_count": 3, "retained_count": 6}
    assert schema.canonical_manifest_bytes(manifest) == schema.canonical_manifest_bytes(disposal_manifest_for(dict(fates)))


def test_inlined_args_need_no_load_relay_and_shard_mode_still_counts_them(tmp_path: Path) -> None:
    from coordinator_core.distill import launch_args

    for name in ("a.md", "b.md"):
        _write(tmp_path, name, 100)
    _write(tmp_path, _G1, 1000)
    payload = _payload([["a.md"], ["b.md"]], {"g1": _G1})

    shard_mode = project_run_cost(payload, tmp_path)
    inlined = project_run_cost(launch_args.build(payload, run_dir=tmp_path / "run")["args"], tmp_path)

    assert shard_mode["dispatches_by_phase"]["load"] == 1 + 2 + 1
    assert inlined["dispatches_by_phase"]["load"] <= 1
    assert inlined["input_bytes_by_phase"]["load"] == 0
    assert inlined["projected"] == shard_mode["projected"]
    assert inlined["projected"]["agents"] == sum(inlined["dispatches_by_phase"].values())
    assert inlined["dispatches_by_phase"]["scan"] == shard_mode["dispatches_by_phase"]["scan"]
    assert inlined["scoped_files_sha256"] == shard_mode["scoped_files_sha256"]


def test_chunked_inlined_args_are_priced_like_the_unchunked_input(tmp_path: Path) -> None:
    from coordinator_core.distill import launch_args

    count = launch_args.MAX_ARRAY_ENTRIES + 3
    payload = _payload([[f"f{i}.md"] for i in range(count)], {})
    args = launch_args.build(payload, run_dir=tmp_path / "run")["args"]
    assert launch_args.CHUNK_KEY in args["batches"]

    cost = project_run_cost(args, tmp_path)

    phases = cost["dispatches_by_phase"]
    assert {k: phases[k] for k in ("load", "scan")} == {"load": 0, "scan": count}
    assert phases["synthesis"] > 0
    assert len(cost["unreadable_files"]) == count
