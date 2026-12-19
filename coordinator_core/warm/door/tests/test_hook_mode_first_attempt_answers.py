"""The built POSIX door in hook mode never answers a submit with empty stdout when the warm engine answers late.

The engine accepts the call and holds it past the submit read deadline. The door then answers the deny the engine-ask
stub never runs behind: `coordinator: SPOOLED as <16-hex>` when the fail-open spool write landed, `coordinator: NOT
SPOOLED` when nothing was spooled, inside the harness hook timeout in both cases.
"""

from __future__ import annotations

import json
import os
import re
import time

import pytest

from coordinator_core.warm.door.tests.test_hook_mode_spools_submit import (  # noqa: F401 -- fixtures and helpers
    _ASK,
    _SILENT_COLD,
    _blocked_spool,
    _make_socket_dir,
    _make_stub_engine_root,
    _payload,
    _repo,
    _run,
    _socket_path_for,
    _spool_files,
    door,
    runtime_base,
)
from coordinator_core.warm.tests.test_door_read_deadline_posix import _WedgedServer

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
    pytest.mark.warm_tier,
    pytest.mark.skipif(os.name == "nt", reason="door_posix is a macOS/Linux binary"),
]

#: The harness kills a hook at this many seconds (`submit_engine_ask._CALLER_BUDGET_S`); the door answers before it.
_HOOK_TIMEOUT_S = 12.0


def _late_engine_run(door, tmp_path, runtime_base, repo, payload, op=_ASK):
    root = _make_stub_engine_root(tmp_path)
    sock = _socket_path_for(runtime_base, root)
    _make_socket_dir(sock)
    server = _WedgedServer(sock)
    started = time.monotonic()
    try:
        proc = _run(door, root, runtime_base, repo, payload, op=op)
    finally:
        server.close()
    return proc, time.monotonic() - started


def test_a_late_engine_answer_is_a_spooled_deny_never_empty_stdout(door, tmp_path, runtime_base):
    repo = _repo(tmp_path)
    payload = _payload(repo)
    proc, elapsed = _late_engine_run(door, tmp_path, runtime_base, repo, payload)

    assert proc.stdout.strip(), proc.stderr
    assert proc.returncode == 0
    assert elapsed < _HOOK_TIMEOUT_S
    hso = json.loads(proc.stdout.decode("utf-8"))["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    match = re.match(r"coordinator: SPOOLED as ([0-9a-f]{16})", hso["permissionDecisionReason"])
    assert match, hso
    assert [p.name for p in _spool_files(repo)] == [match.group(1) + ".json"]


def test_a_late_engine_with_no_spool_write_is_a_not_spooled_deny_never_empty_stdout(door, tmp_path, runtime_base):
    repo = _repo(tmp_path)
    _blocked_spool(repo)
    proc, elapsed = _late_engine_run(door, tmp_path, runtime_base, repo, _payload(repo))

    assert proc.stdout.strip(), proc.stderr
    assert proc.returncode == 0
    assert elapsed < _HOOK_TIMEOUT_S
    hso = json.loads(proc.stdout.decode("utf-8"))["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert hso["permissionDecisionReason"].startswith("coordinator: NOT SPOOLED")
    assert not (repo / ".coordinator-local").is_dir()


def test_another_op_on_a_late_engine_is_not_denied_as_a_submit(door, tmp_path, runtime_base):
    """The other side of the decision: the deny belongs to the submit op alone."""
    repo = _repo(tmp_path)
    proc, _ = _late_engine_run(door, tmp_path, runtime_base, repo, _payload(repo), op="hooks.preuse_bash_dispatch")

    assert proc.returncode == 0
    assert b"permissionDecision\":\"deny" not in proc.stdout
    assert _spool_files(repo) == []
