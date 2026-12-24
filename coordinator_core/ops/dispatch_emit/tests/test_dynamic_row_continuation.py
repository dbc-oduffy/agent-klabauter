"""A row of the composed ask script that stops at its context ceiling is continued by a fresh executor, as a static
plan's row is. Runs the script's own row launcher, prompt and `_runRow` in node with a scripted agent."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit, script_minify, script_rename
from coordinator_core.ops.dispatch_emit.executor_economy import MAX_CONTINUATIONS
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.subagent_sandbox.provision_report import resolve_plugin_root
from coordinator_core.win_portability import no_console_creationflags

_REPO_ROOT = Path(__file__).resolve().parents[4]
_PLUGIN_ROOT = resolve_plugin_root()

#: `_RXn = /.../flags` as the composed script declares its shared patterns.
_HOISTED_REGEX = re.compile(r"\b(_RX\d+) = (/(?:\\.|\[(?:\\.|[^\]\\])*\]|[^/\\\[\n])+/[a-z]*)")

_HARNESS = r"""
const _hoisted = new Proxy({}, { has: (_t, k) => typeof k === 'string' && /^_((?!RX)[A-Z]{2}\d+|SCH)$/.test(k), get: () => '' });
with (_hoisted) { (async () => {
%(patterns)s
  const _incompleteChunks = [], _blockedChunks = [], _unansweredBriefs = [], _stoppedBy = [],
    _notStarted = [], _verifications = [], _landed = {};
  const _gateOwed = {}, _chunkReason = {}, _planHeld = {}, _stoppedText = {};
  let _halted = null, _execLaunched = 0;
  const _rowPlan = {}, _rows = {}, _groups = {};
  const _haltedPlans = new Set(), _haltedPlanReasons = new Map();
  const _ROW_VERIFY_SCHEMA = {}, _gate = { arm: 's' };
  const _agentHead = () => '';
  const _execRetryNull = async (_id, call) => call();
  const replies = %(replies)s, calls = [];
  const agent = async (prompt, opts) => {
    calls.push({ prompt, label: opts.label });
    return opts.label.startsWith('work:C1') ? (replies.shift() ?? 'DONE: a.py') : 'DONE: b.py';
  };
  const _groupRun = (r) => agent('group', { label: 'work:' + r.id });
  const log = () => {};
  const _manifest = { rows: %(rows)s };
%(helper)s
%(row_prompt)s
%(launch)s
  for (const r of _manifest.rows) _launchRow(r);
  await Promise.all(Object.values(_rows));
  console.log(JSON.stringify({ calls, incomplete: _incompleteChunks, notStarted: _notStarted, halted: _halted }));
})().catch((e) => { console.error(e); process.exit(3); }); }
"""


@pytest.fixture(scope="module")
def script() -> str:
    assert _PLUGIN_ROOT, "plugin root did not resolve at import; plan-blitz.mjs is unreachable"
    mp = pytest.MonkeyPatch()
    mp.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)
    mp.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    mp.setattr(ask_compose._prompt_fragments, "HOIST_ENABLED", False)
    # The harness finds the launcher by its source spelling.
    mp.setattr(ask_compose, "_alias_code_idioms", lambda script: script)
    mp.setattr(script_rename, "shorten_identifiers", lambda script, _reserved: script)
    mp.setattr(script_minify, "minify_code", lambda script, _protected: script)
    try:
        return ask_compose.compose_ask_script(
            repo_root=str(_REPO_ROOT), prompt="probe ask", sizing_rel=None, run_id="ask-probe-000000",
            session_id="probe", **REVIEW_KW,
        )
    finally:
        mp.undo()


def _between(script: str, start: str, end: str) -> str:
    at = script.index(start)
    return script[at:script.index(end, at)]


def _run(script: str, replies: list, **row) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    base = {"brief_path": "b.md", "agent_type": "coordinator:executor", "model": "sonnet"}
    program = _HARNESS % {
        "patterns": "\n".join(f"  const {name} = {regex};" for name, regex in _HOISTED_REGEX.findall(script)),
        "helper": emit._run_row_helper_js(),
        "row_prompt": _between(script, "const _rowPrompt = ", "const _groups = {};"),
        "launch": _between(script, "const _launchRow = (r) => {", "const _checkpointWaves = "),
        "replies": json.dumps(replies),
        "rows": json.dumps([
            {**base, "id": "C1", "writes": ["a.py"], "deps": [], **row},
            {**base, "id": "C2", "writes": ["b.py"], "deps": ["C1"]},
        ]),
    }
    out = subprocess.run(
        [node, "-"], input=program, capture_output=True, text=True, encoding="utf-8", timeout=60,
        **no_console_creationflags(),
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _checkpoint(n: int) -> str:
    return f"CHECKPOINT: state/side/C1/C1.checkpoint-{n}.md"


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_checkpointed_row_is_continued_and_releases_its_dependents(script):
    out = _run(script, [_checkpoint(1), "DONE: a.py"])
    assert [c["label"] for c in out["calls"]] == ["work:C1", "work:C1#cont1", "work:C2"]
    first, second, _ = (c["prompt"] for c in out["calls"])
    assert "Continue from" not in first and "agent_leg_remote" in first
    assert "Continue from state/side/C1/C1.checkpoint-1.md;" in second
    assert "write the next checkpoint at state/side/C1/C1.checkpoint-2.md" in second
    assert "b.md" in second
    assert "agent_leg_remote" not in second  # a placed continuation would run the brief from its start
    assert out["incomplete"] == [] and out["halted"] is None


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_row_that_only_checkpoints_stops_at_the_continuation_cap(script):
    out = _run(script, [_checkpoint(n) for n in range(1, 9)])
    assert [c["label"] for c in out["calls"]] == ["work:C1", *(f"work:C1#cont{n}" for n in range(1, MAX_CONTINUATIONS + 1))]
    assert "C1" in out["incomplete"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_grouped_row_is_not_continued(script):
    """Its reply is the group's one shared reply: running it again would return the same checkpoint."""
    out = _run(script, [_checkpoint(1), "DONE: a.py"], group="g1")
    assert [c["label"] for c in out["calls"]] == ["work:C1"]
    assert "C1" in out["incomplete"]
