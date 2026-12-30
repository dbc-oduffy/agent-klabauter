"""A halt commit that lands a delivery note names each file the note claims as shipped and HEAD does not hold."""

from __future__ import annotations

import subprocess

import pytest

from coordinator_core.git import git_state
from coordinator_core.ops.dispatch_emit import halt_note_claims, land_run_halt
from coordinator_core.ops.dispatch_emit.ask_contract import delivery_note_rel
from coordinator_core.ops.dispatch_emit.halt_commit_contents import left_out_from_message
from coordinator_core.ops.dispatch_emit.tests import test_halt_commit_states_contents as states
from coordinator_core.ops.dispatch_emit.tests import test_land_run_halt_record as halt
from coordinator_core.ops.dispatch_emit.tests import test_terminal_commit_halted_record as record
from coordinator_core.ops.dispatch_emit.tests.test_halt_commit_states_contents import halt_repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_land_run_halt_record import frozen_marker_head  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import repo  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

LOST, LOOSE, GONE = "pkg/lost.py", "pkg/loose.py", "pkg/old.py"
CLAIMS = f"# Delivery\n\n## What shipped\n\n- `{LOST}`: new\n- `{LOOSE}`: new\n- Deleted `{GONE}`\n- `helper()` in `seed.txt`\n\n## Verdict\n\nmet\n"


def _put(root, rel: str, text: str) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text, encoding="utf-8")


def _section(text: str) -> str:
    return text.partition(halt_note_claims.HEADING)[2].partition("\n## ")[0]


def test_the_record_commit_names_missing_files_and_not_a_claimed_deletion(repo):  # noqa: F811
    note = delivery_note_rel(record.RUN)
    record._write_record(repo, record.RUN)
    _put(repo, note, CLAIMS)
    _put(repo, LOOSE, "x = 1\n")

    out = record._call(repo)

    assert out["committed"] is True, out
    landed = halt._git(repo, "show", f"{out['sha']}:{note}")
    assert f"`{LOST}`: no such file on disk" in _section(landed) and f"`{LOOSE}`: untracked on disk" in _section(landed)
    assert GONE not in _section(landed) and "seed.txt" not in _section(landed)
    left = left_out_from_message(halt._git(repo, "log", "-1", "--format=%B", out["sha"]))
    assert set(left) == {LOST, LOOSE} and all(land_run_halt._resend_blocker(why) is None for why in left.values()), left
    assert (repo / LOOSE).is_file()


def test_a_note_whose_files_are_all_in_head_is_left_alone(repo):  # noqa: F811
    note = delivery_note_rel(record.RUN)
    record._write_record(repo, record.RUN)
    _put(repo, "pkg/kept.py", "x = 1\n")
    halt._git(repo, "add", "pkg/kept.py")
    halt._git(repo, "commit", "-q", "-m", "kept")
    text = "# Delivery\n\n## What shipped\n\n- `pkg/kept.py`\n"
    _put(repo, note, text)

    out = record._call(repo)

    assert halt._git(repo, "show", f"{out['sha']}:{note}") == text
    assert "Left-Out:" not in halt._git(repo, "log", "-1", "--format=%B", out["sha"])


def test_the_record_lands_when_the_claim_check_fails(repo, monkeypatch):  # noqa: F811
    record._write_record(repo, record.RUN)
    _put(repo, delivery_note_rel(record.RUN), CLAIMS)

    def broken(*_a, **_k):
        raise RuntimeError("no claims today")

    monkeypatch.setattr(halt_note_claims, "_missing", broken)
    assert record._call(repo)["committed"] is True


def _noted_run(root) -> str:
    note = delivery_note_rel(halt.RUN)
    states._declare(root, {"C1": [states.A1, note]})
    _put(root, note, f"# Delivery\n\n## What shipped\n\n- `{states.A1}`\n- `{LOST}`\n")
    return note


def test_a_file_the_same_landing_carries_is_not_named(halt_repo):  # noqa: F811
    note = _noted_run(halt_repo)

    out = halt._call(halt_repo, states.BLOCKED)

    assert out["landed_code_writes"] == [states.A1], out
    section = _section(states._head_text(halt_repo, note))
    assert LOST in section and states.A1 not in section


def test_a_code_commit_that_fails_after_the_note_corrects_the_note(halt_repo, monkeypatch):  # noqa: F811
    note = _noted_run(halt_repo)
    real = land_run_halt._commit_deferred

    def no_code(root, message, paths, deleted, supplied):
        return (None, "disk full") if states.A1 in paths else real(root, message, paths, deleted, supplied)

    monkeypatch.setattr(land_run_halt, "_commit_deferred", no_code)
    halt._call(halt_repo, states.BLOCKED)

    assert f"`{states.A1}`: withheld: disk full" in _section(states._head_text(halt_repo, note))


def test_head_is_read_once_without_a_spawn_and_a_second_pass_changes_nothing(repo, monkeypatch):  # noqa: F811
    note = delivery_note_rel(record.RUN)
    _put(repo, note, "# Delivery\n\n## What shipped\n\n" + "".join(f"- `pkg/d{i}/f{i}.py`\n" for i in range(40)))
    reads: list = []
    real = git_state.read_tree_spine
    monkeypatch.setattr(git_state, "read_tree_spine", lambda *a, **k: reads.append(1) or real(*a, **k))

    def no_spawn(*a, **_k):
        raise AssertionError(f"spawned {a}")

    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    named, rewritten = halt_note_claims.settle(repo, note, landing=[note])
    assert len(named) == 40 and rewritten and len(reads) == 1
    before = (repo / note).read_bytes()
    assert halt_note_claims.settle(repo, note, landing=[note]) == (named, False)
    assert (repo / note).read_bytes() == before


def test_the_section_goes_once_everything_landed(repo):  # noqa: F811
    note = delivery_note_rel(record.RUN)
    text = f"# Delivery\n\nRun: x\n\n## What shipped\n\n- `{LOST}`\n"
    _put(repo, note, text)
    assert halt_note_claims.settle(repo, note, landing=[note])[1] is True
    assert halt_note_claims.settle(repo, note, landing=[note, LOST]) == ({}, True)
    assert (repo / note).read_text(encoding="utf-8") == text
