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
from coordinator_core.ops.dispatch_emit.fanout_cost import GROUP_MEMBER_RESULT_JS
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
  const _agentHead = () => '', _agentRead = () => '', _agentDefsClause = () => '', _briefPrecedenceTail = '', _writes = [];
  const _execRetryNull = async (_id, call) => call();
  const replies = %(replies)s, calls = [];
  const agent = async (prompt, opts) => {
    calls.push({ prompt, label: opts.label });
    if (opts.label === 'work:C2') return 'DONE: b.py';
    return (Array.isArray(replies) ? replies.shift() : replies[opts.label]) ?? 'DONE: a.py';
  };
  const log = () => {};
  const _runId = 'probe', _planRel = %(plan)s;
  const engineOp = async () => ({ cancelled: calls.length >= %(cancel_after)s, error: 'stopped' });
  const _manifest = { rows: %(rows)s };
%(helper)s
%(member_result)s
%(row_prompt)s
%(launch)s
  for (const r of _manifest.rows) _launchRow(r);
  await Promise.all(Object.values(_rows));
  console.log(JSON.stringify({ calls, incomplete: _incompleteChunks, notStarted: _notStarted, halted: _halted, reasons: _chunkReason }));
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


def _run(script: str, replies: list | dict, members: tuple | list = (), plan: str | None = None, cancel_after: int = 10**6, **row) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    base = {"brief_path": "b.md", "agent_type": "coordinator:executor", "model": "sonnet"}
    program = _HARNESS % {
        "patterns": "\n".join(f"  const {name} = {regex};" for name, regex in _HOISTED_REGEX.findall(script)),
        "helper": emit._run_row_helper_js(),
        "row_prompt": _between(script, "const _rowPrompt = ", "const _groups = {};")
        + _between(script, "function _groupPrompt(g)", "function _keptRun("),
        "member_result": GROUP_MEMBER_RESULT_JS,
        "launch": _between(script, "const _launchRow = (r) => {", "const _checkpointWaves = "),
        "replies": json.dumps(replies),
        "plan": json.dumps(plan),
        "cancel_after": cancel_after,
        "rows": json.dumps([
            {**base, "id": "C1", "writes": ["a.py"], "deps": [], **row},
            *({**base, "id": m, "writes": [f"{m}.py"], "deps": [], **row} for m in members),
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
    return f"CHECKPOINT: .coordinator-local/workflow-sidecars/emit/side/C1/C1.checkpoint-{n}.md"


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_checkpointed_row_is_continued_and_releases_its_dependents(script):
    out = _run(script, [_checkpoint(1), "DONE: a.py"])
    assert [c["label"] for c in out["calls"]] == ["work:C1", "work:C1#cont1", "work:C2"]
    first, second, _ = (c["prompt"] for c in out["calls"])
    assert "Continue from" not in first and "agent_leg_remote" in first
    assert "Continue from .coordinator-local/workflow-sidecars/emit/side/C1/C1.checkpoint-1.md;" in second
    assert "write the next checkpoint at .coordinator-local/workflow-sidecars/emit/side/C1/C1.checkpoint-2.md" in second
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
@pytest.mark.parametrize("line", ["C1: CHECKPOINT {p}", "**C1**: CHECKPOINT: `{p}`"])
def test_a_group_member_that_checkpoints_is_continued_by_an_executor_of_its_own(script, line):
    """The group's agent stops once for all its members: the finished one stays done, the other goes on alone."""
    reply = "C3: DONE c.py\n" + line.format(p=".coordinator-local/workflow-sidecars/emit/side/C1/C1.checkpoint-1.md")
    out = _run(script, [reply, "DONE: a.py"], members=["C3"], group="g1")
    assert [c["label"] for c in out["calls"]] == ["work:g1", "work:C1#cont1", "work:C2"]
    group, own, _ = (c["prompt"] for c in out["calls"])
    assert "`<ID>: CHECKPOINT <that path>`" in group
    assert "Continue from .coordinator-local/workflow-sidecars/emit/side/C1/C1.checkpoint-1.md;" in own and "=== Assignment" not in own
    assert out["incomplete"] == [] and out["halted"] is None


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_every_unfinished_group_member_is_continued(script):
    reply = "C1: CHECKPOINT .coordinator-local/workflow-sidecars/emit/side/C1/C1.checkpoint-1.md\nC3: CHECKPOINT .coordinator-local/workflow-sidecars/emit/side/C3/C3.checkpoint-1.md"
    out = _run(script, [reply], members=["C3"], group="g1")
    assert sorted(c["label"] for c in out["calls"]) == ["work:C1#cont1", "work:C2", "work:C3#cont1", "work:g1"]
    assert out["incomplete"] == []


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_partial_group_member_is_not_continued(script):
    out = _run(script, ["C1: PARTIAL half of a.py\nC3: DONE c.py"], members=["C3"], group="g1")
    assert [c["label"] for c in out["calls"]] == ["work:g1"]
    assert "C1" in out["incomplete"] and "C3" not in out["incomplete"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_bare_checkpoint_continues_only_the_member_its_path_names(script):
    """The other member gave no line, so it is asked again for its lost reply, as before."""
    # By label: which of the two later calls starts first differs between engines.
    replies = {
        "work:g1": "CHECKPOINT: .coordinator-local/workflow-sidecars/emit/side/C1/C1.checkpoint-1.md",
        "lost-reply-reask:C3": "PARTIAL: not started",
    }
    out = _run(script, replies, members=["C3"], group="g1")
    labels = [c["label"] for c in out["calls"]]
    assert labels[0] == "work:g1" and {"lost-reply-reask:C3", "work:C1#cont1"} <= set(labels)
    assert "work:C3#cont1" not in labels
    assert "C3" in out["incomplete"] and "C1" not in out["incomplete"]


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("said", [
    "please continue", ".coordinator-local/workflow-sidecars/emit/side/C2/C2.checkpoint-1.md", ".coordinator-local/workflow-sidecars/emit/side/C1/C2.checkpoint-1.md",
    ".coordinator-local/workflow-sidecars/emit/side/C1/C1.checkpoint-0.md", ".coordinator-local/workflow-sidecars/emit/side/C1/notes.md", ".coordinator-local/workflow-sidecars/emit/other-plan/C1/C1.checkpoint-1.md",
    "state/unrelated/side/C1/C1.checkpoint-1.md", "elsewhere/.coordinator-local/workflow-sidecars/emit/side/C1/C1.checkpoint-1.md",
    ".coordinator-local/workflow-sidecars/emit/side/C1/C1.checkpoint-1.md.backup", ".coordinator-local/workflow-sidecars/emit/side/C1/C1.checkpoint-1.md/x",
])
def test_a_checkpoint_that_is_not_the_rows_own_is_never_continued(script, said):
    out = _run(script, [f"CHECKPOINT: {said}"], plan="docs/plans/2026-12/side.md")
    assert [c["label"] for c in out["calls"]] == ["work:C1"]
    assert "C1" in out["incomplete"] and "not a new one of row C1" in out["reasons"]["C1"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_the_same_checkpoint_twice_stops_the_row(script):
    out = _run(script, [_checkpoint(1), _checkpoint(1)])
    assert [c["label"] for c in out["calls"]] == ["work:C1", "work:C1#cont1"]
    assert "C1" in out["incomplete"]


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("said, read", [
    ("CHECKPOINT: `.coordinator-local/workflow-sidecars/emit/side/C1/C1.checkpoint-1.md`.", ".coordinator-local/workflow-sidecars/emit/side/C1/C1.checkpoint-1.md"),
    ("CHECKPOINT: C:\\repo\\.coordinator-local\\workflow-sidecars\\emit\\side\\C1\\C1.checkpoint-1.md",
     ".coordinator-local/workflow-sidecars/emit/side/C1/C1.checkpoint-1.md"),
    ("CHECKPOINT: .coordinator-local/workflow-sidecars/emit/side/C1/C1.checkpoint-4.md", ".coordinator-local/workflow-sidecars/emit/side/C1/C1.checkpoint-4.md"),
])
def test_the_rows_own_checkpoint_is_read_however_it_is_written(script, said, read):
    """An earlier run of the plan can have left checkpoints 1 to 3; the next one asked for is then 5."""
    out = _run(script, [said, "DONE: a.py"], plan="docs/plans/2026-12/side.md")
    assert [c["label"] for c in out["calls"]] == ["work:C1", "work:C1#cont1", "work:C2"]
    prompt = out["calls"][1]["prompt"]
    number = int(read[-4])
    assert f"Continue from {read};" in prompt and f"C1.checkpoint-{number + 1}.md and reply" in prompt


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("reply", [_checkpoint(1), "finished, no status line", ""])
def test_nothing_is_asked_again_after_a_cancel(script, reply):
    out = _run(script, [reply], cancel_after=1)
    assert [c["label"] for c in out["calls"]] == ["work:C1"]
    assert "C1" in out["incomplete"] and str(out["halted"]).startswith("cancelled: ")
