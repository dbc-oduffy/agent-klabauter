"""The minted XS row asks for a failing test recorded before the fix, or the reason none is possible."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.sizing_xs_mint import mint_xs_spine
from coordinator_core.ops.dispatch_emit.spine_read import read_spine

pytestmark = pytest.mark.complete

SIZING_REL = "state/sizings/2026-10-01-xs-thing.yaml"
SIZING = {"intent": "Fix the thing", "exit_criterion": {"statement": "the thing works"}}
RUN_ID = "ask-20261001T000000-abc123"


def _mint(tmp_path: Path, writes: list[str], sizing: dict = SIZING, repo_root: Path | None = None):
    text, path = mint_xs_spine(
        sizing, sizing_rel=SIZING_REL, writes=writes, out_dir=tmp_path / RUN_ID, repo_root=repo_root
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    row, = read_spine(path)
    return row


def test_brief_orders_test_record_fix_with_the_record_dir_run_id(tmp_path: Path) -> None:
    body = _mint(tmp_path, ["pkg/x.py", "pkg/tests/test_x.py"]).body
    assert "write the failing test, record it while the fix is absent, then make the fix" in body
    assert "inside the test body" in body
    assert "xs_none" in body and "does not halt" in body
    payload = json.loads(re.search(r"record_falsifier '(\{.*?\})'", body).group(1))
    assert payload["run_id"] == RUN_ID
    assert payload["kind"] == "xs_test"
    assert payload["how"] == "`python3 -m pytest pkg/tests/test_x.py`"


def test_test_file_already_in_writes_is_named_and_none_added(tmp_path: Path) -> None:
    row = _mint(tmp_path, ["pkg/x.py", "pkg/y_test.py"])
    assert list(row.writes) == ["pkg/x.py", "pkg/y_test.py"]
    assert "Test file: pkg/y_test.py" in row.body


def test_python_code_without_a_test_gets_a_new_test_path_in_writes(tmp_path: Path) -> None:
    row = _mint(tmp_path, ["pkg/x.py"])
    assert list(row.writes) == ["pkg/x.py", "pkg/test_x.py"]
    assert "Test file: pkg/test_x.py" in row.body
    assert "After xs_none, still create pkg/test_x.py" in row.body


def test_new_test_path_uses_an_existing_tests_dir(tmp_path: Path) -> None:
    (tmp_path / "repo" / "pkg" / "tests").mkdir(parents=True)
    row = _mint(tmp_path, ["pkg/my-tool.py"], repo_root=tmp_path / "repo")
    assert list(row.writes) == ["pkg/my-tool.py", "pkg/tests/test_my_tool.py"]


def test_an_existing_test_file_joins_writes_and_is_not_called_new(tmp_path: Path) -> None:
    test = tmp_path / "repo" / "pkg" / "tests" / "test_x.py"
    test.parent.mkdir(parents=True)
    test.write_text("", encoding="utf-8")
    row = _mint(tmp_path, ["pkg/x.py"], repo_root=tmp_path / "repo")
    assert list(row.writes) == ["pkg/x.py", "pkg/tests/test_x.py"]
    assert "Test file: pkg/tests/test_x.py" in row.body
    assert "still create" not in row.body


def test_a_refire_still_asks_for_the_test_file_its_first_run_never_created(tmp_path: Path) -> None:
    (tmp_path / "repo" / "pkg").mkdir(parents=True)
    first = _mint(tmp_path, ["pkg/x.py"], repo_root=tmp_path / "repo")
    again = _mint(tmp_path, list(first.writes), repo_root=tmp_path / "repo")
    assert "After xs_none, still create pkg/test_x.py" in again.body
    assert again.body == first.body


def test_excluded_test_path_is_not_added(tmp_path: Path) -> None:
    sizing = {**SIZING, "intent": "Fix the thing, do not touch pkg/test_x.py"}
    row = _mint(tmp_path, ["pkg/x.py"], sizing=sizing)
    assert list(row.writes) == ["pkg/x.py"]


def test_text_only_edit_adds_no_test_and_names_xs_none(tmp_path: Path) -> None:
    row = _mint(tmp_path, ["docs/x.md"])
    assert list(row.writes) == ["docs/x.md"]
    assert "Test file:" not in row.body
    assert "xs_none" in row.body
    assert "A missing test path is never a reason" in row.body
