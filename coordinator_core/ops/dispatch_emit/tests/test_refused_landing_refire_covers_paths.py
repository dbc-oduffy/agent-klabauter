"""The refire a refused landing offers covers every refused path: the emitted script's own finaliser and halt
commit run under node, and the engine-ask hook adds `add_writes` to the run's declared writes."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM
from coordinator_core.ops.dispatch_emit.tests.test_halt_names_one_refire import _SIZING, _script
from coordinator_core.win_portability import no_console_creationflags

pytestmark = pytest.mark.usefixtures("readable_bodies")

_NODE = shutil.which("node")
FOOTPRINT = [f"src/f{i}.py" for i in range(6)]
REFUSED = [*FOOTPRINT[:5], "calibration/LEDGER.md", "calibration/tests/test_ledger.py"]
UNION = [*FOOTPRINT, "calibration/LEDGER.md", "calibration/tests/test_ledger.py"]
RUN_ID = "ask-20261222T100000-aaaaaa"
REFUSAL = {"committed": False, "refused": "commit-set-not-recorded-hunks", "error": "not the recorded hunks", "paths": REFUSED}


def _run_refused_halt(monkeypatch, *, commit: dict, writes, halted_extra: dict | None = None) -> dict:
    """Run the composed script's finaliser and `_commitHaltRecord` for a commit halt; returns the halted record
    the halt commit carried (what `halted.json` holds)."""
    if _NODE is None:
        pytest.skip("node is not installed")
    finaliser = ask_compose._refire_next_action_helper_js(_SIZING)
    assert finaliser in _script(monkeypatch, "xs")
    helpers = ask_compose._halt_record_commit_fn(
        head="h", anchor="a", script_path="x.mjs", repo_root="/r", run_id=RUN_ID
    )
    halt_commit = helpers[: helpers.index(ask_compose._halt_record_no_token_fn("x.mjs"))]
    halted = {"halted": "commit", "refused": commit.get("refused"), "reason": "r", **(halted_extra or {})}
    program = "\n".join(
        [
            f"const _runId = {json.dumps(RUN_ID)}; const _sizingRel = {json.dumps(_SIZING)};",
            f"const _commit = {json.dumps(commit)}; let _writes = {json.dumps(writes)};",
            f"let _halted = {json.dumps(halted)};",
            "const _RUN_TOKEN = 't'; const _consumedReturns = {}; const _recoveryRecordDoc = {}; const _planRel = null;",
            "const _nextAction = null; const _haltRunOutcome = null; const _docPaths = []; const _testResult = null;",
            "let _record = null;",
            f"const _terminalCommitParamsLine = (p) => {{ _record = p[{json.dumps(HALTED_RECORD_PARAM)}]; return ''; }};",
            "const agent = async () => ({});",
            finaliser,
            halt_commit,
            "_commitHaltRecord().then(() => { _refireNextAction(); console.log(JSON.stringify({ record: _record, halted: _halted })); });",
        ]
    )
    done = subprocess.run(
        [_NODE, "-"], input=program, capture_output=True, text=True, timeout=30, **no_console_creationflags()
    )
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert out["record"]["next_action"] == out["halted"]["next_action"]
    return out["record"]["next_action"]


def _args(call: str) -> dict:
    return json.loads(call[call.index("args: ") + len("args: ") : -2])


@pytest.mark.spawns_process
def test_the_refire_writes_are_the_footprint_and_every_refused_path(monkeypatch):
    action = _run_refused_halt(monkeypatch, commit=REFUSAL, writes=FOOTPRINT)
    args = _args(action["call"])
    assert args["writes"] == UNION and "add_writes" not in args


@pytest.mark.spawns_process
@pytest.mark.parametrize(
    "writes,extra", [([], None), (FOOTPRINT, {"revised_at": "2026-12-23T00:00:00Z"})], ids=["no-footprint", "revised"]
)
def test_without_a_usable_footprint_the_refused_paths_travel_as_add_writes(monkeypatch, writes, extra):
    args = _args(_run_refused_halt(monkeypatch, commit=REFUSAL, writes=writes, halted_extra=extra)["call"])
    assert args["add_writes"] == REFUSED and "writes" not in args


@pytest.mark.spawns_process
@pytest.mark.parametrize(
    "commit", [{"committed": False, "refused": "since-base-overlap"}, {**REFUSAL, "committed": True}]
)
def test_a_halt_with_no_refused_paths_emits_the_footprint_call(monkeypatch, commit):
    args = _args(_run_refused_halt(monkeypatch, commit=commit, writes=FOOTPRINT)["call"])
    assert args == {"sizing": _SIZING, "writes": FOOTPRINT}


def test_the_commit_reply_schema_and_prompts_carry_the_paths_and_records_only_keys():
    props = ask_compose._COMMIT_SCHEMA["properties"]
    assert {"paths", "halt_commit", "holds", "missing_code_writes"} <= set(props)
    commit = ask_compose._commit_stage_call(head="h", anchor="a", repo_root="/r", run_id=RUN_ID)
    halt = ask_compose._halt_record_commit_fn(head="h", anchor="a", script_path="x.mjs", repo_root="/r", run_id=RUN_ID)
    assert "error, refused, paths, " in commit
    assert "halt_commit, holds, missing_code_writes, " in halt


@pytest.mark.spawns_process
def test_the_records_commit_sha_survives_the_emitted_halt_commit_stage():
    if _NODE is None:
        pytest.skip("node is not installed")
    reply = {"committed": False, "sha": None, "holds": "records", "halt_commit": {"committed": True, "sha": "abc123"}}
    stage: list = []
    ask_compose._append_halt_record_commit(stage)
    program = "\n".join(
        [
            f"const _props = {json.dumps(sorted(ask_compose._COMMIT_SCHEMA['properties']))};",
            f"const _reply = {json.dumps(reply)};",
            "const _commitHaltRecord = async () => Object.fromEntries(Object.entries(_reply).filter(([k]) => _props.includes(k)));",
            "const _halted = { halted: 'commit' }; const _RUN_TOKEN = 't'; const _commit = null; const phase = () => {};",
            "const _haltOnUsageLimit = (e) => { throw e; };",
            "(async () => { let _haltCommit = null;",
            *stage,
            "console.log(JSON.stringify(_haltCommit)); })();",
        ]
    )
    done = subprocess.run(
        [_NODE, "-"], input=program, capture_output=True, text=True, timeout=30, **no_console_creationflags()
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["halt_commit"]["sha"] == "abc123"


def test_add_writes_keeps_the_plan_writes_and_gains_the_refused_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "_spine_writes", lambda root, doc: ["src/plan.py"])
    call = {"args": {"sizing": _SIZING, "add_writes": ["src/plan.py", "docs/refused.md"]}}

    assert hook._call_writes(tmp_path, call, {"plan": "docs/plans/p.md"}) == ["src/plan.py", "docs/refused.md"]
    assert hook._call_writes(tmp_path, {"args": {"sizing": _SIZING}}, {"plan": "docs/plans/p.md"}) == []
    assert "add_writes" in hook._ARGS_KEYS


def test_add_writes_never_narrows_a_planned_run_whose_writes_are_unreadable(tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "_spine_writes", lambda root, doc: [])
    call = {"args": {"sizing": _SIZING, "add_writes": ["docs/refused.md"]}}

    assert hook._call_writes(tmp_path, call, {"plan": "docs/plans/p.md"}) == []
    assert hook._call_writes(tmp_path, call, {}) == ["docs/refused.md"]


def test_the_cli_submit_accepts_add_writes(tmp_path):
    from coordinator_core.ops import engine_ask_submit

    reply = engine_ask_submit._submit_reply({"sizing": "", "add_writes": ["docs/refused.md"], "no_such_key": 1}, tmp_path)

    named = reply["reason"].split(". Accepted:")[0]
    assert "no_such_key" in named
    assert "add_writes" not in named
