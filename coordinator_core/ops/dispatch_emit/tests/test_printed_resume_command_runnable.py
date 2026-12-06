"""A printed resume command carries the `session_id` and `caller` the engine-ask submit requires.

Entry point: `halt_refire.host_native_call`, the renderer every printed resume command passes through.
"""

from __future__ import annotations

import json

from coordinator_core.ops.dispatch_emit import halt_refire

_CALL = 'Workflow({name: "coordinator:engine-ask", args: {"sizing": "s.yaml", "resume_run_id": "r1"}})'


def _args(printed: str) -> dict:
    return json.loads(printed.split("'", 1)[1].rsplit("'", 1)[0])


def test_a_workflow_less_host_prints_a_submit_carrying_session_and_caller():
    args = _args(halt_refire.host_native_call(_CALL, "codex", session_id="sess-1"))
    assert args["session_id"] == "sess-1"
    assert args["caller"] == "codex-em"
    assert args["resume_run_id"] == "r1"


def test_a_claude_host_prints_the_workflow_call_unchanged():
    assert halt_refire.host_native_call(_CALL, "claude", session_id="sess-1") == _CALL
    assert halt_refire.host_native_call(_CALL, None) == _CALL


def test_no_known_session_prints_the_caller_alone():
    args = _args(halt_refire.host_native_call(_CALL, "codex"))
    assert "session_id" not in args
    assert args["caller"] == "codex-em"
