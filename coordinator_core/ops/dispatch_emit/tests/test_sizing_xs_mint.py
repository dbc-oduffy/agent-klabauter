"""Tests for the XS arm spine mint."""

from __future__ import annotations

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

from coordinator_core.ops.dispatch_emit import inventory_mint as im
from coordinator_core.ops.dispatch_emit.sizing_xs_mint import mint_xs_spine
from coordinator_core.ops.dispatch_emit.spine_read import read_spine

SIZING_REL = "state/sizings/2026-10-01-xs-thing.yaml"
SIZING = {
    "deliverable_id": "dlv-xs-thing-abc123",
    "intent": "Fix the thing\nmore detail here",
    "exit_criterion": {"statement": "the thing passes: 'quoted' text", "accepted": {"pm_quote": "go"}},
}


def test_mint_round_trips_to_one_dispatchable_row(tmp_path: Path) -> None:
    text, path = mint_xs_spine(
        SIZING, sizing_rel=SIZING_REL, writes=["a/b.py", "a/test_b.py"], out_dir=tmp_path
    )
    assert path == tmp_path / "2026-10-01-xs-thing.spine.md"
    path.write_text(text, encoding="utf-8", newline="\n")
    rows = read_spine(path)
    assert len(rows) == 1
    assert rows[0].id == "X1"
    assert list(rows[0].writes) == ["a/b.py", "a/test_b.py"]
    assert "the thing passes" in rows[0].body


@pytest.mark.parametrize("criterion", [
    "On the detached implementation commit the public caller sums 3 and 4 to 7.",
    "The public caller sums 3 and 4 to 7 under pytest.",
])
def test_executor_proves_local_behavior_and_em_owns_delivery(tmp_path: Path, criterion: str) -> None:
    sizing = dict(SIZING, exit_criterion={"statement": criterion})
    text, path = mint_xs_spine(sizing, sizing_rel=SIZING_REL, writes=["records.py"], out_dir=tmp_path)
    path.write_text(text, encoding="utf-8")
    row, = read_spine(path)
    assert f"Verification (run acceptance criterion): {criterion}" in row.body
    from coordinator_core.ops.dispatch_emit.emit import _row_prompt
    brief = _row_prompt(row, str(path))
    assert "Report the observed result on your working tree" in brief
    assert "The EM owns final verification on the delivered revision" in brief
    assert "this row is DONE only when this holds" not in row.body
    assert list(row.writes) == ["records.py", "test_records.py"]


def test_plan_body_beside_code_routes_to_sidecar_and_body_says_so(tmp_path: Path) -> None:
    text, path = mint_xs_spine(
        SIZING,
        sizing_rel=SIZING_REL,
        writes=["src/x.py", "docs/plans/2026-10-14-p.md", "docs/plans/2026-10-14-p.md"],
        out_dir=tmp_path,
    )
    path.write_text(text, encoding="utf-8", newline="\n")
    row = read_spine(path)[0]
    assert list(row.writes) == ["src/x.py", "docs/plans/2026-10-14-p.evidence.yaml", "src/test_x.py"]
    assert (
        "docs/plans/2026-10-14-p.md is routed to docs/plans/2026-10-14-p.evidence.yaml: "
        "record plan evidence with coordinator-invoke plan.tasks.mutate evidence-append"
    ) in row.body


def test_problems_body_and_plans_only_sets_are_left_as_declared(tmp_path: Path) -> None:
    text, path = mint_xs_spine(
        SIZING, sizing_rel=SIZING_REL, writes=["src/x.py", "docs/problems/2026-10-14-q.md"], out_dir=tmp_path
    )
    path.write_text(text, encoding="utf-8", newline="\n")
    assert list(read_spine(path)[0].writes) == ["src/x.py", "docs/problems/2026-10-14-q.md", "src/test_x.py"]
    text, path = mint_xs_spine(
        SIZING, sizing_rel=SIZING_REL, writes=["docs/plans/2026-10-14-p.md"], out_dir=tmp_path
    )
    assert "routed to" not in text
    assert "docs/plans/2026-10-14-p.md" in text


