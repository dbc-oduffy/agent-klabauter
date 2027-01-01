"""
Tests for coordinator_core.ops.dispatch_emit.inventory_mint.

Spec backlink: docs/plans/2026-09-18-doe-holds-no-scripts.md § S1-C4.
"""

from __future__ import annotations

import re
import textwrap

import pytest

from coordinator_core.ops.dispatch_emit import inventory_mint as im
from coordinator_core.ops.dispatch_emit.emit import _BRIEF_PRECEDENCE_CLAUSE, emit_script
from coordinator_core.ops.dispatch_emit.op import _dispatch_emit
from pathlib import Path

pytestmark = pytest.mark.complete


@pytest.fixture(autouse=True)
def _plans_are_sized(monkeypatch):
    """The fixtures cite plans they never write; emit reads each one."""
    from coordinator_core.ops.dispatch_emit import emit, inventory_sizing

    real_read = emit.read_input_text
    monkeypatch.setattr(emit, "read_input_text", lambda p: real_read(p) if Path(p).is_file() else "")
    monkeypatch.setattr(emit, "resolve_plan_belts", lambda *_a, **_k: None)
    monkeypatch.setattr(
        inventory_sizing,
        "inventory_plan_sizings",
        lambda _root, plans: {inventory_sizing._posix(p): f"state/sizings/{i}.yaml" for i, p in enumerate(plans)},
    )


def _write_inventory(tmp_path, body: str, name: str = "20260918T000000-fixture.md"):
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# live/closed disposition classification
# ---------------------------------------------------------------------------

_LIVE_AND_CLOSED_INVENTORY = textwrap.dedent(
    """\
    ---
    kind: mise-inventory
    run_id: 20260918T000000-fixture
    ---

    # Mise-en-place inventory — fixture

    ## Chunk table

    | id | spec path | summary | footprint | deps | verification | complexity | disposition |
    |---|---|---|---|---|---|---|---|
    | C1 | `docs/plans/fixture.md` | first fixture chunk | `coordinator_core/fixture_a.py` | — | scoped pytest | S | in_progress |
    | C2 | `docs/plans/fixture.md` | second fixture chunk | `coordinator_core/fixture_b.py` | C1 | scoped pytest | S | queued — wave B |
    | C3 | `docs/plans/fixture.md` | terminal EM row | `coordinator_core/fixture_c.py` | C1, C2 | EM-run | S | pending — not yet started |
    | C4 | `docs/plans/fixture.md` | routed-out chunk | `coordinator_core/fixture_d.py` | — | scoped pytest | S | routed out — premise moved |
    """
)


def test_live_dispositions_including_pending_are_minted_routed_out_is_dropped() -> None:
    rows = im.parse_chunk_table(_LIVE_AND_CLOSED_INVENTORY)
    minted = im.mint_rows(rows)
    minted_ids = {row["id"] for row in minted}

    assert minted_ids == {"C1", "C2", "C3"}


def test_pending_is_live_routed_out_is_classified_closed() -> None:
    assert im._is_live_disposition("pending — not yet started") is True
    assert im._is_live_disposition("routed out — premise moved") is False
    assert im._is_live_disposition("in_progress") is True
    assert im._is_live_disposition("queued — wave B") is True


# ---------------------------------------------------------------------------
# unreadable footprint refuses
# ---------------------------------------------------------------------------

_UNREADABLE_FOOTPRINT_INVENTORY = textwrap.dedent(
    """\
    ---
    run_id: 20260918T000000-fixture
    ---

    ## Chunk table

    | id | spec path | summary | footprint | deps | verification | complexity | disposition |
    |---|---|---|---|---|---|---|---|
    | C1 | `docs/plans/fixture.md` | broken footprint | coordinator_core/fixture_a.py | — | scoped pytest | S | in_progress |
    """
)


def test_unreadable_footprint_refuses() -> None:
    rows = im.parse_chunk_table(_UNREADABLE_FOOTPRINT_INVENTORY)
    with pytest.raises(im.FootprintUnreadableError):
        im.mint_rows(rows)


def test_empty_footprint_on_a_live_row_refuses() -> None:
    rows = im.parse_chunk_table(_LIVE_AND_CLOSED_INVENTORY)
    # Flip C3 to LIVE with an empty footprint to exercise the empty-writes
    # refusal -- C3 carries a real footprint in the shared fixture now that
    # `pending` is itself LIVE, so this test clears it back to empty.
    for row in rows:
        if row["id"] == "C3":
            row["disposition"] = "in_progress"
            row["footprint"] = "—"
    with pytest.raises(im.FootprintUnreadableError):
        im.mint_rows(rows)


def test_chunk_table_absent_raises() -> None:
    with pytest.raises(im.ChunkTableAbsentError):
        im.parse_chunk_table("---\nrun_id: x\n---\n\nNo table here.\n")


# ---------------------------------------------------------------------------
# coordinator-klabauter#25 class 1: an escaped pipe inside a cell must not
# split the column.
# ---------------------------------------------------------------------------

_ESCAPED_PIPE_INVENTORY = textwrap.dedent(
    """\
    ---
    run_id: 20260918T000000-fixture
    ---

    ## Chunk table

    | id | spec path | summary | footprint | deps | verification | complexity | disposition |
    |---|---|---|---|---|---|---|---|
    | C1 | `docs/plans/fixture.md` | a \\| b summary | `coordinator_core/fixture_a.py` | — | scoped pytest | S | in_progress |
    """
)


def test_escaped_pipe_inside_a_cell_does_not_split_the_column() -> None:
    rows = im.parse_chunk_table(_ESCAPED_PIPE_INVENTORY)
    assert len(rows) == 1
    assert rows[0]["summary"] == "a | b summary"


# ---------------------------------------------------------------------------
# coordinator-klabauter#25 class 2: a backticked path followed by trailing
# prose is accepted, the path kept and the prose discarded; a cell with no
# backticked path at all still refuses.
# ---------------------------------------------------------------------------

_ANNOTATED_FOOTPRINT_INVENTORY = textwrap.dedent(
    """\
    ---
    run_id: 20260918T000000-fixture
    ---

    ## Chunk table

    | id | spec path | summary | footprint | deps | verification | complexity | disposition |
    |---|---|---|---|---|---|---|---|
    | C1 | `docs/plans/fixture.md` | annotated footprint | `coordinator_core/fixture_a.py` (verify only, no edit) | — | scoped pytest | S | in_progress |
    """
)


