
from __future__ import annotations

import asyncio
import json

import pytest

from coordinator_core.distill.manifest_schema import make_scope_manifest
from coordinator_core.ops._distill_containment import DistillPathError
from coordinator_core.ops.distill_workflow_input import (
    CONSUMER_BATCH_FIELDS,
    CONSUMER_TOP_LEVEL_FIELDS,
    _handler,
    translate_to_workflow_input,
    validate_workflow_input,
)
from pathlib import Path

_WIKI = "docs" + "/wiki/"


def _run(coro):
    return asyncio.run(coro)


def _sample_manifest() -> dict:
    return make_scope_manifest(
        run_id="2026-08-06-15h20",
        batches=[["a.md", "b.md"], ["c.md"]],
        wiki_dirs=["docs/wiki"],
        wiki_slugs=[{"slug": "foo", "path": _WIKI + "foo.md"}],
        cohorts={"harvest": ["a.md", "b.md", "c.md"]},
    )


def test_translate_top_level_field_renames() -> None:
    payload = translate_to_workflow_input(_sample_manifest(), repo_root="/repo")
    assert payload["runId"] == "2026-08-06-15h20"
    assert payload["repoRoot"] == "/repo"
    assert set(payload) == set(CONSUMER_TOP_LEVEL_FIELDS)


def test_translate_batches_shape_and_ids() -> None:
    payload = translate_to_workflow_input(_sample_manifest(), repo_root="/repo")
    batches = payload["batches"]
    assert [b["batchId"] for b in batches] == ["batch-1", "batch-2"]
    assert batches[0]["files"] == ["a.md", "b.md"]
    assert batches[1]["files"] == ["c.md"]
    for b in batches:
        assert set(b) == set(CONSUMER_BATCH_FIELDS)
        assert isinstance(b["description"], str) and b["description"]
        assert b["formatHints"] == {}


def test_translate_wiki_slugs_is_flat_object_map() -> None:
    payload = translate_to_workflow_input(_sample_manifest(), repo_root="/repo")
    assert payload["wikiSlugs"] == {"foo": _WIKI + "foo.md"}
    assert isinstance(payload["wikiSlugs"], dict)


def test_translate_batch_count_and_total_file_count() -> None:
    payload = translate_to_workflow_input(_sample_manifest(), repo_root="/repo")
    assert payload["batch_count"] == 2
    assert payload["total_file_count"] == 3


def test_translate_format_hints_applied_uniformly() -> None:
    payload = translate_to_workflow_input(
        _sample_manifest(), repo_root="/repo", format_hints={"style": "verbose"}
    )
    assert all(b["formatHints"] == {"style": "verbose"} for b in payload["batches"])


def test_validate_well_formed_payload_clean() -> None:
    payload = translate_to_workflow_input(_sample_manifest(), repo_root="/repo")
    assert validate_workflow_input(payload) == []


def test_validate_catches_renamed_top_level_field() -> None:
    payload = translate_to_workflow_input(_sample_manifest(), repo_root="/repo")
    payload["run_id"] = payload.pop("runId")
    errors = validate_workflow_input(payload)
    assert any("runId" in e for e in errors)


def test_validate_catches_missing_per_batch_field() -> None:
    payload = translate_to_workflow_input(_sample_manifest(), repo_root="/repo")
    del payload["batches"][0]["batchId"]
    errors = validate_workflow_input(payload)
    assert any("batchId" in e for e in errors)


def test_validate_catches_batch_count_integrity_mismatch() -> None:
    payload = translate_to_workflow_input(_sample_manifest(), repo_root="/repo")
    payload["batch_count"] = 999
    errors = validate_workflow_input(payload)
    assert any("integrity mismatch" in e for e in errors)


def test_validate_catches_total_file_count_integrity_mismatch() -> None:
    payload = translate_to_workflow_input(_sample_manifest(), repo_root="/repo")
    payload["total_file_count"] = 1
    errors = validate_workflow_input(payload)
    assert any("integrity mismatch" in e for e in errors)


def test_validate_catches_wiki_slugs_wrong_type() -> None:
    payload = translate_to_workflow_input(_sample_manifest(), repo_root="/repo")
    payload["wikiSlugs"] = [{"slug": "foo", "path": _WIKI + "foo.md"}]
    errors = validate_workflow_input(payload)
    assert any("wikiSlugs" in e for e in errors)


