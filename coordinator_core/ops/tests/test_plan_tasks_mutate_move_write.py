"""`_move_write` moves one write between two rows in one locked, all-or-nothing plan write."""

from __future__ import annotations

from pathlib import Path

import coordinator_core.ops.plan_tasks_mutate as ptm

_ROWS = """\
- id: C1
  title: First chunk   # keep this comment
  change_kind: script-edit
  surface: a.py
  writes:
  - a.py
  - x/moved.py
  - a2.py
  queue_scope: project
  deferred: false
  body: |
    first
- id: C2
  title: Second chunk
  change_kind: script-edit
  surface: b.py
  writes:
  - b.py
  queue_scope: project
  deferred: false
  body: |
    second
- id: W1
  title: Widen
  change_kind: script-edit
  surface: x/only.py
  writes:
  - x/only.py
  queue_scope: project
  deferred: false
  body: |
    Engine-written.
- id: C9
  title: Needs W1
  change_kind: script-edit
  surface: d.py
  writes:
  - d.py
  queue_scope: project
  deferred: false
  depends_on:
  - chunk: W1
    gate_kind: output-consumption-runtime
  body: |
    nine
"""

_NONE = lambda src, dst: None  # noqa: E731


def _plan(tmp_path: Path, rows: str = _ROWS, *, crlf: bool = False) -> Path:
    text = f"---\ntitle: T\nstatus: draft\n---\n\n# T\n\n## Tasks\n\n```yaml plan-tasks\n{rows}```\n"
    (tmp_path / ".git").mkdir()
    path = tmp_path / "docs" / "plans" / "p.md"
    path.parent.mkdir(parents=True)
    path.write_bytes((text.replace("\n", "\r\n") if crlf else text).encode())
    return path


def _move(tmp_path, path, p, frm, to, *, drop=False, refuse=_NONE):
    return ptm._move_write(str(path), p, frm, to, tmp_path, tmp_path / ".git", drop_emptied=drop, refuse=refuse)


def test_moves_path_keeps_sibling_order_and_other_rows_bytes(tmp_path):
    path = _plan(tmp_path)
    before = path.read_text()
    reply = _move(tmp_path, path, "x\\moved.py", "C1", "C2")
    assert reply["exit_code"] == 0 and reply["applied"] is True and reply["removed_row"] is False
    after = path.read_text()
    assert "  - a.py\n  - a2.py\n" in after
    assert "  - b.py\n  - x/moved.py\n" in after
    assert after.count("x/moved.py") == 1
    assert "title: First chunk   # keep this comment" in after
    assert after[after.index("- id: W1"):] == before[before.index("- id: W1"):]


def test_surface_follows_first_remaining_write(tmp_path):
    path = _plan(tmp_path)
    assert _move(tmp_path, path, "a.py", "C1", "C2")["applied"] is True
    assert "surface: x/moved.py" in path.read_text()


def test_emptied_row_removed_only_when_drop_emptied(tmp_path):
    path = _plan(tmp_path)
    keep = _move(tmp_path, path, "x/only.py", "W1", "C2", drop=False)
    assert keep["removed_row"] is False and "- id: W1" in path.read_text()
    assert "writes: []" in path.read_text()


def test_drop_emptied_removes_row(tmp_path):
    rows = _ROWS.replace("  depends_on:\n  - chunk: W1\n    gate_kind: output-consumption-runtime\n", "")
    path = _plan(tmp_path, rows)
    reply = _move(tmp_path, path, "x/only.py", "W1", "C2", drop=True)
    assert reply["exit_code"] == 0, reply
    assert reply["removed_row"] is True
    assert "- id: W1" not in path.read_text()


def test_depended_on_emptied_row_leaves_plan_identical(tmp_path):
    path = _plan(tmp_path)
    before = path.read_bytes()
    reply = _move(tmp_path, path, "x/only.py", "W1", "C2", drop=True)
    assert reply["exit_code"] == 1 and "C9" in reply["error"] and "W1" in reply["error"]
    assert path.read_bytes() == before


def test_missing_and_repeated_id_leave_plan_identical(tmp_path):
    path = _plan(tmp_path)
    before = path.read_bytes()
    for frm, to in (("C1", "NOPE"), ("NOPE", "C2"), ("C1", "C1")):
        assert _move(tmp_path, path, "a.py", frm, to)["exit_code"] == 1
    assert path.read_bytes() == before


def test_refuse_reason_leaves_plan_identical_and_sees_both_rows(tmp_path):
    path = _plan(tmp_path)
    before = path.read_bytes()
    seen = []

    def refuse(src, dst):
        seen.append((src["id"], dst["id"]))
        return "closed"

    reply = _move(tmp_path, path, "a.py", "C1", "C2", refuse=refuse)
    assert reply["exit_code"] == 1 and "closed" in reply["error"] and reply["error"].startswith("move-write: ")
    assert seen == [("C1", "C2")] and path.read_bytes() == before


def test_repeat_is_noop_success(tmp_path):
    path = _plan(tmp_path)
    assert _move(tmp_path, path, "a.py", "C1", "C2")["applied"] is True
    after = path.read_bytes()
    reply = _move(tmp_path, path, "a.py", "C1", "C2")
    assert reply["exit_code"] == 0 and reply["applied"] is False
    assert path.read_bytes() == after


def test_target_without_writes_aborts(tmp_path):
    rows = _ROWS.replace("  writes:\n  - b.py\n", "")
    path = _plan(tmp_path, rows)
    before = path.read_bytes()
    reply = _move(tmp_path, path, "a.py", "C1", "C2")
    assert reply["exit_code"] == 1 and "writes" in reply["error"]
    assert path.read_bytes() == before


def test_crlf_kept(tmp_path):
    path = _plan(tmp_path, crlf=True)
    assert _move(tmp_path, path, "a.py", "C1", "C2")["applied"] is True
    data = path.read_bytes()
    assert b"\r\n" in data and b"\n" not in data.replace(b"\r\n", b"")
