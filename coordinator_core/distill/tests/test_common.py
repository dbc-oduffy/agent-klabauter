"""
coordinator_core.distill.tests.test_common

Unit tests for coordinator_core.distill._common — the shared barrier module for the
5 distill-ceremony scripts.

Coverage:
  parse_distillation_log:
    (a) round-trip: a well-formed canonical log with one Run header + multiple rows
    (b) multiple Run headers group rows under the correct run_id
    (c) a row with an invalid disposition is skipped, not raised
    (d) a row appearing before any Run header is skipped
    (e) ASCII "->" is required — a row using a unicode arrow does not match
    (f) fate text is captured verbatim (trimmed) between the comma and "(run: ...)"
    (f2) a fate whose own text ends in a "(run: ...)"-shaped substring pins the
        current, documented, narrow edge-case behavior (Finding 2, 2026-07-12
        code review) — not a fix, a regression pin
  SIDECAR_SUFFIXES / is_sidecar_filename:
    (g) matches a full-suffix-anchored sidecar name (<stem>.review.md)
    (h) rejects a bare substring hit ("review" appearing in the filename but not as
        the anchored suffix)
    (i) matches every suffix in SIDECAR_SUFFIXES at least once
    (j) matches a timestamped variant (already covered by the plain suffix
        endswith check — TIMESTAMPED_SIDECAR_RE was removed as dead code, see
        workflow-review P4 finding 2026-07-12)
    (k) rejects a non-timestamped-prefixed name that isn't in SIDECAR_SUFFIXES
  active_reference_guard:
    (l) returns True when ripgrep finds the needle under an existing scope dir
    (m) returns False when ripgrep finds no match
    (n) returns False (not an error) when none of the scope dirs exist
  frontmatter re-export:
    (o) split_frontmatter / read_fm_field are importable from _common and behave
        identically to the primitives module (single read-only surface, no
        divergent re-implementation)

Spec backlink: pln-distill-ceremony-mechanical-su-1bcb38 § C0
"""

from __future__ import annotations

import shutil
import subprocess

import pytest
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from subprocess import CompletedProcess

_HAS_RG = shutil.which("rg") is not None
_requires_rg = pytest.mark.skipif(not _HAS_RG, reason="ripgrep (rg) not installed")

from coordinator_core.distill import _common
from coordinator_core.distill._common import (
    DISPOSITIONS,
    SIDECAR_SUFFIXES,
    RipgrepUnavailableError,
    active_reference_guard,
    active_reference_guard_many,
    files_citing,
    referenced_needles,
    is_sidecar_filename,
    parse_distillation_log,
    read_fm_field,
    split_frontmatter,
)


def test_parse_single_run_multiple_rows() -> None:
    text = (
        "## Run r-001\n"
        "- docs/plans/foo.md -> DISTILLED, folded into wiki/foo.md (run: r-001)\n"
        "- docs/plans/bar.md -> SKIP, superseded by later plan (run: r-001)\n"
    )
    rows = parse_distillation_log(text)
    assert len(rows) == 2
    assert rows[0].run_id == "r-001"
    assert rows[0].path == "docs/plans/foo.md"
    assert rows[0].disposition == "DISTILLED"
    assert rows[0].fate == "folded into wiki/foo.md"
    assert rows[1].disposition == "SKIP"


def test_parse_multiple_run_headers_group_correctly() -> None:
    text = (
        "## Run r-001\n"
        "- a.md -> PROMOTE, promoted to decision (run: r-001)\n"
        "## Run r-002\n"
        "- b.md -> EPHEMERAL, scratch only (run: r-002)\n"
    )
    rows = parse_distillation_log(text)
    assert len(rows) == 2
    assert rows[0].run_id == "r-001"
    assert rows[0].path == "a.md"
    assert rows[1].run_id == "r-002"
    assert rows[1].path == "b.md"


def test_parse_invalid_disposition_skipped_not_raised() -> None:
    text = (
        "## Run r-001\n"
        "- a.md -> BOGUS, not a real disposition (run: r-001)\n"
        "- b.md -> PRESERVE, kept as-is for now (run: r-001)\n"
    )
    rows = parse_distillation_log(text)
    assert len(rows) == 1
    assert rows[0].path == "b.md"
    assert rows[0].disposition == "PRESERVE"