def test_backticked_path_with_trailing_prose_is_kept_prose_discarded() -> None:
    rows = im.parse_chunk_table(_ANNOTATED_FOOTPRINT_INVENTORY)
    minted = im.mint_rows(rows)
    assert minted[0]["writes"] == ["coordinator_core/fixture_a.py"]


def test_footprint_with_no_backticked_path_names_the_rule() -> None:
    rows = im.parse_chunk_table(_UNREADABLE_FOOTPRINT_INVENTORY)
    with pytest.raises(im.FootprintUnreadableError, match="backtick-quoted path"):
        im.mint_rows(rows)


# ---------------------------------------------------------------------------
# coordinator-klabauter#25 class 3: a glob footprint refuses AT MINT,
# naming the rule.
# ---------------------------------------------------------------------------

_GLOB_FOOTPRINT_INVENTORY = textwrap.dedent(
    """\
    ---
    run_id: 20260918T000000-fixture
    ---

    ## Chunk table

    | id | spec path | summary | footprint | deps | verification | complexity | disposition |
    |---|---|---|---|---|---|---|---|
    | C1 | `docs/plans/fixture.md` | glob footprint | `tests/**/*.py` | — | scoped pytest | S | in_progress |
    """
)


def test_glob_footprint_refuses_at_mint_naming_the_rule() -> None:
    rows = im.parse_chunk_table(_GLOB_FOOTPRINT_INVENTORY)
    with pytest.raises(im.GlobFootprintError, match="unbounded pathspec"):
        im.mint_rows(rows)


# ---------------------------------------------------------------------------
# klabauter#71 F24a: a Next.js App Router path is a literal file, not a
# glob -- its `[slug]`/`(main)` segments must not force `writes_under:`.
# ---------------------------------------------------------------------------

_APP_ROUTER_FOOTPRINT_INVENTORY = textwrap.dedent(
    """\
    ---
    run_id: 20260918T000000-fixture
    ---

    ## Chunk table

    | id | spec path | summary | footprint | deps | verification | complexity | disposition |
    |---|---|---|---|---|---|---|---|
    | C1 | `docs/plans/fixture.md` | app router page | `src/app/(main)/players/[slug]/page.tsx` | — | scoped pytest | S | in_progress |
    """
)


def test_app_router_footprint_is_literal_not_glob() -> None:
    rows = im.parse_chunk_table(_APP_ROUTER_FOOTPRINT_INVENTORY)
    minted = im.mint_rows(rows)
    assert minted[0]["writes"] == [
        "src/app/(main)/players/[slug]/page.tsx"
    ]


@pytest.mark.parametrize(
    "path",
    [
        "src/app/(main)/players/[slug]/page.tsx",
        "src/app/[...slug]/page.tsx",
        "src/app/[[...slug]]/page.tsx",
        "src/app/(auth)/(inner)/page.tsx",
        ":(literal)tests/**/*.py",
    ],
)
def test_is_glob_pathspec_accepts_app_router_and_literal_shapes(path) -> None:
    assert im.is_glob_pathspec(path) is False


@pytest.mark.parametrize(
    "path",
    [
        "tests/**/*.py",
        "tests/*.py",
        "a?b.py",
        "a[bc.py",
        "a]bc.py",
        "src/app/(main/page.tsx",
    ],
)
def test_is_glob_pathspec_still_refuses_real_globs(path) -> None:
    assert im.is_glob_pathspec(path) is True


def test_as_git_pathspec_wraps_bracket_paths_in_literal_magic() -> None:
    assert im.as_git_pathspec("src/app/(main)/players/[slug]/page.tsx") == (
        ":(literal)src/app/(main)/players/[slug]/page.tsx"
    )


def test_as_git_pathspec_leaves_plain_paths_unchanged() -> None:
    assert im.as_git_pathspec("coordinator_core/foo.py") == "coordinator_core/foo.py"


def test_as_git_pathspec_is_idempotent_on_already_prefixed_paths() -> None:
    already = ":(literal)src/app/(main)/page.tsx"
    assert im.as_git_pathspec(already) == already


# ---------------------------------------------------------------------------
# coordinator-klabauter#25 class 4: a directory-shaped entry refuses at
# mint, naming the rule rather than just the entry.
# ---------------------------------------------------------------------------

_DIRECTORY_FOOTPRINT_INVENTORY = textwrap.dedent(
    """\
    ---
    run_id: 20260918T000000-fixture
    ---

    ## Chunk table

    | id | spec path | summary | footprint | deps | verification | complexity | disposition |
    |---|---|---|---|---|---|---|---|
    | C1 | `docs/plans/fixture.md` | directory footprint | `docs/wiki/` | — | scoped pytest | S | in_progress |
    """
)


def test_directory_shaped_footprint_refuses_at_mint_naming_the_rule() -> None:
    rows = im.parse_chunk_table(_DIRECTORY_FOOTPRINT_INVENTORY)
    with pytest.raises(
        im.DirectoryShapedFootprintError, match="directory pathspec"
    ):
        im.mint_rows(rows)


# ---------------------------------------------------------------------------
# coordinator-klabauter#45's smaller Class B note: the no-trailing-separator
# spelling of a directory-shaped entry (`cross-repo/outbox`, no `/`) used to
# pass this same rung and only die later, at the workflow's claimability
# preflight -- both spellings now refuse here, at mint time.
# ---------------------------------------------------------------------------

_NO_TRAILING_SEP_EXISTING_DIRECTORY_INVENTORY = textwrap.dedent(
    """\
    ---
    run_id: 20260918T000000-fixture
    ---

    ## Chunk table

    | id | spec path | summary | footprint | deps | verification | complexity | disposition |
    |---|---|---|---|---|---|---|---|
    | C1 | `docs/plans/fixture.md` | existing dir, no trailing sep | `coordinator_core/ops/dispatch_emit/tests` | — | scoped pytest | S | in_progress |
    """
)


def test_directory_shaped_footprint_without_trailing_separator_refuses_at_mint() -> None:
    rows = im.parse_chunk_table(_NO_TRAILING_SEP_EXISTING_DIRECTORY_INVENTORY)
    with pytest.raises(
        im.DirectoryShapedFootprintError, match="directory pathspec"
    ):
        im.mint_rows(rows)


_NOT_YET_EXISTING_PATH_INVENTORY = textwrap.dedent(
    """\
    ---
    run_id: 20260918T000000-fixture
    ---

    ## Chunk table

    | id | spec path | summary | footprint | deps | verification | complexity | disposition |
    |---|---|---|---|---|---|---|---|
    | C1 | `docs/plans/fixture.md` | not-yet-existing file | `coordinator_core/ops/dispatch_emit/tests/fixture_does_not_exist_yet.py` | — | scoped pytest | S | in_progress |
    """
)