def test_handler_raises_on_missing_manifest() -> None:
    with pytest.raises(ValueError, match=r"manifest.*distill\.scope"):
        _handler({"repo_root": "/repo"}, repo_root=None)


def test_handler_raises_on_manifest_lacking_keys_naming_the_producer_not_keyerror() -> None:
    with pytest.raises(ValueError, match=r"lacks .*wiki_slugs.*distill\.scope"):
        _handler({"manifest": {"run_id": "r", "input_json_path": "x"}, "repo_root": "/repo"}, repo_root=None)


def test_handler_raises_on_missing_repo_root() -> None:
    with pytest.raises(ValueError, match="repo_root"):
        _handler({"manifest": _sample_manifest()}, repo_root=None)


def test_dispatch_message_smoke() -> None:
    import coordinator_core.ipc as ipc
    import coordinator_core.ops  # noqa: F401 — triggers eager registration

    msg = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "distill.workflow_input",
        "params": {"manifest": _sample_manifest(), "repo_root": "/repo"},
    }
    d = _run(ipc.dispatch_message(msg))
    assert "result" in d, f"dispatch_message must succeed; got error: {d.get('error')}"
    assert d["result"]["runId"] == "2026-08-06-15h20"
    assert d["result"]["batch_count"] == 2


def test_shard_splits_batches_and_slugs_with_matching_counts() -> None:
    import json

    from coordinator_core.ops.distill_workflow_input import SLUG_SHARD_MAX_BYTES, shard_workflow_input

    payload = translate_to_workflow_input(_sample_manifest(), repo_root="/r")
    # ~180-byte entries, the real backlog's width: 100 of them would be ~18 KB.
    payload["wikiSlugs"] = {
        f"slug-{i:04d}-{'x' * 60}": f"{_WIKI}{'y' * 80}/s{i}.md" for i in range(250)
    }
    payload["wikiSlugCount"] = len(payload["wikiSlugs"])
    manifest, files = shard_workflow_input(payload)

    assert "batches" not in manifest and "wikiSlugs" not in manifest
    assert len(manifest["batchFiles"]) == manifest["batch_count"]
    assert sum(files[n]["file_count"] for n in manifest["batchFiles"]) == manifest["total_file_count"]
    assert all(files[n]["file_count"] == len(files[n]["files"]) for n in manifest["batchFiles"])
    shards = manifest["slugShardFiles"]
    assert len(shards) > 2 and shards[0] == "wikislugs-0001.json"
    sizes = [len(json.dumps(files[n], separators=(",", ":"), ensure_ascii=False).encode()) for n in shards]
    assert max(sizes) <= SLUG_SHARD_MAX_BYTES
    assert min(sizes[:-1]) > SLUG_SHARD_MAX_BYTES - 400  # greedy fill, not a fixed count
    merged = {k: v for n in shards for k, v in files[n]["entries"].items()}
    assert list(merged) == list(payload["wikiSlugs"])
    assert sum(files[n]["slug_count"] for n in manifest["slugShardFiles"]) == manifest["wikiSlugCount"]
    assert manifest["batchFiles"][0] == "batch-0001.json"


def test_oversize_slug_entry_gets_its_own_shard() -> None:
    from coordinator_core.ops.distill_workflow_input import SLUG_SHARD_MAX_BYTES, shard_workflow_input

    payload = translate_to_workflow_input(_sample_manifest(), repo_root="/r")
    payload["wikiSlugs"] = {"a": "docs" + "/wiki/a.md", "huge": "z" * SLUG_SHARD_MAX_BYTES, "b": "docs" + "/wiki/b.md"}
    payload["wikiSlugCount"] = 3
    manifest, files = shard_workflow_input(payload)
    assert [list(files[n]["entries"]) for n in manifest["slugShardFiles"]] == [["a"], ["huge"], ["b"]]


