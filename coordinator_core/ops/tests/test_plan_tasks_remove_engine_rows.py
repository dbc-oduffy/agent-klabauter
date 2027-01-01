"""`_remove_tasks` drops refused-free rows from the spine all-or-nothing."""

from __future__ import annotations

import subprocess
from pathlib import Path

import coordinator_core.ops.plan_tasks_mutate as ptm
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

_ROWS = """\
- id: C1
  title: First chunk   # keep this comment
  change_kind: script-edit
  surface: a.py
  queue_scope: project
  deferred: false
  body: |
    first
- id: W1
  title: Widen
  change_kind: script-edit
  surface: b.py
  queue_scope: project
  deferred: false
  body: |
    Engine-written by workflow.revise on run r to widen its footprint.
- id: W2
  title: Widen two
  change_kind: script-edit
  surface: c.py
  queue_scope: project
  deferred: false
  body: |
    Engine-written by workflow.revise on run r to widen its footprint.
"""

_DEP = _ROWS + """\
- id: C9
  title: Needs W1
  change_kind: script-edit
  surface: d.py
  queue_scope: project
  deferred: false
  depends_on:
  - chunk: W1
    gate_kind: output-consumption-runtime
  body: |
    nine
"""


def _plan(tmp_path: Path, rows: str, *, crlf: bool = False) -> Path:
    text = f"---\ntitle: T\nstatus: draft\n---\n\n# T\n\n## Tasks\n\n```yaml plan-tasks\n{rows}```\n"
    git_setup.run(
        ["git", "init", "-b", "main"], cwd=tmp_path, capture_output=True, check=True, **no_console_creationflags()
    )
    path = tmp_path / "docs" / "plans" / "p.md"
    path.parent.mkdir(parents=True)
    path.write_bytes((text.replace("\n", "\r\n") if crlf else text).encode())
    return path


def _remove(tmp_path: Path, path: Path, ids: list, refuse=lambda row: None) -> dict:
    return ptm._remove_tasks(str(path), ids, tmp_path, tmp_path / ".git", refuse=refuse)


def _engine(row: dict):
    return None if str(row.get("body", "")).startswith("Engine-written") else "not engine-written"


def test_removes_one_row_and_keeps_other_rows_bytes(tmp_path):
    path = _plan(tmp_path, _ROWS)
    reply = _remove(tmp_path, path, ["W1"], _engine)
    assert reply["exit_code"] == 0 and reply["applied"] is True
    after = path.read_text(encoding="utf-8")
    assert "id: W1" not in after
    assert "title: First chunk   # keep this comment" in after
    head, rest = _ROWS.split("- id: W1")
    expected = head + "- id: W2" + rest.split("- id: W2")[1]
    assert f"```yaml plan-tasks\n{expected}```" in after


def test_refuse_aborts_byte_identically(tmp_path):
    path = _plan(tmp_path, _ROWS)
    before = path.read_bytes()
    reply = _remove(tmp_path, path, ["C1"], _engine)
    assert reply["exit_code"] == 1 and "C1" in reply["error"] and "not engine-written" in reply["error"]
    assert path.read_bytes() == before


def test_absent_id_aborts(tmp_path):
    path = _plan(tmp_path, _ROWS)
    before = path.read_bytes()
    reply = _remove(tmp_path, path, ["W7"])
    assert reply["exit_code"] == 1 and "W7" in reply["error"]
    assert path.read_bytes() == before


def test_dependent_row_aborts_naming_the_removed_id(tmp_path):
    path = _plan(tmp_path, _DEP)
    before = path.read_bytes()
    reply = _remove(tmp_path, path, ["W1"], _engine)
    assert reply["exit_code"] == 1 and "C9" in reply["error"] and "W1" in reply["error"]
    assert path.read_bytes() == before


def test_one_refused_id_removes_neither(tmp_path):
    path = _plan(tmp_path, _ROWS)
    before = path.read_bytes()
    reply = _remove(tmp_path, path, ["W1", "C1"], _engine)
    assert reply["exit_code"] == 1
    assert path.read_bytes() == before


def test_crlf_plan_keeps_its_newlines(tmp_path):
    path = _plan(tmp_path, _ROWS, crlf=True)
    reply = _remove(tmp_path, path, ["W2"], _engine)
    assert reply["exit_code"] == 0
    raw = path.read_bytes()
    assert b"id: W2" not in raw
    assert raw.count(b"\r\n") == raw.count(b"\n")


def test_emptying_the_spine_is_refused(tmp_path):
    path = _plan(tmp_path, "- id: W1" + _ROWS.split("- id: W1")[1].split("- id: W2")[0])
    before = path.read_bytes()
    reply = _remove(tmp_path, path, ["W1"])
    assert reply["exit_code"] == 1 and "no rows" in reply["error"]
    assert path.read_bytes() == before