def test_not_yet_existing_path_is_not_refused_as_directory_shaped() -> None:
    rows = im.parse_chunk_table(_NOT_YET_EXISTING_PATH_INVENTORY)
    minted = im.mint_rows(rows)
    assert minted[0]["surface"] == (
        "coordinator_core/ops/dispatch_emit/tests/fixture_does_not_exist_yet.py"
    )


# ---------------------------------------------------------------------------
# coordinator-klabauter#25 class 5: a dep naming a closed row.
# ---------------------------------------------------------------------------

_DEP_ON_LANDED_INVENTORY = textwrap.dedent(
    """\
    ---
    run_id: 20260918T000000-fixture
    ---

    ## Chunk table

    | id | spec path | summary | footprint | deps | verification | complexity | disposition |
    |---|---|---|---|---|---|---|---|
    | C1 | `docs/plans/fixture.md` | already landed | `coordinator_core/fixture_a.py` | — | scoped pytest | S | landed — shipped in an earlier wave |
    | C2 | `docs/plans/fixture.md` | depends on landed row | `coordinator_core/fixture_b.py` | C1 | scoped pytest | S | in_progress |
    """
)


def test_dep_on_a_landed_row_is_satisfied_edge_dropped() -> None:
    rows = im.parse_chunk_table(_DEP_ON_LANDED_INVENTORY)
    minted = im.mint_rows(rows)
    assert {row["id"] for row in minted} == {"C2"}
    assert "depends_on" not in minted[0]


_DEP_ON_ROUTED_OUT_INVENTORY = textwrap.dedent(
    """\
    ---
    run_id: 20260918T000000-fixture
    ---

    ## Chunk table

    | id | spec path | summary | footprint | deps | verification | complexity | disposition |
    |---|---|---|---|---|---|---|---|
    | C1 | `docs/plans/fixture.md` | routed out row | `coordinator_core/fixture_a.py` | — | scoped pytest | S | routed out — premise moved |
    | C2 | `docs/plans/fixture.md` | blocked by routed-out dep | `coordinator_core/fixture_b.py` | C1 | scoped pytest | S | in_progress |
    | C3 | `docs/plans/fixture.md` | transitively blocked | `coordinator_core/fixture_c.py` | C2 | scoped pytest | S | in_progress |
    """
)


def test_dep_on_a_routed_out_row_routes_the_dependent_out_transitively() -> None:
    rows = im.parse_chunk_table(_DEP_ON_ROUTED_OUT_INVENTORY)
    with pytest.warns(UserWarning, match="routed out"):
        minted = im.mint_rows(rows)
    assert minted == []


# ---------------------------------------------------------------------------
# a Deps edge explained by write overlap is dropped
# ---------------------------------------------------------------------------

_WRITE_OVERLAP_INVENTORY = textwrap.dedent(
    """\
    ---
    run_id: 20260918T000000-fixture
    ---

    ## Chunk table

    | id | spec path | summary | footprint | deps | verification | complexity | disposition |
    |---|---|---|---|---|---|---|---|
    | C1 | `docs/plans/fixture.md` | shared file chunk | `coordinator_core/fixture_shared.py` | — | scoped pytest | S | in_progress |
    | C2 | `docs/plans/fixture.md` | overlapping chunk | `coordinator_core/fixture_shared.py`, `coordinator_core/fixture_c2.py` | C1 | scoped pytest | S | in_progress |
    | C3 | `docs/plans/fixture.md` | non-overlapping chunk | `coordinator_core/fixture_c3.py` | C1 | scoped pytest | S | in_progress |
    """
)


def test_write_overlap_edge_is_kept_alongside_non_overlapping_edge() -> None:
    rows = im.parse_chunk_table(_WRITE_OVERLAP_INVENTORY)
    minted = im.mint_rows(rows)
    by_id = {row["id"]: row for row in minted}

    # C2 shares fixture_shared.py with C1 -- a depends_on reader must still
    # see the edge; overlap never drops it.
    assert by_id["C2"]["depends_on"] == [
        {"chunk": "C1", "gate_kind": "output-consumption-runtime"}
    ]

    # C3 shares nothing with C1 -- the declared edge survives too.
    assert by_id["C3"]["depends_on"] == [
        {"chunk": "C1", "gate_kind": "output-consumption-runtime"}
    ]


# ---------------------------------------------------------------------------
# change_kind inference
# ---------------------------------------------------------------------------

_MIXED_CHANGE_KIND_INVENTORY = textwrap.dedent(
    """\
    ---
    run_id: 20260918T000000-fixture
    ---

    ## Chunk table

    | id | spec path | summary | footprint | deps | verification | complexity | disposition |
    |---|---|---|---|---|---|---|---|
    | C1 | `docs/plans/fixture.md` | doc-only chunk | `docs/research/fixture.md` | — | doc present | S | in_progress |
    | C2 | `docs/plans/fixture.md` | code chunk | `coordinator_core/fixture_a.py` | — | scoped pytest | S | in_progress |
    """
)


def test_change_kind_inferred_from_footprint_extension() -> None:
    rows = im.parse_chunk_table(_MIXED_CHANGE_KIND_INVENTORY)
    minted = im.mint_rows(rows)
    by_id = {row["id"]: row for row in minted}

    assert by_id["C1"]["change_kind"] == "doc-edit"
    assert by_id["C2"]["change_kind"] == "code-edit"


# ---------------------------------------------------------------------------
# mint_spine: end-to-end text + path, deliverable_id inheritance
# ---------------------------------------------------------------------------


def test_mint_spine_writes_no_disk_returns_text_and_run_id_path(tmp_path: Path) -> None:
    inventory_path = _write_inventory(tmp_path, _LIVE_AND_CLOSED_INVENTORY)

    spine_text, spine_path = im.mint_spine(str(inventory_path))

    assert spine_path == tmp_path / "20260918T000000-fixture.spine.md"
    assert not spine_path.exists()
    assert "## Tasks" in spine_text
    assert "```yaml plan-tasks" in spine_text
    assert "id: C1" in spine_text
    assert "id: C2" in spine_text
    assert "id: C3" in spine_text  # live (pending is LIVE vocabulary)
    assert "id: C4" not in spine_text  # closed (routed out)


