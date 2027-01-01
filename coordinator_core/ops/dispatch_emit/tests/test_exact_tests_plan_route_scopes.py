"""A plan composed under a run's exact test list: row checks, terminal leg and drift halt obey it."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import emit, exact_tests
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow

from .conftest import REVIEW_KW

LISTED = "pkg/tests/test_ab.py"
UNLISTED = "pkg/tests/test_other.py"
STEM_TEST = "pkg/tests/test_a.py"


def _repo(tmp_path: Path) -> Path:
    files = {
        "pkg/a.py": "x = 1\n",
        "pkg/b.py": "y = 1\n",
        LISTED: "from pkg import a\nimport pkg.b\n\n\ndef test_x():\n    pass\n",
        UNLISTED: "import pkg.a\n\n\ndef test_y():\n    pass\n",
        STEM_TEST: "def test_a():\n    pass\n",
    }
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git_setup.run(["git", "init", "-q"], cwd=tmp_path, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    git_setup.run(["git", "add", "."], cwd=tmp_path, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return tmp_path


def _rows(b_writes: list[str]) -> list[list[WaveRow]]:
    a = WaveRow(id="A", title="a", surface="pkg", writes=["pkg/a.py"], reads=[], depends_on=[])
    b = WaveRow(id="B", title="b", surface="pkg", writes=b_writes, reads=[], depends_on=["A"])
    return [[a], [b]]


def _compose(root: Path, listed: bool, b_writes: list[str] | None = None) -> str:
    if listed:
        exact_tests.write_pin(root, "wf", [LISTED])
    return emit.compose_script(
        _rows(b_writes or ["pkg/b.py", LISTED]),
        name="wf",
        description="d",
        repo_root=root,
        script_path=str(root / "wf.workflow.mjs"),
        **REVIEW_KW,
    )


def _row_own(script: str) -> dict:
    match = re.search(r"const _rowOwn = (\{.*\});\n", script)
    assert match, "no _rowOwn table"
    return json.loads(match.group(1))


def _widened_text(root: Path, waves: list[list[WaveRow]], row_id: str, listed: bool) -> str:
    """The row's writes and body after test widening, lowercased: what the compose hands its agent as the row."""
    widened = emit._widen_waves_with_test_referencers(waves, root, (LISTED,) if listed else None)
    row = next(r for wave in widened for r in wave if r.id == row_id)
    return "\n".join([*row.writes, row.body or ""]).lower()


def _commit_request(script: str) -> dict:
    marker = "coordinator:terminal-commit-request v1 "
    text = script.split(marker, 1)[1]
    return json.JSONDecoder().raw_decode(text)[0]


def test_a_listed_plan_names_only_listed_tests_and_the_exact_command(tmp_path: Path) -> None:
    script = _compose(_repo(tmp_path), listed=True)

    command = (
        f"python -m coordinator_core.ops.test_leg_run --repo-root {tmp_path.as_posix()} --run-id wf "
        f"--out <sidecar_path> -- {LISTED}"
    )
    assert command in script
    assert script.count(UNLISTED) == 1
    skipped = f"{{ test: {emit._js_string_literal(UNLISTED)}, reason: {emit._js_string_literal(exact_tests.SKIP_REASON)} }}"
    assert skipped in script
    assert UNLISTED not in _widened_text(tmp_path, _rows(["pkg/b.py", LISTED]), "A", True)
    assert '"zero_run_cause"' in script


def test_a_listed_plan_halts_before_its_terminal_commit_on_a_drift_verdict(tmp_path: Path) -> None:
    script = _compose(_repo(tmp_path), listed=True)

    assert "r.zero_run_cause === 'exact-list-drift'" in script
    assert "_halted = 'exact-list-drift:" in script


def test_a_plan_without_a_list_composes_no_exact_leg(tmp_path: Path) -> None:
    script = _compose(_repo(tmp_path), listed=False)

    assert "exact-list-drift" not in script
    assert "zero_run_cause" not in script.split("// coordinator:terminal-commit-request")[0]
    assert UNLISTED in _widened_text(tmp_path, _rows(["pkg/b.py", LISTED]), "A", False)


