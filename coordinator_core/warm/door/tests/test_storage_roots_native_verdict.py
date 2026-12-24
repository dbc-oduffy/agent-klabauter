"""The launcher's own judge gives every question of the storage root table the engine's answer. Commands are question
text; nothing runs them."""

from __future__ import annotations

import json
import os
import subprocess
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
