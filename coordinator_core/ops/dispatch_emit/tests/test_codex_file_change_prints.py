"""A codex row's apply_patch writes (`file_change` events, never a PostToolUse hook) print as the run's own."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.git import checkpoint_hunks as ch
from coordinator_core.git.tests.test_checkpoint_hunks_spawns import MSG, _repo
from coordinator_core.ops.dispatch_emit import hand_edit_record, run_write_prints
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "runC"


def _stream(path: Path, *changed: str, status: str = "completed") -> Path:
    events = [{"type": "item.completed", "item": {"type": "file_change", "status": status,
                                                  "changes": [{"path": p, "kind": "update"} for p in changed]}},
              {"type": "item.completed", "item": {"type": "agent_message", "text": "x"}}, "not json"]
    path.write_text("\n".join(e if isinstance(e, str) else json.dumps(e) for e in events), encoding="utf-8")
    return path


def test_codex_write_without_print_is_withheld_and_with_print_is_own(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    reasons: dict[str, str] = {}
    _, withheld = ch.checkpoint_own_blobs(root, RUN, ["f.txt"], MSG, reasons)
    assert withheld == ["f.txt"] and reasons["f.txt"] == ch.NO_PRINT_REASON

    # str(Path) is already the host's native absolute form (backslashes on Windows); rewriting "/" to "\\" on
    # posix yields a non-absolute string that is not a path under the tree.
    stream = _stream(tmp_path / "stdout.jsonl", str(root / "f.txt"), str(tmp_path / "outside.txt"))
    assert run_write_prints.record_codex_writes(root, RUN, stream) == ["f.txt"]
    reasons.clear()
    ch.checkpoint_own_blobs(root, RUN, ["f.txt"], MSG, reasons)
    assert reasons.get("f.txt") != ch.NO_PRINT_REASON


def test_only_completed_file_changes_in_the_tree_are_printed(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    stream = _stream(tmp_path / "stdout.jsonl", str(root / "f.txt"), status="in_progress")
    assert run_write_prints.record_codex_writes(root, RUN, stream) == []
    assert run_write_prints.read(root, RUN) is None
    assert run_write_prints.record_codex_writes(root, RUN, tmp_path / "absent.jsonl") == []


@pytest.mark.parametrize("kinds, recorded", [(("update",), False), (("delete",), True), (("delete", "add"), False)])
def test_a_missing_file_is_the_runs_deletion_only_when_codex_deleted_it(tmp_path: Path, kinds: tuple, recorded: bool) -> None:
    root = _repo(tmp_path)
    changes = [{"path": str(root / "f.txt"), "kind": kind} for kind in kinds]
    stream = tmp_path / "stdout.jsonl"
    stream.write_text(
        json.dumps({"item": {"type": "file_change", "status": "completed", "changes": changes}}), encoding="utf-8",
    )
    (root / "f.txt").unlink()

    run_write_prints.record_codex_writes(root, RUN, stream)

    assert hand_edit_record.deleted_paths(record_dir(root, RUN)) == ({"f.txt"} if recorded else set())
