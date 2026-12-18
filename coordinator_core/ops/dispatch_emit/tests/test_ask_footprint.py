"""ask_footprint: the footprint-owed truth table and the leg's prompt and schema."""

import json

import pytest

from coordinator_core.ops.dispatch_emit.ask_footprint import (
    ADMIT_WRITE_PATTERN,
    FOOTPRINT_SCHEMA,
    admit_writes_js,
    declared_footprint,
    footprint_owed,
    footprint_prompt,
    is_admitted_write,
)
from coordinator_core.ops.dispatch_emit.sizing_fire import ARM_M_PLUS, ARM_S, ARM_XS


def test_owed_for_xs_without_writes_not_sized_in_run():
    assert footprint_owed(arm=ARM_XS, writes=[], sized_in_run=False) is True


@pytest.mark.parametrize(
    "arm,writes,sized",
    [
        (ARM_XS, ["a.py"], False),
        (ARM_XS, [], True),
        (ARM_S, [], False),
        (ARM_M_PLUS, [], False),
        (None, [], False),
    ],
)
def test_not_owed_otherwise(arm, writes, sized):
    assert footprint_owed(arm=arm, writes=writes, sized_in_run=sized) is False


def test_prompt_names_sizing_and_baton():
    p = footprint_prompt(sizing_rel="state/sizings/s.yaml", baton_path="state/handoffs/b.md")
    assert "state/sizings/s.yaml" in p and "state/handoffs/b.md" in p


@pytest.mark.parametrize(
    "path",
    ["a.py", "coordinator_core/ops/x.py", "docs/plans/a-b.md", ".coordinator-local/x/C1.md", "a..b.py", "dir/..hidden"],
)
def test_admits_repo_relative_files(path):
    assert is_admitted_write(path) is True


@pytest.mark.parametrize(
    "path",
    [
        "", " ", "/etc/passwd", "\\srv\\x", "C" + ":\\x\\y.py", "c" + ":/x/y.py", "~/x.py", "a\\b.py",
        "../x.py", "a/../b.py", "a/..", "..", "src/*.py", "src/**/x.py", "a?.py", "a[1].py", "{a,b}.py",
        "src/", "a/b/", "a\nb.py", "a.py\n", "a.py\r", "a.py ", ".", None, 3, ["a.py"],
    ],
)
def test_rejects_unsafe_or_non_file_writes(path):
    assert is_admitted_write(path) is False


_PROSE = (
    "coordinator_core/bash_guards/tests/test_guard_band_membership.py, test_guard_matchers_ratchet.py, ... "
    "test_folded_guard_transport_parity.py (enumeration/pin edits)"
)


@pytest.mark.parametrize("entry", [_PROSE, "a.py, b.py", "a.py (edits)", "x" * 256 + ".py", "d/" + "x" * 256])
def test_prose_and_overlong_entries_are_not_admitted(entry):
    assert is_admitted_write(entry) is False


def test_a_255_character_name_is_still_admitted():
    assert is_admitted_write("d/" + "x" * 255) is True


def test_split_footprint_entry_splits_a_comma_list_and_refuses_the_remainder_by_name():
    from coordinator_core.ops.dispatch_emit.ask_footprint import partition_footprint, split_footprint_entry

    assert split_footprint_entry("a/b.py") == (["a/b.py"], [])
    admitted, refused = split_footprint_entry(_PROSE)
    assert admitted == ["coordinator_core/bash_guards/tests/test_guard_band_membership.py"]
    assert refused == [
        "test_guard_matchers_ratchet.py", "... test_folded_guard_transport_parity.py (enumeration/pin edits)",
    ]
    assert split_footprint_entry("some words (edits)") == ([], ["some words (edits)"])
    assert split_footprint_entry(3) == ([], ["3"])
    assert partition_footprint(["a/b.py", "a/b.py", "x, y"]) == (["a/b.py"], ["x", "y"])


def test_js_predicate_embeds_the_same_pattern():
    js = admit_writes_js()
    assert js.startswith("((w) => typeof w === 'string'")
    assert json.dumps(ADMIT_WRITE_PATTERN) in js


def test_prompt_omits_baton_clause_when_none():
    p = footprint_prompt(sizing_rel="state/sizings/s.yaml", baton_path=None)
    assert "baton" not in p.lower()


_BATON = """# Baton

## What this covers
Edits `coordinator_core/a.py` and `tests/test_a.py::test_x`.

## Notes
Mentions `coordinator_core/ignored.py` outside the named sections.

## Specification
Again `coordinator_core/a.py:12-20`, plus `ledger_remaining_paths` (no extension).
"""


def test_declared_footprint_returns_both_paths_once():
    assert declared_footprint(_BATON) == ("coordinator_core/a.py", "tests/test_a.py")


def test_declared_footprint_empty_when_none_named():
    assert declared_footprint("## Specification\nNo paths, only `a_symbol`.\n") == ()
    assert declared_footprint("") == ()


@pytest.mark.parametrize("bad", ["../x.py", "a/../x.py", "/etc/x.py", "C:/x.py", "scratch/x.py"])  # abs-path-ok: refusal fixture
def test_declared_footprint_refuses_unsafe_paths(bad):
    assert declared_footprint(f"## Acceptance criteria\n`{bad}` and `ok/y.py`\n") == ("ok/y.py",)


def test_a_memo_send_only_xs_sizing_is_never_owed_a_footprint():
    assert footprint_owed(arm=ARM_XS, writes=[], sized_in_run=False, memo_send=True) is False
    assert footprint_owed(arm=ARM_XS, writes=[], sized_in_run=False, memo_send=False) is True


def test_schema_requires_writes():
    assert FOOTPRINT_SCHEMA["required"] == ["writes"]
    assert "writes" in FOOTPRINT_SCHEMA["properties"]


def test_schema_carries_created_dirs_and_the_prompt_names_it():
    assert "created_dirs" in FOOTPRINT_SCHEMA["properties"]
    assert FOOTPRINT_SCHEMA["required"] == ["writes"]
    assert "created_dirs" in footprint_prompt(sizing_rel="s.yaml", baton_path=None)


def test_created_dirs_predicate_admits_only_safe_trailing_slash_directories():
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    from coordinator_core.ops.dispatch_emit.ask_footprint import admit_created_dirs_js

    cases = ["tests/fixtures/new_dir/", "a.py", "../x/", "/abs/", "a/*/", "/", "a\\b/", ""]
    js = f"const f = {admit_created_dirs_js()}; console.log(JSON.stringify({json.dumps(cases)}.map(f)));"
    out = subprocess.run([node, "-e", js], capture_output=True, text=True, check=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    assert json.loads(out) == [True, False, False, False, False, False, False, False]
