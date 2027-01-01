"""Pins remaining_leg_plan: dispatch, refuse, skip, token normalisation and row-footprint narrowing."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit.ask_contract import LEG_DISPATCH, LEG_REFUSE, LEG_SKIP
from coordinator_core.ops.dispatch_emit.ledger_remaining_paths import (
    PlanRowsUnreadable,
    plan_rows_serving,
    remaining_leg_plan,
)
from pathlib import Path

SIZING = "state/sizings/2026-10-22-x.yaml"


def _repo(tmp_path):
    (tmp_path / "state/sizings").mkdir(parents=True)
    (tmp_path / SIZING).write_text("x")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/mod.py").write_text("x")
    return tmp_path


def _rem(*texts):
    return {"R1": {"remaining": list(texts), "evidence": ""}}


def _row(writes, register_rows=("R1",)) -> SimpleNamespace:
    return SimpleNamespace(writes=tuple(writes), register_rows=tuple(register_rows))


def _plan(rem, notes, writes, root):
    rows = [_row(writes)] if writes else []
    return remaining_leg_plan(rem, notes, rows, ["R1"], [], SIZING, root)


def test_run_3672d0_shape_dispatches_with_sizing(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    rem = _rem(
        f"Update the sizing's falsifier and the ledger row to the rule, in {SIZING}",
        "Work that changed since 4257b125f8: none for R1, so the halt-judged diff cannot count as met",
    )
    plan = _plan(rem, [], [], root)
    assert plan["action"] == LEG_DISPATCH
    assert plan["writes"] == [SIZING]
    assert plan["unwritable"] == []


def test_no_path_no_notes_refuses(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    plan = _plan(_rem("do the thing"), [], [], root)
    assert plan["action"] == LEG_REFUSE
    assert "R1" in plan["reason"]


def test_no_path_with_sha_note_skips(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    plan = _plan(_rem("do the thing"), ["met by 2fd9d96c"], [], root)
    assert plan["action"] == LEG_SKIP
    assert plan["writes"] == []


def test_sha_free_note_with_owed_work_dispatches(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    plan = _plan(_rem("do the thing"), ["please finish it"], [], root)
    assert plan["action"] == LEG_DISPATCH
    assert plan["writes"] == []
    assert "re-plan leg" in plan["reason"]


def test_note_with_nothing_owed_skips(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    plan = remaining_leg_plan({"R1": {"remaining": []}}, ["finish"], [], ["R1"], [], SIZING, root)
    assert plan["action"] == LEG_SKIP


def test_plan_writes_merge_after_manifest_writes_deduplicated(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    rows = [_row(["pkg/mod.py"])]
    plan = remaining_leg_plan(
        _rem("do the thing"), ["finish"], rows, ["R1"], [], SIZING, root,
        plan_writes=["pkg/other.py", "pkg/mod.py"],
    )
    assert plan["action"] == LEG_DISPATCH
    assert plan["writes"] == ["pkg/mod.py", "pkg/other.py"]


_FM = '---\nregister_claims:\n  rows: ["R1"]\n---\n'


def _spine(rows_yaml) -> str:
    return f"{_FM}# P\n\n## Tasks\n\n```yaml plan-tasks\n{rows_yaml}```\n"


def test_plan_rows_serving_register_rows_and_claims_fallback(tmp_path: Path) -> None:
    p = tmp_path / "plan.md"
    p.write_text(_spine(
        "- id: C1\n  disposition: coded\n  writes: [a.py, b.py]\n"
        "- id: C2\n  disposition: open\n  register_rows: [R2]\n  writes: [c.py]\n"
        "- id: C3\n  disposition: open\n  register_rows: [R1]\n  writes: [b.py, d.py]\n"
    ))
    assert plan_rows_serving(p, ["R1"]) == ["a.py", "b.py", "d.py"]
    assert plan_rows_serving(p, ["R2"]) == ["c.py"]


def test_plan_rows_serving_excludes_wont_do_and_spun_off(tmp_path: Path) -> None:
    p = tmp_path / "plan.md"
    p.write_text(_spine(
        "- id: C1\n  disposition: wont_do\n  writes: [a.py]\n"
        "- id: C2\n  disposition: spun_off\n  writes: [b.py]\n"
        "- id: C3\n  disposition: coded\n  writes: [c.py]\n"
    ))
    assert plan_rows_serving(p, ["R1"]) == ["c.py"]


def test_plan_rows_serving_missing_or_unparseable_plan_raises(tmp_path: Path) -> None:
    with pytest.raises(PlanRowsUnreadable, match="nope.md"):
        plan_rows_serving(tmp_path / "nope.md", ["R1"])
    bad = tmp_path / "bad.md"
    bad.write_text("no spine here")
    with pytest.raises(PlanRowsUnreadable, match="spine"):
        plan_rows_serving(bad, ["R1"])


def test_plan_rows_serving_does_not_swallow_other_exceptions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = tmp_path / "plan.md"
    p.write_text(_spine("- id: C1\n  writes: [a.py]\n"))
    import coordinator_core.ops.plan_tasks_render as ptr

    monkeypatch.setattr(ptr, "load_rows", lambda _t: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        plan_rows_serving(p, ["R1"])


def test_xs_arm_sha_free_note_with_owed_work_and_no_writes_refuses_for_want_of_a_replan_leg(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    plan = remaining_leg_plan(_rem("do the thing"), ["finish"], [], ["R1"], [], SIZING, root, arm="xs")
    assert plan["action"] == LEG_REFUSE
    assert "no re-plan leg" in plan["reason"]


def test_non_xs_arm_sha_free_note_with_owed_work_and_no_writes_replans_in_run(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    plan = remaining_leg_plan(_rem("do the thing"), ["finish"], [], ["R1"], [], SIZING, root, arm="m_plus")
    assert plan["action"] == LEG_DISPATCH
    assert "re-plan leg adds" in plan["reason"]


def test_xs_arm_with_writes_still_dispatches(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    plan = remaining_leg_plan(
        _rem("do the thing"), ["finish"], [_row(["pkg/mod.py"])], ["R1"], [], SIZING, root, arm="xs"
    )
    assert plan["action"] == LEG_DISPATCH


def test_product_path_outside_writes_refuses(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    plan = _plan(_rem("fix pkg/mod.py"), [], [], root)
    assert plan["action"] == LEG_REFUSE
    assert plan["unwritable"] == ["pkg/mod.py"]


def test_inherited_named_path_dispatches_and_unnamed_stays_out(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "pkg/other.py").write_text("x")
    plan = remaining_leg_plan(
        _rem("fix pkg/mod.py"), [], [], ["R1"], [], SIZING, root, inherited=["./pkg/mod.py", "pkg/other.py"]
    )
    assert plan["action"] == LEG_DISPATCH
    assert plan["writes"] == ["pkg/mod.py"]
    assert plan["unwritable"] == []


def test_named_path_absent_from_inherited_still_refuses(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    plan = remaining_leg_plan(_rem("fix pkg/mod.py"), [], [], ["R1"], [], SIZING, root, inherited=["pkg/other.py"])
    assert plan["action"] == LEG_REFUSE
    assert plan["unwritable"] == ["pkg/mod.py"]


def test_sha_bearing_note_lifts_unwritable_refusal(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    notes = ["R1 is met by 2fd9d96c (both parity tests green)"]
    plan = _plan(_rem("fix pkg/mod.py"), notes, [], root)
    assert plan["action"] == LEG_SKIP
    assert plan["unwritable"] == ["pkg/mod.py"]


def test_ten_char_sha_note_rerules_and_date_only_note_does_not(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    rem = _rem("fix pkg/mod.py")
    assert _plan(rem, ["met_by 2fd9d96c64"], [], root)["action"] != LEG_REFUSE
    assert _plan(rem, ["20261022"], [], root)["action"] == LEG_REFUSE


def test_note_without_sha_still_refuses_unwritable(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    notes = ["R1 is met, trust me; ran 20261022 and defaced nothing"]
    plan = _plan(_rem("fix pkg/mod.py"), notes, [], root)
    assert plan["action"] == LEG_REFUSE


def test_product_path_in_manifest_writes_dispatches(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    plan = _plan(_rem("fix pkg/mod.py"), [], ["pkg/mod.py"], root)
    assert plan["action"] == LEG_DISPATCH
    assert plan["writes"] == ["pkg/mod.py"]


def test_only_rows_serving_blocking_id_contribute_writes(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    rows = [
        _row(["pkg/mod.py"], ["R1"]),
        _row(["pkg/other.py"], ["R2"]),
        _row(["pkg/none.py"], []),
    ]
    plan = remaining_leg_plan(_rem("fix pkg/mod.py"), [], rows, ["R1"], [], SIZING, root)
    assert plan["action"] == LEG_DISPATCH
    assert plan["writes"] == ["pkg/mod.py"]


def test_row_not_serving_blocking_leaves_named_path_unwritable(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    rows = [_row(["pkg/mod.py"], ["R2"])]
    plan = remaining_leg_plan(_rem("fix pkg/mod.py"), [], rows, ["R1"], [], SIZING, root)
    assert plan["action"] == LEG_REFUSE
    assert plan["unwritable"] == ["pkg/mod.py"]


def test_prose_abbreviations_are_not_paths(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    plan = _plan(_rem("tighten the rule, e.g. the falsifier (i.e. v1.5) in the sizing"), ["met by 2fd9d96c"], [], root)
    assert plan["unwritable"] == []
    assert plan["action"] == LEG_SKIP


def test_token_normalisation(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    rem = _rem(
        f"`{SIZING}:12`,",
        "see /etc/passwd and ../x/pkg/mod.py and scratch/warp/a/b.md",
        "(state\\sizings\\2026-10-22-x.yaml)",
        f"{SIZING}#anchor.",
    )
    plan = _plan(rem, [], [], root)
    assert plan["action"] == LEG_DISPATCH
    assert plan["writes"] == [SIZING]
    assert plan["unwritable"] == []


def test_claude_md_only_skips_and_is_em_owed(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "CLAUDE.md").write_text("x")
    plan = _plan(_rem("add the rule to CLAUDE.md"), [], [], root)
    assert plan["action"] == LEG_SKIP
    assert plan["em_owed"] == ["CLAUDE.md"]
    assert plan["unwritable"] == []
    assert "CLAUDE.md" in plan["reason"]


def test_claude_md_plus_landable_write_dispatches(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "CLAUDE.md").write_text("x")
    plan = _plan(_rem(f"edit CLAUDE.md and {SIZING}"), [], [], root)
    assert plan["action"] == LEG_DISPATCH
    assert plan["em_owed"] == ["CLAUDE.md"]
    assert "CLAUDE.md" not in plan["writes"]
    assert plan["writes"] == [SIZING]


def test_claude_md_does_not_lift_nongated_unwritable_refusal(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "CLAUDE.md").write_text("x")
    plan = _plan(_rem("edit CLAUDE.md and fix pkg/mod.py"), [], [], root)
    assert plan["action"] == LEG_REFUSE
    assert plan["unwritable"] == ["pkg/mod.py"]
    assert plan["em_owed"] == ["CLAUDE.md"]
    assert plan["writes"] == []


def test_exclude_covered_remaining_path_is_in_no_bucket(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "global-doctrine").mkdir()
    (root / "global-doctrine/CLAUDE.md").write_text("x")
    rem = _rem("edit global-doctrine/CLAUDE.md", "edit pkg/mod.py")
    plan = remaining_leg_plan(rem, [], [_row(["pkg/mod.py"])], ["R1"], [], SIZING, root, exclude=["global-doctrine"])
    assert "global-doctrine/CLAUDE.md" not in plan["writes"] + plan["em_owed"] + plan["unwritable"]
    assert plan["action"] == LEG_DISPATCH


def test_default_exclude_keeps_claude_md_em_owed(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "global-doctrine").mkdir()
    (root / "global-doctrine/CLAUDE.md").write_text("x")
    plan = remaining_leg_plan(_rem("edit global-doctrine/CLAUDE.md"), [], [], ["R1"], [], SIZING, root)
    assert plan["em_owed"] == ["global-doctrine/CLAUDE.md"]


def test_derive_ledger_rows_drops_excluded_writes(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ledger_remaining_paths import derive_ledger_rows

    root = _repo(tmp_path)
    (root / "global-doctrine").mkdir()
    (root / "global-doctrine/x.py").write_text("x")
    args = (_rem("edit global-doctrine/x.py pkg/mod.py"), [], ["R1"], {}, [], root)
    assert derive_ledger_rows(*args)[0][0]["writes"] == ["global-doctrine/x.py", "pkg/mod.py"]
    assert derive_ledger_rows(*args, exclude=["global-doctrine"])[0][0]["writes"] == ["pkg/mod.py"]


_OUTBOX = ".coordinator-local/memo-outbox"


def _drafts(root, **to_by_slug) -> None:
    (root / _OUTBOX).mkdir(parents=True)
    for slug, to in to_by_slug.items():
        front = f"---\nto: {to}\n---\n" if to else ""
        (root / _OUTBOX / f"{slug}.md").write_text(front + "body\n", encoding="utf-8")


def test_two_memo_drafts_for_two_receivers_split_into_rows_each_with_memo_to(tmp_path: Path) -> None:
    import yaml

    from coordinator_core.ops.dispatch_emit.ledger_remaining_paths import derive_ledger_rows
    from coordinator_core.ops.dispatch_emit.spine_read import read_spine

    root = _repo(tmp_path)
    (root / ".git").mkdir()
    _drafts(root, a="agent-klabauter", b="rag")
    rem = _rem(f"send {_OUTBOX}/a.md and {_OUTBOX}/b.md", "fix pkg/mod.py")
    rows, underivable = derive_ledger_rows(rem, [], ["R1"], {}, [], root)
    assert underivable == []
    memo = {r["memo_to"]: r["writes"] for r in rows if "memo_to" in r}
    assert memo == {"agent-klabauter": [f"{_OUTBOX}/a.md"], "rag": [f"{_OUTBOX}/b.md"]}
    assert [r["writes"] for r in rows if "memo_to" not in r] == [["pkg/mod.py"]]
    assert len({r["id"] for r in rows}) == 3
    plan = root / "p.md"
    spine = yaml.safe_dump(rows, sort_keys=False)
    plan.write_text(
        f"---\ntitle: p\n---\n\n# p\n\n## Goal\n\ng\n\n## Tasks\n\n```yaml plan-tasks\n{spine}```\n", encoding="utf-8"
    )
    assert {r.id for r in read_spine(plan)} == {r["id"] for r in rows}


def test_single_memo_draft_row_keeps_plain_title_and_carries_memo_to(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ledger_remaining_paths import derive_ledger_rows

    root = _repo(tmp_path)
    _drafts(root, a="agent-klabauter")
    rows, _ = derive_ledger_rows(_rem(f"send {_OUTBOX}/a.md"), [], ["R1"], {}, [], root)
    assert len(rows) == 1
    assert rows[0]["memo_to"] == "agent-klabauter"
    assert "(memo to" not in rows[0]["title"]


def test_memo_draft_without_resolvable_receiver_is_underivable_not_an_unstageable_row(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ledger_remaining_paths import derive_ledger_rows

    root = _repo(tmp_path)
    _drafts(root, a="agent-klabauter", b=None)
    rows, underivable = derive_ledger_rows(
        _rem(f"send {_OUTBOX}/a.md and {_OUTBOX}/b.md"), [], ["R1"], {}, [], root
    )
    assert rows == []
    assert underivable == ["R1"]


def test_derived_row_writes_never_carry_a_directory(tmp_path: Path) -> None:
    """d61dee-2 shape: a gap line naming `state/run-evidence/<run_id>/` must not put the
    directory into the row's writes; scoped commit refuses a directory pathspec."""
    from coordinator_core.ops.dispatch_emit.ledger_remaining_paths import derive_ledger_rows

    root = _repo(tmp_path)
    evidence = "state/run-evidence/ask-20261114T133823-7a3cdc/evidence.md"
    (root / evidence).parent.mkdir(parents=True)
    (root / evidence).write_text("x")
    rem = _rem(
        "Live engine run with Agy plan-review stage and state/run-evidence/<run_id>/ record (plan row C2, EM-performed)",
        "no record under state/run-evidence names an agy stage receipt",
    )
    notes = ["Ruling #75 (via G-EM): Done = a recorded pass. Write evidence to state/run-evidence/<run_id>/."]
    rows, _ = derive_ledger_rows(rem, notes, ["R1"], {"R1": ["pkg/mod.py", evidence]}, [], root)
    writes = rows[0]["writes"]
    assert evidence in writes
    assert not [w for w in writes if (root / w).is_dir()]
    assert rows[0]["writes"][0] != "state/run-evidence"


