"""The planner prefix names the inbox memo an ask or its sizing names as the plan's source_memo."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
import pytest

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_MEMO = "state/cross-repo/inbox/2026-10-16-x.md"


def _script(prompt, ask_source: str = "relayed") -> str:
    return compose_ask_script(
        repo_root="REPO",
        prompt=prompt,
        sizing_rel=None,
        run_id="run-1",
        session_id=None,
        ask_source=ask_source,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub",
        script_path="x.mjs",
        in_run_commit=True,
        **REVIEW_KW,
    )


def _prefix_line(script):
    return next(ln for ln in script.splitlines() if ln.startswith("  const _LEDGER_PREFIX ="))


def test_relayed_ask_naming_one_inbox_memo_carries_the_clause() -> None:
    line = _prefix_line(_script(f"Fix X. Close the memo on landing: {_MEMO}."))
    assert f"Source memo: set plan frontmatter `source_memo: {_MEMO}`" in line
    assert "author no row that edits, closes or sends it" in line


def test_a_pm_ask_carries_the_clause_too() -> None:
    assert "Source memo:" in _prefix_line(_script(f"see {_MEMO}", ask_source="pm"))


def test_ask_naming_no_memo_leaves_the_prefix_without_a_clause() -> None:
    assert "Source memo" not in _script("Fix X, no memo.")


def test_placeholder_is_not_a_memo() -> None:
    assert "Source memo" not in _script("Engine defect: state/cross-repo/inbox/<memo>.md is ignored")


def test_other_repo_inbox_path_is_not_a_memo() -> None:
    assert "Source memo" not in _script("see coordinator-content-repo/state/cross-repo/inbox/a.md")


def test_two_memos_list_both_and_name_the_rest_in_an_open_question() -> None:
    line = _prefix_line(_script("state/cross-repo/inbox/a.md and state/cross-repo/inbox/b.md"))
    assert "Source memos named: `state/cross-repo/inbox/a.md`, `state/cross-repo/inbox/b.md`" in line
    assert "open question" in line


def test_sizing_register_row_text_supplies_the_memo(monkeypatch: pytest.MonkeyPatch) -> None:
    sizing = {"requirement_register": {"rows": [{"source_text": f"close {_MEMO} on landing"}]}}
    monkeypatch.setattr(ask_compose, "load_sizing", lambda *_: sizing)
    assert f"`source_memo: {_MEMO}`" in ask_compose._source_memo_clause("REPO", None, "state/sizings/x.yaml")


def _write_memo(root, body: str, fields: str = "") -> None:
    path = root / _MEMO
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nstatus: open\n{fields}---\n{body}", encoding="utf-8")


def test_composed_script_asks_for_items_and_lists_the_memo_on_disk(tmp_path) -> None:
    _write_memo(tmp_path, "| id | ask |\n|---|---|\n| F28 | a |\n| F33 | b |\n")
    script = compose_ask_script(
        repo_root=str(tmp_path),
        prompt=f"Fix {_MEMO}",
        sizing_rel=None,
        run_id="run-1",
        session_id=None,
        ask_source="relayed",
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub",
        script_path="x.mjs",
        in_run_commit=True,
        **REVIEW_KW,
    )
    line = _prefix_line(script)
    assert "source_memo_items: {covered: [...], open: [...]}" in line
    assert "F28" in line and "F33" in line


def test_listed_items_drop_covered_and_keep_recorded_outstanding(tmp_path) -> None:
    _write_memo(
        tmp_path,
        "### F33: done already\n\n### F46: still owed\n",
        'covered_items: ["F33"]\noutstanding_items: ["found in prose"]\n',
    )
    clause = ask_compose._source_memo_clause(str(tmp_path), _MEMO, None)
    listed = clause.split("Memo items not yet covered: ", 1)[1]
    assert '"F46", "found in prose"' in listed
    assert "F33" not in listed


def test_item_list_is_capped_with_a_tail(tmp_path) -> None:
    cap = ask_compose._SOURCE_MEMO_ITEM_CAP
    _write_memo(tmp_path, "".join(f"- F{n} ask\n" for n in range(1, cap + 3)))
    clause = ask_compose._source_memo_clause(str(tmp_path), _MEMO, None)
    assert f'"F{cap}"' in clause and f'"F{cap + 1}"' not in clause
    assert "2 more; read the memo for the rest" in clause


@pytest.mark.parametrize("content", [None, "---\nstatus: [\n---\n- F1 a\n- F2 b\n"])
def test_unreadable_memo_still_gives_the_instruction_without_a_list(tmp_path, content) -> None:
    if content is not None:
        path = tmp_path / _MEMO
        path.parent.mkdir(parents=True)
        path.write_text(content, encoding="utf-8")
    clause = ask_compose._source_memo_clause(str(tmp_path), _MEMO, None)
    assert "source_memo_items" in clause
    assert "Memo items not yet covered" not in clause


def test_several_memos_carry_the_instruction_and_list_the_first(tmp_path) -> None:
    _write_memo(tmp_path, "- F1 a\n- F2 b\n")
    clause = ask_compose._source_memo_clause(str(tmp_path), f"{_MEMO} state/cross-repo/inbox/b.md", None)
    assert "source_memo_items" in clause
    assert '"F1", "F2"' in clause


def test_unreadable_sizing_yields_no_clause(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_):
        raise OSError("gone")

    monkeypatch.setattr(ask_compose, "load_sizing", boom)
    assert ask_compose._source_memo_clause("REPO", None, "state/sizings/x.yaml") == ""
