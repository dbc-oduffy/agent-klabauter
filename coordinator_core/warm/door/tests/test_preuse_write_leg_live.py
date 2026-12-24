"""`--when-applies=preuse-write-dispatch` through the door image: in-scope writes start the command.

Uses the `test_when_applies` harness. On Windows it runs the built door.exe, so it passes only on an
image built from the current door_core.c.
"""

from __future__ import annotations

import json

import pytest

from coordinator_core.warm.door.tests.test_production_leg_rules_parity import _IN_SCOPE
from coordinator_core.warm.door.tests.test_when_applies import built, run  # noqa: F401 -- fixtures

pytestmark = [pytest.mark.spawns_process, pytest.mark.warm_tier]

_LEG = "preuse-write-dispatch"


def _edit(path: str) -> bytes:
    return json.dumps(
        {"hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {"file_path": path}}
    ).encode()


@pytest.mark.parametrize("path", _IN_SCOPE)
@pytest.mark.parametrize("separator", ["/", "\\"], ids=["forward", "backslash"])
def test_an_in_scope_write_starts_the_command(run, path, separator):
    payload = _edit("C:" + path.replace("/", separator))
    _, started, _ = run(payload, legs=_LEG)
    assert started == payload


@pytest.mark.parametrize("path", ["C:/r/src/x.txt", "C:\\r\\src\\x.py"])
def test_an_out_of_scope_write_starts_nothing(run, path):
    proc, started, _ = run(_edit(path), legs=_LEG)
    assert started is None
    assert proc.returncode == 0 and proc.stdout == b""


def test_a_write_inside_a_registered_external_workspace_starts_the_command(run, tmp_path):
    # trap: not under tmp_path, whose own folder names can put both paths in another leg's scope
    root = "C:/ext/vendor"
    registry = tmp_path / "settings-home" / "machine-local" / "registry.toml"
    registry.parent.mkdir(parents=True)
    registry.write_text(f"[external_workspaces.v]\npath = '{root}'\n", encoding="utf-8")
    inside, outside = _edit(f"{root}/x.txt"), _edit("C:/ext/other/x.txt")
    assert run(inside, legs=_LEG)[1] == inside
    assert run(outside, legs=_LEG)[1] is None


def test_a_registry_table_named_with_an_escape_starts_the_command(run, tmp_path):
    registry = tmp_path / "settings-home" / "machine-local" / "registry.toml"
    registry.parent.mkdir(parents=True)
    registry.write_text('["external\\u005fworkspaces".v]\npath = "/nowhere/else"\n', encoding="utf-8")
    payload = _edit("C:/ext/x.txt")
    assert run(payload, legs=_LEG)[1] == payload