def test_derived_row_writes_never_carry_a_gitignored_path(tmp_path: Path) -> None:
    """d61dee-2 shape: a footprint-widening row served R1 with `scratch/family-stage/LR1/write.out.md`;
    the derived row inherited it and commit_v2 refused the gitignored, untracked path."""
    from coordinator_core.ops.dispatch_emit.ledger_remaining_paths import derive_ledger_rows

    root = _repo(tmp_path)
    (root / ".git").mkdir()
    (root / ".gitignore").write_text("scratch/\n")
    leaked = "scratch/family-stage/LR1/write.out.md"
    (root / leaked).parent.mkdir(parents=True)
    (root / leaked).write_text("x")
    rem = _rem("a plan-review stage routed to Agy whose verdict an engine run consumed")
    rows, _ = derive_ledger_rows(rem, [], ["R1"], {"R1": ["pkg/mod.py", leaked]}, [], root)
    assert rows[0]["writes"] == ["pkg/mod.py"]


def test_a_halt_line_with_a_glued_prompt_pointer_derives_the_real_file(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ledger_remaining_paths import derive_ledger_rows

    (tmp_path / "coordinator_core").mkdir()
    (tmp_path / "coordinator_core/test_machine_resolver.py").write_text("x")
    rem = _rem(
        "acceptance exit unreported: python -m pytest coordinator_core/test_machine_resolver.pyRead "
        "D:/agent-klabauter/state/warp/warp-2026-12-23-disk-budget-caps-machine-key-5982bd-20261223T062851-6e1371"
        "/prompts/p-4eb09a10.md in full and follow it as the rest of this brief.\n"
    )
    rows, _ = derive_ledger_rows(rem, [], ["R1"], {}, [], tmp_path)
    assert rows[0]["writes"] == ["coordinator_core/test_machine_resolver.py"]
