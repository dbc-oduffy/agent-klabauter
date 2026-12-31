"""The item-coverage rule and the memo recorder.

Real git is load-bearing for ``record_coverage``: it refuses untracked memos and
commits its own write.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.frontmatter.primitives import split_frontmatter
from coordinator_core.testing import git_setup
from coordinator_core.ops.memo.item_coverage import (
    Coverage,
    memo_items,
    needs_declaration,
    outstanding,
    plan_coverage,
    record_coverage,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "t@t",
}

_BODY = """
Prose naming F19 and F8.

| id | observation |
|---|---|
| F28 | a |
| **F33** | b |
| `F46` | c |
| F51 | d |
| F52 | e |
"""


def _memo_text(body: str = _BODY, status: str = "open") -> str:
    return f"---\nkind: fyi\nstatus: {status}\nfrom: s\nsummary: A memo.\ncreated: 2026-06-01\n---\n{body}"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
        env=_ENV, **no_console_creationflags(),
    ).stdout


def _repo(tmp_path: Path, text: str, *, track: bool = True) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "work/test")
    (repo / ".gitkeep").touch()
    _git(repo, "add", ".gitkeep")
    _git(repo, "commit", "-m", "init")
    memo = repo / "cross-repo" / "inbox" / "memo.md"
    memo.parent.mkdir(parents=True)
    memo.write_bytes(text.encode("utf-8"))
    if track:
        _git(repo, "add", "cross-repo/inbox/memo.md")
        _git(repo, "commit", "-m", "memo")
    return repo, memo


def _front(memo: Path) -> dict:
    return yaml.safe_load(split_frontmatter(memo.read_text(encoding="utf-8")).fm_text)


def test_id_table_rows_are_items_and_prose_mentions_are_not() -> None:
    assert memo_items(_BODY) == ("F28", "F33", "F46", "F51", "F52")


def test_table_with_another_first_header_is_ignored() -> None:
    assert memo_items("| name | x |\n|---|---|\n| F1 | y |\n") == ()


def test_id_headings_and_bullets() -> None:
    body = "## F28 slow\n- A-3 also\n- **B7**: bold\n- plain words\n  - C9 nested\n"
    assert memo_items(body) == ("F28", "A-3", "B7")


def test_numbered_lists_restarting_are_suffixed() -> None:
    body = "## One\n1. a\n2. b\n\n## Two\n1. c\n2. d\n"
    assert memo_items(body) == ("1", "2", "1.2", "2.2")


def test_numbered_list_split_by_prose_still_counts() -> None:
    assert memo_items("1. a\n\nWhy.\n\n2. b\n") == ("1", "2")


def test_repeated_marker_list_counts_each_entry() -> None:
    assert memo_items("1. a\n1. b\n") == ("1", "1.2")


def test_one_numbered_ask_per_section_counts_each() -> None:
    assert memo_items("## Bug A\n1. fix x\n\n## Bug B\n1. fix y\n") == ("1", "1.2")


def test_single_numbered_entry_fenced_list_and_prose_yield_nothing() -> None:
    assert memo_items("1. only\n") == ()
    assert memo_items("```\n1. a\n2. b\n- F1 x\n```\n") == ()
    assert memo_items("Please fix the thing.\n") == ()


@pytest.mark.parametrize("front", ["title: x", "source_memo: m.md"])
def test_absent_declaration_is_none(front: str) -> None:
    assert plan_coverage(f"---\n{front}\n---\nbody\n") is None


def test_declaration_forms() -> None:
    assert plan_coverage("---\nsource_memo_items: [F1, 2]\n---\n") == Coverage(("F1", "2"))
    parsed = plan_coverage("---\nsource_memo_items: {covered: [F1], open: [F2], not_asks: [1]}\n---\n")
    assert parsed == Coverage(("F1",), ("F2",), ("1",))


@pytest.mark.parametrize(
    "value",
    [
        "F1",
        "",
        "{covered: [F1], extra: []}",
        "{covered: [F1], open: [f1]}",
        "{covered: F1}",
        "[1.2]",
        "[true]",
        "['']",
        '["a\\nb"]',
        "[[F1]]",
    ],
)
def test_malformed_declaration_raises(value: str) -> None:
    with pytest.raises(ValueError):
        plan_coverage(f"---\nsource_memo_items: {value}\n---\n")


def test_int_and_string_labels_match_case_and_space_insensitively() -> None:
    memo = _memo_text("1. a\n2. b\n\n## f3 x\n- F3 again\n")
    assert outstanding(memo, plan_coverage("---\nsource_memo_items: [1, '  2 ', f3]\n---\n")) == ()


def test_outstanding_applies_open_and_not_asks() -> None:
    memo = _memo_text()
    coverage = Coverage(covered=("F33", "F52"), open=("extra",), not_asks=("F51",))
    assert outstanding(memo, coverage) == ("F28", "F46", "extra")
    assert outstanding(memo, Coverage(covered=("F28", "F33", "F46", "F51", "F52"))) == ()


def test_needs_declaration() -> None:
    assert needs_declaration(_memo_text())
    assert not needs_declaration(_memo_text("Please fix the thing.\n"))
    recorded = _memo_text("One ask.\n").replace("status: open\n", 'status: open\ncovered_items: ["a"]\n')
    assert needs_declaration(recorded)


def test_two_recordings_merge_and_leave_status_and_body(tmp_path: Path) -> None:
    repo, memo = _repo(tmp_path, _memo_text())
    body = split_frontmatter(memo.read_text(encoding="utf-8")).body_with_leading_newline

    first = record_coverage(memo, Coverage(covered=("F33", "F52"), not_asks=("F51",)), "r1", "aaa1111")
    assert first["exit_code"] == 0 and first["applied"] is True
    assert first["outstanding"] == ["F28", "F46"]
    front = _front(memo)
    assert front["status"] == "open"
    assert front["covered_items"] == ["F33", "F52"]
    assert front["outstanding_items"] == ["F28", "F46"]

    second = record_coverage(memo, Coverage(covered=("F28", "F46", "F51")), "r2", "bbb2222")
    assert second["outstanding"] == []
    front = _front(memo)
    assert front["status"] == "open"
    assert front["covered_items"] == ["F33", "F52", "F28", "F46", "F51"]
    assert front["outstanding_items"] == []
    assert front["covered_by"] == ["F33, F52: run r1 at aaa1111", "F28, F46, F51: run r2 at bbb2222"]
    assert split_frontmatter(memo.read_text(encoding="utf-8")).body_with_leading_newline == body
    assert _git(repo, "status", "--porcelain", "--", "cross-repo") == ""


def test_label_with_hash_survives_a_second_write(tmp_path: Path) -> None:
    _, memo = _repo(tmp_path, _memo_text("One ask.\n"))
    record_coverage(memo, Coverage(covered=("item #2",)), "r1", "a")
    record_coverage(memo, Coverage(covered=("b",)), "r2", "b")
    assert _front(memo)["covered_items"] == ["item #2", "b"]
    assert "#2\"]" not in memo.read_text(encoding="utf-8")


def test_repeat_by_same_run_is_a_noop_and_commits_a_stranded_write(tmp_path: Path) -> None:
    repo, memo = _repo(tmp_path, _memo_text())
    coverage = Coverage(covered=("F33",))
    record_coverage(memo, coverage, "r1", "a")
    written = memo.read_bytes()

    again = record_coverage(memo, coverage, "r1", "a")
    assert again["applied"] is False and "commit_sha" not in again
    assert again["outstanding"] == ["F28", "F46", "F51", "F52"]

    _git(repo, "reset", "--soft", "HEAD~1")
    _git(repo, "reset", "-q")
    resumed = record_coverage(memo, coverage, "r1", "a")
    assert resumed["resumed"] is True and resumed["commit_sha"]
    assert memo.read_bytes() == written
    assert _git(repo, "status", "--porcelain", "--", "cross-repo") == ""


def test_empty_covered_records_nothing(tmp_path: Path) -> None:
    _, memo = _repo(tmp_path, _memo_text())
    before = memo.read_bytes()
    reply = record_coverage(memo, Coverage(open=("F28",)), "r1", "a")
    assert reply["applied"] is False and reply["outstanding"]
    assert memo.read_bytes() == before


def test_untracked_memo_is_refused_and_bytes_unchanged(tmp_path: Path) -> None:
    _, memo = _repo(tmp_path, _memo_text(), track=False)
    before = memo.read_bytes()
    reply = record_coverage(memo, Coverage(covered=("F33",)), "r1", "a")
    assert reply["exit_code"] == 1 and "not tracked at HEAD" in reply["error"]
    assert "outstanding" not in reply
    assert memo.read_bytes() == before


def test_default_branch_is_refused_and_bytes_unchanged(tmp_path: Path) -> None:
    repo, memo = _repo(tmp_path, _memo_text())
    _git(repo, "checkout", "-q", "-b", "main")
    before = memo.read_bytes()
    assert record_coverage(memo, Coverage(covered=("F33",)), "r1", "a")["exit_code"] == 1
    assert memo.read_bytes() == before


@pytest.mark.parametrize("status", ["actioned", "closed", "superseded"])
def test_other_status_is_refused(tmp_path: Path, status: str) -> None:
    _, memo = _repo(tmp_path, _memo_text(status=status))
    before = memo.read_bytes()
    assert record_coverage(memo, Coverage(covered=("F33",)), "r1", "a")["exit_code"] == 1
    assert memo.read_bytes() == before


def test_reader_around_the_write_sees_all_three_fields_or_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, memo = _repo(tmp_path, _memo_text())
    fields = ("covered_items", "outstanding_items", "covered_by")
    seen: list[int] = []
    real_replace = os.replace

    def _observed() -> None:
        front = _front(memo)
        seen.append(sum(f in front for f in fields))

    def _replace(src, dst, *args, **kwargs):
        if Path(dst).name != memo.name:
            return real_replace(src, dst, *args, **kwargs)
        _observed()
        real_replace(src, dst, *args, **kwargs)
        _observed()

    monkeypatch.setattr(os, "replace", _replace)
    record_coverage(memo, Coverage(covered=("F33",)), "r1", "a")
    assert seen == [0, 3]
