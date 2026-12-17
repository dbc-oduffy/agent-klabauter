"""A review self-correction that ends `scope` over unowned paths gets its plan row from the engine in-run."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.in_run_widen import classify_block_js
from coordinator_core.ops.dispatch_emit.self_correction import HALT_FIX_LABEL, HALT_REVERIFY_LABEL
from coordinator_core.win_portability import no_console_creationflags

from .test_ask_compose import _JUDGE_KW, _compose

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SIZING = "state/sizings/x.yaml"
_OWN = "pkg/mod.py"
_OWN_TEST = "pkg/tests/test_mod.py"
_OWNED = f"{_OWN_TEST}::test_a"
_EXTRA = "pkg/extra.py"
_ADMIT = ask_compose.SCOPE_ADMIT_LABEL

_HARNESS = """
const log = () => {};
const _USAGE_LIMIT_RE = /quota/i;
const _haltOnUsageLimit = (e) => { throw e; };
const _usageHalted = (e) => { if (!_USAGE_LIMIT_RE.test(String((e && e.message) ?? e))) return false; _haltOnUsageLimit(e); return true; };
let _halted = null;
const _runId = 'r1';
const _sizingRel = %(sizing)s, _planRel = 'docs/plans/p.md';
const _gate = { arm: 's' };
const _reviewReused = false;
const _manifest = { review_declared_paths: [%(own)s], ledger_item_ids: ['R1'] };
let _reviewWave = [];
let _reviewReverify = %(reverify)s;
const _calls = [];
const _script = %(replies)s;
%(classify)s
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
console.log(JSON.stringify({ halted: _halted, calls: _calls, reverify: _reviewReverify }));
})();
"""


def _red(*ids, **kw) -> dict:
    rec = {
        "status_after": "fail",
        "failing": list(ids),
        "failing_detail": [{"node_id": i, "message": f"AssertionError in {i}"} for i in ids],
        "pre_existing": [],
        "reverted": [],
    }
    rec.update(kw)
    return rec


def _done(*paths) -> dict:
    return {"status": "DONE", "paths": list(paths), "reason": "ok", "needs_paths": []}


def _scope(*needs) -> dict:
    return {"status": "SCOPE", "paths": [], "reason": "needs a file", "needs_paths": list(needs)}


def _drive(replies: dict) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    program = _HARNESS % {
        "sizing": json.dumps(_SIZING),
        "own": ", ".join(json.dumps(p) for p in (_OWN, _OWN_TEST)),
        "reverify": json.dumps(_red(_OWNED)),
        "replies": json.dumps(replies),
        "classify": classify_block_js(),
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


def _labels(out: dict) -> list[str]:
    return [c["label"] for c in out["calls"]]


def test_a_scope_over_an_unowned_path_adds_the_row_widens_and_runs_the_fix_leg_again():
    out = _drive(
        {
            HALT_FIX_LABEL: [_scope(_EXTRA), _done(_OWN, _EXTRA)],
            _ADMIT: [{"applied": True}],
            HALT_REVERIFY_LABEL: [{"test": _red(status_after="pass", tests_run=1), "slices": []}],
        }
    )

    assert _labels(out) == [HALT_FIX_LABEL, _ADMIT, HALT_FIX_LABEL, HALT_REVERIFY_LABEL]
    admit = out["calls"][1]["prompt"]
    assert "plan.tasks.mutate" in admit and '"verb":"add-task"' in admit
    assert '"admit_run_id":"r1"' in admit and '"plan_path":"docs/plans/p.md"' in admit
    assert f'"writes":["{_EXTRA}"]' in admit and '"id":"scope-1"' in admit and '"register_rows":["R1"]' in admit
    assert _EXTRA in out["calls"][2]["prompt"]
    assert out["halted"] is None


def test_the_admit_task_carries_a_body_built_from_the_gaps_and_the_fix_reason():
    out = _drive(
        {
            HALT_FIX_LABEL: [_scope(_EXTRA), _done(_OWN, _EXTRA)],
            _ADMIT: [{"applied": True}],
            HALT_REVERIFY_LABEL: [{"test": _red(status_after="pass", tests_run=1), "slices": []}],
        }
    )
    admit = out["calls"][1]["prompt"]
    assert '"body":"Self-correction scope admit. Gaps: ' in admit
    assert f"{_OWNED}" in admit.split('"body":', 1)[1].split('","change_kind"', 1)[0]
    assert "needs a file" in admit


def test_the_footprint_widens_only_with_the_paths_the_reply_kept():
    dropped_path = "pkg/gone.py"
    out = _drive(
        {
            HALT_FIX_LABEL: [_scope(_EXTRA, dropped_path), _done(_OWN, _EXTRA)],
            _ADMIT: [{"applied": True, "kept": [_EXTRA], "dropped": {"nonexistent": [dropped_path]}}],
            HALT_REVERIFY_LABEL: [{"test": _red(status_after="pass", tests_run=1), "slices": []}],
        }
    )
    assert _labels(out) == [HALT_FIX_LABEL, _ADMIT, HALT_FIX_LABEL, HALT_REVERIFY_LABEL]
    refix = out["calls"][2]["prompt"]
    assert _EXTRA in refix and dropped_path not in refix


def test_a_reply_that_kept_nothing_is_not_an_admit():
    out = _drive(
        {
            HALT_FIX_LABEL: [_scope(_EXTRA)],
            _ADMIT: [{"applied": True, "kept": [], "dropped": {"excluded": [_EXTRA]}}],
        }
    )
    assert _labels(out) == [HALT_FIX_LABEL, _ADMIT]
    assert out["halted"]["self_correction"]["status"] == "scope"


def test_a_refusal_naming_a_live_owner_halts_naming_the_run_and_the_path():
    owners = {_EXTRA: {"warp-peer-1": "executing"}}
    out = _drive(
        {HALT_FIX_LABEL: [_scope(_EXTRA)], _ADMIT: [{"applied": False, "owners": owners, "error": "claimed"}]}
    )

    assert _labels(out) == [HALT_FIX_LABEL, _ADMIT]
    assert out["halted"]["self_correction"]["status"] == "scope"
    assert out["halted"]["self_correction"]["owners"] == owners
    na = json.dumps(out["halted"]["next_action"])
    assert "live run warp-peer-1: " + _EXTRA in na
    assert "Add a row first" not in na


def test_a_refusal_naming_no_owner_keeps_the_hand_add_task_instruction():
    out = _drive({HALT_FIX_LABEL: [_scope(_EXTRA)], _ADMIT: [{"applied": False, "error": "boom"}]})

    assert _labels(out) == [HALT_FIX_LABEL, _ADMIT]
    assert "Add a row first: coordinator-invoke plan.tasks.mutate" in json.dumps(out["halted"]["next_action"])
    assert "owners" not in out["halted"]["self_correction"]


@pytest.mark.parametrize("protected", ["state/warp/r1/x.json", ".git/config", "CLAUDE.md", "../outside.py"])
def test_a_protected_path_runs_no_admit_leg_and_halts_as_before(protected):
    out = _drive({HALT_FIX_LABEL: [_scope(protected)], _ADMIT: [{"applied": True}]})

    assert _labels(out) == [HALT_FIX_LABEL]
    assert out["halted"]["self_correction"]["status"] == "scope"
    assert "Add a row first: coordinator-invoke plan.tasks.mutate" in json.dumps(out["halted"]["next_action"])


def test_one_protected_path_among_unowned_ones_refuses_the_whole_admit():
    out = _drive({HALT_FIX_LABEL: [_scope(_EXTRA, "state/x.yaml")], _ADMIT: [{"applied": True}]})

    assert _labels(out) == [HALT_FIX_LABEL]
    assert out["halted"]["self_correction"]["needs_paths"] == [_EXTRA, "state/x.yaml"]


def test_a_scope_with_no_needed_path_is_a_direction_call_and_runs_no_admit_leg():
    out = _drive({HALT_FIX_LABEL: [_scope()], _ADMIT: [{"applied": True}]})

    assert _labels(out) == [HALT_FIX_LABEL]
    assert out["halted"]["self_correction"]["status"] == "scope"


def test_the_composed_script_carries_the_scope_admit_leg_on_the_plan_agent():
    script = _compose(**_JUDGE_KW)

    assert f"label:'{_ADMIT}'" in script
    assert "body:admitBody" in script
    assert "admit_run_id" in script
