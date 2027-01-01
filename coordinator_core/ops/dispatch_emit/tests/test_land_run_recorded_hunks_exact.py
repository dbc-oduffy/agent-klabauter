"""land_run refuses a commit set that is not exactly the run's recorded hunks, and judges import closure
against the committed image (HEAD plus the landing bytes), never the worktree."""

from __future__ import annotations


import pytest

from coordinator_core.ops.dispatch_emit import land_refusal_registry as reg
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import land_run


TARGET = "pkg/shared.py"
OTHER = "pkg/other.py"
SEED = "".join(f"line{i}\n" for i in range(1, 13))
OWN = SEED.replace("line10\n", "own10\n")
PEER = SEED.replace("line1\n", "peer1\n")
BOTH = OWN.replace("line1\n", "peer1\n")


def _blocks(base: str, new: str):
    return land_run._hunk_blocks(base.splitlines(keepends=True), new.splitlines(keepends=True))


WITNESS_BASE = "def a():\n    return 1\n\n\ndef z():\n    return 9\n"
WITNESS_RECORDED = WITNESS_BASE.replace("\n\n\ndef z", "\n\n\ndef own():\n    return 2\n\n\ndef z")
WITNESS_LANDING = WITNESS_RECORDED.replace("def own", "def helper():\n    return 3\n\n\ndef own")


def test_a_blank_led_recorded_hunk_inside_a_larger_landing_block_is_not_omitted():
    recorded = _blocks("x = 1\n", "x = 1\n\ndef own():\n    return 2\n")
    landing = _blocks("x = 1\n", "x = 1\n\ndef helper():\n    return 3\n\n\ndef own():\n    return 2\n")
    assert land_run._judge_hunks(recorded, landing) == ([], [])


def test_a_whitespace_only_recorded_hunk_is_skipped():
    recorded = _blocks("a\nb\n", "a\n\n   \nb\n")
    assert recorded
    assert land_run._judge_hunks(recorded, _blocks("a\nb\n", "a\nb\n")) == ([], [])


def test_a_non_blank_recorded_hunk_the_landing_lacks_is_still_omitted():
    recorded = _blocks("a\nb\n", "a\nown\nb\n")
    carried, omitted = land_run._judge_hunks(recorded, _blocks("a\nb\n", "a\nb\n"))
    assert carried == [] and len(omitted) == 1 and "own" in land_run._hunk_header(omitted[0])


def test_a_landing_block_holding_no_recorded_hunk_is_still_carried():
    recorded = _blocks("a\nb\nc\nd\ne\n", "a\nown\nb\nc\nd\ne\n")
    landing = _blocks("a\nb\nc\nd\ne\n", "a\nown\nb\nc\nd\nstray\ne\n")
    carried, omitted = land_run._judge_hunks(recorded, landing)
    assert omitted == [] and len(carried) == 1 and "stray" in land_run._hunk_header(carried[0])


def test_a_pure_add_recorded_hunk_does_not_cover_a_block_that_also_removes_lines():
    recorded = _blocks("a\nb\nc\n", "a\nown\nb\nc\n")
    landing = _blocks("a\nb\nc\n", "a\nown\nc\n")
    carried, omitted = land_run._judge_hunks(recorded, landing)
    assert len(carried) == 1 and len(omitted) == 1


def test_a_stray_line_merged_beside_a_recorded_hunk_is_the_merged_form_not_carried():
    recorded = _blocks("a\nb\n", "a\nown\nb\n")
    landing = _blocks("a\nb\n", "a\nstray\nown\nb\n")
    assert land_run._judge_hunks(recorded, landing) == ([], [])


def test_the_header_names_the_first_non_blank_changed_line():
    assert land_run._hunk_header(((), (b"\n", b"def own():\n"))) == "+'def own():'"


@pytest.mark.spawns_process
def test_the_witness_shape_lands_through_the_gate_and_a_real_omission_refuses(tmp_path):
    import subprocess

    from coordinator_core.git import git_objects
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.dispatch_emit import write_baseline as wb
    from coordinator_core.win_portability import no_console_creationflags

    root = tmp_path / "repo"
    root.mkdir()

    def git(*args):
        git_setup.run(["git", *args], cwd=str(root), check=True, capture_output=True, **no_console_creationflags())

    def put(text):
        (root / TARGET).parent.mkdir(parents=True, exist_ok=True)
        (root / TARGET).write_text(text, encoding="utf-8", newline="\n")

    git("init", "-q")
    for key, value in (("user.email", "t@example.com"), ("user.name", "t"), ("commit.gpgsign", "false"),
                       ("core.autocrlf", "false")):
        git("config", key, value)
    put(WITNESS_BASE)
    git("add", ".")
    git("commit", "-q", "-m", "seed")
    baseline = wb.capture(root, [TARGET])
    common = resolve_git_common_dir(root)
    measured = {"blobs": {TARGET: git_objects.write_object(common, b"blob", WITNESS_RECORDED.encode())}}
    put(WITNESS_LANDING)
    assert land_run._unrecorded_hunk_lines(root, {TARGET}, set(), {}, baseline, measured, set()) == []
    put(WITNESS_BASE)
    got = land_run._unrecorded_hunk_lines(root, {TARGET}, set(), {}, baseline, measured, set())
    assert len(got) == 1 and "omits recorded hunk" in got[0] and "def own" in got[0], got


def test_the_refusal_reason_is_a_registered_head_integrity_refusal():
    entry = reg.classify(land_run.COMMIT_SET_NOT_RECORDED_HUNKS)
    assert entry is not None and entry.kind == "refusal" and entry.denies and entry.harm
