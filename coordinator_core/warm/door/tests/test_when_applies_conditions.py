"""`--when-applies=@<file> -- <command>` through a door built from this tree.

The fixture holds a conditions file and the calls it must, or need not, start the command for.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.warm_tier]

_DOOR_DIR = Path(__file__).resolve().parents[1]
_FIXTURE = json.loads(
    (Path(__file__).resolve().parents[4] / "coordinator/bin/tests/fixtures/when_applies_conditions/cases.json")
    .read_text(encoding="utf-8")
)
_CASES = _FIXTURE["cases"]


@pytest.fixture(scope="module")
def door(tmp_path_factory) -> Path:
    cc = shutil.which("clang") or shutil.which("cc")
    if cc is None:
        pytest.skip("no C compiler")
    out = tmp_path_factory.mktemp("door")
    if os.name == "nt":
        image = out / "hook-run.exe"
        flags = [str(_DOOR_DIR / "door.c"), "-ladvapi32", "-lshell32", "-luser32"]
    else:
        image = out / "hook-run"
        flags = ["-std=c11", f'-DPYTHON_BIN="{sys.executable}"', str(_DOOR_DIR / "door_posix.c")]
    built = subprocess.run(
        [cc, "-O1", "-o", str(image), *flags, str(_DOOR_DIR / "door_core.c")],
        capture_output=True, text=True, timeout=300, **no_console_creationflags(),
    )
    assert built.returncode == 0, built.stderr
    return image


def _fill(value, root: str):
    if isinstance(value, str):
        return value.replace("{root}", root)
    if isinstance(value, dict):
        return {k: _fill(v, root) for k, v in value.items()}
    if isinstance(value, list):
        return [_fill(v, root) for v in value]
    return value


def _start(door: Path, tmp_path: Path, case: dict, conditions=None) -> bool:
    """Runs `case` and reports whether the command started."""
    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    for name in case.get("dirs", []):
        (root / name).mkdir(parents=True, exist_ok=True)
    for name, text in case.get("files", {}).items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8", newline="\n")
    cond = tmp_path / "conditions.json"
    if conditions is None:
        conditions = json.dumps(_FIXTURE["conditions"])
    cond.write_text(conditions, encoding="utf-8")
    fill = lambda v: _fill(v, root.as_posix())
    payload = fill(case["payload"])
    if case.get("cwd") is not None:
        payload["cwd"] = fill(case["cwd"])
    env = dict(os.environ)
    env.pop("CLAUDE_PROJECT_DIR", None)
    if case.get("project_dir") is not None:
        env["CLAUDE_PROJECT_DIR"] = fill(case["project_dir"])
    proc = subprocess.run(
        [str(door), "--stdin-hook", f"--when-applies=@{cond}", "--", sys.executable, "-c", "print('STARTED')"],
        input=json.dumps(payload).encode(), capture_output=True, env=env, timeout=60,
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() in (b"", b"STARTED"), proc.stdout
    return proc.stdout.strip() == b"STARTED"


def test_fixture_holds_every_case():
    assert len(_CASES) == 23


@pytest.mark.parametrize("case", _CASES, ids=[c["name"] for c in _CASES])
def test_case(door, tmp_path, case):
    assert _start(door, tmp_path, case) is case["must_start"]


_QUIET = {
    "project_dir": "{root}", "cwd": "{root}",
    "payload": {"tool_name": "Bash", "tool_input": {"command": "ls"}},
}
_ROWS = [{"tools": ["Bash"], "root_files": ["*.marker"], "command_text": ["zzz"]}]


def _with(**changes) -> str:
    return json.dumps([{**_ROWS[0], **changes}])


def test_the_doubt_baseline_is_skipped(door, tmp_path):
    assert not _start(door, tmp_path, _QUIET, json.dumps(_ROWS))


@pytest.mark.parametrize(
    "conditions",
    [
        "", "{}", "[]", "[{", json.dumps(_ROWS) + "x",
        _with(unknown_rule=["a"]), _with(tools="Bash"), _with(tools=["Edit"]), _with(tools=["B*h"]),
        _with(root_files=["../x"]), _with(root_files=["a?"]), _with(root_files=[]), _with(always=1),
        _with(root_text=[{"file": "a"}]), _with(command_text=["é"]),
        json.dumps([*_ROWS, {"tools": ["Edit"], "newer_rule": True}]),
    ],
    ids=lambda c: c[-60:] or "empty",
)
def test_doubtful_conditions_start(door, tmp_path, conditions):
    assert _start(door, tmp_path, _QUIET, conditions)


@pytest.mark.parametrize(
    "changes",
    [
        {"project_dir": None, "cwd": None},
        {"project_dir": "relative"},
        {"project_dir": "{root}/gone"},
        {"payload": {"tool_name": "Bash", "tool_input": {}}},
        {"payload": {"tool_input": {"command": "ls"}}},
    ],
    ids=["no-root", "relative-root", "missing-folder", "no-command", "no-tool-name"],
)
def test_doubtful_call_starts(door, tmp_path, changes):
    assert _start(door, tmp_path, {**_QUIET, **changes}, json.dumps(_ROWS))


def test_missing_conditions_file_starts(door, tmp_path):
    proc = subprocess.run(
        [str(door), f"--when-applies=@{tmp_path / 'gone.json'}", "--", sys.executable, "-c", "print('STARTED')"],
        input=b'{"tool_name":"Bash"}', capture_output=True, timeout=60, **no_console_creationflags(),
    )
    assert proc.stdout.strip() == b"STARTED"


def test_file_matched_in_a_parent_folder_starts(door, tmp_path):
    (tmp_path / "x.marker").write_text("")
    assert _start(door, tmp_path, _QUIET, json.dumps(_ROWS))
