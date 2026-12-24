"""The launcher's own judge gives every question of the ssh table the engine's answer, in the same words. Commands are
question text; nothing runs them."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.remote_rm_target import remote_refusal
from coordinator_core.warm.door.tests.test_work_loss_without_verdict import selftest  # noqa: F401 -- fixture
from coordinator_core.warm.tests import remote_delete_forms as forms
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.warm_tier]


@pytest.mark.parametrize("registry", [forms.REGISTRY, ""], ids=["lists", "no lists"])
def test_the_door_and_the_shared_table(
    selftest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry: str  # noqa: F811
) -> None:
    (tmp_path / "registry.local.toml").write_text(registry, encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))
    monkeypatch.delenv("COORDINATOR_ALLOW_RM", raising=False)
    wrong = []
    for command, expected in forms.ROWS:
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(tmp_path), "tool_input": {"command": command}}
        proc = subprocess.run([str(selftest), "--native-guard"], input=json.dumps(payload).encode(), capture_output=True,
                              timeout=60, **no_console_creationflags())
        answer = proc.stdout.decode("utf-8", "replace").replace("\r", "")
        said = remote_refusal(command)
        assert not registry or bool(said) == (expected == forms.REFUSED), command
        if answer[:1] != ("1" if said else "0") or (said and said not in answer):
            wrong.append((command, said, answer[:300]))
    assert wrong == []
