"""The clean overlay builds HEAD plus exactly a run's pinned hunks for a hunk-adopted path and fails closed
(never worktree bytes) when a pin cannot be matched or applied."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import run_add_writes
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.win_portability import no_console_creationflags

RUN = "run-hunk-pins-1"
PATH = "pkg/mod.py"
BASE = "".join(f"line{i}\n" for i in range(1, 21))


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True,
        capture_output=True, **no_console_creationflags(),
    )


@pytest.fixture
def world(tmp_path):
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    git_setup.run(["git", "init", "-q", str(root)], check=True, **no_console_creationflags())
    (root / PATH).write_bytes(BASE.encode())
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _edit(root: Path, replacements: dict) -> None:
    lines = BASE.splitlines(keepends=True)
    for n, text in replacements.items():
        lines[n - 1] = text
    (root / PATH).write_bytes("".join(lines).encode())


def _live(root: Path) -> list:
    out = subprocess.run(
        ["git", "diff", "-U0", "--no-color", "HEAD", "--", PATH], cwd=root, capture_output=True, text=True,
        **no_console_creationflags(),
    ).stdout
    return run_add_writes.live_hunks(out)


def _pin(root: Path, run_id: str, hunk: dict, *, whole: bool = False) -> None:
    rdir = record_dir(root, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    keys = ("header", "old_start", "old_len", "new_start", "new_len", "sha")
    line = {"chunk": "C", "path": PATH, "reason": "r", "at": "t"}
    if not whole:
        line["hunks"] = [{k: hunk[k] for k in keys}]
    with (rdir / run_add_writes.ADD_WRITES_FILE).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line) + "\n")


def test_pinned_path_is_head_plus_exactly_the_pinned_hunk_and_the_worktree_is_untouched(world):
    _edit(world, {3: "own3\n", 15: "foreign15\n"})
    before = (world / PATH).read_bytes()
    own = next(h for h in _live(world) if h["old_start"] == 3)
    _pin(world, RUN, own)

    got = cov.pinned_overrides(world, RUN)

    expected = BASE.replace("line3\n", "own3\n").encode()
    assert got == {PATH: expected}
    assert (world / PATH).read_bytes() == before


def test_a_foreign_hunk_above_that_shifts_the_new_side_after_admission_still_matches_by_head_range(world):
    _edit(world, {15: "own15\n"})
    own = _live(world)[0]
    _pin(world, RUN, own)
    lines = BASE.splitlines(keepends=True)
    lines[14] = "own15\n"
    lines[2:3] = ["foreign3a\n", "foreign3b\n", "foreign3c\n"]
    (world / PATH).write_bytes("".join(lines).encode())

    got = cov.pinned_overrides(world, RUN)

    assert got == {PATH: BASE.replace("line15\n", "own15\n").encode()}


def test_a_pure_insertion_and_a_deletion_hunk_apply_in_head_coordinates(world):
    lines = BASE.splitlines(keepends=True)
    del lines[9]
    lines.insert(4, "inserted\n")
    (world / PATH).write_bytes("".join(lines).encode())
    for hunk in _live(world):
        _pin(world, RUN, hunk)

    assert cov.pinned_overrides(world, RUN)[PATH] == "".join(lines).encode()


def test_an_unmatched_pin_fails_closed_naming_path_and_hunk(world):
    _edit(world, {3: "own3\n"})
    own = _live(world)[0]
    _pin(world, RUN, own)
    _edit(world, {3: "someone-else-changed-it\n"})

    with pytest.raises(cov.HunkPinError) as raised:
        cov.pinned_overrides(world, RUN)

    assert PATH in str(raised.value) and own["header"] in str(raised.value)
    assert isinstance(raised.value, cov.ExportError)


def test_a_pinned_path_head_lacks_fails_closed(world):
    _edit(world, {3: "own3\n"})
    own = _live(world)[0]
    _git(world, "rm", "-q", "--cached", PATH)
    _git(world, "commit", "-q", "-m", "untrack")
    _pin(world, RUN, own)

    with pytest.raises(cov.HunkPinError):
        cov.pinned_overrides(world, RUN)


def test_a_whole_path_admission_is_not_hunk_scoped(world):
    _edit(world, {3: "own3\n", 15: "foreign15\n"})
    own = next(h for h in _live(world) if h["old_start"] == 3)
    _pin(world, RUN, own)
    _pin(world, RUN, own, whole=True)

    assert cov.pinned_overrides(world, RUN) == {}


def test_no_pins_leaves_the_own_delta_untouched(world, monkeypatch):
    monkeypatch.setattr(cov, "_own_delta_from_index", lambda *_a: (["a.py"], {"a.py": b"x"}, {}))

    assert cov.own_delta_detail(world, RUN, ["a.py"]) == (["a.py"], {"a.py": b"x"}, {})


def test_pinned_bytes_win_over_a_worktree_bytes_override_and_the_path_joins_the_delta(world, monkeypatch):
    _edit(world, {3: "own3\n", 15: "foreign15\n"})
    worktree = (world / PATH).read_bytes()
    own = next(h for h in _live(world) if h["old_start"] == 3)
    _pin(world, RUN, own)
    monkeypatch.setattr(cov, "_own_delta_from_index", lambda *_a: (["seed.py"], {PATH: worktree}, {}))

    paths, overrides, _ = cov.own_delta_detail(world, RUN, ["seed.py"])

    assert PATH in paths and "seed.py" in paths
    assert overrides[PATH] == BASE.replace("line3\n", "own3\n").encode() != worktree


def test_an_unapplicable_pin_fails_the_own_delta_even_when_the_base_early_returns(world, monkeypatch):
    _edit(world, {3: "own3\n"})
    _pin(world, RUN, _live(world)[0])
    _edit(world, {3: "changed\n"})
    monkeypatch.setattr(cov, "_own_delta_from_index", lambda *_a: ([], {}, {}))

    with pytest.raises(cov.HunkPinError):
        cov.own_delta(world, RUN, [])