def test_parse_row_before_any_run_header_skipped() -> None:
    text = (
        "- orphan.md -> DISTILLED, no header above me (run: r-000)\n"
        "## Run r-001\n"
        "- a.md -> DISTILLED, has a header (run: r-001)\n"
    )
    rows = parse_distillation_log(text)
    assert len(rows) == 1
    assert rows[0].path == "a.md"


def test_parse_requires_ascii_arrow_not_unicode() -> None:
    ascii_text = "## Run r-001\n- a.md -> DISTILLED, fine (run: r-001)\n"
    unicode_text = "## Run r-001\n- a.md → DISTILLED, fine (run: r-001)\n"
    assert len(parse_distillation_log(ascii_text)) == 1
    assert len(parse_distillation_log(unicode_text)) == 0


def test_parse_fate_captured_verbatim_trimmed() -> None:
    text = "## Run r-001\n- a.md -> DISTILLED,   spaced fate text   (run: r-001)\n"
    rows = parse_distillation_log(text)
    assert rows[0].fate == "spaced fate text"


def test_dispositions_constant_matches_plan_spec() -> None:
    assert DISPOSITIONS == {"DISTILLED", "PROMOTE", "EPHEMERAL", "SKIP", "PRESERVE"}


def test_parse_fate_ending_in_run_shaped_substring_pins_documented_edge_case() -> None:
    text = "## Run r-001\n- a.md -> DISTILLED, superseded (run: r-999)\n"
    rows = parse_distillation_log(text)
    assert len(rows) == 1
    assert rows[0].fate == "superseded"
    assert rows[0].run_id == "r-001"


# ---------------------------------------------------------------------------
# SIDECAR_SUFFIXES / is_sidecar_filename
# ---------------------------------------------------------------------------

def test_sidecar_full_suffix_anchored_match() -> None:
    assert is_sidecar_filename("2026-07-12-some-plan.review.md") is True


def test_sidecar_rejects_bare_substring_hit() -> None:
    assert is_sidecar_filename("my-review-notes.md") is False
    assert is_sidecar_filename("review.md") is False


@pytest.mark.parametrize("suffix", SIDECAR_SUFFIXES)
def test_every_declared_suffix_matches(suffix) -> None:
    assert is_sidecar_filename(f"some-stem{suffix}") is True


def test_sidecar_timestamped_variant_matches() -> None:
    # Covered by the plain SIDECAR_SUFFIXES endswith check alone — a former
    # dedicated TIMESTAMPED_SIDECAR_RE regex was confirmed dead code (every
    # string it matched already satisfied endswith(SIDECAR_SUFFIXES)) and
    # removed; see workflow-review P4 finding 2026-07-12.
    assert is_sidecar_filename("2026-07-12_143022-slug.review.md") is True
    assert is_sidecar_filename("2026-07-12T14-slug.c0-findings.md") is True


def test_sidecar_rejects_non_matching_name() -> None:
    assert is_sidecar_filename("plain-design-doc.md") is False
    assert is_sidecar_filename("2026-07-12-plan.md") is False


def test_sidecar_bare_dash_check_suffix_matches() -> None:
    assert is_sidecar_filename("2026-07-10-percolation-engine-agent-klabauter.v3-divergence-check.md") is True


def test_sidecar_bare_dash_review_suffix_matches() -> None:
    # C1 — confirmed real, on-disk class: reviewer-named dash-separated review
    # sidecars (the Staff Engineer-review.md, sonnet-review.md, eng-director-review.md,
    # OVERVIEW.the Director of Engineering-review.md) live under docs/plans/ and state/review-trail/,
    # matched via the closed, named per-reviewer dotted entries (narrowed from
    # an open-ended bare "-review.md" trailing-segment match, 2026-07-23 code
    # review) rather than the generic dotted ".review.md" entry.
    assert is_sidecar_filename("2026-07-19-coverage-gate-single-graph-walk.patrik-review.md") is True
    assert is_sidecar_filename("2026-07-19-coverage-gate-single-graph-walk.sonnet-review.md") is True
    assert is_sidecar_filename("2026-07-06-agent-klabauter-native-op-central-subject-delegation.eng-director-review.md") is True
    assert is_sidecar_filename("OVERVIEW.zoli-review.md") is True


