"""hook-run answers a cut-off engine submission with what could not be checked."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.hooks.production_leg_ledger import RECORDED_DIVERGENCES

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

HOOK_RUN = Path(__file__).resolve().parents[1] / "hook-run.py"
ROOT = HOOK_RUN.parents[2]
MARKER = "could not read this Workflow submission"

#: Runs hook-run.py against this checkout's engine (an unstamped tree is not otherwise resolvable),
#: without asking a warm engine back.
_LAUNCHER = """
import runpy, sys
hook_run, root = sys.argv[1], sys.argv[2]
sys.path[:0] = [root, root + "/coordinator/bin", root + "/coordinator/bin/lib"]
import cc_invoke
from coordinator_core.ipc import allow_unstamped_dispatch_under_pytest
allow_unstamped_dispatch_under_pytest()
cc_invoke.require_dispatch_engine_on_path = lambda: root
main = runpy.run_path(hook_run)["main"]
main.__globals__["_ask_for_the_engine_back"] = lambda: None
sys.exit(main(["hook-run", "--stdin-hook", "hooks.dispatch_event"]))
"""


def _run(stdin: "str | bytes", cwd: Path) -> str:
    done = subprocess.run(
        [sys.executable, "-c", _LAUNCHER, str(HOOK_RUN), str(ROOT)],
        input=stdin.encode("utf-8") if isinstance(stdin, str) else stdin,
        cwd=str(cwd),
        capture_output=True,
        timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    return done.stdout.decode("utf-8").strip()


def _payload(name: str, tool: str = "Workflow", event: str = "PreToolUse") -> str:
    return json.dumps(
        {
            "hook_event_name": event,
            "session_id": "cut-probe",
            "tool_name": tool,
            "tool_input": {"name": name, "args": {"ask": "do the thing"}},
        }
    )


def _cut(body: str, after: str) -> str:
    return body[: body.index(after) + len(after)]


@pytest.mark.parametrize("name", ["coordinator:engine-ask", "bug-blitz"])
def test_cut_submission_is_reported_and_not_denied(name: str, tmp_path: Path) -> None:
    out = json.loads(_run(_cut(_payload(name), name), tmp_path))
    hso = out["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse"
    assert MARKER in hso["additionalContext"]
    assert "permissionDecision" not in hso
    recorded = next(r for r in RECORDED_DIVERGENCES if r.leg == "preuse-workflow-dispatch")
    assert hso["additionalContext"] == recorded.native_only


def test_a_cut_inside_a_multibyte_character_is_still_reported(tmp_path: Path) -> None:
    body = _cut(_payload("bug-blitz"), "bug-blitz").encode("utf-8") + "\u2014".encode("utf-8")[:1]
    assert MARKER in _run(body, tmp_path)


@pytest.mark.parametrize(
    "stdin",
    [
        _cut(_payload("coordinator:other"), "coordinator:other"),
        _cut(_payload("coordinator:engine-ask", tool="Bash"), "engine-ask"),
        _cut(_payload("coordinator:engine-ask", event="PostToolUse"), "engine-ask"),
        "",
        "{}",
        json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Nope", "note": '"Workflow" name: "engine-ask"'}),
    ],
    ids=["other-workflow", "not-workflow", "not-pretooluse", "empty", "valid-empty", "valid-json"],
)
def test_other_input_answers_as_before(stdin: str, tmp_path: Path) -> None:
    assert _run(stdin, tmp_path) == "{}"