def test_handler_emits_relevant_guides_per_batch_additively(tmp_path: Path) -> None:
    (tmp_path / "docs" / "wiki").mkdir(parents=True)
    (tmp_path / "docs" / "wiki" / "foo.md").write_text("# Quartz relay\nquartz relay shards\n", encoding="utf-8")
    (tmp_path / "docs" / "wiki" / "bar.md").write_text("# Other\nnothing\n", encoding="utf-8")
    (tmp_path / "a.md").write_text("quartz relay notes", encoding="utf-8")
    manifest = make_scope_manifest(
        run_id="r",
        batches=[["a.md"], ["c.md"]],
        wiki_dirs=["docs/wiki"],
        wiki_slugs=[
            {"slug": "foo", "path": _WIKI + "foo.md"},
            {"slug": "bar", "path": _WIKI + "bar.md"},
        ],
        cohorts={"harvest": ["a.md", "c.md"]},
    )
    payload = _handler({"manifest": manifest, "repo_root": str(tmp_path)}, repo_root=None)
    assert payload["batches"][0]["relevantGuides"][0]["slug"] == "foo"
    assert payload["batches"][1]["relevantGuides"] == []
    assert payload["wikiSlugCount"] == 2 and payload["batch_count"] == 2
    assert validate_workflow_input(payload) == []


def test_relevant_guides_drop_outlines_before_the_batch_cap_refuses() -> None:
    from coordinator_core.ops.distill_workflow_input import SLUG_SHARD_MAX_BYTES, shard_workflow_input

    big = [{"slug": f"g{i}", "path": "p", "outline": ["# " + "x" * 400]} for i in range(60)]
    payload = translate_to_workflow_input(_sample_manifest(), repo_root="/r", relevant_guides=[big, []])
    kept = payload["batches"][0]["relevantGuides"]
    assert len(kept) == len(big) and all("outline" not in g for g in kept)
    shard_workflow_input(payload)  # does not raise: the hint yielded, the batch fit


def test_attach_relevant_guides_after_digests_degrades_to_paths_and_fits() -> None:
    from coordinator_core.ops.distill_workflow_input import (
        SLUG_SHARD_MAX_BYTES,
        attach_relevant_guides,
        shard_workflow_input,
    )

    payload = translate_to_workflow_input(_sample_manifest(), repo_root="/r")
    batch = payload["batches"][0]
    batch["digests"] = {f: f"d/{'y' * 100}/{f}" for f in batch["files"]}
    guides = [{"slug": f"g{i}", "path": f"w/g{i}.md", "outline": ["# " + "x" * 300]} for i in range(60)]
    attach_relevant_guides(payload, [guides, []])
    kept = payload["batches"][0]["relevantGuides"]
    assert kept and all("outline" not in g for g in kept)
    assert [g["slug"] for g in kept] == [g["slug"] for g in guides[: len(kept)]]
    assert payload["batches"][1]["relevantGuides"] == []
    shard_workflow_input(payload)  # does not raise
    assert SLUG_SHARD_MAX_BYTES == 12_000


def test_relevant_guides_yield_entries_when_even_paths_do_not_fit() -> None:
    huge = [{"slug": f"g{i}", "path": "p" * 500, "outline": []} for i in range(60)]
    payload = translate_to_workflow_input(_sample_manifest(), repo_root="/r", relevant_guides=[huge, []])
    kept = payload["batches"][0]["relevantGuides"]
    assert 0 < len(kept) < len(huge) and kept == huge[: len(kept)]


def test_validate_catches_relevant_guides_wrong_type() -> None:
    payload = translate_to_workflow_input(_sample_manifest(), repo_root="/r")
    payload["batches"][0]["relevantGuides"] = "foo"
    assert any("relevantGuides" in e for e in validate_workflow_input(payload))


def test_batch_over_relay_cap_refuses() -> None:
    import pytest

    from coordinator_core.ops.distill_workflow_input import SLUG_SHARD_MAX_BYTES, shard_workflow_input

    payload = translate_to_workflow_input(_sample_manifest(), repo_root="/r")
    payload["batches"][0]["files"] = ["f" * SLUG_SHARD_MAX_BYTES]
    with pytest.raises(ValueError, match="batch-0001.json"):
        shard_workflow_input(payload)


def _sized(root, rel, n) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * n)


def _tier_manifest(files_by_batch):
    flat = [f for b in files_by_batch for f in b]
    return make_scope_manifest(
        run_id="rt",
        batches=files_by_batch,
        wiki_dirs=["docs/wiki"],
        wiki_slugs=[{"slug": "g", "path": _WIKI + "g.md"}],
        cohorts={"harvest": flat},
    )