def test_sidecar_narrowed_suffixes_reject_plausible_non_reviewer_plan_filename() -> None:
    assert is_sidecar_filename(
        "2026-07-23-hook-repoint-validation-doctrine-hooks-check.md"
    ) is False
    assert is_sidecar_filename("2026-07-10-percolation-engine-v3-delta-review.md") is False
    assert is_sidecar_filename("2026-07-01-some-plan.pre-commit-hook-check.md") is False


def test_sidecar_corpus_archive_specs_all_match_no_plan_body_matches() -> None:
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[3]
    corpus_dir = repo_root / "archive" / "specs" / "2026-07"
    if not corpus_dir.is_dir():
        pytest.skip("archive/specs/2026-07 corpus dir not present")

    plan_body_seen = False
    sidecar_seen = False
    for entry in corpus_dir.iterdir():
        if not entry.is_file():
            continue
        name = entry.name
        looks_like_sidecar = any(
            name.endswith(suffix) for suffix in SIDECAR_SUFFIXES
        )
        if looks_like_sidecar:
            sidecar_seen = True
            assert is_sidecar_filename(name) is True, name
        else:
            plan_body_seen = True
            assert is_sidecar_filename(name) is False, name

    assert plan_body_seen
    assert sidecar_seen


@_requires_rg
def test_active_reference_guard_finds_match(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "some-doc.md").write_text("references archive/specs/old-thing.md here\n")
    assert active_reference_guard("archive/specs/old-thing.md", tmp_path) is True


@_requires_rg
def test_active_reference_guard_no_match(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "some-doc.md").write_text("nothing relevant here\n")
    assert active_reference_guard("archive/specs/old-thing.md", tmp_path) is False


_STAMP = "<!-- generated by mechanical_disposition.py --pointer-page -->\n"


def _pointer_tree(tmp_path, *, with_unstamped):
    wiki = tmp_path / "docs" / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "pointer.md").write_text(_STAMP + "see state/backlog/x.md\n")
    if with_unstamped:
        (wiki / "plain.md").write_text("see state/backlog/x.md\n")
    return wiki


def _fail_reads_of(monkeypatch, name):
    real_read_text = _common.Path.read_text
    real_open = _common.Path.open

    def read_text(self, *a, **k):
        if self.name == name:
            raise PermissionError("unreadable")
        return real_read_text(self, *a, **k)

    def open_(self, *a, **k):
        if self.name == name:
            raise PermissionError("unreadable")
        return real_open(self, *a, **k)

    monkeypatch.setattr(_common.Path, "read_text", read_text)
    monkeypatch.setattr(_common.Path, "open", open_)


def test_is_pointer_text_window_is_first_4096_chars():
    assert _common.is_pointer_text(_STAMP)
    assert not _common.is_pointer_text("x" * 4096 + _STAMP)
    assert not _common.is_pointer_text("--pointer-page only")


def test_is_pointer_page_unreadable_is_not_a_pointer_page(tmp_path):
    assert _common.is_pointer_page(tmp_path / "absent.md") is False


@_requires_rg
def test_files_citing_pointer_page_is_dropped_unstamped_kept(tmp_path):
    _pointer_tree(tmp_path, with_unstamped=True)
    got = files_citing(["state/backlog/x.md"], tmp_path, ["docs/wiki"])
    assert got == {"state/backlog/x.md": ["docs" + "/wiki/plain.md"]}


@_requires_rg
def test_files_citing_pointer_page_only_cites_nothing(tmp_path):
    _pointer_tree(tmp_path, with_unstamped=False)
    assert files_citing(["state/backlog/x.md"], tmp_path, ["docs/wiki"]) == {
        "state/backlog/x.md": []
    }


@_requires_rg
def test_files_citing_pointer_page_unreadable_file_stays_listed(tmp_path, monkeypatch):
    _pointer_tree(tmp_path, with_unstamped=True)
    _fail_reads_of(monkeypatch, "plain.md")
    got = files_citing(["state/backlog/x.md"], tmp_path, ["docs/wiki"])
    assert got == {"state/backlog/x.md": ["docs" + "/wiki/plain.md"]}


def test_referenced_needles_pointer_page_cases(tmp_path, monkeypatch):
    wiki = _pointer_tree(tmp_path, with_unstamped=True)
    pointer, plain = str(wiki / "pointer.md"), str(wiki / "plain.md")
    assert referenced_needles(["state/backlog/x.md"], [pointer]) == {"state/backlog/x.md": False}
    assert referenced_needles(["state/backlog/x.md"], [pointer, plain]) == {
        "state/backlog/x.md": True
    }
    _fail_reads_of(monkeypatch, "plain.md")
    assert referenced_needles(["state/backlog/x.md"], [pointer, plain]) == {
        "state/backlog/x.md": True
    }