def test_a_listed_row_check_narrows_to_the_list_and_skips_the_rest(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    exact_tests.write_pin(root, "wf", [LISTED])
    row = WaveRow(
        id="A", title="a", surface="pkg", writes=["pkg/a.py", UNLISTED, LISTED], reads=[], depends_on=[],
        verification_runs=True,
    )
    declared = frozenset(row.writes)
    not_run: list = []

    kept = emit._row_verify_scope(
        row, repo_root=root, declared=declared, mapped_cache={}, exact=(LISTED,), not_run=not_run
    )
    every = emit._row_verify_scope(row, repo_root=root, declared=declared, mapped_cache={})

    assert kept == [LISTED]
    assert set(every) == {STEM_TEST, UNLISTED, LISTED}
    assert not_run == [(STEM_TEST, exact_tests.SKIP_REASON), (UNLISTED, exact_tests.SKIP_REASON)]


def test_a_row_with_no_listed_test_is_skipped(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    row = WaveRow(
        id="A", title="a", surface="pkg", writes=["pkg/a.py", UNLISTED], reads=[], depends_on=[],
        verification_runs=True,
    )
    not_run: list = []

    scope = emit._row_verify_scope(
        row, repo_root=root, declared=frozenset(row.writes), mapped_cache={}, exact=(LISTED,), not_run=not_run
    )

    assert scope is None
    assert not_run == [(STEM_TEST, exact_tests.SKIP_REASON), (UNLISTED, exact_tests.SKIP_REASON)]


def test_the_review_map_keeps_only_listed_targets(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    rows = [w for wave in _rows(["pkg/b.py"]) for w in wave]
    row = rows[0]

    every = emit._verify_scope_by_path([row], root)
    narrowed = emit._verify_scope_by_path([row], root, (LISTED,))

    assert every["pkg/a.py"] == [STEM_TEST]
    assert "pkg/a.py" not in narrowed


def test_the_terminal_scope_is_the_list_and_leaves_a_later_part_file_out(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    later = "pkg/tests/test_later.py"
    leg = emit._ExactLeg((LISTED, later), "wf", root.as_posix())

    scope, not_run = emit._exact_terminal_scope(leg, [UNLISTED, LISTED], root, frozenset({"pkg/a.py"}))

    assert scope == [LISTED]
    assert not_run == [(UNLISTED, exact_tests.SKIP_REASON), (later, emit._EXACT_LATER_PART_REASON)]


def test_a_listed_file_this_compose_creates_stays_in_the_terminal_scope(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    created = "pkg/tests/test_new.py"
    leg = emit._ExactLeg((created,), "wf", root.as_posix())

    scope, not_run = emit._exact_terminal_scope(leg, [], root, frozenset({created}))

    assert scope == [created] and not_run == []


def test_an_unreadable_pin_is_not_an_ordinary_run(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    exact_tests.write_pin(root, "wf", [LISTED])
    exact_tests._pin_path(root, "wf").write_text("{", encoding="utf-8")

    with pytest.raises(exact_tests.ExactTestsPinError):
        _compose(root, listed=False)


@pytest.mark.parametrize("listed", [False, True])
def test_a_test_file_a_later_wave_row_declares_is_granted_to_no_earlier_row(tmp_path: Path, listed: bool) -> None:
    script = _compose(_repo(tmp_path), listed=listed)

    own = _row_own(script)
    a_text = _widened_text(tmp_path, _rows(["pkg/b.py", LISTED]), "A", listed)
    request = _commit_request(script)
    chunk_a = next(c for c in request["chunks"] if c["id"] == "A")
    chunk_b = next(c for c in request["chunks"] if c["id"] == "B")
    row_a_prompt = script.split("_rows['A'] = ", 1)[1].split("_rows['B'] = ", 1)[0]

    assert own["A"]["w"][0] == "pkg/a.py"
    assert LISTED not in chunk_a["paths"] and LISTED not in chunk_a["declared"]
    assert LISTED in chunk_b["paths"]
    assert f"outside your writes: run, do not edit:\n- `{LISTED}`" in a_text
    assert f"in your writes: run them:\n- `{LISTED}`" not in a_text
    assert f"paths: ['pkg/a.py', '{LISTED}'" not in row_a_prompt


@pytest.mark.parametrize("listed", [False, True])
def test_a_test_file_two_rows_reach_by_widening_is_granted_to_the_later_row_only(tmp_path: Path, listed: bool) -> None:
    script = _compose(_repo(tmp_path), listed=listed, b_writes=["pkg/b.py"])

    a_text = _widened_text(tmp_path, _rows(["pkg/b.py"]), "A", listed)
    request = _commit_request(script)
    chunk_a = next(c for c in request["chunks"] if c["id"] == "A")
    chunk_b = next(c for c in request["chunks"] if c["id"] == "B")
    row_a_prompt = script.split("_rows['A'] = ", 1)[1].split("_rows['B'] = ", 1)[0]

    assert LISTED not in chunk_a["paths"] and LISTED not in chunk_a["declared"]
    assert (LISTED in chunk_b["paths"]) is (not listed)
    assert f"in your writes: run them:\n- `{LISTED}`" not in a_text
    assert f"paths: ['pkg/a.py', '{LISTED}'" not in row_a_prompt
    if not listed:
        assert f"outside your writes: run, do not edit:\n- `{LISTED}`" in a_text


def _one_row() -> list[list[WaveRow]]:
    return [[WaveRow(id="X", title="x", surface="pkg", writes=["pkg/a.py"], reads=[], depends_on=[])]]


def _single_row_compose(root: Path, listed: bool) -> str:
    """A one-row run with exact writes: the XS shape of the plan route."""
    if listed:
        exact_tests.write_pin(root, "wf", [LISTED])
    return emit.compose_script(
        _one_row(), name="wf", description="d", repo_root=root,
        script_path=str(root / "wf.workflow.mjs"), **REVIEW_KW,
    )


def test_a_one_row_run_with_exact_writes_gets_the_default_selection_without_a_list(tmp_path: Path) -> None:
    script = _single_row_compose(_repo(tmp_path), listed=False)

    assert UNLISTED in _widened_text(tmp_path, _one_row(), "X", False)
    assert "exact-list-drift" not in script


def test_a_one_row_run_with_exact_writes_obeys_the_list_and_widens_nothing(tmp_path: Path) -> None:
    script = _single_row_compose(_repo(tmp_path), listed=True)

    own = _widened_text(tmp_path, _one_row(), "X", True)
    assert UNLISTED not in own
    assert "_halted = 'exact-list-drift:" in script
    chunk = next(c for c in _commit_request(script)["chunks"] if c["id"] == "X")
    assert chunk["paths"][:1] == ["pkg/a.py"] and LISTED not in chunk["paths"]