def test_handler_digests_an_over_tier_batch_before_splitting(tmp_path: Path) -> None:
    from coordinator_core.distill.run_cost import project_run_cost

    big = "# T\n" + ("prose line\n" * 20) + "```yaml plan-tasks\n" + "- id: C1\n  title: t\n  body: " + "y" * 450_000 + "\n```\n"
    (tmp_path / "docs" / "wiki").mkdir(parents=True)
    (tmp_path / "docs" / "wiki" / "g.md").write_text("# g\n", encoding="utf-8")
    (tmp_path / "a.md").write_text(big, encoding="utf-8")
    payload = _handler({"manifest": _tier_manifest([["a.md"]]), "repo_root": str(tmp_path)}, repo_root=None)
    assert payload["batch_count"] == 1
    assert "a.md" in payload["batches"][0]["digests"]
    cost = project_run_cost(payload, tmp_path)
    assert cost["max_scan_prompt_tokens"] <= 100_000


def test_handler_splits_when_digests_are_not_enough_and_renumbers(tmp_path: Path) -> None:
    from coordinator_core.distill.run_cost import project_run_cost

    (tmp_path / "docs" / "wiki").mkdir(parents=True)
    (tmp_path / "docs" / "wiki" / "g.md").write_text("# g\n", encoding="utf-8")
    for name in ("a.md", "b.md", "c.md"):  # prose-only: the digest keeps every byte
        (tmp_path / name).write_text("prose line\n" * 15_000, encoding="utf-8")  # 165,000 B each
    payload = _handler({"manifest": _tier_manifest([["a.md", "b.md", "c.md"]]), "repo_root": str(tmp_path)}, repo_root=None)
    assert [b["batchId"] for b in payload["batches"]] == ["batch-1", "batch-2"]
    assert payload["batch_count"] == 2 and payload["total_file_count"] == 3
    assert [b["files"] for b in payload["batches"]] == [["a.md", "b.md"], ["c.md"]]
    assert sorted(f for b in payload["batches"] for f in b["files"]) == ["a.md", "b.md", "c.md"]
    assert payload["batches"][1]["description"] == "Batch 2 of 2 (1 files)"
    assert validate_workflow_input(payload) == []
    cost = project_run_cost(payload, tmp_path)
    assert max(cost["scan_prompt_tokens_by_batch"]) <= 100_000


def test_under_tier_batches_are_untouched(tmp_path: Path) -> None:
    (tmp_path / "docs" / "wiki").mkdir(parents=True)
    (tmp_path / "docs" / "wiki" / "g.md").write_text("# g\n", encoding="utf-8")
    (tmp_path / "a.md").write_text("small", encoding="utf-8")
    payload = _handler({"manifest": _tier_manifest([["a.md"]]), "repo_root": str(tmp_path)}, repo_root=None)
    assert "digests" not in payload["batches"][0] and payload["batches"][0]["batchId"] == "batch-1"
    assert not (tmp_path / "state").exists()


def test_split_past_max_batches_drops_the_trailing_batches_and_never_raises(tmp_path: Path) -> None:
    from coordinator_core.ops.distill_workflow_input import fit_scan_tier

    files = [f"f{i}.md" for i in range(5)]
    for name in files:
        _sized(tmp_path, name, 300_000)  # one per batch: each alone is under the tier
    payload = translate_to_workflow_input(_tier_manifest([files]), repo_root=str(tmp_path))
    fit_scan_tier(payload, max_batches=2)
    assert [b["files"] for b in payload["batches"]] == [files[:1], files[1:2]]
    assert payload["batch_count"] == 2 and payload["total_file_count"] == 2
    assert [b["batchId"] for b in payload["batches"]] == ["batch-1", "batch-2"]


def test_split_within_max_batches_keeps_every_file(tmp_path: Path) -> None:
    from coordinator_core.ops.distill_workflow_input import fit_scan_tier

    files = [f"f{i}.md" for i in range(5)]
    for name in files:
        _sized(tmp_path, name, 300_000)
    for cap in (None, 5, 9):
        payload = translate_to_workflow_input(_tier_manifest([files]), repo_root=str(tmp_path))
        fit_scan_tier(payload, max_batches=cap)
        assert payload["total_file_count"] == 5 and payload["batch_count"] == 5