@_requires_rg
@pytest.mark.parametrize("exclude", [True, False])
def test_active_reference_guard_pointer_page_cases(tmp_path, monkeypatch, exclude):
    wiki = _pointer_tree(tmp_path, with_unstamped=False)
    needle = "state/backlog/x.md"
    assert active_reference_guard(needle, tmp_path, exclude_provenance_blocks=exclude) is False
    assert active_reference_guard_many([needle], tmp_path) == {needle: False}
    (wiki / "plain.md").write_text("see state/backlog/x.md\n")
    assert active_reference_guard(needle, tmp_path, exclude_provenance_blocks=exclude) is True
    assert active_reference_guard_many([needle], tmp_path) == {needle: True}


@_requires_rg
def test_active_reference_guard_pointer_page_unreadable_head_counts_as_cited(tmp_path, monkeypatch):
    wiki = _pointer_tree(tmp_path, with_unstamped=False)
    _fail_reads_of(monkeypatch, "pointer.md")
    assert (
        active_reference_guard("state/backlog/x.md", tmp_path, exclude_provenance_blocks=False)
        is True
    )


def test_active_reference_guard_absent_scope_returns_false(tmp_path: Path) -> None:
    assert active_reference_guard("anything", tmp_path) is False


def test_active_reference_guard_raises_on_ripgrep_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()

    monkeypatch.setattr(_common.shutil, "which", lambda name: f"/usr/bin/{name}")

    def fake_run(*args, **kwargs) -> CompletedProcess[str]:
        return subprocess.CompletedProcess(args, returncode=2, stdout="", stderr="boom")

    monkeypatch.setattr(_common.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError):
        active_reference_guard("needle", tmp_path)


def _force_rg_absent(monkeypatch) -> None:
    monkeypatch.setattr(_common.shutil, "which", lambda _name: None)


def test_every_reference_guard_refuses_without_rg_and_reads_zero_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _force_rg_absent(monkeypatch)
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "some-doc.md").write_text("references archive/specs/old-thing.md here\n")
    reads: list[object] = []
    real_read_text = _common.Path.read_text

    def counting_read_text(self, *args, **kwargs) -> str:
        reads.append(self)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(_common.Path, "read_text", counting_read_text)
    needle = "archive/specs/old-thing.md"
    with pytest.raises(RipgrepUnavailableError):
        active_reference_guard(needle, tmp_path)
    with pytest.raises(RipgrepUnavailableError):
        active_reference_guard_many([needle], tmp_path)
    with pytest.raises(RipgrepUnavailableError):
        files_citing([needle], tmp_path, ["docs"])
    assert reads == []


def test_ripgrep_unavailable_is_a_runtime_error() -> None:
    assert issubclass(RipgrepUnavailableError, RuntimeError)


def test_referenced_needles_reads_each_file_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    files = []
    for i in range(3):
        f = tmp_path / f"f{i}.md"
        f.write_text("cites a.md and b.md\n", encoding="utf-8")
        files.append(str(f))
    reads: list[object] = []
    real_read_text = _common.Path.read_text

    def counting_read_text(self, *args, **kwargs) -> str:
        reads.append(self)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(_common.Path, "read_text", counting_read_text)
    result = referenced_needles(["a.md", "b.md", "c.md"], files)
    assert result == {"a.md": True, "b.md": True, "c.md": False}
    assert len(reads) == 3


def test_referenced_needles_unreadable_file_blocks_every_needle(tmp_path: Path) -> None:
    result = referenced_needles(["a.md", "b.md"], [str(tmp_path / "missing.md")])
    assert result == {"a.md": True, "b.md": True}


@_requires_rg
def test_referenced_needles_parity_with_per_needle_guard(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "live.md").write_text("see x/live.md and x/both.md\n", encoding="utf-8")
    (docs / "tomb.md").write_text(
        "---\n"
        "archived_handoff:\n"
        "  - path: x/tomb-only.md\n"
        "  - path: x/both.md\n"
        "---\n"
        "body\n",
        encoding="utf-8",
    )
    needles = ["x/live.md", "x/both.md", "x/tomb-only.md", "x/absent.md"]
    batched = active_reference_guard_many(needles, tmp_path)
    assert batched == {n: active_reference_guard(n, tmp_path) for n in needles}
    assert batched == {
        "x/live.md": True,
        "x/both.md": True,
        "x/tomb-only.md": False,
        "x/absent.md": False,
    }


