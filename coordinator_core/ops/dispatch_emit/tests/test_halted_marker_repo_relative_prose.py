"""`halted.json` names files under the repo by their relative path; other paths, kinds and commands stay as given."""

from __future__ import annotations

import json
from pathlib import Path, PureWindowsPath

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

RUN = "ask-20261223T000000-abc123"


def test_the_written_marker_names_repo_files_relative(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    record = root / RECORD_DIR_ROOT / RUN
    record.mkdir(parents=True)
    other = tmp_path / "repo-other" / "b.py"
    halted_run._write(record, {
        "status": "halted",
        "halted": f"no slices (Read {root}/state/p.md)",
        "reason": f"no such file: '{root}/scratch/a.py'; see {other}; cwd {root}",
        "next_action": {"detail": f"Read {root}/state/p.md in full", "call": f"run --file {root}/x.json"},
        "blocking_items": [{"remaining": [f"{root}/c.py:3 fails"], "evidence": f"({root}/d.py)"}],
    })

    held = json.loads((record / "halted.json").read_text(encoding="utf-8"))

    assert held["reason"] == f"no such file: 'scratch/a.py'; see {other}; cwd {root}"
    assert held["next_action"] == {"detail": "Read state/p.md in full", "call": f"run --file {root}/x.json"}
    assert held["blocking_items"] == [{"remaining": ["c.py:3 fails"], "evidence": "(d.py)"}]
    assert held["halted"] == f"no slices (Read {root}/state/p.md)"


def test_a_windows_root_is_cut_in_every_separator_form() -> None:
    root = PureWindowsPath(r"C:\dev\repo")
    text = r"C:\dev\repo\a\b.py, C:/dev/repo/a/b.py, C:\\dev\\repo\\a.py, C:\dev\repo-two\a.py"
    out = halted_run._repo_relative_prose({"reason": text}, root)
    assert out["reason"] == r"a\b.py, a/b.py, a.py, C:\dev\repo-two\a.py"
