"""
coordinator_core.ops.tests.test_distill_scope

Unit tests for coordinator_core.ops.distill_scope — the "distill.scope" op (C10).

Coverage:
  dr146_normalize / slugify_stem (ported DR-146 stem-normalization constants):
    (a) strips a leading YYYY-MM-DD- date prefix
    (b) strips exactly one of -shape/-design/-v2 (first match, listed order)
    (c) de-pluralizes a trailing non-"ss" "s"
    (d) slugify_stem collapses non-alnum runs to a single hyphen, trims edges
  compute_scope, fixture-repo golden:
    (e) harvest cohort = ripe_filter.harvest ∩ harvest_debt.harvest_debt (a ripe spec
        already logged harvested is excluded; an un-ripe undebted spec is excluded)
    (f) sidecar cohort routed via sidecar_candidate_ids (no rg spawn; the guard is
        delete-time), never via ripe_filter's own raw sidecars field
    (g) handoff resolution gate: consumed/claimed + shipped_in + not-abandoned passes;
        missing shipped_in, wrong status, or deployment_state: abandoned all SKIP
    (h) memos cohort enumerates cross-repo/archive/*.md verbatim
    (i) wiki_dirs defaults to ["docs/wiki"]; adds "coordinator/docs/wiki" when present
    (j) wiki_slugs flat index keys on slugify_stem(filename stem)
    (k) batching: scannable cohort chunked into batch_size-sized batches, chronological
        by embedded date prefix then path
  determinism (AC1):
    (l) two compute_scope() calls over the same fixture tree with the same run_id
        produce byte-identical canonical_manifest_bytes() output
  write_scope_manifest:
    (m) writes state/scratch/artifact-distillation/<run-id>/input.json, valid JSON,
        schema_version present and first key
    (n) write-confined: a second run-id's write never touches the first run-id's file
  handler:
    (o) repo_root=None raises ValueError (no silent meta-repo fallback)
    (p) missing run_id param raises ValueError (no wallclock minting)
    (q) end-to-end dispatch_message smoke via the real registered wiring

Spec backlink: pln-agent-klabauter-driven-ceremony-redesig-c7fe9a § C10
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.distill.manifest_schema import canonical_manifest_bytes
from coordinator_core.ops._distill_containment import DistillPathError
from coordinator_core.ops import distill_scope as ds
from coordinator_core.ops.distill_scope import (
    DR146_DATE_PREFIX_RE,
    DR146_MIN_STEM_LEN,
    DR146_STRIP_SUFFIXES,
    PM_RULING_2026_08_06_COHORT_SPECS,
    STEM_PREFIX_LEN,
    CohortSpec,
    _date_sort_key,
    _default_cohort_specs,
    _handler,
    compute_scope,
    scannable_count,
    dr146_normalize,
    empty_wiki_warning,
    pack_batches,
    render_summary,
    slugify_stem,
    wiki_slugs_as_dict,
    workflow_input,
    write_scope_manifest,
)
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_passthrough_kwargs

# Spawns a real external process; runs at cadence gates, not per-commit.
# Spawn ratchet: coordinator_core/tests/test_no_new_spawning_tests.py
pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]

_WIKI = "docs" + "/wiki/"


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# DR-146 constants ported byte-for-byte from distill-harvest.workflow.js
# ---------------------------------------------------------------------------


def test_dr146_constants_match_js_port() -> None:
    assert DR146_STRIP_SUFFIXES == ("-shape", "-design", "-v2")
    assert DR146_MIN_STEM_LEN == 8
    assert STEM_PREFIX_LEN == 6
    assert DR146_DATE_PREFIX_RE.match("2026-07-23-foo")


def test_dr146_normalize_strips_date_prefix() -> None:
    assert dr146_normalize("2026-07-23-foo-bar") == "foo-bar"


def test_dr146_normalize_strips_one_suffix_first_match() -> None:
    assert dr146_normalize("percolation-engine-shape") == "percolation-engine"
    assert dr146_normalize("percolation-engine-design") == "percolation-engine"
    assert dr146_normalize("percolation-engine-v2") == "percolation-engine"


def test_dr146_normalize_depluralizes_non_ss_trailing_s() -> None:
    assert dr146_normalize("guides") == "guide"
    assert dr146_normalize("process") == "process"  # ends in "ss" -> untouched


def test_slugify_stem_collapses_non_alnum_and_trims() -> None:
    assert slugify_stem("Foo_Bar Baz!!") == "foo-bar-baz"
    assert slugify_stem("--leading-trailing--") == "leading-trailing"


# ---------------------------------------------------------------------------
# Fixture-repo golden
# ---------------------------------------------------------------------------


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture()
def fixture_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"

    # archive/specs: one ripe-and-undebted, one ripe-but-already-harvested,
    # one not-ripe (draft), one sidecar-suffixed with implemented status.
    _write(
        root / "archive" / "specs" / "2026-07-01-alpha.md",
        "---\nstatus: implemented\n---\nbody\n",
    )
    _write(
        root / "archive" / "specs" / "2026-07-02-beta.md",
        "---\nstatus: shipped\n---\nbody\n",
    )
    _write(
        root / "archive" / "specs" / "2026-07-03-gamma.md",
        "---\nstatus: draft\n---\nbody\n",
    )
    _write(
        root / "archive" / "specs" / "2026-07-04-delta.review.md",
        "---\nstatus: implemented\n---\nbody\n",
    )

    # canonical log: beta already harvested (DISTILLED); alpha is not.
    _write(
        root / "state" / "distillation-log.md",
        "## Run 2026-07-05-00h00\n"
        "- archive/specs/2026-07-02-beta.md -> DISTILLED, promoted (run: 2026-07-05-00h00)\n",
    )

    # archive/handoffs: one eligible, three not.
    _write(
        root / "archive" / "handoffs" / "2026-07-01-eligible.md",
        "---\nstatus: consumed\nshipped_in: abc1234\n---\nbody\n",
    )
    _write(
        root / "archive" / "handoffs" / "2026-07-02-no-shipped-in.md",
        "---\nstatus: consumed\n---\nbody\n",
    )
    _write(
        root / "archive" / "handoffs" / "2026-07-03-abandoned.md",
        "---\nstatus: consumed\nshipped_in: abc1234\ndeployment_state: abandoned\n---\nbody\n",
    )
    _write(
        root / "archive" / "handoffs" / "2026-07-04-wrong-status.md",
        "---\nstatus: open\nshipped_in: abc1234\n---\nbody\n",
    )
    _write(
        root / "archive" / "handoffs" / "2026-07-05-claimed.md",
        "---\nstatus: claimed\nshipped_in: def5678\n---\nbody\n",
    )

    # cross-repo/archive: actioned memos.
    _write(root / "cross-repo" / "archive" / "2026-07-01-memo-one.md", "memo one\n")
    _write(root / "cross-repo" / "archive" / "2026-07-02-memo-two.md", "memo two\n")

    # docs/wiki: one existing guide.
    _write(root / "docs" / "wiki" / "percolation-engine.md", "# Percolation Engine\n")

    return root


def test_compute_scope_harvest_cohort_is_ripe_and_undebted(fixture_repo) -> None:
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    assert result.manifest["cohorts"]["harvest"] == ["archive/specs/2026-07-01-alpha.md"]
    assert "archive/specs/2026-07-02-beta.md" not in result.manifest["cohorts"]["harvest"]
    assert "archive/specs/2026-07-03-gamma.md" not in result.manifest["cohorts"]["harvest"]


def test_compute_scope_sidecar_cohort_via_sweep_not_ripe_filter(fixture_repo) -> None:
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    assert result.manifest["cohorts"]["sidecars"] == [
        "archive/specs/2026-07-04-delta.review.md"
    ]
    assert "archive/specs/2026-07-04-delta.review.md" not in result.manifest["cohorts"]["harvest"]


def test_compute_scope_reports_referenced_sidecar_without_spawning_rg(fixture_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """The op reports candidates and spawns nothing; the reference decision is the
    delete-time guard's, which still blocks a referenced sidecar."""
    from coordinator_core.distill.delete_guard import check_active_reference

    rel = "archive/specs/2026-07-04-delta.review.md"
    _write(fixture_repo / "docs" / "cites.md", f"see {rel}\n")

    def _no_spawn(*args, **kwargs):
        raise AssertionError(f"distill.scope spawned: {args[:1]}")

    with monkeypatch.context() as m:
        m.setattr(subprocess, "run", _no_spawn)
        m.setattr(subprocess, "Popen", _no_spawn)
        result = compute_scope(fixture_repo, run_id="2026-07-23-01h00")

    assert result.manifest["cohorts"]["sidecars"] == [rel]
    if shutil.which("rg"):
        assert check_active_reference(rel, fixture_repo).passed is False


def test_compute_scope_handoff_resolution_gate(fixture_repo) -> None:
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    handoffs = result.manifest["cohorts"]["handoffs"]
    assert "archive/handoffs/2026-07-01-eligible.md" in handoffs
    assert "archive/handoffs/2026-07-05-claimed.md" in handoffs
    assert "archive/handoffs/2026-07-02-no-shipped-in.md" not in handoffs
    assert "archive/handoffs/2026-07-03-abandoned.md" not in handoffs
    assert "archive/handoffs/2026-07-04-wrong-status.md" not in handoffs
    assert len(handoffs) == 2


def test_compute_scope_memos_cohort(fixture_repo) -> None:
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    assert result.manifest["cohorts"]["memos"] == [
        "cross-repo/archive/2026-07-01-memo-one.md",
        "cross-repo/archive/2026-07-02-memo-two.md",
    ]


def test_compute_scope_wiki_inventory_default_dirs(fixture_repo) -> None:
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    assert result.manifest["wiki_dirs"] == ["docs/wiki"]
    assert isinstance(result.manifest["wiki_slugs"], list)
    assert wiki_slugs_as_dict(result.manifest) == {
        "percolation-engine": _WIKI + "percolation-engine.md"
    }


def test_compute_scope_wiki_inventory_indexes_nested_pages(fixture_repo) -> None:
    """C3 (ANWH): the navigable-hierarchy wiki nests family pages under a
    family directory. wiki_slugs must index a nested page (rglob, not the
    prior top-level-only glob), keyed and pathed exactly as a top-level page,
    and must never index a generated _index.md."""
    _write(fixture_repo / "docs" / "wiki" / "fam.md", "# Fam\n")
    _write(fixture_repo / "docs" / "wiki" / "fam" / "child.md", "# Child\n")
    _write(fixture_repo / "docs" / "wiki" / "fam" / "_index.md", "# Index\n")

    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    slugs = wiki_slugs_as_dict(result.manifest)

    assert slugs["fam"] == _WIKI + "fam.md"
    assert slugs["child"] == _WIKI + "fam/child.md"
    assert "index" not in slugs
    assert _WIKI + "fam/_index.md" not in slugs.values()


def test_compute_scope_wiki_inventory_adds_coordinator_dir_when_present(fixture_repo) -> None:
    _write(
        fixture_repo / "coordinator" / "docs" / "wiki" / "other-guide.md",
        "# Other\n",
    )
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    assert result.manifest["wiki_dirs"] == ["docs/wiki", "coordinator/docs/wiki"]
    assert "other-guide" in wiki_slugs_as_dict(result.manifest)


def test_compute_scope_default_wiki_dirs_include_guides_when_present(fixture_repo) -> None:
    _write(fixture_repo / "docs" / "guides" / "league-rules.md", "# League\n")
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    assert result.manifest["wiki_dirs"] == ["docs/wiki", "docs/guides"]
    assert "league-rules" in wiki_slugs_as_dict(result.manifest)


def test_empty_wiki_warning_names_dirs_when_slugs_zero_but_guides_exist(fixture_repo) -> None:
    _write(fixture_repo / "docs" / "guides" / "league-rules.md", "# League\n")
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00", wiki_dirs=["docs/empty"])
    assert result.manifest["wiki_slugs"] == []
    warning = empty_wiki_warning(fixture_repo, result.manifest)
    assert warning is not None
    assert "docs/guides" in warning and "docs/empty" in warning


def test_empty_wiki_warning_silent_when_slugs_present_or_no_candidate_files(fixture_repo, tmp_path: Path) -> None:
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    assert empty_wiki_warning(fixture_repo, result.manifest) is None
    bare = tmp_path / "bare"
    bare.mkdir()
    assert empty_wiki_warning(bare, {"wiki_slugs": [], "wiki_dirs": []}) is None


def test_compute_scope_batching_respects_batch_size(fixture_repo) -> None:
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00", batch_size=2)
    batches = result.manifest["batches"]
    total = sum(len(b) for b in batches)
    assert total == result.counts["scannable"]
    assert all(len(b) <= 2 for b in batches)


def test_compute_scope_batching_chronological_order(fixture_repo) -> None:
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00", batch_size=100)
    flat = [p for batch in result.manifest["batches"] for p in batch]
    assert flat == sorted(flat, key=_date_sort_key)


def test_pack_batches_closes_batch_at_byte_budget_and_keeps_order() -> None:
    sizes = {"a": 40, "b": 40, "c": 40, "d": 10}
    batches = pack_batches(list(sizes), size_of=sizes.__getitem__, byte_budget=100, max_files=50)
    assert batches == [["a", "b"], ["c", "d"]]


def test_pack_batches_oversize_file_gets_own_batch_never_dropped() -> None:
    sizes = {"a": 10, "huge": 1000, "b": 10}
    batches = pack_batches(list(sizes), size_of=sizes.__getitem__, byte_budget=100, max_files=50)
    assert batches == [["a"], ["huge"], ["b"]]


def test_pack_batches_max_files_is_hard_cap_under_budget() -> None:
    paths = [f"p{i}" for i in range(5)]
    batches = pack_batches(paths, size_of=lambda _p: 1, byte_budget=10**9, max_files=2)
    assert batches == [["p0", "p1"], ["p2", "p3"], ["p4"]]


def test_pack_batches_empty_input_yields_no_batches() -> None:
    assert pack_batches([], size_of=lambda _p: 1, byte_budget=10, max_files=3) == []


def test_compute_scope_byte_budget_splits_by_on_disk_size(fixture_repo) -> None:
    _write(fixture_repo / "cross-repo" / "archive" / "2026-07-01-memo-one.md", "x" * 500)
    _write(fixture_repo / "cross-repo" / "archive" / "2026-07-02-memo-two.md", "y" * 500)
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00", byte_budget=600)
    batches = result.manifest["batches"]
    assert result.counts["batches"] == len(batches)
    assert sum(len(b) for b in batches) == result.counts["scannable"]
    for b in batches:
        assert "cross-repo/archive/2026-07-01-memo-one.md" not in b or "cross-repo/archive/2026-07-02-memo-two.md" not in b


def test_compute_scope_size_of_hook_replaces_on_disk_size(fixture_repo) -> None:
    solo = compute_scope(fixture_repo, run_id="2026-07-23-01h00", size_of=lambda _p: 10**9)
    assert all(len(b) == 1 for b in solo.manifest["batches"])
    assert solo.counts["batches"] == solo.counts["scannable"]


def test_pack_batches_entry_budget_is_a_third_axis() -> None:
    batches = pack_batches(
        ["a", "b", "c"], size_of=lambda _p: 1, byte_budget=10**9, max_files=50,
        entry_cost_of=lambda _p: 60, entry_budget=100,
    )
    assert batches == [["a"], ["b"], ["c"]]


def test_compute_scope_write_digests_packs_by_digest_bytes_and_maps_paths(fixture_repo) -> None:
    big = "---\nstatus: draft\n---\nprose\n```yaml plan-tasks\n- id: C0\n  title: T\n" + "  body: x\n" * 500 + "```\n"
    _write(fixture_repo / "cross-repo" / "archive" / "2026-07-01-memo-one.md", big)
    plain = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    assert plain.digests == {}
    digested = compute_scope(fixture_repo, run_id="2026-07-23-01h00", write_digests=True)
    assert set(digested.digests) == {p for b in digested.manifest["batches"] for p in b}
    for rel, digest_rel in digested.digests.items():
        assert digest_rel.startswith("state/scratch/artifact-distillation/2026-07-23-01h00/digest/")
        assert (fixture_repo / digest_rel).stat().st_size <= (fixture_repo / rel).stat().st_size
    # the original path stays the join key: manifest batches are unchanged by digesting
    assert digested.manifest["batches"] == plain.manifest["batches"]


def test_compute_scope_size_of_hook_overrides_digest_sizes(fixture_repo) -> None:
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00", write_digests=True, size_of=lambda _p: 10**9)
    assert all(len(b) == 1 for b in result.manifest["batches"])


def test_handler_batch_files_carry_digests_and_stay_under_relay_cap(fixture_repo) -> None:
    from coordinator_core.ops.distill_workflow_input import SLUG_SHARD_MAX_BYTES

    for i in range(60):
        _write(
            fixture_repo / "cross-repo" / "archive" / f"2026-07-{i % 28 + 1:02d}-memo-{i:03d}-{'x' * 40}.md",
            "---\ndistill_fate: ratification\n---\nbody\n",
        )
    result = _handler({"run_id": "2026-07-23-01h00"}, repo_root=fixture_repo / ".git")
    manifest = json.loads((fixture_repo / result["workflow_input_path"]).read_text(encoding="utf-8"))
    assert manifest["batchFiles"]
    for name in manifest["batchFiles"]:
        batch_path = (fixture_repo / result["workflow_input_path"]).parent / name
        raw = batch_path.read_text(encoding="utf-8")
        batch = json.loads(raw)
        assert len(json.dumps(batch, separators=(",", ":")).encode()) <= SLUG_SHARD_MAX_BYTES
        assert set(batch["digests"]) == set(batch["files"])
        for digest_rel in batch["digests"].values():
            assert (fixture_repo / digest_rel).is_file()


