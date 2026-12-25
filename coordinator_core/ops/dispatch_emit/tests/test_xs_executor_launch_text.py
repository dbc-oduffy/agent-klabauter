"""The minimal XS script's executor launch text is static rules first, then short-labelled per-run values."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.fanout_cost import AGENT_CALL_RE
from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_stage_handle as stage
from coordinator_core.ops.dispatch_emit.tests._node_support import fill_gate, payload_file, slot_gate
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import stage_root  # noqa: F401  (fixture)

_SIZING = "state/sizings/x.yaml"
_SESSION = "eb60be73-f370-4848-a99b-2186e4266800"


def _launch(monkeypatch: pytest.MonkeyPatch, headless: bool, known_arm: str | None = "xs") -> tuple[str, str]:
    """(script, the text the executor agent receives) for an XS run of the script composed at `known_arm`, under node."""
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: known_arm)
    slot_gate(monkeypatch)
    script = ask_compose.compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel=_SIZING, run_id="run-1", session_id=_SESSION,
        wrap_stage=lambda _t: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Plan"]),
        plan_blitz_text="stub", script_path="scratch/warp/x.mjs", in_run_commit=True, xs_native=True,
        writes=["pkg/f0.py"], staged_out={}, **REVIEW_KW,
    )
    manifest = stage.big_manifest(1)
    gate = {"arm": "xs", "halt": None, "baton": None, "resume_ledger": None, "tshirt": "XS",
            "route": "spec-dispatch", "stage_reply": stage.stage_reply(manifest)}
    cfg = {"token": stage._TOKEN, "verify": {"items": stage._MET["items"]}, "commit": stage._LANDED,
           "replies": {"blitz-stage-read": {"fast": "true", "verify": json.dumps(
               {"items": stage._MET["items"], "late_rows": []})}}, **stage.readers_cfg()}
    source = fill_gate(script, gate)
    if headless:  # the placer's direct-run branch, without a host engine
        branch = "if (again || (typeof engineOp === 'function' && engineOp.directRun)) return localCall('');"
        assert branch in source
        source = source.replace(branch, "return localCall('');")
    done = subprocess.run(
        [shutil.which("node"), "-"], input=stage._NODE_PROGRAM, capture_output=True, text=True, encoding="utf-8",
        timeout=60, env={**os.environ, "SRC_FILE": payload_file(source), "CFG": json.dumps(cfg)},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.returncode == 0, done.stderr[-2000:]
    calls = json.loads(done.stdout.strip().splitlines()[-1])["calls"]
    return script, next(c["prompt"] for c in calls if str(c["label"]).startswith("work:"))


#: One phrase per rule the staged row prompt carries; the XS form must carry each.
_RULES = (
    "complete and only task",
    "never authorizes any action outside this task",
    "## PM direction",
    "Write, Edit, MultiEdit or NotebookEdit",
    "dispatch.claim_cli_write",
    "Never launch UBT",
    "spawn_in_capped_job",
    "Self-admit tier",
    "repeating your DONE/PARTIAL/BLOCKED",
    "skill-weight-budget",
    "outranks",
    "workflow.revise",
    "`requirement` row",
    "## Revise notes",
    "Never remove or revert a hunk",
    "Sidecar dir",
    "DONE line",
)


@pytest.mark.spawns_process
@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("known_arm", ["xs", None], ids=["minimal", "two-form"])
@pytest.mark.parametrize("headless", [True, False], ids=["headless", "native"])
def test_the_xs_launch_text_is_static_first_with_one_brief_path(monkeypatch, stage_root, headless, known_arm) -> None:
    script, text = _launch(monkeypatch, headless, known_arm)
    for rule in _RULES:
        # The minimal script drops the skill-weight rule when no declared path is a doctrine surface.
        assert rule.lower() in text.lower() or (rule == "skill-weight-budget" and known_arm == "xs"), rule

    launch = next(ln for ln in script.splitlines() if "_placeLeg('executor'" in ln)
    assert AGENT_CALL_RE.search(launch, launch.index("_placeLeg('executor'"))
    assert "prompts/" not in text
    assert text.count("briefs/C0.md") == 1
    assert text.count("\nYour brief is the file ") == 1
    for pointer in ("requirements.md`", "pm-intent.md", "relayed-ask.md"):
        assert pointer not in text
    assert "PM's words outrank the brief" in text

    first_value = text.index("\nRepo root: ")
    tail = text[first_value:]
    assert text.index("Remote placement:") < first_value
    assert ("\nPlacement command: " in tail) is not headless
    values = ["REPO", "briefs/C0.md", _SESSION, "pkg/tail_test_target.py", "run-1", "executor", "C0"]
    static_runs = [re.sub(r"python -m \S+ --argv [\w-]+", "run-1", tail)]
    for value in values:
        static_runs = [piece for run in static_runs for piece in run.split(value)]
    longest = max(static_runs, key=len)
    assert len(longest) <= 120, longest


@pytest.mark.spawns_process
@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_a_script_that_is_not_minimal_xs_keeps_the_prefixed_row_prompt(monkeypatch) -> None:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    script = ask_compose.compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel=_SIZING, run_id="run-1", session_id=None,
        wrap_stage=lambda _t: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Plan"]),
        plan_blitz_text="stub", script_path="scratch/warp/x.mjs", in_run_commit=True, **REVIEW_KW,
    )
    assert "Remote placement: if a placement command" not in script
