"""The unregistered native handoff reaches a real checked launch. Only Popen is replaced."""
import json
import os
import time
from pathlib import Path

from coordinator_core.ask_spool.tests.test_native_handoff_watch import _tick
from coordinator_core.hooks.tests.test_handoff_start import (
    SID, ask_contract, private, ready, repo,  # noqa: F401
)
from coordinator_core.ops.dispatch_emit import handoff_start, run_token
from coordinator_core.ops.workflow_fire import fire, fire_owner_index

_REAL_FIRE = fire.fire_workflow


def test_unregistered_workflow_reaches_the_checked_process_once(repo, ready, monkeypatch):
    pointer = Path(os.environ["COORDINATOR_SETTINGS_HOME"]) / "machine-local" / ".coordinator-content-root"
    pointer.parent.mkdir(parents=True, exist_ok=True)
    (repo / "coordinator").mkdir(exist_ok=True)
    pointer.write_text(str(repo), encoding="utf-8")
    original = repo / ask_contract.RUN_DIR_ROOT / f"{ready}.workflow.mjs"
    source = original.read_bytes()
    registry = fire._registry_dir(str(repo))
    registry.mkdir(parents=True, exist_ok=True)
    assert not (registry / "inputs").exists()
    if fire_owner_index.supports_coverage():
        assert fire_owner_index.ensure_bootstrapped(registry)
        assert fire_owner_index.is_complete(registry)
    seen = []

    class Finished:
        pid = 98765432

        def poll(self):
            return 0

    def at_spawn(command, **kwargs):
        if "-p" not in command:
            raise OSError("only the workflow driver is simulated")
        snapshot, = original.parent.glob(".checked-fire-*.workflow.mjs")
        parameters, = registry.rglob("*.start-args.json")
        if os.name != "nt":
            assert parameters.stat().st_mode & 0o077 == 0
        seen.append((snapshot, parameters, json.loads(parameters.read_bytes()), command))
        return Finished()

    monkeypatch.setattr(fire, "fire_workflow", _REAL_FIRE)
    monkeypatch.setattr(fire.subprocess, "Popen", at_spawn)
    now = time.time()
    _tick(monkeypatch, now + 902)
    if fire_owner_index.supports_coverage():
        assert fire_owner_index.is_complete(registry)
    _tick(monkeypatch, now + 1910)
    state = handoff_start.recovery(ask_contract.record_dir(repo, ready))
    assert len(seen) == 1, state.get("fire_failed")
    snapshot, parameters, args, command = seen[0]
    prompt = command[command.index("-p") + 1]
    assert snapshot.read_bytes() == source
    assert parameters.name == f"{state['fired']}.start-args.json"
    assert args["repoRoot"] == repo.as_posix()
    assert args["runToken"] and args["runToken"] == run_token.escrowed(repo, ready)
    assert all(repr(path.as_posix()) in prompt for path in (snapshot, parameters, original))
    assert "dispatch.land_run" in prompt and "args" in prompt
    record = json.loads((registry / f"{state['fired']}.json").read_bytes())
    assert record["notify_to"] == SID and record["execution_started"]
    assert args["runToken"] not in json.dumps([command, record])
    assert args["runToken"].encode() not in source
    assert not parameters.exists()