def test_mint_spine_inherits_deliverable_id_from_source_baton_never_mints(tmp_path: Path) -> None:
    baton_path = tmp_path / "baton.md"
    baton_path.write_text(
        "---\ndeliverable_id: dlv-fixture-baton-abc123\n---\n\nBaton.\n",
        encoding="utf-8",
    )
    inventory_text = _LIVE_AND_CLOSED_INVENTORY.replace(
        "run_id: 20260918T000000-fixture\n",
        "run_id: 20260918T000000-fixture\nsource_baton: baton.md\n",
    )
    inventory_path = _write_inventory(tmp_path, inventory_text)

    spine_text, _ = im.mint_spine(str(inventory_path))

    assert "deliverable_id: dlv-fixture-baton-abc123" in spine_text


def test_mint_spine_omits_deliverable_id_when_no_source_baton(tmp_path: Path) -> None:
    inventory_path = _write_inventory(tmp_path, _LIVE_AND_CLOSED_INVENTORY)

    spine_text, _ = im.mint_spine(str(inventory_path))

    assert "deliverable_id" not in spine_text


# ---------------------------------------------------------------------------
# spine parses back through the plan-tasks fenced-block reader, and every
# agent prompt of an inventory-minted emission still leads with
# _BRIEF_PRECEDENCE_CLAUSE
# ---------------------------------------------------------------------------