def test_frontmatter_cites_sizing_and_statement(tmp_path: Path) -> None:
    text, _ = mint_xs_spine(SIZING, sizing_rel=SIZING_REL, writes=["a.md"], out_dir=tmp_path)
    assert f"sizing_object: {SIZING_REL}" in text
    assert "deliverable_id: dlv-xs-thing-abc123" in text
    assert "run_id: 2026-10-01-xs-thing" in text
    assert "the thing passes: 'quoted' text" in text


def test_deliverable_id_omitted_when_absent(tmp_path: Path) -> None:
    sizing = {k: v for k, v in SIZING.items() if k != "deliverable_id"}
    text, _ = mint_xs_spine(sizing, sizing_rel=SIZING_REL, writes=["a.py"], out_dir=tmp_path)
    assert "\ndeliverable_id:" not in text


def test_glob_writes_refused(tmp_path: Path) -> None:
    with pytest.raises(im.GlobFootprintError):
        mint_xs_spine(SIZING, sizing_rel=SIZING_REL, writes=["a/*.py"], out_dir=tmp_path)


def test_directory_writes_refused(tmp_path: Path) -> None:
    with pytest.raises(im.DirectoryShapedFootprintError):
        mint_xs_spine(SIZING, sizing_rel=SIZING_REL, writes=["a/dir/"], out_dir=tmp_path)


def test_empty_writes_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        mint_xs_spine(SIZING, sizing_rel=SIZING_REL, writes=[], out_dir=tmp_path)


def test_minted_spine_derives_lightweight_review_tier(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.emit import derive_review_tier

    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / SIZING_REL).write_text("estimate:\n  tshirt: XS\n", encoding="utf-8")
    text, path = mint_xs_spine(SIZING, sizing_rel=SIZING_REL, writes=["a.py"], out_dir=tmp_path)
    assert derive_review_tier(path, repo_root=tmp_path, plan_text=text) == "lightweight"