def test_a_manifest_already_over_the_cap_is_not_refused_when_nothing_splits(tmp_path: Path) -> None:
    (tmp_path / "docs" / "wiki").mkdir(parents=True)
    (tmp_path / "docs" / "wiki" / "g.md").write_text("# g\n", encoding="utf-8")
    batches = [[f"f{i}.md"] for i in range(8)]
    payload = _handler({"manifest": _tier_manifest(batches), "repo_root": str(tmp_path)}, repo_root=None)
    assert payload["batch_count"] == 8


def test_fit_scan_tier_prices_guides_into_every_split_batch(tmp_path: Path) -> None:
    from coordinator_core.ops.distill_workflow_input import fit_scan_tier

    _sized(tmp_path, "a.md", 200_000)
    _sized(tmp_path, "b.md", 200_000)
    _sized(tmp_path, _WIKI + "g.md", 150_000)
    payload = translate_to_workflow_input(_tier_manifest([["a.md", "b.md"]]), repo_root=str(tmp_path))
    guides = [[{"slug": "g", "path": _WIKI + "g.md"}]]
    still_over = fit_scan_tier(payload, guides=guides)
    assert still_over == [] and payload["batch_count"] == 2
    # 350,000 B of file+guide is 87,500 tokens: each split batch carries the guide and fits.
    assert all(b["relevantGuides"] for b in payload["batches"])


def test_fit_scan_tier_lone_oversized_file_sheds_guides_and_is_reported(tmp_path: Path) -> None:
    from coordinator_core.ops.distill_workflow_input import fit_scan_tier

    _sized(tmp_path, "huge.md", 500_000)
    _sized(tmp_path, _WIKI + "g.md", 1_000)
    payload = translate_to_workflow_input(_tier_manifest([["huge.md"]]), repo_root=str(tmp_path))
    still_over = fit_scan_tier(payload, guides=[[{"slug": "g", "path": _WIKI + "g.md"}]])
    assert still_over == ["batch-1"] and payload["batches"][0]["relevantGuides"] == []


def test_handler_names_a_batch_no_split_can_bring_under_the_tier(tmp_path: Path) -> None:
    (tmp_path / "docs" / "wiki").mkdir(parents=True)
    (tmp_path / "docs" / "wiki" / "g.md").write_text("# g\n", encoding="utf-8")
    (tmp_path / "huge.md").write_text("prose line\n" * 40_000, encoding="utf-8")
    (tmp_path / "small.md").write_text("# s\n", encoding="utf-8")
    over = _handler({"manifest": _tier_manifest([["huge.md"]]), "repo_root": str(tmp_path)}, repo_root=None)
    assert over["over_tier_batches"] == ["batch-1"]
    fine = _handler({"manifest": _tier_manifest([["small.md"]]), "repo_root": str(tmp_path)}, repo_root=None)
    assert "over_tier_batches" not in fine


def _write_digests(root, run_id) -> None:
    import json

    d = root / "state" / "scratch" / "backlog-pass" / run_id
    d.mkdir(parents=True)
    topics = [
        {"topic_key": "alpha", "tokens": 10, "text": "A digest", "paths": ["docs/plans/a.md"]},
        {"topic_key": "beta", "tokens": 7, "text": "B digest", "paths": ["docs/plans/b.md", "docs/plans/c.md"]},
    ]
    (d / "digests.json").write_text(json.dumps({"topics": topics}), encoding="utf-8")


def test_handler_with_digests_emits_one_unit_per_topic(tmp_path: Path) -> None:
    _write_digests(tmp_path, "2026-08-06-15h20")
    payload = _handler({"manifest": _sample_manifest(), "repo_root": str(tmp_path)}, repo_root=None)
    assert [b["batchId"] for b in payload["batches"]] == ["topic-1", "topic-2"]
    assert [b["topic"] for b in payload["batches"]] == ["alpha", "beta"]
    assert payload["batches"][1]["digest"] == "B digest"
    assert payload["batch_count"] == 2 and payload["total_file_count"] == 3
    assert validate_workflow_input(payload) == []