def test_minted_spine_round_trips_through_read_spine(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.spine_read import read_spine

    inventory_path = _write_inventory(tmp_path, _WRITE_OVERLAP_INVENTORY)
    spine_text, spine_path = im.mint_spine(str(inventory_path))
    spine_path.write_text(spine_text, encoding="utf-8")

    emitter_rows = read_spine(str(spine_path))
    assert {row.id for row in emitter_rows} == {"C1", "C2", "C3"}


@pytest.mark.parametrize("month", ["", "2026-09"])
def test_emit_accepts_a_flat_and_a_month_sharded_record_under_the_repo(tmp_path: Path, month: str) -> None:
    home = tmp_path / "state" / "mise-inventory" / month
    home.mkdir(parents=True)
    record = _write_inventory(home, _WRITE_OVERLAP_INVENTORY)

    assert im.record_repo_root(record) == tmp_path.resolve()
    assert im._resolve_spec_plan_path(record, "docs/plans/p.md") == tmp_path.resolve() / "docs/plans/p.md"
    result = _dispatch_emit(
        {
            "inventory_path": str(record),
            "output_path": str(tmp_path / "fixture.workflow.mjs"),
            "target_root": str(tmp_path),
        },
        repo_root=tmp_path,
    )
    assert result["ok"] is True


def test_dispatch_emit_inventory_path_emits_prompts_leading_with_precedence_clause(tmp_path: Path) -> None:
    inventory_path = _write_inventory(tmp_path, _WRITE_OVERLAP_INVENTORY)
    output_path = tmp_path / "fixture.workflow.mjs"

    result = _dispatch_emit(
        {
            "inventory_path": str(inventory_path),
            "output_path": str(output_path),
            "target_root": str(tmp_path),
        }
    )

    assert result["ok"] is True
    script = output_path.read_text(encoding="utf-8")

    # The emitted script carries the clause once, in entry 0 of the prompt-head table
    # (`_shared`, renamed on delivery), a template literal (backtick-escaped), and every row's executor prompt is composed as
    # `_shared[0] + 'Execute <id>: ...'`, so each resolved leg prompt leads with it.
    shared_match = re.search(r"const (\w+) = \[\s*`((?:\\.|[^`\\])*)`", script)
    assert shared_match is not None, "emitted script has no prompt-head table"
    shared_head = re.sub(r"\\(.)", r"\1", shared_match.group(2))
    assert shared_head.startswith(_BRIEF_PRECEDENCE_CLAUSE)

    for chunk_id in ("C1", "C2", "C3"):
        composed = re.findall(re.escape(shared_match.group(1)) + r"\[0\] \+ 'Execute " + chunk_id + ":", script)
        assert len(composed) == 1, f"{chunk_id}: leg prompt is not composed from the clause-leading _shared[0]"


# ---------------------------------------------------------------------------
# execution_mode: operator is carried from the source plan's own spine onto
# the minted row, and read_spine excludes it downstream (module docstring:
# the plan route already handles operator rows -- the inventory route must
# not drop the same field).
# ---------------------------------------------------------------------------

_OPERATOR_PLAN_FIXTURE = textwrap.dedent(
    """\
    ---
    run_id: fixture-plan
    ---

    ## Tasks

    ```yaml plan-tasks
    - id: C6
      title: Operator step
      writes:
        - some/operator/file.txt
      execution_mode: operator
    - id: C7
      title: Agent step
      writes:
        - some/agent/file.txt
    ```
    """
)


def _write_plan_and_inventory(tmp_path, chunk_table_ids=("P144-C6", "P144-C7")):
    """`<repo>/docs/plans/fixture-plan.md` plus
    `<repo>/state/mise-inventory/<file>.md`, matching the real on-disk shape
    `_resolve_spec_plan_path` resolves a relative `spec path` against --
    `tmp_path` stands in for `<repo>`."""
    plan_dir = tmp_path / "docs" / "plans"
    plan_dir.mkdir(parents=True)
    plan_path = plan_dir / "fixture-plan.md"
    plan_path.write_text(_OPERATOR_PLAN_FIXTURE, encoding="utf-8")

    inv_dir = tmp_path / "state" / "mise-inventory"
    inv_dir.mkdir(parents=True)
    inventory_text = textwrap.dedent(
        f"""\
        ---
        run_id: 20260918T000000-fixture
        ---

        ## Chunk table

        | id | spec path | summary | footprint | deps | verification | complexity | disposition |
        |---|---|---|---|---|---|---|---|
        | {chunk_table_ids[0]} | `docs/plans/fixture-plan.md` | operator row | `some/operator/file.txt` | — | scoped pytest | S | in_progress |
        | {chunk_table_ids[1]} | `docs/plans/fixture-plan.md` | agent row | `some/agent/file.txt` | — | scoped pytest | S | in_progress |
        """
    )
    inventory_path = inv_dir / "20260918T000000-fixture.md"
    inventory_path.write_text(inventory_text, encoding="utf-8")
    return inventory_path, plan_path


def test_operator_row_carried_from_plan_onto_minted_row(tmp_path: Path) -> None:
    inventory_path, _ = _write_plan_and_inventory(tmp_path)
    rows = im.parse_chunk_table(inventory_path.read_text(encoding="utf-8"))
    minted = im.mint_rows(rows, inventory_path=inventory_path)
    by_id = {row["id"]: row for row in minted}

    assert by_id["P144-C6"]["execution_mode"] == "operator"
    assert "execution_mode" not in by_id["P144-C7"]


def test_non_operator_row_unaffected_by_the_plan_lookup(tmp_path: Path) -> None:
    inventory_path, _ = _write_plan_and_inventory(tmp_path)
    rows = im.parse_chunk_table(inventory_path.read_text(encoding="utf-8"))
    minted = im.mint_rows(rows, inventory_path=inventory_path)
    by_id = {row["id"]: row for row in minted}

    assert by_id["P144-C7"]["title"] == "agent row"
    assert "execution_mode" not in by_id["P144-C7"]


def test_operator_row_then_excluded_by_read_spine_with_reason_operator(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.spine_read import read_spine

    inventory_path, _ = _write_plan_and_inventory(tmp_path)
    spine_text, spine_path = im.mint_spine(str(inventory_path))
    spine_path.write_text(spine_text, encoding="utf-8")

    exclusions: list = []
    rows = read_spine(str(spine_path), exclusions=exclusions)

    assert {row.id for row in rows} == {"P144-C7"}
    operator_exclusions = [e for e in exclusions if e["id"] == "P144-C6"]
    assert len(operator_exclusions) == 1
    assert operator_exclusions[0]["reason"] == "operator"


def test_missing_plan_carries_nothing(tmp_path: Path) -> None:
    inv_dir = tmp_path / "state" / "mise-inventory"
    inv_dir.mkdir(parents=True)
    inventory_text = textwrap.dedent(
        """\
        ---
        run_id: 20260918T000000-fixture
        ---

        ## Chunk table

        | id | spec path | summary | footprint | deps | verification | complexity | disposition |
        |---|---|---|---|---|---|---|---|
        | C1 | `docs/plans/does-not-exist.md` | no plan here | `some/file.txt` | — | scoped pytest | S | in_progress |
        """
    )
    inventory_path = inv_dir / "20260918T000000-fixture.md"
    inventory_path.write_text(inventory_text, encoding="utf-8")

    rows = im.parse_chunk_table(inventory_text)
    minted = im.mint_rows(rows, inventory_path=inventory_path)

    assert "execution_mode" not in minted[0]


def test_no_inventory_path_carries_nothing_standalone_call_unaffected(tmp_path: Path) -> None:
    inventory_path, _ = _write_plan_and_inventory(tmp_path)
    rows = im.parse_chunk_table(inventory_path.read_text(encoding="utf-8"))
    minted = im.mint_rows(rows)  # no inventory_path -- old call shape
    by_id = {row["id"]: row for row in minted}

    assert "execution_mode" not in by_id["P144-C6"]


def test_dispatch_emit_rejects_both_plan_path_and_inventory_path(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.op import InventoryPathConflictError

    inventory_path = _write_inventory(tmp_path, _WRITE_OVERLAP_INVENTORY)
    with pytest.raises(InventoryPathConflictError):
        _dispatch_emit(
            {
                "plan_path": "docs/plans/whatever.md",
                "inventory_path": str(inventory_path),
                "output_path": str(tmp_path / "out.mjs"),
            }
        )


# ---------------------------------------------------------------------------
# a Chunk-table row whose spec path is a WHOLE plan (item id names no row in
# that plan) expands into that plan's own chunk DAG, namespaced
# `<item-id>.<chunk-id>`; a plain row's spec (no plan-tasks spine) stays a
# single executor (coordinator-claude#72 F25b).
# ---------------------------------------------------------------------------

_TWO_CHUNK_PLAN_FIXTURE = textwrap.dedent(
    """\
    ---
    run_id: fixture-plan-a
    ---

    ## Tasks

    ```yaml plan-tasks
    - id: A1
      title: First A step
      writes:
        - some/plan_a/one.py
    - id: A2
      title: Second A step
      writes:
        - some/plan_a/two.py
      depends_on:
        - {chunk: A1, gate_kind: output-consumption-runtime}
    ```
    """
)

_ONE_CHUNK_PLAN_FIXTURE = textwrap.dedent(
    """\
    ---
    run_id: fixture-plan-b
    ---

    ## Tasks

    ```yaml plan-tasks
    - id: B1
      title: Only B step
      writes:
        - some/plan_b/one.py
    ```
    """
)


def _write_two_plan_inventory(tmp_path):
    plan_dir = tmp_path / "docs" / "plans"
    plan_dir.mkdir(parents=True)
    (plan_dir / "fixture-plan-a.md").write_text(_TWO_CHUNK_PLAN_FIXTURE, encoding="utf-8")
    (plan_dir / "fixture-plan-b.md").write_text(_ONE_CHUNK_PLAN_FIXTURE, encoding="utf-8")

    inv_dir = tmp_path / "state" / "mise-inventory"
    inv_dir.mkdir(parents=True)
    inventory_text = textwrap.dedent(
        """\
        ---
        run_id: 20260918T000000-two-plan
        ---

        ## Chunk table

        | id | spec path | summary | footprint | deps | verification | complexity | disposition |
        |---|---|---|---|---|---|---|---|
        | P1 | `docs/plans/fixture-plan-a.md` | whole plan A | `docs/plans/fixture-plan-a.md` | — | scoped pytest | S | in_progress |
        | P2 | `docs/plans/fixture-plan-b.md` | whole plan B | `docs/plans/fixture-plan-b.md` | P1 | scoped pytest | S | in_progress |
        """
    )
    inventory_path = inv_dir / "20260918T000000-two-plan.md"
    inventory_path.write_text(inventory_text, encoding="utf-8")
    return inventory_path


def test_plan_sourced_inventory_row_expands_into_its_plan_chunk_dag(tmp_path: Path) -> None:
    inventory_path = _write_two_plan_inventory(tmp_path)
    rows = im.parse_chunk_table(inventory_path.read_text(encoding="utf-8"))
    minted = im.mint_rows(rows, inventory_path=inventory_path)
    by_id = {row["id"]: row for row in minted}

    assert set(by_id) == {"P1.A1", "P1.A2", "P2.B1"}

    # Intra-plan order is preserved, namespaced.
    assert by_id["P1.A2"]["depends_on"] == [
        {"chunk": "P1.A1", "gate_kind": "output-consumption-runtime"}
    ]
    assert "depends_on" not in by_id["P1.A1"]

    # Inter-plan order: P2's only (root) chunk waits on EVERY chunk of the
    # plan P2 declared a dependency on, not just its roots.
    assert {edge["chunk"] for edge in by_id["P2.B1"]["depends_on"]} == {
        "P1.A1",
        "P1.A2",
    }


def test_plan_sourced_expanded_rows_name_their_source_plan(tmp_path: Path) -> None:
    # emit's `_row_source_plan` keys `_rowPlan` on the body's leading
    # `Spec: <plan> (<id>)` line; an expanded row missing it turns a
    # plan-scoped stop rule into a whole-run halt.
    from coordinator_core.ops.dispatch_emit.emit import _ROW_SPEC_PLAN_RE

    inventory_path = _write_two_plan_inventory(tmp_path)
    plan_a = tmp_path / "docs" / "plans" / "fixture-plan-a.md"
    plan_a.write_text(
        _TWO_CHUNK_PLAN_FIXTURE.replace(
            "  title: First A step\n",
            "  title: First A step\n  body: |\n    Do the first step.\n",
        ),
        encoding="utf-8",
    )
    rows = im.parse_chunk_table(inventory_path.read_text(encoding="utf-8"))
    minted = im.mint_rows(rows, inventory_path=inventory_path)
    by_id = {row["id"]: row for row in minted}

    expected = {
        "P1.A1": "docs/plans/fixture-plan-a.md",
        "P1.A2": "docs/plans/fixture-plan-a.md",
        "P2.B1": "docs/plans/fixture-plan-b.md",
    }
    for row_id, plan in expected.items():
        match = _ROW_SPEC_PLAN_RE.match(by_id[row_id]["body"].splitlines()[0])
        assert match is not None, row_id
        assert match.group(1) == plan
    assert "Do the first step." in by_id["P1.A1"]["body"]


def _fire_context_inventory(tmp_path, cell: str | None):
    """Two-plan inventory whose P1 row carries a `fire context` column
    (`None` omits the column entirely). Plan A's A1 has a `body:`, A2 none."""
    inventory_path = _write_two_plan_inventory(tmp_path)
    plan_a = tmp_path / "docs" / "plans" / "fixture-plan-a.md"
    plan_a.write_text(
        _TWO_CHUNK_PLAN_FIXTURE.replace(
            "  title: First A step\n",
            "  title: First A step\n  body: |\n    Do the first step.\n",
        ),
        encoding="utf-8",
    )
    if cell is not None:
        lines = inventory_path.read_text(encoding="utf-8").splitlines()
        out = []
        for line in lines:
            if line.startswith("| id "):
                line += " fire context |"
            elif line.startswith("|---"):
                line += "---|"
            elif line.startswith("| P1 "):
                line += f" {cell} |"
            elif line.startswith("| P2 "):
                line += " — |"
            out.append(line)
        inventory_path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return inventory_path


def _mint_by_id(inventory_path):
    rows = im.parse_chunk_table(inventory_path.read_text(encoding="utf-8"))
    return {r["id"]: r for r in im.mint_rows(rows, inventory_path=inventory_path)}


def test_fire_context_reaches_every_chunk_of_an_expanded_plan_row(tmp_path: Path) -> None:
    ref = "G-CAPTURE/2026/j"
    by_id = _mint_by_id(_fire_context_inventory(tmp_path, ref))
    for row_id in ("P1.A1", "P1.A2"):
        body = by_id[row_id]["body"]
        assert body.splitlines()[-1] == f"Fire context: {ref}", row_id
        assert body.startswith(f"Spec: docs/plans/fixture-plan-a.md ({row_id})\n"), row_id
    assert "Fire context" not in by_id["P2.B1"]["body"]


def test_fire_context_reaches_a_plain_single_row_mint(tmp_path: Path) -> None:
    inv = _write_inventory(
        tmp_path,
        textwrap.dedent(
            """\
            ## Chunk table

            | id | summary | footprint | deps | verification | disposition | fire context |
            |---|---|---|---|---|---|---|
            | C1 | plain | `coordinator_core/a.py` | — | pytest | in_progress | grant X |
            """
        ),
    )
    rows = im.parse_chunk_table(inv.read_text(encoding="utf-8"))
    body = im.mint_rows(rows)[0]["body"]
    assert body.endswith("Fire context: grant X\n")


@pytest.mark.parametrize("cell", [None, "—", "-", "  "])
def test_absent_column_or_empty_fire_context_adds_nothing(tmp_path: Path, cell) -> None:
    by_id = _mint_by_id(_fire_context_inventory(tmp_path, cell))
    for row in by_id.values():
        assert "Fire context" not in row["body"]


def test_plan_sourced_inventory_row_emits_one_script_with_ordered_waves(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.spine_read import read_spine
    from coordinator_core.ops.dispatch_emit.wave_map import build_waves

    inventory_path = _write_two_plan_inventory(tmp_path)
    spine_text, spine_path = im.mint_spine(str(inventory_path))
    spine_path.write_text(spine_text, encoding="utf-8")

    waves = build_waves(read_spine(str(spine_path)))
    wave_ids = [sorted(row.id for row in wave) for wave in waves]

    assert wave_ids == [["P1.A1"], ["P1.A2"], ["P2.B1"]]


def test_plain_row_spec_with_no_plan_tasks_spine_stays_a_single_executor(tmp_path: Path) -> None:
    plan_dir = tmp_path / "docs" / "plans"
    plan_dir.mkdir(parents=True)
    (plan_dir / "fixture-plan-a.md").write_text(_TWO_CHUNK_PLAN_FIXTURE, encoding="utf-8")

    inv_dir = tmp_path / "state" / "mise-inventory"
    inv_dir.mkdir(parents=True)
    inventory_text = textwrap.dedent(
        """\
        ---
        run_id: 20260918T000000-plain-row
        ---

        ## Chunk table

        | id | spec path | summary | footprint | deps | verification | complexity | disposition |
        |---|---|---|---|---|---|---|---|
        | C1 | `docs/plans/no-such-plan.md` | plain doc row | `docs/research/notes.md` | — | scoped pytest | S | in_progress |
        """
    )
    inventory_path = inv_dir / "20260918T000000-plain-row.md"
    inventory_path.write_text(inventory_text, encoding="utf-8")

    rows = im.parse_chunk_table(inventory_text)
    minted = im.mint_rows(rows, inventory_path=inventory_path)

    assert [row["id"] for row in minted] == ["C1"]
    assert "depends_on" not in minted[0]


_WRITES_UNDER_ONLY_INVENTORY = textwrap.dedent(
    """\
    ## Chunk table

    | id | spec path | summary | footprint | deps | verification | complexity | disposition |
    |---|---|---|---|---|---|---|---|
    | C1 | `docs/plans/fixture.md` | sweep a directory | writes_under: `coordinator_core/fixture_dir/` | — | scoped pytest | S | pending |
    | C2 | `docs/plans/fixture.md` | file plus directory | `coordinator_core/fixture_a.py` writes_under: `docs/wiki/` | — | scoped pytest | S | pending |
    """
)


def test_writes_under_footprint_is_minted_onto_the_row() -> None:
    minted = {r["id"]: r for r in im.mint_rows(im.parse_chunk_table(_WRITES_UNDER_ONLY_INVENTORY))}
    assert minted["C1"]["writes"] == []
    assert minted["C1"]["writes_under"] == ["coordinator_core/fixture_dir/"]
    assert minted["C1"]["surface"] == "coordinator_core/fixture_dir/"
    assert minted["C2"]["writes"] == ["coordinator_core/fixture_a.py"]
    assert minted["C2"]["writes_under"] == ["docs/wiki/"]


_CONSUMES_PLAN_FIXTURE = textwrap.dedent(
    """\
    ---
    run_id: fixture-plan-c
    ---

    ## Tasks

    ```yaml plan-tasks
    - id: C1
      title: Producer
      writes:
        - lib/gate.ts
    - id: C2
      title: Consumer, ordered only by what it consumes
      writes:
        - app/route.ts
      writes_under:
        - app/pages/
      consumes:
        - lib/gate.ts
    ```
    """
)


def test_plan_sourced_rows_carry_consumes_and_writes_under(tmp_path: Path) -> None:
    # Dropping `consumes` loses the derived C1 -> C2 edge, and dropping
    # `writes_under` narrows C2's footprint: a mise run once dispatched 11
    # consumers beside their producers this way.
    plan_dir = tmp_path / "docs" / "plans"
    plan_dir.mkdir(parents=True)
    (plan_dir / "fixture-plan-c.md").write_text(_CONSUMES_PLAN_FIXTURE, encoding="utf-8")
    inv_dir = tmp_path / "state" / "mise-inventory"
    inv_dir.mkdir(parents=True)
    inventory_path = inv_dir / "20260918T000000-consumes.md"
    inventory_path.write_text(
        textwrap.dedent(
            """\
            ---
            run_id: 20260918T000000-consumes
            ---

            ## Chunk table

            | id | spec path | summary | footprint | deps | verification | complexity | disposition |
            |---|---|---|---|---|---|---|---|
            | P3 | `docs/plans/fixture-plan-c.md` | whole plan C | `docs/plans/fixture-plan-c.md` | — | scoped pytest | S | in_progress |
            """
        ),
        encoding="utf-8",
    )
    rows = im.parse_chunk_table(inventory_path.read_text(encoding="utf-8"))
    by_id = {row["id"]: row for row in im.mint_rows(rows, inventory_path=inventory_path)}

    assert by_id["P3.C2"]["consumes"] == ["lib/gate.ts"]
    assert by_id["P3.C2"]["writes_under"] == ["app/pages/"]
    assert "consumes" not in by_id["P3.C1"]


# ---------------------------------------------------------------------------
# `<row>.<chunk>` deps: one edge onto one minted chunk of an earlier,
# plan-expanded row; a plain id keeps the whole-item fan-out.
# ---------------------------------------------------------------------------

_BLOCKED_CHUNK_PLAN_FIXTURE = _TWO_CHUNK_PLAN_FIXTURE.replace(
    "```\n",
    "- id: A3\n"
    "  title: Third A step\n"
    "  writes:\n"
    "    - some/plan_a/three.py\n"
    "  depends_on_plan:\n"
    "    - {plan: docs/plans/fixture-plan-c.md, chunk: C1, gate_kind: epistemic-premise}\n"
    "```\n",
)
assert "```yaml plan-tasks\n" in _BLOCKED_CHUNK_PLAN_FIXTURE

_LANDED_PLAN_FIXTURE = textwrap.dedent(
    """\
    ---
    run_id: fixture-plan-c
    ---

    ## Tasks

    ```yaml plan-tasks
    - id: C1
      title: Landed
      disposition: coded
      writes:
        - some/plan_c/one.py
    ```
    """
)


def _dotted_inventory(tmp_path, deps: str, p1_disposition: str = "in_progress"):
    (tmp_path / ".git").mkdir()
    plan_dir = tmp_path / "docs" / "plans"
    plan_dir.mkdir(parents=True)
    (plan_dir / "fixture-plan-a.md").write_text(_BLOCKED_CHUNK_PLAN_FIXTURE, encoding="utf-8")
    (plan_dir / "fixture-plan-b.md").write_text(_ONE_CHUNK_PLAN_FIXTURE, encoding="utf-8")
    (plan_dir / "fixture-plan-c.md").write_text(_LANDED_PLAN_FIXTURE, encoding="utf-8")
    inv_dir = tmp_path / "state" / "mise-inventory"
    inv_dir.mkdir(parents=True)
    text = textwrap.dedent(
        f"""\
        ---
        run_id: 20260918T000000-dotted
        ---

        ## Chunk table

        | id | spec path | summary | footprint | deps | verification | complexity | disposition |
        |---|---|---|---|---|---|---|---|
        | P1 | `docs/plans/fixture-plan-a.md` | whole plan A | `docs/plans/fixture-plan-a.md` | — | scoped pytest | S | {p1_disposition} |
        | P2 | `docs/plans/fixture-plan-b.md` | whole plan B | `docs/plans/fixture-plan-b.md` | {"—" if deps.startswith("P3") else deps} | scoped pytest | S | in_progress |
        | P3 | | plain | `some/plain.py` | — | scoped pytest | S | in_progress |
        | P4 | | after plain | `some/plain4.py` | {deps if deps.startswith("P3") else "—"} | scoped pytest | S | in_progress |
        """
    )
    path = inv_dir / "20260918T000000-dotted.md"
    path.write_text(text, encoding="utf-8")
    return path


def _mint(path):
    return im.mint_rows(
        im.parse_chunk_table(path.read_text(encoding="utf-8")), inventory_path=path
    )


def test_dotted_dep_yields_a_single_edge_onto_that_chunk(tmp_path: Path) -> None:
    by_id = {r["id"]: r for r in _mint(_dotted_inventory(tmp_path, "P1.A2"))}
    assert by_id["P2.B1"]["depends_on"] == [
        {"chunk": "P1.A2", "gate_kind": "output-consumption-runtime"}
    ]


def test_plain_dep_still_fans_out_to_every_minted_chunk(tmp_path: Path) -> None:
    with pytest.warns(UserWarning):
        by_id = {r["id"]: r for r in _mint(_dotted_inventory(tmp_path, "P1"))}
    assert {e["chunk"] for e in by_id["P2.B1"]["depends_on"]} == {"P1.A1", "P1.A2", "P1.A3"}


def test_dotted_dep_on_an_unknown_chunk_refuses(tmp_path: Path) -> None:
    with pytest.raises(im.DottedDependencyError, match="no chunk 'Z9'"):
        _mint(_dotted_inventory(tmp_path, "P1.Z9"))


def test_dotted_dep_on_a_non_expanded_row_refuses(tmp_path: Path) -> None:
    with pytest.raises(im.DottedDependencyError, match="did not expand"):
        _mint(_dotted_inventory(tmp_path, "P3.C1"))


def test_dotted_dep_on_a_later_row_refuses(tmp_path: Path) -> None:
    path = _dotted_inventory(tmp_path, "P4.X")
    with pytest.raises(im.DottedDependencyError, match="does not appear earlier"):
        _mint(path)


def test_plain_dep_on_a_row_with_a_cross_plan_blocked_chunk_warns(tmp_path: Path) -> None:
    with pytest.warns(UserWarning) as record:
        _mint(_dotted_inventory(tmp_path, "P1"))
    text = "\n".join(str(w.message) for w in record)
    for needle in ("'P2'", "'P1'", "'A3'", "P1.<chunk>"):
        assert needle in text


def test_dotted_dep_does_not_warn_about_blocked_chunks(tmp_path: Path, recwarn: pytest.WarningsRecorder) -> None:
    _mint(_dotted_inventory(tmp_path, "P1.A1"))
    assert not [w for w in recwarn if "depends_on_plan" in str(w.message)]


def _bound_row(rid, *targets, path: str = "src/shared.py"):
    return {
        "id": rid,
        "writes": [path],
        "depends_on": [{"chunk": t, "gate_kind": "output-consumption-runtime"} for t in targets],
    }


def test_bound_shared_path_group_takes_unblocked_members_in_order_and_defers_the_blocked_one() -> None:
    rows = [_bound_row("c.C0", "pred.P1"), _bound_row("b.B0", "a.A0"), _bound_row("a.A0")]
    taken, report = im.select_tranche(rows, ["c", "b", "a", "pred"], 10, bound={"b": {"a"}})
    assert sorted(r["id"] for r in taken) == ["a.A0", "b.B0"]
    assert [d["plan"] for d in report["deferred"]] == ["c"]
    assert "pred" in report["deferred"][0]["reason"]
    order, _ = im._pick_groups(
        [["c", "b", "a"]],
        {"a": 1, "b": 1, "c": 1},
        {"a": set(), "b": {"a"}, "c": {"pred"}},
        {"c": "src/shared.py"},
        10,
        {"c": "a (depends_on_plan of b)"},
    )
    assert order == ["a", "b"]


def test_bound_shared_path_group_with_no_blocked_member_is_taken_whole_in_order() -> None:
    rows = [_bound_row("b.B0", "a.A0"), _bound_row("a.A0"), _bound_row("c.C0")]
    taken, report = im.select_tranche(rows, ["b", "a", "c"], 10, bound={"b": {"a"}})
    assert sorted(r["id"] for r in taken) == ["a.A0", "b.B0", "c.C0"] and report["deferred"] == []
    by_id = {r["id"]: r for r in taken}
    assert [e["chunk"] for e in by_id["b.B0"]["depends_on"]] == ["a.A0"]


def test_bound_group_member_whose_in_group_predecessor_is_blocked_defers_with_it() -> None:
    rows = [
        _bound_row("a.A0", "pred.P1"),
        _bound_row("b.B0", "a.A0"),
        _bound_row("c.C0"),
    ]
    taken, report = im.select_tranche(rows, ["a", "b", "c", "pred"], 10, bound={"b": {"a"}})
    assert [r["id"] for r in taken] == ["c.C0"]
    assert sorted(d["plan"] for d in report["deferred"]) == ["a", "b"]


def test_dotted_dep_on_a_closed_satisfied_parent_yields_no_edge(tmp_path: Path) -> None:
    by_id = {r["id"]: r for r in _mint(_dotted_inventory(tmp_path, "P1.A2", "landed"))}
    assert "depends_on" not in by_id["P2.B1"]


def _plan_edge_vs_shared_write_inventory(tmp_path, early_plan_edge: bool):
    (tmp_path / ".git").mkdir()
    plan_dir = tmp_path / "docs" / "plans"
    plan_dir.mkdir(parents=True)
    edge = (
        "  depends_on_plan:\n"
        "    - {plan: docs/plans/fixture-plan-y.md, chunk: Y1, gate_kind: epistemic-premise}\n"
        if early_plan_edge
        else ""
    )
    (plan_dir / "fixture-plan-x.md").write_text(
        "---\nrun_id: fixture-plan-x\n---\n\n## Tasks\n\n```yaml plan-tasks\n"
        "- id: X1\n  title: X step\n  writes:\n    - some/shared/catalog.py\n"
        + edge
        + "```\n",
        encoding="utf-8",
    )
    (plan_dir / "fixture-plan-y.md").write_text(
        "---\nrun_id: fixture-plan-y\n---\n\n## Tasks\n\n```yaml plan-tasks\n"
        "- id: Y1\n  title: Y step\n  writes:\n    - some/shared/catalog.py\n```\n",
        encoding="utf-8",
    )
    inv_dir = tmp_path / "state" / "mise-inventory"
    inv_dir.mkdir(parents=True)
    path = inv_dir / "20261109T000000-seam.md"
    path.write_text(
        "---\nrun_id: 20261109T000000-seam\n---\n\n## Chunk table\n\n"
        "| id | spec path | summary | footprint | deps | verification | complexity | disposition |\n"
        "|---|---|---|---|---|---|---|---|\n"
        "| PX | `docs/plans/fixture-plan-x.md` | plan X | `docs/plans/fixture-plan-x.md` | — | scoped pytest | S | in_progress |\n"
        "| PY | `docs/plans/fixture-plan-y.md` | plan Y | `docs/plans/fixture-plan-y.md` | — | scoped pytest | S | in_progress |\n",
        encoding="utf-8",
    )
    return path


def test_declared_plan_edge_outranks_an_opposite_shared_write_edge(tmp_path: Path) -> None:
    by_id = {r["id"]: r for r in _mint(_plan_edge_vs_shared_write_inventory(tmp_path, True))}
    assert [e["chunk"] for e in by_id["PX.X1"]["depends_on"]] == ["PY.Y1"]
    assert "depends_on" not in by_id["PY.Y1"]


def test_shared_write_edge_still_derived_without_a_plan_edge(tmp_path: Path) -> None:
    by_id = {r["id"]: r for r in _mint(_plan_edge_vs_shared_write_inventory(tmp_path, False))}
    assert "depends_on" not in by_id["PX.X1"]
    assert [e["chunk"] for e in by_id["PY.Y1"]["depends_on"]] == ["PX.X1"]