def test_handler_batch_files_carry_relevant_guides_within_cap(fixture_repo) -> None:
    from coordinator_core.ops.distill_workflow_input import SLUG_SHARD_MAX_BYTES

    _write(
        fixture_repo / "archive" / "specs" / "2026-07-06-percolation-engine-notes.md",
        "---\nstatus: implemented\n---\n" + "percolation engine notes\n" * 600,
    )
    _write(
        fixture_repo / "archive" / "daily-summaries" / "2026-07-06.md",
        "- percolation engine: archive/specs/2026-07-06-percolation-engine-notes.md\n",
    )
    _write(fixture_repo / "docs" / "wiki" / "unrelated-topic.md", "# Unrelated Topic\n")
    result = _handler({"run_id": "2026-07-23-01h00"}, repo_root=fixture_repo / ".git")
    run_dir = (fixture_repo / result["workflow_input_path"]).parent
    manifest = json.loads((fixture_repo / result["workflow_input_path"]).read_text(encoding="utf-8"))
    assert manifest["batchFiles"]
    guide_paths: set[str] = set()
    for name in manifest["batchFiles"]:
        batch = json.loads((run_dir / name).read_text(encoding="utf-8"))
        assert len(json.dumps(batch, separators=(",", ":")).encode()) <= SLUG_SHARD_MAX_BYTES
        guide_paths |= {g["path"] for g in batch["relevantGuides"]}
    assert _WIKI + "percolation-engine.md" in guide_paths


# ---------------------------------------------------------------------------
# Data-driven cohort_specs (2026-08-06 PM ruling)
# ---------------------------------------------------------------------------


def test_default_cohort_specs_reproduces_hardcoded_behavior(fixture_repo) -> None:
    """cohort_specs=None (the default) must reproduce the pre-ruling hardcoded
    handoffs+memos cohorts byte-for-byte — the sibling-repo compatibility
    contract this chunk must not break."""
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    assert result.manifest["cohorts"]["handoffs"] == [
        "archive/handoffs/2026-07-01-eligible.md",
        "archive/handoffs/2026-07-05-claimed.md",
    ]
    assert result.manifest["cohorts"]["memos"] == [
        "cross-repo/archive/2026-07-01-memo-one.md",
        "cross-repo/archive/2026-07-02-memo-two.md",
    ]
    assert result.manifest["cohort_modes"]["handoffs"] == "harvest"
    assert result.manifest["cohort_modes"]["memos"] == "harvest"


def test_cohort_specs_invalid_mode_rejected() -> None:
    with pytest.raises(ValueError, match="mode must be one of"):
        CohortSpec(name="bad", glob="foo/*.md", mode="delete")


def test_cohort_specs_unknown_filter_rejected() -> None:
    with pytest.raises(ValueError, match="unknown filter"):
        CohortSpec(name="bad", glob="foo/*.md", filter="not_a_real_filter")


def test_pm_ruling_cohort_specs_reproduces_ruling_as_config(fixture_repo) -> None:
    """AC: the 2026-08-06 ruling is reproducible purely as config — archive/
    completed/ and state/week-changelog/ are first-class harvest cohorts,
    memos narrow to the distill_fate-promote subset, and archived handoffs
    become check-only (never batched)."""
    _write(
        fixture_repo / "archive" / "completed" / "2026-08" / "2026-08-01-done.md",
        "done\n",
    )
    _write(
        fixture_repo / "state" / "week-changelog" / "2026-08-03.md",
        "changelog\n",
    )
    _write(
        fixture_repo / "cross-repo" / "archive" / "2026-07-01-memo-one.md",
        "---\ndistill_fate: ratification\n---\nmemo one\n",
    )

    result = compute_scope(
        fixture_repo,
        run_id="2026-07-23-01h00",
        cohort_specs=list(PM_RULING_2026_08_06_COHORT_SPECS),
    )
    cohorts = result.manifest["cohorts"]
    modes = result.manifest["cohort_modes"]

    assert cohorts["completed"] == [
        "archive/completed/2026-08/2026-08-01-done.md"
    ]
    assert modes["completed"] == "harvest"
    assert "week_changelog" not in cohorts

    # memo-one now carries a promote-signal distill_fate and is included;
    # memo-two never got a distill_fate field and is excluded.
    assert cohorts["memos"] == ["cross-repo/archive/2026-07-01-memo-one.md"]

    # archived handoffs are no cohort at all, and never batched for harvest.
    assert "handoffs" not in cohorts
    flat_batched = {p for batch in result.manifest["batches"] for p in batch}
    assert "archive/handoffs/2026-07-01-eligible.md" not in flat_batched
    assert "archive/completed/2026-08/2026-08-01-done.md" in flat_batched
    assert "state/week-changelog/2026-08-03.md" not in flat_batched
    assert "cross-repo/archive/2026-07-01-memo-one.md" in flat_batched


def _warp_run(
    root: Path, run_id: str, *, terminal: bool = True, halted: str | None = None, journal: bool = True,
    box: str | None = None, writer_box: str | None = None,
) -> None:
    run = root / "state" / "warp" / run_id
    _write(run / "run.json", json.dumps({"box_id": box} if box else {}))
    if journal:
        _write(run / "own-edits.jsonl", "")
    _write(run / "manifest.json", "{}")
    _write(run / "requirements.md", "ask\n")
    if terminal:
        _write(run / "run-outcome.json", "{}")
    if halted is not None or writer_box is not None:
        _write(run / "halted.json", json.dumps({"halted": halted or "stalled", "writer_box": writer_box}))
    if terminal and writer_box is not None:  # a halt record voids run-outcome.json; the tracked outcome ends the run
        _write(root / "state" / "run-evidence" / run_id / "outcome.json", json.dumps({"state": "landed"}))


