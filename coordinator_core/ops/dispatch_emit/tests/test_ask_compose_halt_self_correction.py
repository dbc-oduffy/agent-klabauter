"""The composed ask script closes the run's own review gaps in-run before the review_blocked halt."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.self_correction import HALT_FIX_LABEL, HALT_REVERIFY_LABEL
from coordinator_core.win_portability import no_console_creationflags

from .test_ask_compose import _JUDGE_KW, _compose

_SIZING = "state/sizings/x.yaml"
_OWN = "pkg/mod.py"
_OWN_TEST = "pkg/tests/test_mod.py"
_OWNED = f"{_OWN_TEST}::test_a"
_FOREIGN = "other/tests/test_peer.py::test_b"


def test_review_recovery_sits_between_the_review_wave_and_the_blocked_halt():
    # The composed script is minified, so compare with whitespace removed.
    script = re.sub(r"\s+", "", _compose(**_JUDGE_KW))
    assert ask_compose._review_blocked_halt_js(None).startswith("  const _reviewBlockedHalt = async () => {")
    halt = "const_reviewBlockedHalt=async()=>{"

    recover_at = script.index("const_reviewRecover=async")
    assert script.index("phase('Reviewwave')") < recover_at < script.index(halt)
    assert script.index("await_reviewRecover();") < script.index(halt)
    assert f"label:'{HALT_FIX_LABEL}'" in script and f"label:'{HALT_REVERIFY_LABEL}'" in script
    assert "for(letattempt=1;!_halted;attempt++)" in script
    assert "attempt<=__CAP__" not in script


def _recover(**kw) -> str:
    return ask_compose._review_recover_js(
        head="H", anchor="A", session_tail="", record_dir="state/warp/r1", run_id="r1", **kw
    )


def _opts(js: str, label: str) -> str:
    """The option object of the `agent(...)` call carrying `label`."""
    at = js.index(f"label: '{label}'")
    return js[at : js.index("schema:", at)]


def test_halt_reverify_runs_on_the_haiku_test_runner_and_halt_fix_stays_on_the_executor():
    js = _recover()
    reverify, fix = _opts(js, HALT_REVERIFY_LABEL), _opts(js, HALT_FIX_LABEL)
    assert "agentType: 'coordinator:test-runner'" in reverify and "model: 'haiku'" in reverify
    assert "agentType: 'coordinator:executor'" in fix and "model: 'sonnet'" in fix


def test_halt_reverify_carries_the_test_runner_clause_and_keeps_its_type_on_a_bare_host():
    from coordinator_core.ops.dispatch_emit import emit

    clause = emit._test_runner_clause("REPO")
    assert clause.replace("'", "\\'") in _recover(repo_root="REPO")
    bare = _opts(_recover(agent_type_host=emit._AGENT_TYPE_HOST_DEGRADED), HALT_REVERIFY_LABEL)
    assert "agentType: 'coordinator:test-runner'" in bare and "general-purpose" not in bare
    assert "model: 'haiku'" in bare


def test_halt_reverify_leg_carries_the_run_id_so_the_mirror_holds_the_runs_untracked_writes():
    js = _recover(run_base_sha="b" * 40)
    prompt = js[js.index("Halt re-verify leg (review).") : js.index(f"label: '{HALT_REVERIFY_LABEL}'")]
    assert "--run-id r1" in prompt.split(" -- ", 1)[0]


def test_halt_reverify_names_the_one_engine_test_command_and_no_rerun_loop():
    js = _recover()
    prompt = js[js.index("Halt re-verify leg (review).") : js.index(f"label: '{HALT_REVERIFY_LABEL}'")]
    prompt = prompt.split("Sidecar dir (yours", 1)[0]
    assert prompt.count("coordinator_core.ops.test_leg_remote") == 1
    assert "coordinator_core.ops.test_leg_run" not in prompt
    assert "halt-reverify-tests.json" in prompt
    for word in ("alone", "background", "sleep", "poll"):
        assert word not in prompt.lower()


_HARNESS = """
const log = () => {};
const _USAGE_LIMIT_RE = /quota/i;
const _haltOnUsageLimit = (e) => { throw e; };
const _usageHalted = (e) => { if (!_USAGE_LIMIT_RE.test(String((e && e.message) ?? e))) return false; _haltOnUsageLimit(e); return true; };
let _halted = null; let _emFollowups = [];
const _runId = 'r1';
const _sizingRel = %(sizing)s, _planRel = 'p.md';
const _gate = { arm: %(arm)s };
const _reviewReused = false;
const _manifest = { review_declared_paths: [%(own)s], ledger_item_ids: ['R1'] };
let _reviewWave = %(wave)s;
let _reviewReverify = %(reverify)s;
const _calls = [];
const _script = %(replies)s;
const agent = async (prompt, opts) => {
  _calls.push({ label: opts.label, prompt });
  const queue = _script[opts.label] || [];
  const next = queue.shift();
  return next === undefined ? null : next;
};
%(refire)s
(async () => {
%(recover)s
%(halt)s
_refireNextAction();
console.log(JSON.stringify({ halted: _halted, calls: _calls, reverify: _reviewReverify, foreign: _foreignReds, wave: _reviewWave }));
})();
"""


def _drive(*, reverify, replies, wave=None, arm="s", own=(_OWN, _OWN_TEST)) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    program = _HARNESS % {
        "sizing": json.dumps(_SIZING),
        "arm": json.dumps(arm),
        "own": ", ".join(json.dumps(p) for p in own),
        "wave": json.dumps(wave or []),
        "reverify": json.dumps(reverify),
        "replies": json.dumps(replies),
        "refire": ask_compose._refire_next_action_helper_js(_SIZING),
        "recover": ask_compose._review_recover_js(
            head="H", anchor="A", session_tail="", record_dir="state/warp/r1", run_id="r1"
        ),
        "halt": ask_compose._review_blocked_halt_js(_SIZING),
    }
    proc = subprocess.run(
        [node, "-"], input=program, capture_output=True, text=True, timeout=60, **no_console_creationflags()
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _red(*ids, **kw) -> dict:
    rec = {
        "status_after": "fail",
        "failing": list(ids),
        "failing_detail": [{"node_id": i, "message": f"AssertionError in {i}\nsecond"} for i in ids],
        "pre_existing": [],
        "reverted": [],
        "tests_run": 3,
    }
    rec.update(kw)
    return rec


def _green() -> dict:
    return _red(status_after="pass")


def _done(*paths) -> dict:
    return {"status": "DONE", "paths": list(paths), "reason": "ok", "needs_paths": []}


def _labels(out) -> list[str]:
    return [c["label"] for c in out["calls"]]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_owned_red_fixed_on_attempt_one_runs_no_halt():
    out = _drive(
        reverify=_red(_OWNED),
        replies={HALT_FIX_LABEL: [_done(_OWN)], HALT_REVERIFY_LABEL: [{"test": _green(), "slices": []}]},
    )

    assert _labels(out) == [HALT_FIX_LABEL, HALT_REVERIFY_LABEL]
    assert out["halted"] is None
    assert _OWNED in out["calls"][0]["prompt"] and "AssertionError in" in out["calls"][0]["prompt"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_fix_that_swaps_the_gap_each_leg_continues_while_progressing_then_holds_on_no_progress():
    swap = [{"test": _red(f"{_OWN_TEST}::test_{n}"), "slices": []} for n in "bcc"]
    out = _drive(
        reverify=_red(_OWNED),
        replies={HALT_FIX_LABEL: [_done(_OWN)] * 3, HALT_REVERIFY_LABEL: swap},
    )

    assert _labels(out).count(HALT_FIX_LABEL) == 3
    assert out["halted"]["halted"] == "review_blocked"
    assert out["halted"]["self_correction"]["status"] == "no-progress"
    assert out["halted"]["self_correction"]["attempts"] == 3


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_unchanged_gaps_after_one_leg_stop_as_no_progress():
    out = _drive(
        reverify=_red(_OWNED),
        replies={HALT_FIX_LABEL: [_done(_OWN), _done(_OWN)], HALT_REVERIFY_LABEL: [{"test": _red(_OWNED), "slices": []}]},
    )

    assert _labels(out).count(HALT_FIX_LABEL) == 1
    assert out["halted"]["self_correction"]["status"] == "no-progress"
    assert "ended no-progress" in json.dumps(out["halted"]["next_action"])
    assert "executor fix leg against these failing tests" in json.dumps(out["halted"]["next_action"])


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_foreign_only_reds_run_one_foreign_fix_leg_and_no_halt_and_are_recorded():
    out = _drive(reverify=_red(_FOREIGN), replies={})

    assert [c["label"] for c in out["calls"]] == [HALT_REVERIFY_LABEL, HALT_FIX_LABEL]
    assert "foreign red" in out["calls"][1]["prompt"]
    assert out["halted"] is None
    assert out["foreign"] == [_FOREIGN]
    assert out["reverify"]["foreign"] == [_FOREIGN]
    assert out["reverify"]["foreign_unverified"] == [_FOREIGN]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_mixed_run_briefs_the_fix_leg_with_the_owned_red_only_and_halts_without_the_foreign_one():
    out = _drive(
        reverify=_red(_OWNED, _FOREIGN),
        replies={HALT_FIX_LABEL: [_done(_OWN)], HALT_REVERIFY_LABEL: [{"test": _red(_OWNED, _FOREIGN), "slices": []}]},
    )

    assert _FOREIGN not in out["calls"][0]["prompt"]
    assert out["halted"]["failing"] == [{"node_id": _OWNED, "message": "AssertionError in " + _OWNED + "\nsecond"}]
    assert _FOREIGN not in json.dumps(out["halted"]["gaps"])


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize(
    "reply",
    [
        {"status": "SCOPE", "paths": [], "reason": "needs a new file", "needs_paths": ["tools/new_cli.py"]},
        _done("tools/new_cli.py"),
    ],
)
def test_a_scope_reply_or_a_write_outside_the_footprint_halts_naming_the_path_after_one_leg(reply):
    out = _drive(reverify=_red(_OWNED), replies={HALT_FIX_LABEL: [reply, reply]})

    assert _labels(out) == [HALT_FIX_LABEL]
    sc = out["halted"]["self_correction"]
    assert sc["status"] == "scope" and sc["needs_paths"] == ["tools/new_cli.py"]
    assert "tools/new_cli.py" in json.dumps(out["halted"]["next_action"])
    assert "add-task" in json.dumps(out["halted"]["next_action"])


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_blocked_slice_without_a_red_is_briefed_by_its_sidecar_and_cleared_by_the_reverify():
    wave = [{"slice_id": "s1", "verdict": "BLOCKED", "findings": 2, "applied": 0, "sidecar_path": "rev/s1.md"}]
    clear = {"test": _green(), "slices": [{"slice_id": "s1", "findings": [], "applied": True}]}
    out = _drive(
        reverify=_green(), wave=wave, replies={HALT_FIX_LABEL: [_done(_OWN)], HALT_REVERIFY_LABEL: [clear]}
    )

    assert _labels(out) == [HALT_FIX_LABEL, HALT_REVERIFY_LABEL]
    assert "rev/s1.md" in out["calls"][0]["prompt"]
    assert out["halted"] is None
    assert out["wave"][0]["applied"] == 2


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_the_xs_arm_runs_no_self_correction_leg():
    out = _drive(reverify=_red(_OWNED), replies={}, arm=ask_compose.ARM_XS)

    assert out["calls"] == []
    assert out["halted"]["halted"] == "review_blocked"
    assert out["halted"]["self_correction"] is None


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_failing_test_halt_carries_a_reason_and_blocking_items_the_trailer_reads():
    from coordinator_core.ops.dispatch_emit.ask_contract import HALT_NO_REASON_TEXT, halted_record_message

    out = _drive(reverify=_red(_OWNED), replies={}, arm=ask_compose.ARM_XS)
    halted = out["halted"]

    assert _OWNED in halted["reason"]
    assert halted["blocking_items"] == [{"id": _OWNED, "remaining": halted["gaps"][0].split(": ", 1)[1]}]
    message = halted_record_message("r1", halted)
    assert _OWNED in message and HALT_NO_REASON_TEXT not in message


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_blocked_slice_halt_carries_a_reason_and_blocking_items_the_trailer_reads():
    from coordinator_core.ops.dispatch_emit.ask_contract import HALT_NO_REASON_TEXT, halted_record_message

    wave = [{"slice_id": "s1", "verdict": "BLOCKED", "findings": 2, "applied": 0, "sidecar_path": "rev/s1.md"}]
    out = _drive(reverify=_green(), wave=wave, replies={}, arm=ask_compose.ARM_XS)
    halted = out["halted"]

    assert "s1" in halted["reason"]
    assert halted["blocking_items"] == [{"id": "slice:s1", "remaining": "2 unapplied finding(s), see rev/s1.md"}]
    message = halted_record_message("r1", halted)
    assert "s1" in message
    assert HALT_NO_REASON_TEXT not in message


_LIVE = "warp-2026-12-01-live-20261201T000000-aaaaaa"
_PATH_HOLDERS_OP = "dispatch.path_holders"


def _drive_scope_admit(admit_reply: dict, engine_reply: dict) -> dict:
    """Drive a refused scope-admit through the composed review recovery with `engineOp` stubbed to `engine_reply`."""
    from coordinator_core.ops.dispatch_emit.in_run_widen import classify_block_js

    from . import test_ask_compose_outside_footprint_engine_adds_row as scoped

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    stub = (
        "const _engineCalls = [];\n"
        f"const engineOp = async (op, params) => {{ _engineCalls.push({{ op, params }}); return {json.dumps(engine_reply)}; }};\n"
    )
    program = scoped._HARNESS % {
        "sizing": json.dumps(_SIZING),
        "own": ", ".join(json.dumps(p) for p in (_OWN, _OWN_TEST)),
        "reverify": json.dumps(_red(_OWNED)),
        "replies": json.dumps({HALT_FIX_LABEL: [{"status": "SCOPE", "paths": [], "reason": "r", "needs_paths": [scoped._EXTRA]}],
                               scoped._ADMIT: [admit_reply]}),
        "classify": classify_block_js() + stub,
        "refire": ask_compose._refire_next_action_helper_js(_SIZING),
        "recover": ask_compose._review_recover_js(
            head="H", anchor="A", session_tail="", record_dir="state/warp/r1", run_id="r1"
        ),
        "halt": ask_compose._review_blocked_halt_js(_SIZING),
    }
    program = program.replace("calls: _calls,", "calls: _calls, engine: _engineCalls,")
    proc = subprocess.run(
        [node, "-"], input=program, capture_output=True, text=True, timeout=60, **no_console_creationflags()
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_the_scope_admit_schema_and_prompt_carry_no_owners():
    assert "owners" not in ask_compose._SCOPE_ADMIT_SCHEMA["properties"]
    js = _recover()
    prompt = js[js.index("Scope-admit leg") if "Scope-admit leg" in js else 0 : js.index(f"label: '{ask_compose.SCOPE_ADMIT_LABEL}'")]
    assert "owners" not in prompt


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_the_replan_names_only_the_run_ids_the_holder_op_calls_held_never_the_agents_owners():
    from . import test_ask_compose_outside_footprint_engine_adds_row as scoped

    out = _drive_scope_admit(
        {"applied": False, "owners": {scoped._EXTRA: {"note": 1}}, "error": "claimed"},
        {"ok": True, "holders": {scoped._EXTRA: [_LIVE], "pkg/other.py": []}},
    )

    assert out["engine"][0]["op"] == _PATH_HOLDERS_OP
    assert out["engine"][0]["params"] == {"paths": [scoped._EXTRA], "own_run_id": "r1"}
    assert out["halted"]["self_correction"]["owners"] == {scoped._EXTRA: [_LIVE]}
    na = json.dumps(out["halted"]["next_action"])
    assert f"run {_LIVE}: {scoped._EXTRA}" in na and "note" not in na and "live run" not in na


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_path_the_holder_op_calls_unheld_keeps_the_hand_add_task_instruction():
    from . import test_ask_compose_outside_footprint_engine_adds_row as scoped

    out = _drive_scope_admit(
        {"applied": False, "owners": {scoped._EXTRA: {"landed-run": 1}}, "error": "boom"},
        {"ok": True, "holders": {scoped._EXTRA: []}},
    )

    assert "owners" not in out["halted"]["self_correction"]
    na = json.dumps(out["halted"]["next_action"])
    assert "Add a row first: coordinator-invoke plan.tasks.mutate" in na and "landed-run" not in na