def test_handler_reports_only_the_over_tier_topic_digest(tmp_path: Path) -> None:
    import json

    from coordinator_core.distill.prompt_tier import BYTES_PER_TOKEN, LONG_PROMPT_TIER_TOKENS

    _write_digests(tmp_path, "run-x")
    path = tmp_path / "state" / "scratch" / "backlog-pass" / "run-x" / "digests.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["topics"][1]["text"] = "x" * ((LONG_PROMPT_TIER_TOKENS + 1) * BYTES_PER_TOKEN)
    path.write_text(json.dumps(data), encoding="utf-8")
    payload = _handler(
        {"manifest": _sample_manifest(), "repo_root": str(tmp_path), "backlog_run_id": "run-x"}, repo_root=None
    )
    assert payload["over_tier_batches"] == ["topic-2"]
    clean = _handler({"manifest": _sample_manifest(), "repo_root": str(tmp_path), "backlog_run_id": "nope"}, repo_root=None)
    assert "over_tier_batches" not in clean


def test_handler_backlog_run_id_param_selects_the_digests(tmp_path: Path) -> None:
    _write_digests(tmp_path, "other-run")
    payload = _handler(
        {"manifest": _sample_manifest(), "repo_root": str(tmp_path), "backlog_run_id": "other-run"},
        repo_root=None,
    )
    assert payload["batch_count"] == 2


def test_handler_without_digests_keeps_per_file_batches(tmp_path: Path) -> None:
    payload = _handler({"manifest": _sample_manifest(), "repo_root": str(tmp_path)}, repo_root=None)
    assert [b["batchId"] for b in payload["batches"]] == ["batch-1", "batch-2"]
    assert all("topic" not in b for b in payload["batches"])


def test_backlog_run_id_escaping_the_pass_dir_is_refused(tmp_path: Path) -> None:
    from coordinator_core.ops.distill_workflow_input import load_backlog_digests

    with pytest.raises(DistillPathError):
        load_backlog_digests(tmp_path, "../x")
    assert load_backlog_digests(tmp_path, "absent") is None


def _outside_bytes(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _symlink(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("host cannot create a symlink")


@pytest.mark.parametrize("shape", ["absolute", "dotdot", "dot_git", "symlink"])
@pytest.mark.parametrize(
    "param", ["run_id", "backlog_run_id", "batches[0][1]", "wiki_dirs[0]", "wiki_slugs[0].path", "topics[0].paths[0]"]
)
def test_handler_refuses_a_hostile_path(tmp_path: Path, param: str, shape: str) -> None:
    root, outside = tmp_path / "repo", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "digests.json").write_text('{"topics": []}', encoding="utf-8")
    manifest = _sample_manifest()
    params = {"manifest": manifest, "repo_root": str(root)}
    if shape == "symlink":
        base = {"run_id": "state/scratch/artifact-distillation", "backlog_run_id": "state/scratch/backlog-pass"}
        _symlink(root / base.get(param, "") / "escape", outside)
        value = "escape"
    else:
        value = {"absolute": str(outside), "dotdot": "../outside", "dot_git": ".git"}[shape]
    if param in ("run_id", "backlog_run_id"):
        (manifest if param == "run_id" else params)[param] = value
    elif param == "batches[0][1]":
        manifest["batches"][0][1] = value
    elif param == "wiki_dirs[0]":
        manifest["wiki_dirs"][0] = value
    elif param == "wiki_slugs[0].path":
        manifest["wiki_slugs"][0]["path"] = value
    else:
        digests = root / "state/scratch/backlog-pass" / manifest["run_id"] / "digests.json"
        digests.parent.mkdir(parents=True)
        digests.write_text(json.dumps({"topics": [{"topic_key": "t", "paths": [value]}]}), encoding="utf-8")
    before = _outside_bytes(outside)

    with pytest.raises(DistillPathError) as caught:
        _handler(params, repo_root=None)

    assert caught.value.param == param
    assert _outside_bytes(outside) == before


def test_handler_refuses_a_symlinked_digest_dir_and_a_relative_repo_root(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    manifest = _sample_manifest()
    _symlink(tmp_path / "repo/state/scratch/artifact-distillation" / manifest["run_id"] / "digest", outside)
    with pytest.raises(DistillPathError):
        _handler({"manifest": manifest, "repo_root": str(tmp_path / "repo")}, repo_root=None)
    assert not list(outside.iterdir())
    with pytest.raises(DistillPathError) as caught:
        _handler({"manifest": manifest, "repo_root": "repo"}, repo_root=None)
    assert caught.value.param == "repo_root"