def test_declared_gated_row_is_minted_withheld_never_dropped(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.cross_repo_write_refusal import gated_rows
    from coordinator_core.ops.plan_tasks_render import load_rows

    gated = [{"title": "DoE dead-op prose", "owner_repo": "coordinator-content-repo", "requires": "landed-work"}]
    text, path = mint_xs_spine(
        SIZING, sizing_rel=SIZING_REL, writes=["a.py"], out_dir=tmp_path, gated=gated
    )
    path.write_text(text, encoding="utf-8", newline="\n")
    exclusions: list = []
    rows = read_spine(path, exclusions=exclusions)
    assert [r.id for r in rows] == ["X1"]
    raw = {r["id"]: r for r in load_rows(text).rows}
    withheld = gated_rows(exclusions, raw)
    assert [(g.id, g.reason, g.owner_repo) for g in withheld] == [("X2", "external_gate", "coordinator-content-repo")]


def _gate_of(text: str, row_id: str) -> dict:
    from coordinator_core.ops.plan_tasks_render import load_rows

    raw = {r["id"]: r for r in load_rows(text).rows}
    return raw[row_id]["external_gate"][0]


def test_landed_work_gate_is_minted_with_a_deterministic_closure_key(tmp_path: Path) -> None:
    gated = [{"title": "peer lands", "owner_repo": "coordinator-content-repo", "requires": "landed-work"}]
    text, _ = mint_xs_spine(SIZING, sizing_rel=SIZING_REL, writes=["a.py"], out_dir=tmp_path, gated=gated)
    again, _ = mint_xs_spine(SIZING, sizing_rel=SIZING_REL, writes=["a.py"], out_dir=tmp_path, gated=gated)
    key = _gate_of(text, "X2")["closure_key"]
    assert key == {"kind": "deliverable", "id": "dlv-xs-thing-abc123-x2"}
    assert _gate_of(again, "X2")["closure_key"] == key


def test_declared_closure_key_is_kept_and_malformed_one_is_replaced(tmp_path: Path) -> None:
    good = {"title": "t", "owner_repo": "r", "closure_key": {"kind": "memo-thread", "id": "m.md"}}
    bad = {"title": "t", "owner_repo": "r", "closure_key": {"kind": "bogus", "id": "m"}}
    text, _ = mint_xs_spine(SIZING, sizing_rel=SIZING_REL, writes=["a.py"], out_dir=tmp_path, gated=[good, bad])
    assert _gate_of(text, "X2")["closure_key"] == {"kind": "memo-thread", "id": "m.md"}
    assert _gate_of(text, "X3")["closure_key"]["kind"] == "deliverable"


def test_closure_key_falls_back_to_plan_id_without_a_deliverable_id() -> None:
    from coordinator_core.ops.dispatch_emit.sizing_xs_mint import _landed_work_closure_key, xs_spine_plan_id

    stem = "2026-10-01-xs-thing"
    assert _landed_work_closure_key({}, {}, stem, "X2") == {
        "kind": "deliverable",
        "id": f"{xs_spine_plan_id(stem)}-x2",
    }


MEMO = ".coordinator-local/memo-outbox/engine-asks.md"
MEMO_SIZING = {
    "intent": "Ask the engine",
    "exit_criterion": {"statement": "the engine-asks memo is sent to agent-klabauter-em."},
}


def _spine_rows(tmp_path, sizing, writes, **kw):
    text, path = mint_xs_spine(sizing, sizing_rel=SIZING_REL, writes=writes, out_dir=tmp_path, **kw)
    path.write_text(text, encoding="utf-8", newline="\n")
    return read_spine(path), _raw_memo_to(text)


def _raw_memo_to(text):
    from coordinator_core.ops.plan_tasks_render import load_rows

    return {r["id"]: r.get("memo_to") for r in load_rows(text).rows}


def test_memo_draft_splits_into_memo_send_row_with_receiver_from_exit_criterion(tmp_path: Path) -> None:
    rows, to = _spine_rows(tmp_path, MEMO_SIZING, ["a/ev.yaml", MEMO, "h/handoff.md"])
    by_id = {r.id: r for r in rows}
    assert list(by_id["X1"].writes) == ["a/ev.yaml", "h/handoff.md"]
    assert list(by_id["M1"].writes) == [MEMO]
    assert to["M1"] == "agent-klabauter-em" and to["X1"] is None


def test_sizing_memo_to_wins_over_draft_and_criterion(tmp_path: Path) -> None:
    (tmp_path / ".coordinator-local" / "memo-outbox").mkdir(parents=True)
    (tmp_path / MEMO).write_text("---\nto: draft-em\n---\nbody\n", encoding="utf-8")
    rows, to = _spine_rows(tmp_path, {**MEMO_SIZING, "memo_to": "sizing-em"}, [MEMO], repo_root=tmp_path)
    assert [r.id for r in rows] == ["M1"] and to["M1"] == "sizing-em"


def test_draft_to_frontmatter_beats_exit_criterion(tmp_path: Path) -> None:
    (tmp_path / ".coordinator-local" / "memo-outbox").mkdir(parents=True)
    (tmp_path / MEMO).write_text("---\nto: draft-em\n---\nbody\n", encoding="utf-8")
    _, to = _spine_rows(tmp_path, MEMO_SIZING, ["a.py", MEMO], repo_root=tmp_path)
    assert to["M1"] == "draft-em"


def test_unresolvable_receiver_is_a_named_refusal(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.sizing_xs_mint import MemoReceiverUnresolvedError

    with pytest.raises(MemoReceiverUnresolvedError):
        mint_xs_spine(SIZING, sizing_rel=SIZING_REL, writes=["a.py", MEMO], out_dir=tmp_path)


@pytest.mark.parametrize(
    "statement",
    [
        "A reply memo to coordinator-content-repo-em naming the landing shas is sent",
        "Reply to coordinator-content-repo-em with the shas.",
    ],
)
def test_receiver_resolves_from_memo_to_and_reply_to_phrasings(tmp_path: Path, statement) -> None:
    sizing = {"intent": "x", "exit_criterion": {"statement": statement}}
    _, to = _spine_rows(tmp_path, sizing, ["a.py", MEMO])
    assert to["M1"] == "coordinator-content-repo-em"


def test_criterion_naming_no_receiver_still_refuses(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.sizing_xs_mint import MemoReceiverUnresolvedError

    sizing = {"intent": "x", "exit_criterion": {"statement": "A memo naming the landing shas is sent"}}
    with pytest.raises(MemoReceiverUnresolvedError):
        mint_xs_spine(sizing, sizing_rel=SIZING_REL, writes=["a.py", MEMO], out_dir=tmp_path)


def test_backslash_memo_path_splits_identically(tmp_path: Path) -> None:
    rows, _ = _spine_rows(tmp_path, MEMO_SIZING, ["a.py", MEMO.replace("/", "\\")])
    assert {r.id: list(r.writes) for r in rows} == {"X1": ["a.py", "test_a.py"], "M1": [MEMO]}


def test_sent_receipt_is_not_a_draft(tmp_path: Path) -> None:
    receipt = ".coordinator-local/memo-outbox/sent/engine-asks.md"
    text, _ = mint_xs_spine(SIZING, sizing_rel=SIZING_REL, writes=["a.py", receipt], out_dir=tmp_path)
    assert "memo_to" not in text


def _ledger_sizing(*rows):
    return {
        **SIZING,
        "requirement_register": {
            "rows": [
                {"id": f"R{i}", "source_text": text, "status": status, "anchor": "relayed"}
                for i, (text, status) in enumerate(rows, start=1)
            ]
        },
    }


def _repo_with(tmp_path, *rels):
    for rel in rels:
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x\n", encoding="utf-8")
    return tmp_path


def _rows_by_id(tmp_path, sizing, writes, repo):
    text, path = mint_xs_spine(sizing, sizing_rel=SIZING_REL, writes=writes, out_dir=tmp_path / "out", repo_root=repo)
    from coordinator_core.ops.plan_tasks_render import load_rows

    return text, {r["id"]: r for r in load_rows(text).rows}


def test_ledger_plan_body_and_claude_md_split_into_x1_and_em_row(tmp_path: Path) -> None:
    repo = _repo_with(tmp_path / "repo", "docs/plans/p.md", "CLAUDE.md", "src/x.py")
    sizing = _ledger_sizing(("strip the banner in docs/plans/p.md and edit CLAUDE.md", "open"))
    _, rows = _rows_by_id(tmp_path, sizing, ["src/x.py"], repo)
    assert rows["X1"]["writes"] == ["src/x.py", "src/test_x.py"]
    assert rows["P1"]["writes"] == ["docs/plans/p.md"]
    assert rows["E1"]["performer"] == "em"
    assert rows["E1"]["writes"] == ["CLAUDE.md"]


def test_deferred_and_waived_rows_add_no_path(tmp_path: Path) -> None:
    repo = _repo_with(tmp_path / "repo", "docs/plans/p.md", "CLAUDE.md", "src/x.py")
    sizing = _ledger_sizing(("docs/plans/p.md", "deferred"), ("CLAUDE.md", "waived"))
    _, rows = _rows_by_id(tmp_path, sizing, ["src/x.py"], repo)
    assert list(rows) == ["X1"]
    assert rows["X1"]["writes"] == ["src/x.py", "src/test_x.py"]


def test_no_repo_root_leaves_mint_unchanged(tmp_path: Path) -> None:
    sizing = _ledger_sizing(("docs/plans/p.md CLAUDE.md", "open"))
    text, _ = mint_xs_spine(sizing, sizing_rel=SIZING_REL, writes=["src/x.py"], out_dir=tmp_path)
    assert "CLAUDE.md" not in text.split("## Tasks")[1]


def test_em_row_body_never_mentions_a_grant(tmp_path: Path) -> None:
    repo = _repo_with(tmp_path / "repo", "CLAUDE.md", "src/x.py")
    _, rows = _rows_by_id(tmp_path, _ledger_sizing(("edit CLAUDE.md", "open")), ["src/x.py"], repo)
    assert "grant" not in rows["E1"]["body"].lower()


def test_plan_body_named_by_writes_and_register_stays_as_itself(tmp_path: Path) -> None:
    repo = _repo_with(tmp_path / "repo", "docs/plans/p.md", "src/x.py")
    text, rows = _rows_by_id(
        tmp_path, _ledger_sizing(("edit docs/plans/p.md", "open")), ["src/x.py", "docs/plans/p.md"], repo
    )
    assert rows["X1"]["writes"] == ["src/x.py", "src/test_x.py"]
    assert rows["P1"]["writes"] == ["docs/plans/p.md"]
    assert "evidence.yaml" not in text


def test_path_named_only_as_provenance_is_not_a_write(tmp_path: Path) -> None:
    repo = _repo_with(tmp_path / "repo", "docs/x.md", "src/x.py")
    _, rows = _rows_by_id(tmp_path, _ledger_sizing(("provenance: see docs/x.md", "open")), ["src/x.py"], repo)
    assert rows["X1"]["writes"] == ["src/x.py", "src/test_x.py"]


def test_path_governed_by_an_edit_verb_is_kept(tmp_path: Path) -> None:
    repo = _repo_with(tmp_path / "repo", "docs/x.md", "src/x.py")
    _, rows = _rows_by_id(tmp_path, _ledger_sizing(("edit docs/x.md", "open")), ["src/x.py"], repo)
    assert "docs/x.md" in rows["X1"]["writes"]


def test_provenance_sentence_in_a_row_with_a_verb_elsewhere_is_not_a_write(tmp_path: Path) -> None:
    repo = _repo_with(tmp_path / "repo", "docs/x.md", "src/x.py")
    sizing = _ledger_sizing(("Fix the parser. Provenance: docs/x.md.", "open"))
    _, rows = _rows_by_id(tmp_path, sizing, ["src/x.py"], repo)
    assert rows["X1"]["writes"] == ["src/x.py", "src/test_x.py"]


def test_provenance_line_after_a_newline_is_not_a_write(tmp_path: Path) -> None:
    repo = _repo_with(tmp_path / "repo", "docs/x.md", "src/x.py")
    sizing = _ledger_sizing(("Fix the parser\nprovenance: docs/x.md", "open"))
    _, rows = _rows_by_id(tmp_path, sizing, ["src/x.py"], repo)
    assert rows["X1"]["writes"] == ["src/x.py", "src/test_x.py"]


def test_case_variant_of_existing_file_mints_the_tracked_spelling(tmp_path: Path) -> None:
    repo = _repo_with(tmp_path / "repo", "src/x.py", "src/blocked.py")
    sizing = _ledger_sizing(("fix SRC/BLOCKED.py", "open"))
    _, rows = _rows_by_id(tmp_path, sizing, ["src/x.py"], repo)
    assert "src/blocked.py" in rows["X1"]["writes"]
    assert "SRC/BLOCKED.py" not in rows["X1"]["writes"]


def test_new_file_in_existing_directory_is_minted_and_orphan_dir_is_not(tmp_path: Path) -> None:
    repo = _repo_with(tmp_path / "repo", "src/x.py")
    sizing = _ledger_sizing(("add src/test_missing.py and nodir/none.py", "open"))
    _, rows = _rows_by_id(tmp_path, sizing, ["src/x.py"], repo)
    assert "src/test_missing.py" in rows["X1"]["writes"]
    assert "nodir/none.py" not in rows["X1"]["writes"]


_EXCLUDING_ROW = "edit CLAUDE.md, global-doctrine/CLAUDE.md and a/b.py, but do not touch global-doctrine"


def test_ask_excluded_path_names_no_row(tmp_path: Path) -> None:
    repo = _repo_with(tmp_path / "repo", "CLAUDE.md", "global-doctrine/CLAUDE.md", "a/b.py")
    sizing = {**_ledger_sizing((_EXCLUDING_ROW, "open")), "intent": "Fix the thing\nnot global-doctrine"}
    text, rows = _rows_by_id(tmp_path, sizing, ["a/b.py"], repo)
    assert rows["E1"]["writes"] == ["CLAUDE.md"]
    assert rows["X1"]["title"] == "Fix the thing"
    for row in rows.values():
        assert "global-doctrine" not in " ".join([*row["writes"], str(row.get("surface")), row["title"]])
    # second case: no other CLAUDE.md-class path, so no E1 row at all
    only = {**_ledger_sizing(("edit global-doctrine/CLAUDE.md and a/b.py, do not touch global-doctrine", "open"))}
    _, rows = _rows_by_id(tmp_path, only, ["a/b.py"], repo)
    assert "E1" not in rows


def test_ask_excluded_supplied_write_is_reported_as_a_conflict(tmp_path: Path) -> None:
    repo = _repo_with(tmp_path / "repo", "global-doctrine/CLAUDE.md", "a/b.py")
    sizing = _ledger_sizing(("do not touch global-doctrine", "open"))
    conflicts: list[dict[str, str]] = []
    mint_xs_spine(
        sizing, sizing_rel=SIZING_REL, writes=["a/b.py", "global-doctrine/CLAUDE.md"],
        out_dir=tmp_path / "out", repo_root=repo, conflicts=conflicts,
    )
    assert conflicts == [
        {"path": "global-doctrine/CLAUDE.md", "sentence": "ask excludes: global-doctrine", "status": "conflict"}
    ]
    _, rows = _rows_by_id(tmp_path, sizing, ["a/b.py"], repo)
    assert rows["X1"]["writes"] == ["a/b.py", "a/test_b.py"]


def test_conditional_wait_reports_no_conflict(tmp_path: Path) -> None:
    repo = _repo_with(tmp_path / "repo", "global-doctrine/CLAUDE.md", "a/b.py")
    sizing = _ledger_sizing(("until the peer lands, do not touch global-doctrine", "open"))
    conflicts: list[dict[str, str]] = []
    mint_xs_spine(
        sizing, sizing_rel=SIZING_REL, writes=["a/b.py", "global-doctrine/CLAUDE.md"],
        out_dir=tmp_path / "out", repo_root=repo, conflicts=conflicts,
    )
    assert conflicts == []


def test_plans_only_ledger_body_stays_in_x1(tmp_path: Path) -> None:
    repo = _repo_with(tmp_path / "repo", "docs/plans/p.md")
    _, rows = _rows_by_id(tmp_path, _ledger_sizing(("docs/plans/p.md", "open")), ["docs/plans/p.md"], repo)
    assert list(rows) == ["X1"]
    assert rows["X1"]["writes"] == ["docs/plans/p.md"]


def test_verbless_failing_node_id_file_joins_x1_writes(tmp_path: Path) -> None:
    repo = _repo_with(tmp_path / "repo", "src/x.py", "pkg/tests/test_k.py")
    sizing = _ledger_sizing(("pkg/tests/test_k.py::TestA::test_one is red", "open"))
    _, rows = _rows_by_id(tmp_path, sizing, ["src/x.py"], repo)
    assert rows["X1"]["writes"] == ["src/x.py", "pkg/tests/test_k.py"]


def test_node_id_in_deferred_row_or_missing_file_adds_nothing(tmp_path: Path) -> None:
    repo = _repo_with(tmp_path / "repo", "src/x.py", "pkg/tests/test_k.py")
    sizing = _ledger_sizing(
        ("pkg/tests/test_k.py::test_one is red", "deferred"),
        ("nodir/test_gone.py::test_two is red", "open"),
    )
    _, rows = _rows_by_id(tmp_path, sizing, ["src/x.py"], repo)
    assert rows["X1"]["writes"] == ["src/x.py", "src/test_x.py"]


def test_ledger_named_test_files_drops_excluded(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.sizing_xs_mint import ledger_named_test_files

    repo = _repo_with(tmp_path / "repo", "pkg/tests/test_k.py", "keep/tests/test_j.py")
    sizing = _ledger_sizing(
        ("pkg/tests/test_k.py::t and keep/tests/test_j.py::t are red, do not touch pkg", "open")
    )
    assert ledger_named_test_files(sizing, repo) == ["keep/tests/test_j.py"]

