"""The launcher's own judge gives every question of the storage root table the engine's answer. Commands are question
text; nothing runs them."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

import pytest

from coordinator_core.bash_guards.tests.test_destructive_rm_storage_roots import World, world  # noqa: F401 -- fixture
from coordinator_core.warm.door.tests.test_work_loss_without_verdict import selftest  # noqa: F401 -- fixture
from coordinator_core.warm.tests import storage_root_forms as forms
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.warm_tier]


@pytest.mark.parametrize("files, rows", [pytest.param(files, rows, id=name) for name, files, rows in forms.CASES
                                         if os.name != "nt" or not name.startswith("links")] + [
    pytest.param(forms.CASES[0][1], forms.FIND_ROWS, id="deleting finds")])
def test_the_door_and_the_shared_table(selftest, world: World, files: Dict[str, str], rows: List[forms.Row]) -> None:  # noqa: F811
    w = world(files)
    wrong = []
    for command, expected in rows:
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": w + "/elsewhere",
                   "tool_input": {"command": command.replace("{w}", w)}}
        proc = subprocess.run([str(selftest), "--native-guard"], input=json.dumps(payload).encode(), capture_output=True,
                              timeout=60, **no_console_creationflags())
        answer = proc.stdout.decode("utf-8", "replace").splitlines()
        if answer[:1] != ["1" if expected == forms.REFUSED else "0"]:
            wrong.append((command, expected, answer))
    assert wrong == []


@pytest.mark.skipif(not (sys.platform.startswith("linux") and shutil.which("bwrap")), reason="needs its own Linux mounts")
def test_a_mount_table_of_more_than_a_megabyte_is_read(selftest, world: World) -> None:  # noqa: F811
    """trap: with no table each path counts as one on a network: links are not followed, a folder that is gone is a root."""
    _name, files, rows = next(case for case in forms.CASES if case[0] == "links: a root registered through one")
    w = world(files)
    deep = Path(w, "elsewhere")
    while len(str(deep)) < 3600:
        deep /= "d" * 200
    deep.mkdir(parents=True)
    asked = Path(w, "asked")
    asked.mkdir()
    for n, (command, _expected) in enumerate(rows):
        (asked / f"{n:03d}").write_text(json.dumps({
            "hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": w + "/elsewhere",
            "tool_input": {"command": command.replace("{w}", w)}}), encoding="utf-8")
    script = f"wc -c < /proc/self/mountinfo; for q in '{asked}'/*; do /judge --native-guard < \"$q\" | head -n 1; done"
    # One sandbox for all questions: its mounts take seconds.
    proc = subprocess.run(
        ["bwrap", "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib", "--symlink",
         "usr/lib64", "/lib64", "--proc", "/proc", "--ro-bind", str(selftest), "/judge", "--bind", w, w,
         *["--bind", str(deep), str(deep)] * 160, "sh", "-c", script], capture_output=True, text=True, timeout=60)
    if proc.returncode:
        pytest.skip("no mounts for an ordinary user here: " + proc.stderr[-200:])
    size, *answers = proc.stdout.splitlines()
    assert int(size) > 1 << 20
    assert answers == ["1" if expected == forms.REFUSED else "0" for _command, expected in rows]