def _clear_boxes(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    from coordinator_core.distill import warp_consumed

    monkeypatch.setattr(warp_consumed, "registry_get", lambda key: value)


def _warp_members(root: Path) -> tuple[list[str], list[dict]]:
    result = _admit_scope(root)
    return result.manifest["cohorts"]["warp_runs"], result.warp_runs_left_out


def test_box_rule_offers_and_leaves_out_runs(fixture_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_boxes(monkeypatch, "box-ok,\nbox-too")
    _warp_run(fixture_repo, "warp-uncleared", box="box-other")
    _warp_run(fixture_repo, "warp-uncleared-writer", box="box-ok", writer_box="box-other")
    _warp_run(fixture_repo, "warp-cleared", box="box-too", journal=False)
    _warp_run(fixture_repo, "warp-unnamed-here")
    _warp_run(fixture_repo, "warp-unnamed-away", journal=False, writer_box="box-ok")
    members, left_out = _warp_members(fixture_repo)
    assert members == [
        "state/warp/warp-cleared/distill-record.md",
        "state/warp/warp-unnamed-here/distill-record.md",
    ]
    assert left_out == [
        {"run": "warp-uncleared", "reason": "box-not-cleared", "box": "box-other"},
        {"run": "warp-uncleared-writer", "reason": "box-not-cleared", "box": "box-other"},
        {"run": "warp-unnamed-away", "reason": "no-box-no-local-journal", "box": None},
    ]


def test_unset_cleared_key_clears_no_box(fixture_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_boxes(monkeypatch, None)
    _warp_run(fixture_repo, "warp-named", box="box-ok")
    _warp_run(fixture_repo, "warp-unnamed")
    members, left_out = _warp_members(fixture_repo)
    assert members == ["state/warp/warp-unnamed/distill-record.md"]
    assert [(r["run"], r["reason"]) for r in left_out] == [("warp-named", "box-not-cleared")]


def test_box_facts_are_cached_but_the_verdict_is_not(fixture_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.distill import warp_consumed

    monkeypatch.setattr(ds, "_RACY_WINDOW_NS", -10**12)
    reads: list[Path] = []
    real = warp_consumed.read_box
    ds._code_fingerprint()

    def counting(path: Path, field: str):
        reads.append(path)
        return real(path, field)

    monkeypatch.setattr(warp_consumed, "read_box", counting)
    _clear_boxes(monkeypatch, None)
    _warp_run(fixture_repo, "warp-named", box="box-ok")
    _warp_run(fixture_repo, "warp-unnamed", journal=False)

    def count() -> int:
        return ds.scannable_count(fixture_repo, cohort_specs=_PM_SPECS)

    before = count()
    first = [p for p in reads if p.is_file()]
    reads.clear()
    assert count() == before
    assert first and not [p for p in reads if p.is_file()]

    _clear_boxes(monkeypatch, "box-ok")
    assert count() == before + 1
    _write(fixture_repo / "state" / "warp" / "warp-unnamed" / "own-edits.jsonl", "")
    assert count() == before + 2


def test_scope_op_writes_the_left_out_runs(fixture_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _git_init(fixture_repo)
    _clear_boxes(monkeypatch, None)
    _warp_run(fixture_repo, "warp-named", box="box-ok")
    _warp_run(fixture_repo, "warp-unnamed", journal=False)
    reply = _dispatch_scope(fixture_repo, "2026-07-05-10h00")["result"]
    block = reply["warp_runs_left_out"]
    assert block["total"] == 2
    assert block["by_reason"] == {"box-not-cleared": 1, "no-box-no-local-journal": 1}
    written = json.loads((fixture_repo / block["path"]).read_text(encoding="utf-8"))
    assert [r["run"] for r in written["runs"]] == ["warp-named", "warp-unnamed"]
    assert "warp_runs_left_out=2" in reply["summary"] and block["path"] in reply["summary"]
    assert ds._is_unconsumed_scope_dir((fixture_repo / block["path"]).parent)


def _log_consumed_run(root: Path, run_id: str, disposition: str = "DISTILLED") -> None:
    log = root / "state" / "distillation-log.md"
    log.write_text(
        log.read_text(encoding="utf-8")
        + f"- state/warp/{run_id}/ -> {disposition}, promoted (run: 2026-07-05-00h00)\n",
        encoding="utf-8",
    )


def test_warp_runs_cohort_admits_only_terminal_unconsumed_unparked_runs(fixture_repo) -> None:
    _warp_run(fixture_repo, "warp-open")
    _warp_run(fixture_repo, "warp-consumed")
    _warp_run(fixture_repo, "warp-parked", halted="parked")
    _warp_run(fixture_repo, "warp-halted", halted="stalled")
    _warp_run(fixture_repo, "warp-preserved")
    _warp_run(fixture_repo, "warp-live", terminal=False)
    _log_consumed_run(fixture_repo, "warp-consumed")
    _log_consumed_run(fixture_repo, "warp-preserved", "PRESERVE")
    _log_consumed_run(fixture_repo, "warp-live")

    for kwargs in ({}, {"cohort_specs": list(PM_RULING_2026_08_06_COHORT_SPECS)}):
        result = compute_scope(fixture_repo, run_id="2026-07-23-01h00", **kwargs)
        assert result.manifest["cohorts"]["warp_runs"] == [
            "state/warp/warp-open/distill-record.md",
            "state/warp/warp-preserved/distill-record.md",
        ]
        assert result.manifest["cohort_modes"]["warp_runs"] == "harvest"


def test_warp_runs_cohort_offers_an_abandoned_run_without_an_outcome_file(fixture_repo) -> None:
    for name in ("warp-halt-file", "warp-bare", "warp-open-state"):
        _warp_run(fixture_repo, name, terminal=False, halted="stalled" if name == "warp-halt-file" else None)
    for name, state in (("warp-halt-file", "abandoned"), ("warp-bare", "abandoned"), ("warp-open-state", "halted")):
        _write(fixture_repo / "state" / "run-evidence" / name / "outcome.json", json.dumps({"state": state}))

    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    assert result.manifest["cohorts"]["warp_runs"] == [
        "state/warp/warp-bare/distill-record.md",
        "state/warp/warp-halt-file/distill-record.md",
    ]


def test_warp_runs_cohort_offers_nothing_when_the_log_is_unreadable(fixture_repo) -> None:
    _warp_run(fixture_repo, "warp-open")
    (fixture_repo / "state" / "distillation-log.md").write_bytes(b"\xff\xfe\x00bad")
    assert ds._warp_runs_to_offer(fixture_repo, "state/distillation-log.md") == set()


def test_default_cohort_specs_carries_warp_runs_row() -> None:
    specs = {s.name: s for s in _default_cohort_specs("archive/handoffs", "cross-repo/archive")}
    assert specs["warp_runs"].glob == "state/warp/*/distill-record.md"
    assert specs["warp_runs"].filter is None
    assert specs["warp_runs"].mode == "harvest"
    assert any(s.name == "warp_runs" for s in PM_RULING_2026_08_06_COHORT_SPECS)


_OLD_A = "warp-2026-07-01-alpha-20260701T010000-aaaaaa"
_OLD_B = "warp-2026-07-01-beta-20260701T020000-bbbbbb"
_NEW = "ask-20260702T010000-cccccc"


def _two_days(root: Path) -> None:
    for name in (_OLD_A, _OLD_B, _NEW):
        _warp_run(root, name)
        _write(root / "state" / "warp" / name / "ask.md", "do the thing\n")


def _record(root: Path, run_id: str) -> Path:
    return root / "state" / "warp" / run_id / "distill-record.md"


def _warp_rows(rows: list[dict[str, str]]) -> set[str]:
    return {r["path"] for r in rows if r["cohort"] == "warp_runs"}


def _batched(result) -> list[str]:
    return [p for b in result.manifest["batches"] for p in b if p.startswith("state/warp/")]


def _rel(run_id: str) -> str:
    return f"state/warp/{run_id}/distill-record.md"


def test_default_scope_offers_only_the_oldest_days_runs_as_written_records(fixture_repo) -> None:
    _two_days(fixture_repo)
    owed = scannable_count(fixture_repo)
    assert not _record(fixture_repo, _OLD_A).exists()

    out = _handler({"run_id": "2026-07-23-01h00"}, repo_root=fixture_repo / ".git")

    manifest = json.loads((fixture_repo / out["input_json_path"]).read_text(encoding="utf-8"))
    batched = {p for b in manifest["batches"] for p in b if p.startswith("state/warp/")}
    assert batched == {_rel(_OLD_A), _rel(_OLD_B)}
    assert _warp_rows(manifest["deferred"]) == {_rel(_NEW)}
    assert "> do the thing" in _record(fixture_repo, _OLD_A).read_text(encoding="utf-8")
    assert f"Same ask as run {_OLD_A}." in _record(fixture_repo, _OLD_B).read_text(encoding="utf-8")
    assert not _record(fixture_repo, _NEW).exists()
    assert out["counts"]["warp_runs_waiting"] == 3
    assert out["counts"]["warp_days_waiting"] == 2
    assert out["counts"]["scannable"] + out["counts"]["deferred"] == owed


def test_warp_day_picks_the_day_and_a_bad_value_is_refused(fixture_repo) -> None:
    _two_days(fixture_repo)
    result = compute_scope(fixture_repo, run_id="r", admit=True, warp_day="2026-07-02")
    assert _batched(result) == [_rel(_NEW)]
    assert _warp_rows(result.manifest["deferred"]) == {_rel(_OLD_A), _rel(_OLD_B)}
    with pytest.raises(ValueError, match="warp_day"):
        _handler({"run_id": "r", "warp_day": "July"}, repo_root=fixture_repo / ".git")


def test_an_unchanged_record_is_not_rewritten(fixture_repo) -> None:
    _two_days(fixture_repo)
    compute_scope(fixture_repo, run_id="r", admit=True)
    record = _record(fixture_repo, _OLD_A)
    os.utime(record, (1, 1))
    compute_scope(fixture_repo, run_id="r", admit=True)
    assert record.stat().st_mtime == 1
    _write(record.parent / "ask.md", "another thing\n")
    compute_scope(fixture_repo, run_id="r", admit=True)
    assert "> another thing" in record.read_text(encoding="utf-8")


def test_the_watermark_cursor_never_hides_or_moves_for_warp_records(fixture_repo, monkeypatch) -> None:
    _two_days(fixture_repo)
    wm = ds._run_watermark.Watermark(kind="distill", base_sha="a" * 40, cursor="9999 past-everything")
    monkeypatch.setattr(ds, "_head_sha", lambda _root: "b" * 40)
    monkeypatch.setattr(ds._run_watermark, "load", lambda *_a: wm)
    monkeypatch.setattr(ds._run_watermark, "changed_since", lambda *_a, **_k: ds._run_watermark.ChangedSet())

    result = compute_scope(fixture_repo, run_id="r", admit=True)

    assert set(_batched(result)) == {_rel(_OLD_A), _rel(_OLD_B)}
    assert "state/warp/" not in (result.watermark.cursor or "")
    assert result.watermark.pass_complete is False
    assert scannable_count(fixture_repo, owed_since_watermark=True) == 3


def test_a_citation_of_the_record_file_name_captures_no_run(fixture_repo) -> None:
    _two_days(fixture_repo)
    _write(fixture_repo / "docs" / "wiki" / "runs.md", "See distill-record.md.\n")
    _write(fixture_repo / "docs" / "decisions" / "DR-1.md", "See distill-record.md.\n")
    result = compute_scope(fixture_repo, run_id="r", admit=True)
    assert set(_batched(result)) == {_rel(_OLD_A), _rel(_OLD_B)}
    assert result.counts["warp_runs_waiting"] == 3


# ---------------------------------------------------------------------------
# Determinism (AC1)
# ---------------------------------------------------------------------------


def test_compute_scope_determinism(fixture_repo) -> None:
    a = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    b = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    assert canonical_manifest_bytes(a.manifest) == canonical_manifest_bytes(b.manifest)


# ---------------------------------------------------------------------------
# write_scope_manifest
# ---------------------------------------------------------------------------


def test_write_scope_manifest_writes_valid_json(fixture_repo) -> None:
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    written = write_scope_manifest(fixture_repo, result.manifest)
    assert written == fixture_repo / "state" / "scratch" / "artifact-distillation" / "2026-07-23-01h00" / "input.json"
    loaded = json.loads(written.read_text(encoding="utf-8"))
    assert next(iter(loaded)) == "schema_version"
    assert loaded["run_id"] == "2026-07-23-01h00"


def test_workflow_input_matches_distill_harvest_input_shape(fixture_repo) -> None:
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00", batch_size=2)
    wf = workflow_input(result.manifest, fixture_repo)
    assert wf["runId"] == "2026-07-23-01h00"
    assert wf["wikiDirs"] == result.manifest["wiki_dirs"]
    assert isinstance(wf["wikiSlugs"], dict)
    assert [b["files"] for b in wf["batches"]] == result.manifest["batches"]
    assert wf["wikiSlugCount"] == len(wf["wikiSlugs"])


def test_write_scope_manifest_write_confined_to_own_run_id(fixture_repo) -> None:
    result_a = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    result_b = compute_scope(fixture_repo, run_id="2026-07-23-02h00")
    written_a = write_scope_manifest(fixture_repo, result_a.manifest)
    written_b = write_scope_manifest(fixture_repo, result_b.manifest)
    assert written_a != written_b
    assert written_a.exists()
    assert written_b.exists()
    assert json.loads(written_a.read_text())["run_id"] == "2026-07-23-01h00"
    assert json.loads(written_b.read_text())["run_id"] == "2026-07-23-02h00"


# ---------------------------------------------------------------------------
# handler
# ---------------------------------------------------------------------------


def test_handler_raises_on_repo_root_none() -> None:
    with pytest.raises(ValueError, match="_origin_worktree"):
        _handler({"run_id": "2026-07-23-01h00"}, repo_root=None)


def test_handler_raises_on_missing_run_id(fixture_repo) -> None:
    with pytest.raises(ValueError, match=r"'run_id' param \(str, e\.g\. '\d{4}-\d{2}-\d{2}-\d{2}h\d{2}'"):
        _handler({}, repo_root=fixture_repo / ".git")


def test_dispatch_message_smoke(fixture_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end command-type dispatch via the REAL registered wiring
    (ops/__init__.py eager import + _registry_map.py + op_scopes.py + the
    @register_op decorator) — proves distill.scope is reachable exactly as a
    caller would invoke it, not just as a directly-imported Python function."""
    import coordinator_core.ipc as ipc
    import coordinator_core.ops  # noqa: F401 — triggers eager registration

    git_setup.run(["git", "init", "-q"], cwd=fixture_repo, check=True, **no_console_passthrough_kwargs())

    msg = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "distill.scope",
        "params": {"run_id": "2026-07-23-01h00"},
        "_origin_worktree": str(fixture_repo),
    }
    d = _run(ipc.dispatch_message(msg))
    assert "result" in d, f"dispatch_message must succeed; got error: {d.get('error')}"
    assert d["result"]["run_id"] == "2026-07-23-01h00"
    assert "summary" in d["result"]


# ---------------------------------------------------------------------------
# render_summary — data-driven cohort names, not hardcoded handoffs/memos
#
# render_summary previously hardcoded
# `handoffs=`/`memos=` (defended by `.get(..., 0)`), so a caller supplying a
# fully custom cohort_specs list with different cohort names got a summary
# that silently fabricated "handoffs=0 memos=0" and never showed the
# actually-configured cohorts at all.
# ---------------------------------------------------------------------------


def test_render_summary_shows_default_handoffs_and_memos_counts(fixture_repo) -> None:
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    summary = render_summary(result.manifest, result.counts)
    assert f"handoffs={result.counts['handoffs']}" in summary
    assert f"memos={result.counts['memos']}" in summary


def test_render_summary_reflects_custom_cohort_specs_names(fixture_repo) -> None:
    custom_specs = [
        CohortSpec(name="week_changelog", glob="state/week-changelog/**/*.md", filter=None, mode="harvest"),
    ]
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00", cohort_specs=custom_specs)
    summary = render_summary(result.manifest, result.counts)

    # the custom cohort name must actually appear, with its real count
    assert f"week_changelog={result.counts['week_changelog']}" in summary
    # the old hardcoded names must NOT be fabricated as "0" — they are simply
    # absent from this run's counts and must not be silently invented
    assert "handoffs=" not in summary
    assert "memos=" not in summary


# ---------------------------------------------------------------------------
# cohort_specs handler param — malformed rows raise ValueError, not a raw
# TypeError leaking a Python implementation detail to a JSON-RPC caller.
# ---------------------------------------------------------------------------


def test_handler_cohort_specs_malformed_row_raises_value_error_not_type_error(fixture_repo) -> None:
    with pytest.raises(ValueError, match="cohort_specs"):
        _handler(
            {
                "run_id": "2026-07-23-01h00",
                "cohort_specs": [{"name": "bad", "glob": "x/*.md", "typo_field": "oops"}],
            },
            repo_root=fixture_repo / ".git",
        )


def test_handler_cohort_specs_non_dict_row_raises_value_error(fixture_repo) -> None:
    with pytest.raises(ValueError, match="cohort_specs"):
        _handler(
            {"run_id": "2026-07-23-01h00", "cohort_specs": ["not-a-dict"]},
            repo_root=fixture_repo / ".git",
        )


def _handler_cohorts(repo: Path, run_id: str, **params) -> dict:
    result = _handler({"run_id": run_id, **params}, repo_root=repo / ".git")
    return json.loads((repo / result["input_json_path"]).read_text(encoding="utf-8"))["cohorts"]


def test_handler_name_only_warp_runs_row_equals_the_default_cohort(fixture_repo) -> None:
    _warp_run(fixture_repo, "warp-open")
    default = _handler_cohorts(fixture_repo, "2026-07-23-01h00")
    named = _handler_cohorts(fixture_repo, "2026-07-23-02h00", cohort_specs=[{"name": "warp_runs"}])
    assert named["warp_runs"] == ["state/warp/warp-open/distill-record.md"] == default["warp_runs"]


def test_handler_name_only_rows_resolve_and_mix_with_full_rows(fixture_repo) -> None:
    _warp_run(fixture_repo, "warp-open")
    _write(fixture_repo / "cross-repo" / "archive" / "2026-07-03-memo-fate.md", "---\ndistill_fate: commitment\n---\nbody\n")
    _write(fixture_repo / "archive" / "completed" / "2026-08" / "2026-08-01-done.md", "done\n")
    default = _handler_cohorts(fixture_repo, "2026-07-23-01h00")
    full = {"name": "extra", "glob": "archive/completed/**/*.md"}
    mixed = _handler_cohorts(
        fixture_repo,
        "2026-07-23-02h00",
        cohort_specs=[{"name": "memos"}, {"name": "completed"}, {"name": "warp_runs"}, full],
    )
    for name in ("memos", "completed", "warp_runs"):
        assert default[name], name
        assert mixed[name] == default[name]
    assert "extra" in mixed


@pytest.mark.parametrize("name", ["handoffs", "nope", ["warp_runs"]])
def test_handler_name_only_row_with_an_unknown_name_lists_the_accepted_names(fixture_repo, name) -> None:
    with pytest.raises(ValueError, match="memos, completed, warp_runs"):
        _handler(
            {"run_id": "2026-07-23-01h00", "cohort_specs": [{"name": name}]},
            repo_root=fixture_repo / ".git",
        )


def test_handler_cohort_row_with_more_than_a_name_still_needs_a_glob(fixture_repo) -> None:
    with pytest.raises(ValueError, match="malformed.*glob"):
        _handler(
            {"run_id": "2026-07-23-01h00", "cohort_specs": [{"name": "warp_runs", "mode": "harvest"}]},
            repo_root=fixture_repo / ".git",
        )


def test_memo_cohorts_follow_a_state_rooted_corpus(fixture_repo) -> None:
    """A repo whose memo corpus lives under state/cross-repo/ is scanned there, for the default
    cohort and for the 2026-08-06 ruling's row, which names the legacy path."""
    (fixture_repo / "state").mkdir(exist_ok=True)
    (fixture_repo / "cross-repo").rename(fixture_repo / "state" / "cross-repo")
    _write(
        fixture_repo / "state" / "cross-repo" / "archive" / "2026-07-01-memo-one.md",
        "---\ndistill_fate: ratification\n---\nmemo one\n",
    )

    default = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    assert default.manifest["cohorts"]["memos"] == [
        "state/cross-repo/archive/2026-07-01-memo-one.md",
        "state/cross-repo/archive/2026-07-02-memo-two.md",
    ]

    ruling = compute_scope(
        fixture_repo,
        run_id="2026-07-23-01h00",
        cohort_specs=list(PM_RULING_2026_08_06_COHORT_SPECS),
    )
    assert ruling.manifest["cohorts"]["memos"] == ["state/cross-repo/archive/2026-07-01-memo-one.md"]


# ---------------------------------------------------------------------------
# mechanical_fate triage: frontmatter-decided rows leave the scan batches
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("---\ndistill_fate: ephemeral\n---\nbody\n", "ephemeral"),
        ('---\ndistill_fate: "ephemeral"\n---\nbody\n', "ephemeral"),
        ("---\ndistill_fate: ratification\n---\nbody\n", None),
        ("---\nstatus: consumed\n---\nbody\n", None),
        ("no frontmatter\ndistill_fate: ephemeral\n", None),
        ("---\ndistill_fate: ephemeral\n", None),
    ],
)
def test_mechanical_fate_decides_from_frontmatter_alone(text, expected) -> None:
    from coordinator_core.ops.distill_scope import mechanical_fate

    assert mechanical_fate(text) == expected


def _add_fate_rows(root: Path) -> None:
    _write(root / "cross-repo" / "archive" / "2026-07-03-memo-eph.md", "---\ndistill_fate: ephemeral\n---\nm\n")
    _write(root / "cross-repo" / "archive" / "2026-07-04-memo-promote.md", "---\ndistill_fate: commitment\n---\nm\n")
    _write(
        root / "archive" / "handoffs" / "2026-07-06-eph-handoff.md",
        "---\nstatus: consumed\nshipped_in: abc1234\ndistill_fate: ephemeral\n---\nh\n",
    )


def test_compute_scope_tags_ephemeral_rows_out_of_batches(fixture_repo) -> None:
    _add_fate_rows(fixture_repo)
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    mech = {r["path"]: r for r in result.manifest["mechanical"]}
    assert set(mech) == {
        "cross-repo/archive/2026-07-03-memo-eph.md",
        "archive/handoffs/2026-07-06-eph-handoff.md",
    }
    assert mech["cross-repo/archive/2026-07-03-memo-eph.md"] == {
        "path": "cross-repo/archive/2026-07-03-memo-eph.md",
        "cohort": "memos",
        "mechanical_fate": "ephemeral",
    }
    assert mech["archive/handoffs/2026-07-06-eph-handoff.md"]["cohort"] == "handoffs"
    batched = {p for batch in result.manifest["batches"] for p in batch}
    assert batched.isdisjoint(mech)
    assert "cross-repo/archive/2026-07-04-memo-promote.md" in batched
    assert result.counts["mechanical"] == 2
    assert result.counts["scannable"] == len(batched)
    # the cohort listing is unchanged: tagging removes batch rows, not cohort membership
    assert "cross-repo/archive/2026-07-03-memo-eph.md" in result.manifest["cohorts"]["memos"]


def test_compute_scope_without_fate_rows_emits_empty_mechanical(fixture_repo) -> None:
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    assert result.manifest["mechanical"] == []
    assert result.counts["mechanical"] == 0


def test_handler_workflow_input_excludes_mechanical_rows(fixture_repo, wide_budget) -> None:
    _write(fixture_repo / "cross-repo" / "archive" / "2026-07-04-memo-promote.md", "---\ndistill_fate: commitment\n---\nm\n")
    before = _handler({"run_id": "2026-07-23-01h00"}, repo_root=fixture_repo / ".git")
    before_total = json.loads((fixture_repo / before["workflow_input_path"]).read_text(encoding="utf-8"))[
        "total_file_count"
    ]
    assert before_total == 1
    _write(fixture_repo / "archive" / "completed" / "2026-07-07-eph.md", "---\ndistill_fate: ephemeral\n---\nc\n")
    _write(fixture_repo / "cross-repo" / "archive" / "2026-07-08-memo-promote-two.md", "---\ndistill_fate: commitment\n---\nm\n")
    after = _handler({"run_id": "2026-07-23-02h00"}, repo_root=fixture_repo / ".git")
    payload = json.loads((fixture_repo / after["workflow_input_path"]).read_text(encoding="utf-8"))
    assert after["counts"]["mechanical"] == 1
    # +1 promote memo batched; the ephemeral completed row is not
    assert payload["total_file_count"] == before_total + 1
    assert "mechanical" in after["summary"]


def _add_plans(root: Path) -> None:
    _write(root / "docs" / "plans" / "2026-11-01-a.md", "---\nstatus: implemented\n---\nbody\n")
    _write(root / "docs" / "plans" / "2026-11-02-b.md", "---\nstatus: draft\n---\nbody\n")
    _write(root / "docs" / "plans" / "2026-11-03-c.md", "---\nstatus: implemented\n---\nbody\n")
    _write(root / "docs" / "plans" / "2026-11" / "2026-11-04-d.md", "---\nstatus: implemented\n---\nbody\n")
    _write(root / "docs" / "plans" / "sidecars" / "x" / "run.md", "---\nstatus: implemented\n---\nbody\n")
    _write(root / "docs" / "plans" / "2026-11-05-e.review.md", "---\nstatus: implemented\n---\nbody\n")


def test_plans_cohort_holds_implemented_undebted_plans_only(fixture_repo) -> None:
    _add_plans(fixture_repo)
    log = fixture_repo / "state" / "distillation-log.md"
    log.write_text(
        log.read_text(encoding="utf-8")
        + "- docs/plans/2026-11-03-c.md -> DISTILLED, promoted (run: 2026-07-05-00h00)\n",
        encoding="utf-8",
    )
    result = compute_scope(fixture_repo, run_id="2026-07-23-01h00")
    assert result.manifest["cohorts"]["plans"] == [
        "docs/plans/2026-11-01-a.md",
        "docs/plans/2026-11/2026-11-04-d.md",
    ]
    assert result.manifest["cohort_modes"]["plans"] == "harvest"
    assert result.counts["plans"] == 2
    batched = {p for batch in result.manifest["batches"] for p in batch}
    assert {"docs/plans/2026-11-01-a.md", "docs/plans/2026-11/2026-11-04-d.md"} <= batched
    assert not any(p.startswith("docs/plans/sidecars/") or p.endswith(".review.md") for p in batched)
    assert "docs/plans/2026-11-02-b.md" not in batched
    assert "docs/plans/2026-11-03-c.md" not in batched
    # the specs cohort stays specs-only, and plans' non-ripe rows never reach `skip`
    assert result.manifest["cohorts"]["harvest"] == ["archive/specs/2026-07-01-alpha.md"]
    assert not any(p.startswith("docs/plans/") for p in result.manifest["cohorts"]["skip"])


def test_plans_cohort_a_nested_log_row_credits_the_dated_subdir_plan(fixture_repo) -> None:
    _add_plans(fixture_repo)
    log = fixture_repo / "state" / "distillation-log.md"
    log.write_text(
        log.read_text(encoding="utf-8")
        + "- docs/plans/2026-11/2026-11-04-d.md -> DISTILLED, promoted (run: 2026-07-05-00h00)\n",
        encoding="utf-8",
    )
    cohort = compute_scope(fixture_repo, run_id="r").manifest["cohorts"]["plans"]
    assert "docs/plans/2026-11/2026-11-04-d.md" not in cohort
    assert "docs/plans/2026-11-01-a.md" in cohort


def test_plans_cohort_an_ephemeral_log_row_is_not_a_harvest(fixture_repo) -> None:
    _add_plans(fixture_repo)
    log = fixture_repo / "state" / "distillation-log.md"
    log.write_text(
        log.read_text(encoding="utf-8") + "- docs/plans/2026-11-01-a.md -> EPHEMERAL, no durable knowledge\n",
        encoding="utf-8",
    )
    assert "docs/plans/2026-11-01-a.md" in compute_scope(fixture_repo, run_id="r").manifest["cohorts"]["plans"]


def test_plans_cohort_is_empty_without_a_plans_dir(fixture_repo) -> None:
    result = compute_scope(fixture_repo, run_id="r")
    assert result.manifest["cohorts"]["plans"] == []
    assert result.counts["plans"] == 0


def test_scannable_count_equals_compute_scope_scannable_at_pm_ruling(fixture_repo) -> None:
    _add_plans(fixture_repo)
    _add_fate_rows(fixture_repo)
    _write(
        fixture_repo / "docs" / "plans" / "2026-11-06-eph.md",
        "---\nstatus: implemented\ndistill_fate: ephemeral\n---\nbody\n",
    )
    _write(
        fixture_repo / "archive" / "daily-summaries" / "2026-11-07.md",
        "- shipped docs/plans/2026-11-01-a.md and docs/plans/2026-11-06-eph.md\n",
    )
    scope = compute_scope(
        fixture_repo, run_id="r", cohort_specs=list(PM_RULING_2026_08_06_COHORT_SPECS), admit=True
    )
    assert scannable_count(fixture_repo) == scope.counts["scannable"] + scope.counts["deferred"]
    assert scope.counts["plans"] == 4
    assert scope.counts["mechanical"] == 1  # the ephemeral plan; the ephemeral memo/handoff are not in this cohort set
    assert "docs/plans/2026-11-06-eph.md" not in {p for b in scope.manifest["batches"] for p in b}


def _fresh_repo_with_log(fixture_repo: Path, log_text: str | None) -> None:
    log = fixture_repo / "state" / "distillation-log.md"
    if log_text is None:
        log.unlink()
    else:
        log.write_text(log_text, encoding="utf-8")


def test_an_absent_log_is_an_empty_baseline_not_a_refusal(fixture_repo) -> None:
    _fresh_repo_with_log(fixture_repo, None)
    scope = compute_scope(fixture_repo, run_id="r")
    assert "archive/specs/2026-07-01-alpha.md" in scope.manifest["cohorts"]["harvest"]
    # beta was credited only by the log that no longer exists: it is undebted again.
    assert "archive/specs/2026-07-02-beta.md" in scope.manifest["cohorts"]["harvest"]
    admitted = compute_scope(
        fixture_repo, run_id="r2", cohort_specs=list(PM_RULING_2026_08_06_COHORT_SPECS), admit=True
    )
    assert scannable_count(fixture_repo) == admitted.counts["scannable"] + admitted.counts["deferred"]
    assert not (fixture_repo / "state" / "distillation-log.md").exists()


def test_a_header_only_log_is_an_empty_baseline(fixture_repo) -> None:
    _fresh_repo_with_log(fixture_repo, "# Distillation Log\n\n## Run 2026-07-05-00h00\n")
    scope = compute_scope(fixture_repo, run_id="r")
    assert "archive/specs/2026-07-02-beta.md" in scope.manifest["cohorts"]["harvest"]


def test_a_log_with_content_and_no_parseable_row_still_refuses(fixture_repo) -> None:
    from coordinator_core.distill.harvest_debt import DistillationLogUnparseableError

    _fresh_repo_with_log(fixture_repo, "some prose that is no table and no row\n")
    with pytest.raises(DistillationLogUnparseableError):
        compute_scope(fixture_repo, run_id="r")
    with pytest.raises(DistillationLogUnparseableError):
        scannable_count(fixture_repo)


def test_the_handler_scopes_an_absent_log_repo(fixture_repo) -> None:
    _fresh_repo_with_log(fixture_repo, None)
    result = _handler({"run_id": "fresh"}, repo_root=fixture_repo / ".git")
    assert (fixture_repo / result["input_json_path"]).is_file()
    assert not (fixture_repo / "state" / "distillation-log.md").exists()


def test_the_handler_scopes_params_repo_root_not_the_injected_repo(fixture_repo, tmp_path: Path) -> None:
    other = tmp_path / "other"
    (other / "archive" / "specs").mkdir(parents=True)
    _write(fixture_repo / ".git" / "HEAD", "ref: refs/heads/main\n")
    result = _handler({"run_id": "r", "repo_root": str(fixture_repo / ".git")}, repo_root=other / ".git")
    assert (fixture_repo / result["input_json_path"]).is_file()
    assert not (other / "state").exists()


# ---------------------------------------------------------------------------
# Containment: a refused call reads, writes and deletes nothing outside the repo
# ---------------------------------------------------------------------------

_HOSTILE = ("absolute", "dotdot", "dot_git", "symlink")


def _outside_bytes(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _symlink(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("host cannot create a symlink")


@pytest.fixture()
def contained(fixture_repo: Path, tmp_path: Path) -> tuple[Path, Path, Path]:
    """``(repo, outside dir, an old unconsumed scope dir a successful call would retire)``."""
    outside = tmp_path / "outside"
    _write(outside / "keep.md", "---\nstatus: implemented\n---\nkeep\n")
    old = fixture_repo / "state" / "scratch" / "artifact-distillation" / "old-run"
    for name in ("input.json", "workflow-input.json"):
        _write(old / name, "{}")
    stamp = time.time() - 3 * 24 * 3600
    for path in (old / "input.json", old / "workflow-input.json", old):
        os.utime(path, (stamp, stamp))
    return fixture_repo, outside, old


def _hostile(shape: str, repo: Path, outside: Path) -> str:
    if shape == "symlink":
        _symlink(repo / "escape", outside)
        return "escape"
    return {"absolute": str(outside), "dotdot": "../outside", "dot_git": ".git/x"}[shape]


@pytest.mark.parametrize("shape", _HOSTILE)
@pytest.mark.parametrize(
    "param",
    ["specs_dir", "plans_dir", "handoffs_dir", "memos_dir", "log_path", "wiki_dirs[1]", "cohort_specs[0].glob", "run_id"],
)
def test_handler_refuses_a_hostile_path_and_touches_nothing(contained, param: str, shape: str) -> None:
    repo, outside, old = contained
    if param == "run_id":
        if shape == "symlink":
            _symlink(repo / "state" / "scratch" / "artifact-distillation" / "linked", outside)
            value: object = "linked"
        else:
            value = {"absolute": str(outside), "dotdot": "../../../../outside", "dot_git": ".git"}[shape]
        params = {"run_id": value}
    else:
        value = _hostile(shape, repo, outside)
        if param == "wiki_dirs[1]":
            params = {"run_id": "r", "wiki_dirs": ["docs/wiki", value]}
        elif param == "cohort_specs[0].glob":
            params = {"run_id": "r", "cohort_specs": [{"name": "x", "glob": f"{value}/*.md"}]}
        else:
            params = {"run_id": "r", param: value}
    before = _outside_bytes(outside)

    with pytest.raises(DistillPathError) as caught:
        _handler(params, repo_root=repo / ".git")

    assert caught.value.param == param
    assert _outside_bytes(outside) == before
    assert old.is_dir()


@pytest.mark.parametrize("param", ["specs_dir", "wiki_dirs[0]"])
def test_handler_refuses_a_non_string_path(contained, param: str) -> None:
    repo, _outside, old = contained
    params = {"run_id": "r", "wiki_dirs": [7]} if param == "wiki_dirs[0]" else {"run_id": "r", "specs_dir": 7}
    with pytest.raises(DistillPathError) as caught:
        _handler(params, repo_root=repo / ".git")
    assert caught.value.param == param
    assert old.is_dir()


def test_handler_accepted_call_retires_the_old_scope_dir(contained) -> None:
    repo, _outside, old = contained
    _handler({"run_id": "r"}, repo_root=repo / ".git")
    assert not old.exists()


@pytest.mark.parametrize("value", ["", "relative/repo", "{plain}"])
def test_handler_refuses_a_repo_root_that_is_not_a_git_repo(contained, tmp_path: Path, value: str) -> None:
    repo, _outside, old = contained
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(DistillPathError) as caught:
        _handler({"run_id": "r", "repo_root": value.format(plain=plain)}, repo_root=repo / ".git")
    assert caught.value.param == "repo_root"
    assert not (plain / "state").exists()
    assert old.is_dir()


@pytest.mark.parametrize(
    ("link", "param"),
    [
        ("archive/specs/2026-07-09-linked.md", "specs_dir"),
        ("cross-repo/archive/2026-07-09-linked.md", "cohort_specs[0].glob"),
        ("docs/wiki/linked.md", "wiki_dirs[0]"),
        ("state/distillation-log/2026-07.md", "log_path"),
        ("state/scratch/artifact-distillation/r/digest", "run_id"),
    ],
)
def test_handler_refuses_a_symlink_found_inside_a_scanned_place(contained, link: str, param: str) -> None:
    repo, outside, old = contained
    _symlink(repo / link, outside if param == "run_id" else outside / "keep.md")
    before = _outside_bytes(outside)
    with pytest.raises(DistillPathError) as caught:
        _handler({"run_id": "r"}, repo_root=repo / ".git")
    assert caught.value.param == param
    assert _outside_bytes(outside) == before
    assert old.is_dir()


@pytest.mark.parametrize("linked", ["run", "record"])
def test_a_warp_run_leading_outside_is_refused_and_not_written(contained, linked: str) -> None:
    repo, outside, _old = contained
    _write(outside / "run.json", "{}")
    if linked == "run":
        _symlink(repo / "state" / "warp" / "linked", outside)
    else:
        _write(repo / "state" / "warp" / "linked" / "run.json", "{}")
        _symlink(repo / "state" / "warp" / "linked" / "distill-record.md", outside / "keep.md")
    before = _outside_bytes(outside)
    with pytest.raises(DistillPathError):
        _handler({"run_id": "r"}, repo_root=repo / ".git")
    assert _outside_bytes(outside) == before


def test_direct_callers_are_checked_on_the_resolved_defaults(contained) -> None:
    repo, outside, old = contained
    shutil.rmtree(repo / "docs" / "wiki")
    _symlink(repo / "docs" / "wiki", outside)
    for call in (lambda: compute_scope(repo, run_id="r"), lambda: scannable_count(repo)):
        with pytest.raises(DistillPathError):
            call()
    with pytest.raises(DistillPathError):
        ds.retire_prior_scope_dirs(repo, "../x")
    assert old.is_dir()


def test_scannable_count_takes_an_absolute_log_path_only_inside_the_repo(contained) -> None:
    repo, outside, _old = contained
    relative = scannable_count(repo, log_path="state/distillation-log.md")
    assert scannable_count(repo, log_path=str(repo / "state" / "distillation-log.md")) == relative
    with pytest.raises(DistillPathError):
        scannable_count(repo, log_path=str(outside / "log.md"))


def test_the_documented_defaults_work_where_no_directory_exists(tmp_path: Path) -> None:
    bare = tmp_path / "bare"
    (bare / ".git").mkdir(parents=True)
    _write(bare / ".git" / "HEAD", "ref: refs/heads/main\n")
    result = _handler({"run_id": "r", "repo_root": str(bare)})
    assert (bare / result["input_json_path"]).is_file()


def test_the_handler_without_params_repo_root_scopes_the_injected_repo(fixture_repo, tmp_path: Path) -> None:
    other = tmp_path / "other"
    (other / "archive" / "specs").mkdir(parents=True)
    result = _handler({"run_id": "r"}, repo_root=other / ".git")
    assert (other / result["input_json_path"]).is_file()
    assert not (fixture_repo / "state" / "scratch").exists()


def test_scannable_count_cap_stops_at_cap_and_is_exact_below_it(fixture_repo) -> None:
    for day in range(1, 5):
        _backlog_file(fixture_repo, f"2026-11-0{day}")
    full = scannable_count(fixture_repo)
    assert full > 2
    assert scannable_count(fixture_repo, cap=2) == 2
    assert scannable_count(fixture_repo, cap=full) == full
    assert scannable_count(fixture_repo, cap=full + 10) == full


# ---------------------------------------------------------------------------
# a repeat scope call replaces the prior unconsumed scope dir
# ---------------------------------------------------------------------------


def _scope_dirs(repo: Path) -> list[str]:
    base = repo / "state" / "scratch" / "artifact-distillation"
    return sorted(p.name for p in base.iterdir() if p.is_dir())


def _git_init(repo: Path) -> None:
    git_setup.run(["git", "init", "-q"], cwd=repo, check=True, **no_console_passthrough_kwargs())


def _dispatch_scope(repo: Path, run_id: str) -> dict:
    import coordinator_core.ipc as ipc
    import coordinator_core.ops  # noqa: F401

    msg = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "distill.scope",
        "params": {"run_id": run_id},
        "_origin_worktree": str(repo),
    }
    d = _run(ipc.dispatch_message(msg))
    assert "result" in d, d.get("error")
    return d


def _age(repo: Path, run_id: str, seconds: float = 2 * 86400) -> None:
    d = repo / "state" / "scratch" / "artifact-distillation" / run_id
    old = d.stat().st_mtime - seconds
    for p in [d, *d.iterdir()]:
        os.utime(p, (old, old))


def test_two_scope_calls_through_dispatch_leave_one_run_dir(fixture_repo) -> None:
    _git_init(fixture_repo)
    _dispatch_scope(fixture_repo, "2026-07-23-01h00")
    _age(fixture_repo, "2026-07-23-01h00")
    _dispatch_scope(fixture_repo, "2026-07-23-02h00")
    assert _scope_dirs(fixture_repo) == ["2026-07-23-02h00"]


def test_back_to_back_scope_calls_leave_one_dir(fixture_repo) -> None:
    _git_init(fixture_repo)
    _handler({"run_id": "2026-07-23-01h00"}, repo_root=fixture_repo)
    _age(fixture_repo, "2026-07-23-01h00")
    _handler({"run_id": "2026-07-23-02h00"}, repo_root=fixture_repo)
    assert _scope_dirs(fixture_repo) == ["2026-07-23-02h00"]


def test_scope_keeps_a_young_unconsumed_dir_a_live_run_may_still_read(fixture_repo) -> None:
    _git_init(fixture_repo)
    _handler({"run_id": "2026-07-23-01h00"}, repo_root=fixture_repo)
    _handler({"run_id": "2026-07-23-02h00"}, repo_root=fixture_repo)
    assert _scope_dirs(fixture_repo) == ["2026-07-23-01h00", "2026-07-23-02h00"]


def test_rescoping_a_consumed_same_run_id_clears_stale_downstream_files(fixture_repo) -> None:
    _git_init(fixture_repo)
    _handler({"run_id": "autofire"}, repo_root=fixture_repo)
    d = fixture_repo / "state" / "scratch" / "artifact-distillation" / "autofire"
    (d / "disposal-manifest.json").write_text("{}", encoding="utf-8")
    _handler({"run_id": "autofire"}, repo_root=fixture_repo)
    assert not (d / "disposal-manifest.json").exists()
    assert (d / "input.json").is_file()


def test_scope_keeps_a_prior_dir_a_downstream_step_has_written_into(fixture_repo) -> None:
    _git_init(fixture_repo)
    _handler({"run_id": "2026-07-23-01h00"}, repo_root=fixture_repo)
    consumed = fixture_repo / "state" / "scratch" / "artifact-distillation" / "2026-07-23-01h00"
    (consumed / "disposal-manifest.json").write_text("{}", encoding="utf-8")
    _handler({"run_id": "2026-07-23-02h00"}, repo_root=fixture_repo)
    assert _scope_dirs(fixture_repo) == ["2026-07-23-01h00", "2026-07-23-02h00"]


def test_scope_keeps_non_scope_siblings(fixture_repo) -> None:
    _git_init(fixture_repo)
    base = fixture_repo / "state" / "scratch" / "artifact-distillation"
    probe = base / "perf-probe"
    probe.mkdir(parents=True)
    (probe / "note.txt").write_text("x", encoding="utf-8")
    (base / "loose.params.json").write_text("{}", encoding="utf-8")
    _handler({"run_id": "2026-07-23-01h00"}, repo_root=fixture_repo)
    assert _scope_dirs(fixture_repo) == ["2026-07-23-01h00", "perf-probe"]
    assert (base / "loose.params.json").exists()


def test_rescoping_the_same_run_id_keeps_its_dir(fixture_repo) -> None:
    _git_init(fixture_repo)
    _handler({"run_id": "2026-07-23-01h00"}, repo_root=fixture_repo)
    _handler({"run_id": "2026-07-23-01h00"}, repo_root=fixture_repo)
    assert _scope_dirs(fixture_repo) == ["2026-07-23-01h00"]


# ---------------------------------------------------------------------------
# Incremental scope: the per-file stat cache serves the same scope a cache-less run computes
# ---------------------------------------------------------------------------

_HOUR_NS = 3600 * 10**9


@pytest.fixture(autouse=True)
def _hermetic_cache_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ds, "registry_get", lambda _key: None)


@pytest.fixture()
def wide_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """A run budget roomy enough that the default fit never narrows a small fixture."""
    from coordinator_core.contract.run_budget import RunBudget

    monkeypatch.setattr(ds._run_budget, "load", lambda _ceremony, path=None: RunBudget(1000, 100_000_000, 10_000))


def _set_mtime(path: Path, ago_ns: int) -> None:
    t = time.time_ns() - ago_ns
    os.utime(path, ns=(t, t))


def _age_tree(root: Path, ago_ns: int = _HOUR_NS) -> None:
    """Move every file's mtime out of the racy window, so its cache entry is storable."""
    for p in root.rglob("*"):
        if p.is_file():
            _set_mtime(p, ago_ns)


def _edit(path: Path, text: str, ago_ns: int = _HOUR_NS // 2) -> None:
    _write(path, text)
    _set_mtime(path, ago_ns)


def _cache_dir(repo: Path) -> Path:
    return repo / ".coordinator-local" / "cache" / "distill-scope"


def _drop_cache(repo: Path) -> None:
    shutil.rmtree(_cache_dir(repo), ignore_errors=True)


def _snapshot(result, run_id: str) -> dict:
    """The scope a run produced: manifest, counts and digest paths, run id normalised away."""
    raw = json.dumps(
        {"manifest": result.manifest, "counts": result.counts, "digests": result.digests}, sort_keys=True
    )
    return json.loads(raw.replace(run_id, "RUN"))


def _no_source_reads(monkeypatch) -> None:
    """Fail on any read of a source file or any digest build: only a stat may serve a warm scope."""

    def boom(*_a, **_k):
        raise AssertionError("a warm scope re-read a source file")

    monkeypatch.setattr(ds._ripe_filter, "_classify_one", boom)
    monkeypatch.setattr(ds, "_head_fate", boom)
    monkeypatch.setattr(ds._scan_digest, "build_digest", boom)
    monkeypatch.setattr(ds, "parse_distillation_log", boom)
    for name in list(ds._COHORT_FILTERS):
        monkeypatch.setitem(ds._COHORT_FILTERS, name, boom)


def test_cold_and_warm_scope_are_identical_and_the_warm_one_reads_no_source(fixture_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _age_tree(fixture_repo)
    cold = compute_scope(fixture_repo, run_id="R", write_digests=True)
    assert (_cache_dir(fixture_repo)).is_dir()
    with monkeypatch.context() as m:
        _no_source_reads(m)
        warm = compute_scope(fixture_repo, run_id="R", write_digests=True)
    assert _snapshot(warm, "R") == _snapshot(cold, "R")
    _drop_cache(fixture_repo)
    assert _snapshot(compute_scope(fixture_repo, run_id="R", write_digests=True), "R") == _snapshot(cold, "R")


def test_stale_entries_serve_the_same_scope_a_cache_less_run_computes(fixture_repo) -> None:
    """Touch (same size, new mtime), delete, add, and edit the log: each change shows up in the
    cached scope exactly as in a scope computed with no cache at all."""
    _age_tree(fixture_repo)
    compute_scope(fixture_repo, run_id="R", write_digests=True)

    def assert_matches_cache_less(label: str) -> None:
        cached = compute_scope(fixture_repo, run_id="R", write_digests=True)
        _drop_cache(fixture_repo)
        fresh = compute_scope(fixture_repo, run_id="R", write_digests=True)
        assert _snapshot(cached, "R") == _snapshot(fresh, "R"), label

    specs = fixture_repo / "archive" / "specs"
    # same size ("shipped" -> "partial"), new mtime: only the stat key can tell
    _edit(specs / "2026-07-02-beta.md", "---\nstatus: partial\n---\nbody\n")
    assert_matches_cache_less("touched")
    compute_scope(fixture_repo, run_id="R", write_digests=True)
    (fixture_repo / "cross-repo" / "archive" / "2026-07-01-memo-one.md").unlink()
    assert_matches_cache_less("deleted")
    compute_scope(fixture_repo, run_id="R", write_digests=True)
    _edit(fixture_repo / "cross-repo" / "archive" / "2026-07-09-memo-new.md", "new memo\n")
    _edit(fixture_repo / "archive" / "handoffs" / "2026-07-09-new-eligible.md", "---\nstatus: claimed\nshipped_in: a1\n---\n")
    assert_matches_cache_less("added")
    compute_scope(fixture_repo, run_id="R", write_digests=True)
    log = fixture_repo / "state" / "distillation-log.md"
    _edit(
        log,
        log.read_text(encoding="utf-8")
        + "- archive/specs/2026-07-01-alpha.md -> DISTILLED, promoted (run: 2026-07-05-00h00)\n",
    )
    cached = compute_scope(fixture_repo, run_id="R", write_digests=True)
    assert "archive/specs/2026-07-01-alpha.md" not in cached.manifest["cohorts"]["harvest"]
    assert_matches_cache_less("log edited")


def test_a_run_dir_wiped_between_runs_gets_its_digests_back_without_rereading_sources(fixture_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _age_tree(fixture_repo)
    first = compute_scope(fixture_repo, run_id="R", write_digests=True)
    expected = {rel: (fixture_repo / d).read_bytes() for rel, d in first.digests.items()}
    assert expected
    shutil.rmtree(fixture_repo / "state" / "scratch" / "artifact-distillation" / "R")
    with monkeypatch.context() as m:
        _no_source_reads(m)
        again = compute_scope(fixture_repo, run_id="R", write_digests=True)
        other = compute_scope(fixture_repo, run_id="S", write_digests=True)
    for result in (again, other):
        assert {rel: (fixture_repo / d).read_bytes() for rel, d in result.digests.items()} == expected


def test_an_unchanged_digest_is_not_rewritten_and_a_tampered_one_is(fixture_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _age_tree(fixture_repo)
    first = compute_scope(fixture_repo, run_id="R", write_digests=True)
    rel, digest_rel = next(iter(first.digests.items()))
    target = fixture_repo / digest_rel
    written: list[str] = []
    real = ds._write_digest_file
    monkeypatch.setattr(ds, "_write_digest_file", lambda d, name, body: written.append(name) or real(d, name, body))
    compute_scope(fixture_repo, run_id="R", write_digests=True)
    assert written == []
    original = target.read_bytes()
    target.write_bytes(original + b"tampered")
    again = compute_scope(fixture_repo, run_id="R", write_digests=True)
    assert written == [target.name]
    assert target.read_bytes() == original
    assert again.digests == first.digests


def test_a_changed_fact_deriving_function_discards_the_cache(fixture_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _age_tree(fixture_repo)
    compute_scope(fixture_repo, run_id="R")
    calls: list[str] = []
    real = ds._head_fate
    monkeypatch.setattr(ds, "_head_fate", lambda path: calls.append(str(path)) or real(path))
    compute_scope(fixture_repo, run_id="R")
    assert calls == []
    ds._code_fingerprint.cache_clear()
    monkeypatch.setattr(ds, "_handoff_eligible", lambda text: False)
    try:
        assert ds._code_fingerprint() != _fingerprint_of_original()
        compute_scope(fixture_repo, run_id="R")
        assert calls, "a changed _handoff_eligible must not be served from the old cache"
    finally:
        ds._code_fingerprint.cache_clear()


def _fingerprint_of_original() -> str:
    return _ORIGINAL_FINGERPRINT


_ORIGINAL_FINGERPRINT = ds._code_fingerprint()


def test_a_schema_mismatch_in_the_stored_cache_is_a_full_miss_not_an_error(fixture_repo) -> None:
    _age_tree(fixture_repo)
    cold = compute_scope(fixture_repo, run_id="R")
    path = next(_cache_dir(fixture_repo).glob("facts-*.json"))
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["files"]
    stored["schema"] = "0:stale"
    path.write_text(json.dumps(stored), encoding="utf-8")
    assert _snapshot(compute_scope(fixture_repo, run_id="R"), "R") == _snapshot(cold, "R")
    assert json.loads(path.read_text(encoding="utf-8"))["schema"] == ds._code_fingerprint()
    path.write_text("{not json", encoding="utf-8")
    assert _snapshot(compute_scope(fixture_repo, run_id="R"), "R") == _snapshot(cold, "R")


def test_an_entry_modified_inside_the_racy_window_is_never_stored(fixture_repo) -> None:
    """Files created just now sit inside the window where a same-size rewrite could keep the
    same stat; their facts are recomputed every run instead of cached."""
    compute_scope(fixture_repo, run_id="R")
    stored = json.loads(next(_cache_dir(fixture_repo).glob("facts-*.json")).read_text(encoding="utf-8"))
    assert stored["files"] == {}


def test_the_log_entry_obeys_the_racy_window_like_file_entries(fixture_repo) -> None:
    """A log modified inside the window is never stored; once aged out it is."""
    _age_tree(fixture_repo)
    log = fixture_repo / "state" / "distillation-log.md"
    _set_mtime(log, 0)
    compute_scope(fixture_repo, run_id="R")
    path = next(_cache_dir(fixture_repo).glob("facts-*.json"))
    assert json.loads(path.read_text(encoding="utf-8"))["log"] == {}
    _set_mtime(log, _HOUR_NS)
    compute_scope(fixture_repo, run_id="R")
    assert json.loads(path.read_text(encoding="utf-8"))["log"]["canonical"]


def test_a_failed_cache_store_is_not_an_error(fixture_repo) -> None:
    _age_tree(fixture_repo)
    expected = _snapshot(compute_scope(fixture_repo, run_id="R", write_digests=True), "R")
    shutil.rmtree(_cache_dir(fixture_repo).parent)
    _cache_dir(fixture_repo).parent.write_text("a file where the cache dir belongs", encoding="utf-8")
    assert _snapshot(compute_scope(fixture_repo, run_id="R", write_digests=True), "R") == expected


def test_the_cache_root_follows_the_settings_registry_key(fixture_repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = tmp_path / "elsewhere"
    monkeypatch.setattr(ds, "registry_get", lambda key: str(base) if key == "paths.distill_scope_cache" else None)
    _age_tree(fixture_repo)
    compute_scope(fixture_repo, run_id="R", write_digests=True)
    assert list((base / "distill-scope").glob("facts-*.json"))
    assert not (fixture_repo / ".coordinator-local").exists()


def test_a_warm_scope_spawns_nothing(fixture_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _age_tree(fixture_repo)
    compute_scope(fixture_repo, run_id="R", write_digests=True)

    def no_spawn(*args, **kwargs):
        raise AssertionError(f"distill.scope spawned: {args[:1]}")

    monkeypatch.setattr(subprocess, "run", no_spawn)
    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    compute_scope(fixture_repo, run_id="R", write_digests=True)


def test_scandir_cohorts_equal_the_library_oracle_the_scope_used_before(fixture_repo) -> None:
    """harvest / skip / sidecars equal ripe_filter + harvest_debt + sidecar_sweep over a tree with
    nested month dirs, a non-markdown file, a legacy action-table row and an ambiguous basename."""
    from coordinator_core.distill.harvest_debt import compute_harvest_debt
    from coordinator_core.distill.ripe_filter import scan_spec_dir
    from coordinator_core.distill.sidecar_sweep import sidecar_candidate_ids

    specs = fixture_repo / "archive" / "specs"
    _write(specs / "2026-06" / "2026-06-01-nested.md", "---\nstatus: implemented\n---\nx\n")
    _write(specs / "2026-06" / "2026-06-02-dupe.md", "---\nstatus: implemented\n---\nx\n")
    _write(specs / "2026-07" / "2026-06-02-dupe.md", "---\nstatus: implemented\n---\nx\n")
    _write(specs / "2026-06" / "2026-06-03-legacy.md", "---\nstatus: implemented\n---\nx\n")
    _write(specs / "2026-06" / "notes.txt", "not markdown\n")
    _write(specs / "2026-06" / "2026-06-04-nofm.md", "no frontmatter\n")
    _write(specs / "2026-06" / "2026-06-05-x.plan-coverage-check.md", "---\nstatus: implemented\n---\n")
    log = fixture_repo / "state" / "distillation-log.md"
    log.write_text(
        log.read_text(encoding="utf-8")
        + "# Columns: date | action | path | last_sha | belongs_to_spec | reason\n"
        + "2026-06-10 | harvested | archive/specs/old-place/2026-06-03-legacy.md | abc | - | r\n"
        + "2026-06-10 | harvested | archive/specs/old-place/2026-06-02-dupe.md | abc | - | r\n",
        encoding="utf-8",
    )
    result = compute_scope(fixture_repo, run_id="R")
    ripe = scan_spec_dir(specs)
    debt = compute_harvest_debt(specs, log)
    assert result.manifest["cohorts"]["harvest"] == sorted(
        f"archive/specs/{p}" for p in set(ripe.harvest) & set(debt.harvest_debt)
    )
    assert result.manifest["cohorts"]["skip"] == sorted(f"archive/specs/{r.path}" for r in ripe.skip)
    assert result.manifest["cohorts"]["sidecars"] == sorted(sidecar_candidate_ids(specs, fixture_repo))
    assert result.counts["harvest_debt_total"] == debt.total_specs
    assert result.counts["harvest_debt_warn"] == int(debt.warn)
    assert "archive/specs/2026-06/2026-06-03-legacy.md" not in result.manifest["cohorts"]["harvest"]
    assert "archive/specs/2026-06/2026-06-02-dupe.md" in result.manifest["cohorts"]["harvest"]


def test_handler_serves_guides_from_cache_and_ranks_only_the_batches_that_changed(
    fixture_repo, monkeypatch: pytest.MonkeyPatch, wide_budget
) -> None:
    from coordinator_core.distill import guide_index

    for i in range(6):
        _write(
            fixture_repo / "cross-repo" / "archive" / f"2026-07-{10 + i:02d}-memo-{i}.md",
            f"---\ndistill_fate: ratification\n---\npercolation engine memo {i}\n",
        )
    _age_tree(fixture_repo)
    params = {"run_id": "R", "batch_size": 2}
    first = _handler(dict(params), repo_root=fixture_repo / ".git")
    run_dir = (fixture_repo / first["workflow_input_path"]).parent

    def batch_files() -> dict[str, str]:
        return {p.name: p.read_text(encoding="utf-8") for p in sorted(run_dir.glob("batch-*.json"))}

    expected = batch_files()
    assert len(expected) > 2
    real = guide_index.relevant_guides_for_batches
    ranked: list[list[list[str]]] = []
    monkeypatch.setattr(
        guide_index,
        "relevant_guides_for_batches",
        lambda root, batches, slugs, **kw: ranked.append(batches) or real(root, batches, slugs, **kw),
    )
    _handler(dict(params), repo_root=fixture_repo / ".git")
    assert ranked == []
    assert batch_files() == expected

    victim = fixture_repo / "cross-repo" / "archive" / "2026-07-12-memo-2.md"
    _edit(victim, "---\ndistill_fate: ratification\n---\npercolation engine memo two, rewritten\n")
    _handler(dict(params), repo_root=fixture_repo / ".git")
    (reranked,) = ranked
    assert all(len(batch) <= 2 for batch in reranked)
    assert len(reranked) == 1 and "cross-repo/archive/2026-07-12-memo-2.md" in reranked[0]

    ranked.clear()
    _edit(fixture_repo / "docs" / "wiki" / "percolation-engine.md", "# Percolation Engine\n\nchanged\n")
    _handler(dict(params), repo_root=fixture_repo / ".git")
    (all_batches,) = ranked
    assert len(all_batches) == len(expected)


# ---------------------------------------------------------------------------
# Admission: logs first, cited and heavy plans only, a batch budget
# ---------------------------------------------------------------------------

_HEAVY = "weighty plan body\n" * 800
_PM_SPECS = list(PM_RULING_2026_08_06_COHORT_SPECS)


def _admit_scope(root: Path, **kw):
    return compute_scope(root, run_id="r", cohort_specs=_PM_SPECS, admit=True, **kw)


def _heavy_plan(root: Path, name: str, extra: str = "") -> str:
    rel = f"docs/plans/{name}.md"
    _write(root / rel, f"---\nstatus: implemented\n---\n{extra}{_HEAVY}")
    return rel


def _log(root: Path, day: str, *cites: str) -> str:
    rel = f"archive/daily-summaries/{day}.md"
    _write(root / rel, "".join(f"- moved the needle: {c}\n" for c in cites) or "- a quiet day\n")
    return rel


def _backlog_file(root: Path, day: str) -> str:
    """One batchable candidate dated ``day``: a heavy plan and the log that cites it."""
    plan = _heavy_plan(root, f"{day}-bk")
    _log(root, day, plan)
    return plan


def _not_admitted(scope) -> dict[str, str]:
    return {row["path"]: row["reason"] for row in scope.manifest["not_admitted"]}


def _batched(scope) -> list[str]:
    return [p for batch in scope.manifest["batches"] for p in batch]


def test_cite_keys_name_plans_by_dated_stem_or_path() -> None:
    text = (
        "see docs/plans/2026-11/2026-11-13-Big-Refactor.md and 2026-11-14-new-system-ab12cd, "
        "also archive/specs/old_spec.md; ignore " + _WIKI + "guide.md"
    )
    assert ds._cite_keys(text) == [
        "2026-11-13-big-refactor",
        "2026-11-14-new-system-ab12cd",
        "old-spec",
    ]


def test_logs_are_triage_only_and_a_cited_plan_is_the_only_candidate(tmp_path, monkeypatch, wide_budget):
    root = _watermarked_repo(tmp_path, monkeypatch)
    for day in _LOG_DAYS[1:]:
        for rel in (_log_rel(day), f"archive/daily-summaries/{day}.md"):
            (root / rel).unlink()
    cited = _log_rel(_LOG_DAYS[0])
    _log(root, "2026-11-09", "nothing of note")
    logs = [f"archive/daily-summaries/{_LOG_DAYS[0]}.md", "archive/daily-summaries/2026-11-09.md"]
    scope = _admit_scope(root)
    assert scope.manifest["cohorts"]["logs"] == logs
    assert scope.counts["logs"] == 2 and scope.counts["scannable"] == 1
    assert _batched(scope) == [cited]
    assert scope.counts["log_cited_plan_count"] == 1 and _not_admitted(scope).get(cited) is None
    assert scannable_count(root, cohort_specs=_PM_SPECS) == 1
    assert scope.watermark is not None
    assert scope.watermark.cursor.endswith(cited)
    assert scope.counts["backlog_total"] == 1 and scope.watermark.pass_complete is False
    assert not [rel for rel in scope.keys if rel in logs]


def test_admission_refuses_light_plans_and_ranks_uncited_ones_after_cited_ones(fixture_repo, wide_budget) -> None:
    uncited = _heavy_plan(fixture_repo, "2026-11-01-uncited")
    cited = _heavy_plan(fixture_repo, "2026-11-04-cited")
    light = "docs/plans/2026-11-02-light.md"
    _write(fixture_repo / light, "---\nstatus: implemented\n---\nsmall\n")
    _log(fixture_repo, "2026-11-03", light, cited)
    scope = _admit_scope(fixture_repo)
    reasons = _not_admitted(scope)
    assert reasons == {light: "below_admission", "archive/specs/2026-07-01-alpha.md": "below_admission"}
    batched = _batched(scope)
    assert batched.index(cited) < batched.index(uncited) and light not in batched
    assert scope.counts["not_admitted"] == len(reasons)


def test_admission_refuses_what_a_guide_or_decision_already_cites(fixture_repo, wide_budget) -> None:
    in_guide = _heavy_plan(fixture_repo, "2026-11-01-in-guide")
    in_decision = _heavy_plan(fixture_repo, "2026-11-02-in-decision")
    fresh = _heavy_plan(fixture_repo, "2026-11-03-fresh")
    _log(fixture_repo, "2026-11-04", in_guide, in_decision, fresh)
    _write(fixture_repo / "docs" / "wiki" / "guide.md", "Distilled from docs/plans/2026-11-01-in-guide.md\n")
    _write(fixture_repo / "docs" / "decisions" / "DR-1.md", "Ratifies 2026-11-02-in-decision\n")
    scope = _admit_scope(fixture_repo)
    reasons = _not_admitted(scope)
    assert reasons[in_guide] == "already_captured"
    assert reasons[in_decision] == "already_captured"
    assert fresh in _batched(scope)


def test_a_harvested_log_is_no_target_and_its_citations_do_not_rank_a_plan(fixture_repo, wide_budget) -> None:
    plan = _heavy_plan(fixture_repo, "2026-11-01-big")
    done = _log(fixture_repo, "2026-11-02", plan)
    log = fixture_repo / "state" / "distillation-log.md"
    log.write_text(
        log.read_text(encoding="utf-8") + f"- {done} -> DISTILLED, promoted (run: 2026-07-05-00h00)\n",
        encoding="utf-8",
    )
    scope = _admit_scope(fixture_repo)
    assert done not in scope.manifest["cohorts"]["logs"]
    assert done not in _batched(scope)
    assert plan in _batched(scope) and scope.counts["log_cited_plan_count"] == 0


def test_log_headers_are_not_log_entries(fixture_repo) -> None:
    _write(fixture_repo / "state" / "week-changelog" / "HEADER.md", "# Week Changelog\n")
    _write(fixture_repo / "state" / "week-changelog" / "HEADER.priorities.abc.md", "priorities\n")
    _write(fixture_repo / "state" / "week-changelog" / "2026-11-09.md", "- a day\n")
    _write(fixture_repo / "archive" / "week-changelogs" / "2026-06-14" / "2026-07-01-machine-a.md", "- a day\n")
    scope = _admit_scope(fixture_repo)
    assert scope.manifest["cohorts"]["logs"] == [
        "archive/week-changelogs/2026-06-14/2026-07-01-machine-a.md",
        "state/week-changelog/2026-11-09.md",
    ]


def test_cited_plans_rank_by_citation_count_then_bytes(fixture_repo, wide_budget) -> None:
    once = _heavy_plan(fixture_repo, "2026-11-01-once")
    twice = _heavy_plan(fixture_repo, "2026-11-02-twice")
    fatter = _heavy_plan(fixture_repo, "2026-11-03-fatter", extra="more\n" * 2000)
    _log(fixture_repo, "2026-11-05", once, twice, fatter)
    _log(fixture_repo, "2026-11-06", twice, fatter)
    plans = [p for p in _batched(_admit_scope(fixture_repo)) if p.startswith("docs/plans/")]
    assert plans == [fatter, twice, once]


def _harvest_log_row(root: Path, rel: str) -> None:
    log = root / "state" / "distillation-log.md"
    log.write_text(
        log.read_text(encoding="utf-8") + f"- {rel} -> DISTILLED, promoted (run: 2026-07-05-00h00)\n", encoding="utf-8"
    )


def _completed(root: Path, name: str, body: str = "") -> str:
    rel = f"archive/completed/{name}.md"
    _write(root / rel, f"---\nstatus: pending-release\n---\n{body}{_HEAVY}")
    return rel


def test_all_logs_harvested_still_admits_uncited_plans_oldest_first_plans_before_completion(
    fixture_repo, wide_budget
):
    newer = _heavy_plan(fixture_repo, "2026-11-03-newer")
    older = _heavy_plan(fixture_repo, "2026-11-01-older")
    _harvest_log_row(fixture_repo, _log(fixture_repo, "2026-11-10", newer))
    old_rec = _completed(fixture_repo, "2026-10-01-old-record")
    new_rec = _completed(fixture_repo, "2026-11-20-new-record")
    scope = _admit_scope(fixture_repo)
    batched = _batched(scope)
    assert scope.counts["log_cited_plan_count"] == 0
    assert batched == [older, newer, old_rec] and new_rec not in batched
    assert _not_admitted(scope)[new_rec] == "not_log_cited"


def test_fallback_admission_stays_inside_the_batch_file_cap(fixture_repo, wide_budget):
    for day in ("01", "02", "03", "04"):
        _heavy_plan(fixture_repo, f"2026-11-{day}-uncited")
    scope = _admit_scope(fixture_repo, batch_size=2, max_scan_batches=1)
    assert _batched(scope) == [f"docs/plans/2026-11-0{d}-uncited.md" for d in (1, 2)]
    assert scope.counts["deferred"] == 2 and scope.counts["backlog_total"] == 2 + 2 + 1


def test_harvest_debt_counts_only_unharvested_specs_and_the_old_key_stays_an_alias(fixture_repo):
    counts = compute_scope(fixture_repo, run_id="r").counts
    assert counts["archived_spec_total"] == 3
    assert counts["harvest_debt"] == 2
    assert counts["harvest_debt_total"] == counts["archived_spec_total"]


def test_not_admitted_by_reason_shape_is_reason_to_cohort_to_int(fixture_repo, wide_budget):
    _heavy_plan(fixture_repo, "2026-11-01-uncited")
    _completed(fixture_repo, "2026-11-30-unreached")
    _write(fixture_repo / "docs/plans/2026-11-04-tiny.md", "---\nstatus: implemented\n---\nsmall\n")
    c = _admit_scope(fixture_repo, batch_size=100, max_scan_batches=1).counts
    by_reason = c["not_admitted_by_reason"]
    assert set(by_reason) == {"not_log_cited", "below_admission", "already_captured"}
    for by_cohort in by_reason.values():
        assert isinstance(by_cohort, dict)
        assert set(by_cohort) == {"plans_specs", "completed", "other"}
        assert all(type(n) is int for n in by_cohort.values())
    assert sum(sum(v.values()) for v in by_reason.values()) == c["not_admitted"]


def test_backlog_total_is_scannable_plus_deferred_plus_not_admitted_less_captured(fixture_repo, wide_budget):
    uncited = _heavy_plan(fixture_repo, "2026-11-01-uncited")
    in_guide = _heavy_plan(fixture_repo, "2026-11-02-in-guide")
    _write(fixture_repo / "docs" / "wiki" / "guide.md", "From docs/plans/2026-11-02-in-guide.md\n")
    light = "docs/plans/2026-11-03-light.md"
    _write(fixture_repo / light, "---\nstatus: implemented\n---\n" + "x" * 8000)
    tiny = "docs/plans/2026-11-04-tiny.md"
    _write(fixture_repo / tiny, "---\nstatus: implemented\n---\nsmall\n")
    _harvest_log_row(fixture_repo, "archive/daily-summaries/2026-11-10.md")
    _log(fixture_repo, "2026-11-10", uncited)
    unreached = _completed(fixture_repo, "2026-11-30-unreached")
    scope = _admit_scope(fixture_repo, batch_size=100, max_scan_batches=1)
    c = scope.counts
    by_reason = c["not_admitted_by_reason"]
    assert by_reason == {
        "not_log_cited": {"plans_specs": 0, "completed": 1, "other": 0},
        "below_admission": {"plans_specs": 3, "completed": 0, "other": 0},
        "already_captured": {"plans_specs": 1, "completed": 0, "other": 0},
    }
    assert "not_admitted_by_cohort" not in c
    assert c["below_admission_near_floor"] == 1
    assert _not_admitted(scope)[unreached] == "not_log_cited" and _not_admitted(scope)[in_guide] == "already_captured"
    assert c["backlog_total"] == c["scannable"] + c["deferred"] + c["not_admitted"] - 1
    assert "backlog_total=" in render_summary(scope.manifest, c)


def test_a_completion_record_of_a_captured_or_harvested_plan_is_already_captured(fixture_repo, wide_budget):
    _harvest_log_row(fixture_repo, "archive/daily-summaries/2026-11-10.md")
    _log(fixture_repo, "2026-11-10", "nothing")
    _write(fixture_repo / "docs" / "wiki" / "guide.md", "From docs/plans/2026-09-01-captured-plan.md\n")
    via_wiki = _completed(fixture_repo, "2026-09-02-rec-a", "Delivered docs/plans/2026-09-01-captured-plan.md\n")
    _harvest_log_row(fixture_repo, "archive/specs/2026-09-03-harvested-plan.md")
    via_log = _completed(fixture_repo, "2026-09-04-rec-b", "Delivered 2026-09-03-harvested-plan\n")
    source = _completed(fixture_repo, "2026-09-05-rec-c", "Delivered 2026-09-06-open-plan\n")
    reasons = _not_admitted(_admit_scope(fixture_repo))
    assert reasons[via_wiki] == reasons[via_log] == "already_captured"
    assert source not in reasons


def test_a_generated_pointer_page_is_not_a_capture(fixture_repo, wide_budget):
    _harvest_log_row(fixture_repo, "archive/daily-summaries/2026-11-10.md")
    _log(fixture_repo, "2026-11-10", "nothing")
    _write(
        fixture_repo / "docs" / "wiki" / "durable-pointer-index.md",
        "# Durable pointer index\n\nGenerated by `mechanical_disposition.py --pointer-page`; never hand-edit.\n\n"
        "## @abc archive/completed\n- `2026-09-02-rec-p.md` 1-5 rc\n",
    )
    pointed = _completed(fixture_repo, "2026-09-02-rec-p", "Delivered 2026-09-06-open-plan\n")
    assert _not_admitted(_admit_scope(fixture_repo)).get(pointed) != "already_captured"
    _write(fixture_repo / "docs" / "wiki" / "guide.md", "From archive/completed/2026-09-02-rec-p.md\n")
    assert _not_admitted(_admit_scope(fixture_repo))[pointed] == "already_captured"


def test_a_page_with_only_the_loose_pointer_flag_is_still_a_capture(fixture_repo, wide_budget):
    _harvest_log_row(fixture_repo, "archive/daily-summaries/2026-11-10.md")
    _log(fixture_repo, "2026-11-10", "nothing")
    _write(
        fixture_repo / "docs" / "wiki" / "flag-notes.md",
        "# Flag notes\n\nThe `--pointer-page` flag is documented here.\n\n"
        "From archive/completed/2026-09-02-rec-p.md\n",
    )
    pointed = _completed(fixture_repo, "2026-09-02-rec-p", "Delivered 2026-09-06-open-plan\n")
    assert _not_admitted(_admit_scope(fixture_repo))[pointed] == "already_captured"


def test_pass_complete_holds_only_at_zero_backlog(tmp_path, monkeypatch):
    from coordinator_core import run_watermark

    monkeypatch.setattr(run_watermark, "registry_get", lambda _key: None)
    root = tmp_path / "empty-wm"
    _write(root / "state" / "distillation-log.md", "## Run seed\n")
    _git_init(root)
    for argv in (["config", "user.email", "t@example.com"], ["config", "user.name", "T"], ["add", "-A"], ["commit", "-q", "-m", "seed"]):
        git_setup.run(["git", *argv], cwd=root, check=True, **no_console_passthrough_kwargs())
    scope = _admit_scope(root)
    assert scope.counts["backlog_total"] == 0 and scope.watermark.pass_complete is True
    _heavy_plan(root, "2026-11-01-late")
    scope = _admit_scope(root)
    assert scope.counts["backlog_total"] == 1 and scope.watermark.pass_complete is False
    assert scope.settle([]).pass_complete is False


def test_an_ephemeral_fate_stays_mechanical_never_not_admitted(fixture_repo) -> None:
    eph = "docs/plans/2026-11-01-eph.md"
    _write(fixture_repo / eph, "---\nstatus: implemented\ndistill_fate: ephemeral\n---\nx\n")
    scope = _admit_scope(fixture_repo)
    assert eph in {row["path"] for row in scope.manifest["mechanical"]}
    assert eph not in _not_admitted(scope)


def test_admission_adds_the_logs_cohort_to_a_caller_set_without_one(fixture_repo) -> None:
    _log(fixture_repo, "2026-11-02", "a day")
    spec = CohortSpec(name="completed", glob="archive/completed/**/*.md")
    scope = compute_scope(fixture_repo, run_id="r", cohort_specs=[spec], admit=True)
    assert scope.manifest["cohorts"]["logs"] == ["archive/daily-summaries/2026-11-02.md"]


def test_the_batch_budget_defers_overflow_and_keeps_it_out_of_mechanical(fixture_repo) -> None:
    for day in range(1, 6):
        _backlog_file(fixture_repo, f"2026-11-0{day}")
    scope = _admit_scope(fixture_repo, size_of=lambda rel: 600, byte_budget=1000, max_scan_batches=2)
    assert scope.manifest["batches"] == [[_log_rel("2026-11-01")], [_log_rel("2026-11-02")]]
    deferred = [row["path"] for row in scope.manifest["deferred"]]
    assert deferred == [_log_rel(f"2026-11-0{day}") for day in (3, 4, 5)]
    assert {row["cohort"] for row in scope.manifest["deferred"]} == {ds.PLANS_COHORT}
    assert scope.counts["scannable"] == 2 and scope.counts["deferred"] == 3
    assert not set(deferred) & {row["path"] for row in scope.manifest["mechanical"]}


def test_every_candidate_settles_exactly_once_and_scannable_count_agrees(fixture_repo) -> None:
    _add_plans(fixture_repo)
    _add_fate_rows(fixture_repo)
    _heavy_plan(fixture_repo, "2026-11-11-uncited")
    for day in range(1, 5):
        _backlog_file(fixture_repo, f"2026-11-0{day}")
    specs = ds._with_logs(_PM_SPECS)
    before = compute_scope(fixture_repo, run_id="r", cohort_specs=specs)
    candidates = set(_batched(before)) | {row["path"] for row in before.manifest["mechanical"]}
    after = compute_scope(
        fixture_repo, run_id="r", cohort_specs=specs, admit=True,
        size_of=lambda rel: 600, byte_budget=1000, max_scan_batches=2,
    )
    manifest = after.manifest
    assert after.counts["deferred"] > 0 and manifest["not_admitted"]
    settled = (
        _batched(after)
        + [row["path"] for row in manifest["mechanical"]]
        + [row["path"] for row in manifest["not_admitted"]]
        + [row["path"] for row in manifest["deferred"]]
    )
    assert len(settled) == len(set(settled))
    assert set(settled) == candidates
    from coordinator_core.distill import manifest_schema

    assert manifest_schema.validate_scope_manifest(manifest) == []
    assert scannable_count(fixture_repo, cohort_specs=_PM_SPECS) == after.counts["scannable"] + after.counts["deferred"]
    assert not {row["path"] for row in manifest["not_admitted"]} & {row["path"] for row in manifest["mechanical"]}


def test_cohort_excluded_counts_the_dropped_default_cohorts_and_lists_none(fixture_repo) -> None:
    scope = _admit_scope(fixture_repo)
    assert scope.counts["cohort_excluded"] == 7  # 5 handoffs, 2 memos with no distill_fate
    listed = {row["path"] for row in scope.manifest["not_admitted"]}
    assert not any(p.startswith(("archive/handoffs/", "cross-repo/archive/")) for p in listed)
    assert "handoffs" not in scope.manifest["cohorts"]


def test_the_op_default_admits_under_the_pm_ruling_set(fixture_repo, wide_budget) -> None:
    plan = _heavy_plan(fixture_repo, "2026-11-01-big")
    _log(fixture_repo, "2026-11-02", plan)
    result = _handler({"run_id": "r"}, repo_root=fixture_repo / ".git")
    counts = result["counts"]
    assert "handoffs" not in counts and counts["memos"] == 0
    assert counts["logs"] == 1 and counts["scannable"] == 1 and counts["deferred"] == 0
    assert counts["cohort_excluded"] == 7
    assert "not_admitted=" in result["summary"]
    manifest = json.loads((fixture_repo / result["input_json_path"]).read_text(encoding="utf-8"))
    assert manifest["not_admitted"] and manifest["deferred"] == []


def test_admission_is_deterministic_across_runs(fixture_repo) -> None:
    plan = _heavy_plan(fixture_repo, "2026-11-01-big")
    _log(fixture_repo, "2026-11-02", plan)
    first = _admit_scope(fixture_repo)
    second = _admit_scope(fixture_repo)
    assert canonical_manifest_bytes(first.manifest) == canonical_manifest_bytes(second.manifest)


# ---------------------------------------------------------------------------
# Coverage watermark: delta plus backlog slice, advanced only by a promote
# ---------------------------------------------------------------------------

_LOG_DAYS = ["2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05"]


def _watermarked_repo(tmp_path: Path, monkeypatch) -> Path:
    from coordinator_core import run_watermark

    monkeypatch.setattr(run_watermark, "registry_get", lambda _key: None)
    root = tmp_path / "wm-repo"
    _write(root / "state" / "distillation-log.md", "## Run seed\n")
    for day in _LOG_DAYS:
        _backlog_file(root, day)
    _git_init(root)
    for argv in (
        ["config", "user.email", "t@example.com"],
        ["config", "user.name", "T"],
        ["add", "-A"],
        ["commit", "-q", "-m", "seed"],
    ):
        git_setup.run(["git", *argv], cwd=root, check=True, **no_console_passthrough_kwargs())
    return root


def _slice_scope(root: Path):
    return _admit_scope(root, batch_size=3, max_scan_batches=1)


def _commit_watermark(root: Path, result, run_id: str = "r"):
    from coordinator_core import run_watermark

    run_dir = root / "state" / "scratch" / "artifact-distillation" / run_id
    run_watermark.stage(run_dir, result.watermark)
    return run_watermark.promote(root, run_dir, "distill")


def _log_rel(day: str) -> str:
    return f"docs/plans/{day}-bk.md"


def _touch(root: Path, rel: str) -> None:
    path = root / rel
    path.write_text(path.read_text(encoding="utf-8") + "edited after the run\n", encoding="utf-8")


def test_scope_after_promote_is_delta_plus_next_backlog_slice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _watermarked_repo(tmp_path, monkeypatch)
    first = _slice_scope(root)
    assert sorted(_batched(first)) == [_log_rel(d) for d in _LOG_DAYS[:3]]
    assert first.counts["deferred"] == 2
    _commit_watermark(root, first)

    _touch(root, _log_rel(_LOG_DAYS[0]))
    second = _slice_scope(root)
    assert sorted(_batched(second)) == sorted(_log_rel(d) for d in [_LOG_DAYS[0], *_LOG_DAYS[3:]])
    assert second.counts["deferred"] == 2
    assert _log_rel(_LOG_DAYS[1]) not in _batched(second)


def test_completed_pass_scopes_only_changed_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _watermarked_repo(tmp_path, monkeypatch)
    for _ in range(2):
        _commit_watermark(root, _slice_scope(root))
    quiet = _slice_scope(root)
    assert _batched(quiet) == [] and quiet.counts["deferred"] == len(_LOG_DAYS)

    _touch(root, _log_rel(_LOG_DAYS[3]))
    delta = _slice_scope(root)
    assert _batched(delta) == [_log_rel(_LOG_DAYS[3])]
    assert delta.counts["deferred"] == len(_LOG_DAYS) - 1


def test_owed_since_watermark_counts_changed_plus_past_cursor_with_one_changed_since(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core import run_watermark

    root = _watermarked_repo(tmp_path, monkeypatch)
    assert scannable_count(root, owed_since_watermark=True) == len(_LOG_DAYS)
    for _ in range(2):
        _commit_watermark(root, _slice_scope(root))
    calls: list[int] = []
    real = run_watermark.changed_since
    monkeypatch.setattr(run_watermark, "changed_since", lambda *a, **k: calls.append(1) or real(*a, **k))
    assert scannable_count(root, owed_since_watermark=True) == 0
    assert scannable_count(root) == len(_LOG_DAYS)
    _touch(root, _log_rel(_LOG_DAYS[3]))
    calls.clear()
    assert scannable_count(root, owed_since_watermark=True) == 1
    assert calls == [1]


def test_a_changed_file_deferred_by_packing_stays_owed_past_the_new_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _watermarked_repo(tmp_path, monkeypatch)
    for _ in range(2):
        _commit_watermark(root, _slice_scope(root))
    edited = [_log_rel(_LOG_DAYS[0]), _log_rel(_LOG_DAYS[1])]
    for rel in edited:
        _touch(root, rel)
    for argv in (["add", "-A"], ["commit", "-q", "-m", "edit"]):
        subprocess.run(["git", *argv], cwd=root, check=True, **no_console_passthrough_kwargs())
    one_batch = _admit_scope(root, size_of=lambda rel: 600, byte_budget=1000, max_scan_batches=1)
    assert _batched(one_batch) == edited[:1]
    _commit_watermark(root, one_batch)
    assert _batched(_slice_scope(root)) == edited[1:]


def test_a_narrowed_cohort_run_keeps_the_deferred_files_it_cannot_see(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core import run_watermark

    root = _watermarked_repo(tmp_path, monkeypatch)
    base = _slice_scope(root).watermark.base_sha
    rel = "cross-repo/archive/2026-07-03-memo.md"
    _write(root / rel, "body\n")
    key = f"2026-07-03 {rel}"
    run_dir = root / "state" / "scratch" / "artifact-distillation" / "seed"
    run_watermark.stage(run_dir, run_watermark.Watermark("distill", base, None, None, False, (key,)))
    run_watermark.promote(root, run_dir, "distill")
    narrowed = compute_scope(root, run_id="r", cohort_specs=[], admit=True)
    assert key in narrowed.watermark.deferred
    (root / rel).unlink()
    assert key not in compute_scope(root, run_id="r", cohort_specs=[], admit=True).watermark.deferred


@pytest.mark.parametrize("narrowing", ["tighter_glob", "specs_dir", "plans_dir"])
def test_a_run_narrowed_without_dropping_a_cohort_name_keeps_the_stored_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, narrowing: str
) -> None:
    from coordinator_core import run_watermark

    root = _watermarked_repo(tmp_path, monkeypatch)
    base = _slice_scope(root).watermark.base_sha
    rel = "cross-repo/archive/2026-07-03-memo.md"
    _write(root / rel, "body\n")
    key = f"2026-07-03 {rel}"
    run_dir = root / "state" / "scratch" / "artifact-distillation" / "seed"
    run_watermark.stage(run_dir, run_watermark.Watermark("distill", base, None, None, False, (key,)))
    run_watermark.promote(root, run_dir, "distill")
    subprocess.run(
        ["git", "commit", "-q", "--allow-empty", "-m", "later"], cwd=root, check=True,
        **no_console_passthrough_kwargs(),
    )
    full = compute_scope(root, run_id="r", cohort_specs=list(PM_RULING_2026_08_06_COHORT_SPECS), admit=True)
    assert full.watermark.base_sha != base
    kwargs: dict = {"cohort_specs": list(PM_RULING_2026_08_06_COHORT_SPECS)}
    if narrowing == "tighter_glob":
        kwargs["cohort_specs"][0] = ds.CohortSpec(name="memos", glob="cross-repo/archive/none-*.md")
    else:
        kwargs[narrowing] = "elsewhere"
    narrowed = compute_scope(root, run_id="r", admit=True, **kwargs)
    assert narrowed.watermark.base_sha == base
    if narrowing == "tighter_glob":
        assert key in narrowed.watermark.deferred


def test_a_narrowed_cohort_run_does_not_lose_an_edit_outside_its_cohorts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _watermarked_repo(tmp_path, monkeypatch)
    done = "archive/completed/2026-07-01-done.md"
    _write(root / done, _HEAVY)
    _log(root, "2026-07-20", done)
    seen: list[str] = []
    while done not in seen:
        first = _slice_scope(root)
        assert _batched(first)
        seen += _batched(first)
        _commit_watermark(root, first)
    while _batched(rest := _slice_scope(root)):
        _commit_watermark(root, rest)
    _touch(root, done)
    for argv in (["add", "-A"], ["commit", "-q", "-m", "edit"]):
        subprocess.run(["git", *argv], cwd=root, check=True, **no_console_passthrough_kwargs())
    narrowed = compute_scope(root, run_id="r", cohort_specs=[], admit=True)
    assert done not in _batched(narrowed)
    _commit_watermark(root, narrowed)
    assert _batched(_slice_scope(root)) == [done]


def test_unpromoted_runs_leave_the_watermark_absent_and_rescope_identically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _watermarked_repo(tmp_path, monkeypatch)
    first = _slice_scope(root)
    second = _slice_scope(root)
    assert _batched(first) == _batched(second)
    assert not (root / "state" / "run-watermarks").exists()


def test_the_handler_stages_the_proposal_and_never_the_state_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wide_budget) -> None:
    root = _watermarked_repo(tmp_path, monkeypatch)
    result = _handler({"run_id": "r", "batch_size": 2}, repo_root=root / ".git")
    pending = root / "state" / "scratch" / "artifact-distillation" / "r" / "watermark.pending.json"
    assert result["counts"]["scannable"] == 5 and pending.is_file()
    assert json.loads(pending.read_text(encoding="utf-8"))["pass_complete"] is False
    assert not (root / "state" / "run-watermarks").exists()


def test_no_head_means_no_watermark_and_the_full_admitted_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import run_watermark

    monkeypatch.setattr(run_watermark, "registry_get", lambda _key: None)
    root = tmp_path / "unborn"
    _write(root / "state" / "distillation-log.md", "## Run seed\n")
    for day in _LOG_DAYS:
        _backlog_file(root, day)
    _git_init(root)
    scope = _slice_scope(root)
    assert scope.watermark is None
    assert _batched(scope) == [_log_rel(d) for d in _LOG_DAYS[:3]] and scope.counts["deferred"] == 2


def test_byte_packing_overflow_holds_the_cursor_before_the_first_deferred_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _watermarked_repo(tmp_path, monkeypatch)
    scope = _admit_scope(root, batch_size=100, max_scan_batches=1, byte_budget=1, size_of=lambda _rel: 1)
    assert len(_batched(scope)) == 1
    assert scope.watermark.cursor == f"{_LOG_DAYS[0]} {_log_rel(_LOG_DAYS[0])}"
    assert scope.watermark.pass_complete is False


# ---------------------------------------------------------------------------
# Run budget: the default admission narrows to fit, defers and never refuses
# ---------------------------------------------------------------------------


def _slice_cost(topics: int, batches: int = 1, file_bytes: int = 0):
    """``projected_cost`` of a run of ``topics`` topics in ``batches`` batches over ``file_bytes`` of files."""
    return ds.projected_cost(
        ds.run_fixed_cost(),
        topics=topics,
        batches=batches,
        scan_bytes=ds.scan_bytes_bound(file_bytes, batches),
    )


def _fit_tokens_for_topics(topics: int) -> int:
    """Token cap that admits exactly ``topics`` topics of one batch (slack covers the fixture's heavy-plan bytes)."""
    return _slice_cost(topics, file_bytes=_files_for_topics(topics) * (len(_HEAVY) + 64)).tokens + 1_000


def _narrow_to_topics(monkeypatch, topics: int, agents: int = 1000, minutes: int = 10_000) -> None:
    from coordinator_core.contract.run_budget import RunBudget

    cap = RunBudget(agents, _fit_tokens_for_topics(topics), minutes)
    monkeypatch.setattr(ds._run_budget, "load", lambda _c, path=None: cap)
    # no whole-backlog lift: the narrowed token cap is the one that binds
    monkeypatch.setattr(ds._run_budget, "whole_backlog_bar", lambda path=None: cap.tokens)


def test_default_admission_takes_a_backlog_that_fits_the_whole_backlog_bar_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.contract import run_budget

    root = _watermarked_repo(tmp_path, monkeypatch)
    cap = run_budget.RunBudget(10, 30_000, 15)
    monkeypatch.setattr(ds._run_budget, "load", lambda _c, path=None: cap)
    scope = _admit_scope(root)
    block = scope.manifest["budget"]
    # five files exceed the narrowed slice token cap but fit the 1M bar: not cut
    assert block["projected"]["tokens"] > cap.tokens
    assert len(_batched(scope)) == len(_LOG_DAYS) and scope.counts["deferred"] == 0
    assert block["cap"]["tokens"] == run_budget.whole_backlog_bar()
    assert all(block["within"].values())


def _files_for_topics(topics: int) -> int:
    """Most files whose projected synthesis is still ``topics`` topics."""
    return topics * ds._schema.SYNTHESIS_CORPUS_FILES // ds._schema.SYNTHESIS_CORPUS_TOPICS


def test_synthesis_is_priced_per_topic_and_files_open_topics_at_the_corpus_ratio():
    per = ds._schema.SYNTHESIS_TOPICS_PER_AGENT
    one = ds.synthesis_cost(1)
    assert (one.agents, one.tokens, one.minutes) == (
        1,
        ds._schema.SYNTHESIS_PER_TOPIC_TOKENS,
        ds._schema.SYNTHESIS_PER_CALL_MINUTES,
    )
    assert ds.synthesis_cost(7).tokens == 7 * one.tokens
    # agents and minutes follow synth calls of SYNTHESIS_TOPICS_PER_AGENT topics, never one per topic
    assert ds.synthesis_cost(0).agents == 0
    assert ds.synthesis_cost(per).agents == 1 and ds.synthesis_cost(per + 1).agents == 2
    assert ds.synthesis_cost(per + 1).minutes == 2 * ds._schema.SYNTHESIS_PER_CALL_MINUTES
    assert ds.projected_topics(0) == 0 and ds.projected_topics(1) == 1
    for topics in (1, 3, 4, 10):
        fits = _files_for_topics(topics)
        assert ds.projected_topics(fits) == topics and ds.projected_topics(fits + 1) == topics + 1
    assert _files_for_topics(10) > 10


def test_budget_block_projection_is_the_one_shared_projection() -> None:
    fixed = ds.run_fixed_cost()
    base = ds.budget_block(fixed, files=0, batches=0, scan_bytes=0)["projected"]
    full = ds.budget_block(fixed, files=44, batches=2, scan_bytes=8_000)["projected"]
    synth = ds.synthesis_cost(ds.projected_topics(44))
    shared = ds.projected_cost(fixed, topics=ds.projected_topics(44), batches=2, scan_bytes=8_000)
    assert base == {"agents": fixed.agents, "tokens": fixed.tokens, "minutes": fixed.minutes}
    assert full == {"agents": shared.agents, "tokens": shared.tokens, "minutes": shared.minutes}
    assert full["agents"] == fixed.agents + 2 * ds._schema.SCAN_BATCH_AGENTS + synth.agents
    assert full["minutes"] == fixed.minutes + 2 * ds._schema.SCAN_BATCH_MINUTES + synth.minutes
    assert full["tokens"] == fixed.tokens + synth.tokens + ds._prompt_tier.estimate_tokens(8_000)
    assert fixed.agents == ds._schema.SYNTHESIS_FIXED_AGENTS
    assert fixed.tokens == ds._schema.SYNTHESIS_FIXED_TOKENS


def test_a_slice_whose_topics_exceed_the_token_cap_is_over_budget() -> None:
    from coordinator_core.contract import run_budget

    fixed = ds.run_fixed_cost()
    cap = run_budget.load("distill")
    over = ds.fit_files(fixed, _paths(1000), lambda _p: 0) + ds._schema.SYNTHESIS_CORPUS_FILES
    block = ds.budget_block(fixed, files=over, batches=1, scan_bytes=0)
    assert not all(block["within"].values())
    assert block["projected"]["agents"] > cap.agents or block["projected"]["tokens"] > cap.tokens


def _paths(n: int) -> list[str]:
    return [f"archive/daily-summaries/f{i:04d}.md" for i in range(n)]


def _meets_every_axis(cost, cap) -> bool:
    return cost.agents <= cap.agents and cost.tokens <= cap.tokens and cost.minutes <= cap.minutes


def _plain_log_repo(tmp_path: Path, days: int) -> Path:
    root = tmp_path / "plain-repo"
    _write(root / "state" / "distillation-log.md", "## Run seed\n")
    for i in range(days):
        _backlog_file(root, f"2026-10-{i + 1:02d}")
    return root


def test_default_admission_narrows_files_when_synthesis_exceeds_the_token_cap(tmp_path, monkeypatch):
    root = _watermarked_repo(tmp_path, monkeypatch)
    _narrow_to_topics(monkeypatch, 2)
    scope = _admit_scope(root, batch_size=100)
    block = scope.manifest["budget"]
    admitted = _files_for_topics(2)
    assert len(_batched(scope)) == admitted < len(_LOG_DAYS)
    assert scope.counts["deferred"] == len(_LOG_DAYS) - admitted
    assert len(scope.manifest["deferred"]) == len(_LOG_DAYS) - admitted
    assert all(block["within"].values())
    assert block["projected"]["tokens"] <= _fit_tokens_for_topics(2)


def test_default_admission_narrows_on_the_agents_axis_and_still_meets_the_bar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.contract.run_budget import RunBudget

    root = _watermarked_repo(tmp_path, monkeypatch)
    cap = RunBudget(_slice_cost(2, batches=2).agents, 100_000_000, 10_000)
    monkeypatch.setattr(ds._run_budget, "load", lambda _c, path=None: cap)
    scope = _admit_scope(root, batch_size=1)
    block = scope.manifest["budget"]
    assert len(_batched(scope)) == _files_for_topics(2) < len(_LOG_DAYS)
    assert all(block["within"].values()) and block["projected"]["agents"] == cap.agents


def test_default_admission_at_default_args_takes_a_large_backlog_whole_with_the_bar_met(tmp_path, monkeypatch):
    from coordinator_core.contract import run_budget

    monkeypatch.setattr(ds, "registry_get", lambda _key: None)
    root = _plain_log_repo(tmp_path, 28)
    cap = run_budget.load("distill")
    scope = _admit_scope(root)
    block = scope.manifest["budget"]
    assert len(_batched(scope)) == 28 and scope.counts["deferred"] == 0
    assert len(_batched(scope)) + scope.counts["deferred"] == ds.scannable_count(root)
    assert all(block["within"].values()) and block["cap"]["agents"] == cap.agents


def test_default_slice_admits_about_54_files_and_meets_every_axis_at_default_args():
    from coordinator_core.contract import run_budget

    fixed = ds.run_fixed_cost()
    cap = run_budget.load("distill")
    size = 1_000
    admitted = ds.fit_files(fixed, _paths(2000), lambda _p: size)
    assert 50 <= admitted <= 60

    def cost_of(n: int):
        batches = len(ds.pack_batches(_paths(n), size_of=lambda _p: size, byte_budget=ds.SCAN_BATCH_BYTE_BUDGET, max_files=ds.DEFAULT_BATCH_MAX_FILES))
        return ds.projected_cost(
            fixed, topics=ds.projected_topics(n), batches=batches, scan_bytes=ds.scan_bytes_bound(n * size, batches)
        )

    assert _meets_every_axis(cost_of(admitted), cap) and not _meets_every_axis(cost_of(admitted + 1), cap)


def test_a_backlog_over_the_whole_backlog_bar_is_still_cut():
    from coordinator_core.contract import run_budget

    fixed = ds.run_fixed_cost()
    fits = ds.fit_files(fixed, _paths(2000), lambda _p: 1_000)
    assert 0 < fits < 2000
    whole = ds.fit_files(fixed, _paths(30), lambda _p: 14_000)
    assert whole == 30
    assert ds.fit_files(fixed, _paths(30), lambda _p: 14_000, whole_backlog=False) < 30
    cost = ds.projected_cost(fixed, topics=ds.projected_topics(30), batches=1, scan_bytes=ds.scan_bytes_bound(420_000, 1))
    assert run_budget.load("distill").tokens < cost.tokens <= run_budget.whole_backlog_bar()


def test_default_admission_covers_a_backlog_under_the_whole_backlog_bar(tmp_path, monkeypatch):
    from coordinator_core.contract.run_budget import RunBudget

    root = _watermarked_repo(tmp_path, monkeypatch)
    fixed = ds.run_fixed_cost()
    cap = RunBudget(1000, 1_000_000, 10_000)
    monkeypatch.setattr(ds._run_budget, "load", lambda _c, path=None: cap)
    size = 1_000

    def slice_cost(n: int):
        paths = _paths(n)
        batches = len(ds.pack_batches(paths, size_of=lambda _p: size, byte_budget=ds.SCAN_BATCH_BYTE_BUDGET, max_files=100))
        return ds.projected_cost(
            fixed,
            topics=ds.projected_topics(n),
            batches=batches,
            scan_bytes=ds.scan_bytes_bound(n * size, batches),
        )

    # a backlog whose projection fits the slice cap is admitted whole
    assert _meets_every_axis(slice_cost(len(_LOG_DAYS)), cap)
    assert _admit_scope(root, batch_size=1).counts["deferred"] == 0
    assert ds.fit_files(fixed, _paths(7), lambda _p: size) == 7
    # a larger backlog is cut to the largest slice meeting every axis and covered by several runs; their
    # summed tokens may pass the whole-backlog bar, which the backlog-pass ledger reports rather than guarantees
    big = 500
    admitted = ds.fit_files(fixed, _paths(big), lambda _p: size)
    assert 0 < admitted < big
    assert _meets_every_axis(slice_cost(admitted), cap) and not _meets_every_axis(slice_cost(admitted + 1), cap)
    covering = [min(admitted, big - done) for done in range(0, big, admitted)]
    assert len(covering) > 1 and all(_meets_every_axis(slice_cost(n), cap) for n in covering)


def test_the_topic_file_cap_holds_when_no_watermark_resolves(tmp_path, monkeypatch):
    root = tmp_path / "plain-repo"
    _write(root / "state" / "distillation-log.md", "## Run seed\n")
    for day in _LOG_DAYS:
        _backlog_file(root, day)
    _narrow_to_topics(monkeypatch, 2)
    scope = _admit_scope(root, batch_size=100)
    cap = _files_for_topics(2)
    assert len(_batched(scope)) == cap
    assert scope.counts["deferred"] == len(_LOG_DAYS) - cap


def test_default_admission_with_room_for_every_file_defers_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wide_budget) -> None:
    root = _watermarked_repo(tmp_path, monkeypatch)
    scope = _admit_scope(root, batch_size=100)
    assert len(_batched(scope)) == len(_LOG_DAYS) and scope.counts["deferred"] == 0
    assert all(scope.manifest["budget"]["within"].values())


def test_a_larger_budget_admits_more_batches_than_the_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.contract.run_budget import RunBudget

    root = _watermarked_repo(tmp_path, monkeypatch)
    _narrow_to_topics(monkeypatch, 1)
    narrow = len(_admit_scope(root, batch_size=1).manifest["batches"])
    monkeypatch.setattr(ds._run_budget, "load", lambda _c, path=None: RunBudget(1000, 100_000_000, 10_000))
    wide = _admit_scope(root, batch_size=1)
    assert len(wide.manifest["batches"]) > narrow and wide.counts["deferred"] < len(_LOG_DAYS) - narrow + 1


def test_a_budget_one_batch_alone_exceeds_still_admits_one_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.contract.run_budget import RunBudget

    root = _watermarked_repo(tmp_path, monkeypatch)
    monkeypatch.setattr(ds._run_budget, "load", lambda _c, path=None: RunBudget(1, 1, 1))
    scope = _admit_scope(root, batch_size=1)
    block = scope.manifest["budget"]
    assert len(scope.manifest["batches"]) == 1
    assert block["over_cap_fixed"] is False and block["within"]["agents"] is False


def test_a_run_narrowed_by_the_budget_is_followed_by_the_files_it_deferred(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _watermarked_repo(tmp_path, monkeypatch)
    _narrow_to_topics(monkeypatch, 1)
    seen: list[str] = []
    for _ in _LOG_DAYS:
        scope = _admit_scope(root, batch_size=1)
        assert len(_batched(scope)) == 1
        seen.extend(_batched(scope))
        _commit_watermark(root, scope)
    assert seen == [_log_rel(d) for d in _LOG_DAYS]


def test_the_handler_reports_the_budget_and_records_the_run_in_the_backlog_pass_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import backlog_pass_ledger

    root = _watermarked_repo(tmp_path, monkeypatch)
    _narrow_to_topics(monkeypatch, 1, agents=10)
    result = _handler({"run_id": "r", "batch_size": 1}, repo_root=root / ".git")
    assert result["budget"]["within"]["agents"] is True and result["counts"]["deferred"] == len(_LOG_DAYS) - 1
    ledger = backlog_pass_ledger.summary(str(root), "distill")
    assert ledger["runs"] == 1 and ledger["open"] is True
    assert ledger["cumulative_tokens"] == result["budget"]["projected"]["tokens"]


def test_the_handler_projects_two_agents_for_one_batch_over_a_many_shard_wiki(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.distill_workflow_input import _slug_shards

    monkeypatch.setattr(ds, "registry_get", lambda _key: None)
    root = _plain_log_repo(tmp_path, 6)
    for i in range(500):
        _write(root / "docs" / "wiki" / f"{'g' * 150}-{i:04d}.md", "# g\n")

    result = _handler({"run_id": "r"}, repo_root=root / ".git")

    assert len(_slug_shards({f"{'g' * 150}-{i:04d}": f"docs/wiki/{'g' * 150}-{i:04d}.md" for i in range(500)})) > 10
    assert (result["counts"]["scannable"], result["counts"]["batches"]) == (6, 1)
    budget = result["budget"]
    assert budget["projected"]["agents"] == 2
    assert budget["over_cap_fixed"] is False and budget["within"]["agents"] is True


def test_files_a_tier_split_drops_are_deferred_and_the_watermark_holds_before_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wide_budget) -> None:
    from coordinator_core.ops import distill_workflow_input as dwi

    real = dwi.attach_relevant_guides

    def drop_last(payload, guides, **kw) -> None:
        real(payload, guides, **kw)
        payload["batches"] = payload["batches"][:-1]

    monkeypatch.setattr(dwi, "attach_relevant_guides", drop_last)
    root = _watermarked_repo(tmp_path, monkeypatch)
    result = _handler({"run_id": "r", "batch_size": 1}, repo_root=root / ".git")
    manifest = json.loads((root / result["input_json_path"]).read_text(encoding="utf-8"))
    dropped = _log_rel(_LOG_DAYS[-1])
    assert result["counts"]["scannable"] == len(_LOG_DAYS) - 1 and result["counts"]["deferred"] == 1
    assert [row["path"] for row in manifest["deferred"]] == [dropped]
    assert dropped not in [p for batch in manifest["batches"] for p in batch]
    pending = root / "state" / "scratch" / "artifact-distillation" / "r" / "watermark.pending.json"
    assert json.loads(pending.read_text(encoding="utf-8"))["pass_complete"] is False


def test_an_explicit_scan_cap_is_the_fitted_batch_count_and_defers_the_rest(tmp_path, monkeypatch, wide_budget):
    root = _watermarked_repo(tmp_path, monkeypatch)
    scope = _admit_scope(root, batch_size=1, max_scan_batches=2)
    assert scope.fitted_batches == 2 and len(scope.manifest["batches"]) == 2
    assert scope.counts["deferred"] == len(_LOG_DAYS) - 2


def test_handler_passes_measurement_overrides_through_and_records_them(fixture_repo, monkeypatch):
    from coordinator_core.ops import distill_scope as ds

    seen = {}
    real = ds.compute_scope

    def spy(*a, **k):
        seen.update({key: k.get(key) for key in ("max_scan_batches", "byte_budget", "batch_size")})
        return real(*a, **k)

    monkeypatch.setattr(ds, "compute_scope", spy)
    out = _handler(
        {"run_id": "2026-11-15-22h00", "max_scan_batches": 7, "byte_budget": 900_000, "batch_size": 3}, repo_root=fixture_repo / ".git"
    )
    assert seen == {"max_scan_batches": 7, "byte_budget": 900_000, "batch_size": 3}
    assert out["measurement_override"] == {"max_scan_batches": 7, "byte_budget": 900_000, "batch_size": 3}


def test_handler_default_slice_carries_no_measurement_override(fixture_repo):
    out = _handler({"run_id": "2026-11-15-22h01"}, repo_root=fixture_repo / ".git")
    assert out["measurement_override"] is None


@pytest.mark.parametrize("bad", [0, -1, "5", True, 2.5])
def test_handler_refuses_a_non_positive_or_non_int_override(fixture_repo, bad):
    with pytest.raises(ValueError, match="positive integer"):
        _handler({"run_id": "2026-11-15-22h02", "max_scan_batches": bad}, repo_root=fixture_repo / ".git")


# only_named_cohorts


_NAMED = [{"name": "notes", "glob": "notes/**/*.md"}]


def _only_named_repo(root: Path) -> None:
    _write(root / "notes" / "2026-07-10-note.md", "note\n")
    _add_plans(root)


def _scoped_paths(manifest: dict) -> set[str]:
    rows = [*manifest.get("mechanical", []), *manifest["not_admitted"], *manifest["deferred"]]
    return {p for b in manifest["batches"] for p in b} | {row["path"] for row in rows}


def test_only_named_cohorts_leaves_specs_and_plans_out(fixture_repo, wide_budget) -> None:
    from coordinator_core.ops import backlog_pass_ledger

    _only_named_repo(fixture_repo)
    _write(fixture_repo / "docs" / "plans" / "2026-11-09-eph.md", "---\nstatus: implemented\ndistill_fate: ephemeral\n---\np\n")
    spec, plan = "archive/specs/2026-07-01-alpha.md", "docs/plans/2026-11-01-a.md"

    both = _handler({"run_id": "2026-07-23-01h00", "cohort_specs": _NAMED}, repo_root=fixture_repo / ".git")
    full = json.loads((fixture_repo / both["input_json_path"]).read_text(encoding="utf-8"))
    assert {spec, plan} <= _scoped_paths(full)
    ledger = backlog_pass_ledger.summary(str(fixture_repo), "distill")

    only = _handler(
        {"run_id": "2026-07-23-02h00", "cohort_specs": _NAMED, "only_named_cohorts": True},
        repo_root=fixture_repo / ".git",
    )
    manifest = json.loads((fixture_repo / only["input_json_path"]).read_text(encoding="utf-8"))
    assert _scoped_paths(manifest) == {"notes/2026-07-10-note.md"}
    assert set(manifest["cohorts"]) == {"logs", "notes"} == set(manifest["cohort_modes"])
    absent = {"harvest", "skip", "sidecars", "plans", "harvest_debt", "archived_spec_total", "harvest_debt_warn"}
    assert not absent & set(only["counts"])
    assert "harvest" not in only["summary"] and " plans=" not in only["summary"]
    assert "notes=1" in only["summary"]
    assert backlog_pass_ledger.summary(str(fixture_repo), "distill") == ledger


@pytest.mark.parametrize(
    "params",
    [
        {"only_named_cohorts": True},
        {"only_named_cohorts": "true", "cohort_specs": _NAMED},
        {"only_named_cohorts": 1, "cohort_specs": _NAMED},
        {"only_named_cohorts": None, "cohort_specs": _NAMED},
    ],
)
def test_only_named_cohorts_refusals_leave_the_tree_unchanged(fixture_repo, params) -> None:
    _only_named_repo(fixture_repo)
    _handler({"run_id": "2026-07-23-01h00"}, repo_root=fixture_repo / ".git")
    _age_tree(fixture_repo / "state" / "scratch" / "artifact-distillation" / "2026-07-23-01h00", 48 * _HOUR_NS)

    def tree() -> dict[str, bytes]:
        return {p.as_posix(): p.read_bytes() for p in fixture_repo.rglob("*") if p.is_file()}

    before = tree()
    with pytest.raises(ValueError, match="only_named_cohorts"):
        _handler({"run_id": "2026-07-23-02h00", **params}, repo_root=fixture_repo / ".git")
    assert tree() == before


def test_compute_scope_refuses_only_named_cohorts_without_cohort_specs(fixture_repo) -> None:
    with pytest.raises(ValueError, match="only_named_cohorts"):
        compute_scope(fixture_repo, run_id="r", only_named_cohorts=True)


def test_only_named_with_the_full_cohort_set_keeps_the_stored_deferred_plans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wide_budget
) -> None:
    root = _watermarked_repo(tmp_path, monkeypatch)
    _commit_watermark(root, _admit_scope(root))
    for day in _LOG_DAYS:
        _touch(root, _log_rel(day))
    subprocess.run(["git", "commit", "-qam", "edit"], cwd=root, check=True, **no_console_passthrough_kwargs())
    narrow = _admit_scope(root, batch_size=1, max_scan_batches=1)
    _commit_watermark(root, narrow)
    held = narrow.watermark
    assert held.deferred

    only = _admit_scope(root, only_named_cohorts=True)

    assert not _batched(only)
    assert set(held.deferred) <= set(only.watermark.deferred)
    assert (only.watermark.base_sha, only.watermark.cursor) == (held.base_sha, held.cursor)


def test_only_named_run_hides_no_unscanned_file_from_the_next_full_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wide_budget
) -> None:
    root = _watermarked_repo(tmp_path, monkeypatch)
    _write(root / "notes" / "2026-12-01-note.md", "note\n")
    only = compute_scope(
        root,
        run_id="r",
        cohort_specs=[CohortSpec(name="notes", glob="notes/**/*.md")],
        admit=True,
        only_named_cohorts=True,
    )
    assert _batched(only) == ["notes/2026-12-01-note.md"]
    _commit_watermark(root, only)

    assert _batched(_admit_scope(root)) == [_log_rel(d) for d in _LOG_DAYS]


# ---------------------------------------------------------------------------
# Lifted run records: priced without a scan agent
# ---------------------------------------------------------------------------

_RECORD_COUNT = 1_477


def _handler_over(root: Path, pattern: str, name: str) -> dict:
    """``_handler`` at default arguments over ``_RECORD_COUNT`` small files at ``pattern``."""
    for i in range(_RECORD_COUNT):
        _write(root / pattern.format(f"run-{i:04d}"), '{"status": "ok"}\n')
    return _handler(
        {
            "run_id": "2026-07-23-01h00",
            "cohort_specs": [{"name": name, "glob": pattern.format("*")}],
            "only_named_cohorts": True,
        },
        repo_root=root / ".git",
    )


def test_the_default_slice_takes_every_run_record_and_prices_it_without_scan_agents(fixture_repo) -> None:
    from coordinator_core.distill.run_cost import project_run_cost

    out = _handler_over(fixture_repo, "state/warp/{}/halted.json", "run_records")

    assert out["counts"]["scannable"] == _RECORD_COUNT and out["counts"]["deferred"] == 0
    projected = out["budget"]["projected"]
    assert 5 <= projected["agents"] <= 10
    assert projected["tokens"] <= 200_000
    manifest = json.loads((fixture_repo / out["input_json_path"]).read_text(encoding="utf-8"))
    consumer = ds.workflow_input(manifest, fixture_repo)
    assert project_run_cost(consumer, fixture_repo)["projected"] == projected


def test_as_many_ordinary_files_are_still_cut_to_the_scan_priced_slice(fixture_repo) -> None:
    out = _handler_over(fixture_repo, "notes/{}.md", "notes")

    assert 0 < out["counts"]["scannable"] < 100
    assert out["counts"]["scannable"] + out["counts"]["deferred"] == _RECORD_COUNT


@pytest.mark.parametrize(
    ("rel", "lifted"),
    [
        ("state/warp/r/run-outcome.json", True),
        ("state/warp/r/halted.json", True),
        ("state/warp/r/run.json", True),
        ("state/warp/r/distill-record.md", False),
        ("state/warp/r/other.json", False),
        ("state/warp/run.json", False),
        ("state/warp/r/sub/run.json", False),
        ("notes/r/run.json", False),
    ],
)
def test_only_the_named_records_directly_under_a_run_dir_are_lifted(rel: str, lifted: bool) -> None:
    assert ds.is_lifted_run_record(rel) is lifted


def test_distill_record_files_keep_the_scan_price_in_the_fit() -> None:
    records = [f"state/warp/r{i:04d}/distill-record.md" for i in range(500)]
    fit = ds.fit_files(ds.run_fixed_cost(), records, lambda _p: 1_000)
    assert fit == ds.fit_files(ds.run_fixed_cost(), _paths(500), lambda _p: 1_000)
    assert ds.scan_shape([records[:3]], lambda _p: 10) == (0, 1, 30)


def test_a_mixed_slice_adds_the_record_price_to_the_scan_price() -> None:
    fixed = ds.run_fixed_cost()
    alone = ds.projected_cost(fixed, topics=4, batches=1, scan_bytes=1_000)
    mixed = ds.projected_cost(fixed, topics=4, batches=1, scan_bytes=1_000, records=_RECORD_COUNT)
    extra = ds.record_synthesis_cost(_RECORD_COUNT)

    assert (extra.agents, extra.tokens) == (5, 18 * ds._schema.SYNTHESIS_PER_TOPIC_TOKENS)
    assert (mixed.agents, mixed.tokens, mixed.minutes) == (
        alone.agents + extra.agents,
        alone.tokens + extra.tokens,
        alone.minutes + extra.minutes,
    )
    record = "state/warp/r/run.json"
    assert ds.scan_shape([[record], [record, "a.md"]], lambda _p: 10) == (2, 1, 10)