# ---------------------------------------------------------------------------
# active_reference_guard — provenance-marker-block exclusion
#
# 2026-07-23 cross-repo proposal (claude-central-em ->
# cross-repo/inbox/2026-07-23-claude-central-em-distill-active-reference-provenance-exclusion.md):
# a harvest-provenance block (PROVENANCE_MARKER_KEYS) records a harvested artifact's own
# repo-relative path as a tombstone, which previously tripped this guard against itself and
# made the artifact permanently undeletable. Marker key set per
# coordinator/docs/wiki/provenance-markers.md § "The marker key set (the contract)".
# ---------------------------------------------------------------------------

@_requires_rg
def test_active_reference_guard_excludes_provenance_only_citation(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "harvested.md").write_text(
        "---\n"
        "archived_handoff:\n"
        "  - path: archive/handoffs/old-thing.md\n"
        "    workstream: foo\n"
        "---\n"
        "body text with nothing else\n"
    )
    assert active_reference_guard("archive/handoffs/old-thing.md", tmp_path) is False


@_requires_rg
def test_active_reference_guard_excludes_cross_repo_memo_tombstone(tmp_path: Path) -> None:
    # The memo half of the same contract: a harvested commitment memo whose ONLY citation is
    # its own `cross_repo_memo:` tombstone is deletable. Pinned separately from the
    # `archived_handoff:` case because the two keys arrive from different harvest paths — a
    # regression that dropped either one from PROVENANCE_MARKER_KEYS would leave that whole
    # artifact class permanently undeletable while the other class kept passing.
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "harvested.md").write_text(
        "---\n"
        "cross_repo_memo:\n"
        "  - path: cross-repo/archive/old-memo.md\n"
        "    sender: claude-central-em\n"
        "---\n"
        "body text with nothing else\n",
        encoding="utf-8",
    )
    assert active_reference_guard("cross-repo/archive/old-memo.md", tmp_path) is False


@_requires_rg
def test_active_reference_guard_blocks_citation_outside_provenance_block(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "still-cited.md").write_text(
        "---\n"
        "status: active\n"
        "---\n"
        "see archive/handoffs/old-thing.md for context\n"
    )
    assert active_reference_guard("archive/handoffs/old-thing.md", tmp_path) is True


@_requires_rg
def test_active_reference_guard_blocks_when_cited_both_inside_and_outside_provenance_block(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "harvested.md").write_text(
        "---\n"
        "archived_handoff:\n"
        "  - path: archive/handoffs/old-thing.md\n"
        "---\n"
        "and also mentioned again here: archive/handoffs/old-thing.md\n"
    )
    assert active_reference_guard("archive/handoffs/old-thing.md", tmp_path) is True


@_requires_rg
def test_active_reference_guard_blocks_on_unknown_marker_key(tmp_path: Path) -> None:
    # A citation inside a frontmatter block under a key that is NOT in
    # PROVENANCE_MARKER_KEYS is not recognized as a tombstone -> blocks, exactly like a
    # plain prose citation. Ambiguity blocks; only the named, DoE-ratified key set is
    # excluded — a lookalike key must not be inferred as a marker.
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "custom-provenance.md").write_text(
        "---\n"
        "some_other_provenance:\n"
        "  - path: archive/handoffs/old-thing.md\n"
        "---\n"
        "body text\n"
    )
    assert active_reference_guard("archive/handoffs/old-thing.md", tmp_path) is True


def test_frontmatter_reexports_are_the_primitives_functions() -> None:
    from coordinator_core.frontmatter import primitives

    assert split_frontmatter is primitives.split_frontmatter
    assert read_fm_field is primitives.read_fm_field


def test_frontmatter_reexport_round_trip() -> None:
    text = "---\nstatus: implemented\n---\nbody text\n"
    split = split_frontmatter(text)
    assert split is not None
    assert read_fm_field(split.fm_text, "status") == "implemented"


def test_common_does_not_export_mutation_helpers() -> None:
    for name in ("insert_fm_field", "replace_fm_field", "remove_fm_field", "rebuild"):
        assert not hasattr(_common, name) or name not in _common.__all__
