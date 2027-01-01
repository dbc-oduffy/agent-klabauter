"""A verdict-pin-stale refire dispatches review agents for the drifted files only, and no executor row.

The gate reply comes from the production `ask_gate` over a halted-run fixture; the composed review wave
runs under node with a counting `agent()` stub.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate, halted_run
from coordinator_core.ops.dispatch_emit.ask_compose import _PACKED_EXPRS, _SHARED_REVIEW_THUNKS
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_resume_review_blocked_slices import (
    _WAVE_END,
    _WAVE_START,
    _compose,
)
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume_phases import RUN, _halt, _reply
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.usefixtures("readable_compose")]

_DRIFTED = ["b.py"]
_REASON = (
    "verdict-pin-stale: review verdict judged other bytes than the tree carries for 1 file(s); "
    "re-review only: " + ", ".join(_DRIFTED)
)

# Counting stub: three prep slices, one file each; the stub reviewer honours the prompt's review_slice_ids line.
_HARNESS = """
const _SLICE_FILES = { s1: 'a.py', s2: 'b.py', s3: 'c.py' };
const _PREP_IDS = Object.keys(_SLICE_FILES);
const _calls = [];
const log = () => {};
const phase = () => {};
const parallel = (thunks) => Promise.all(thunks.map((t) => t()));
const _agentDefsClause = () => ''; const _agentHead = () => ''; const _agentRead = () => '';
let _halted = null, _xsTail = false, _noReviewPaths = false, _waveNotRun = [], _reviewPrep = null, _reviewWave = null;
let _deliveryVerdict = null, _deliveryNotRun = null, _reviewIntegration = null, _integrationNotRun = false, _reviewReverify = null;
let _footprintReviewed = false, _alreadyDelivered = false, _metBySkipped = false;
const _prepLeg = '', _codeReviewOwed = false, _briefPrecedenceTail = '';
const _planRel = 'p.md', _sizingRel = 's.yaml', _SESSION_ID = 'sid', _deliveryNotes = null, _reviewPaths = ['a.py', 'b.py', 'c.py'];
const _manifest = { rows: Array.from({ length: 9 }, (_, i) => ({ id: 'R' + i })) };
const _ragGate = async () => {};
const _cancelCheck = async () => {};
const _gateEvidence = null;
const _gate = %(gate)s;
const _reusePhase = (n) => !_halted && Array.isArray(_gate.resume_phases?.reuse) && _gate.resume_phases.reuse.includes(n);
const _phaseVerdict = (n) => _gate.resume_phases?.verdicts?.[n] ?? null;
%(consts)s
const agent = async (prompt, opts) => {
  _calls.push({ label: opts.label, prompt });
  if (opts.label !== 'review:coordinator:code-reviewer') return null;
  const i = Number(/group_index: (\\d+)/.exec(prompt)[1]), n = Number(/group_count: (\\d+)/.exec(prompt)[1]);
  const only = /review_slice_ids: (\\[[^\\n]*\\])/.exec(prompt);
  const g = Math.max(1, Math.min(_PREP_IDS.length, n));
  let at = 0; for (let k = 0; k < i && k < g; k++) at += Math.floor(_PREP_IDS.length / g) + (k < _PREP_IDS.length %% g ? 1 : 0);
  const size = i < g ? Math.floor(_PREP_IDS.length / g) + (i < _PREP_IDS.length %% g ? 1 : 0) : 0;
  let ids = _PREP_IDS.slice(at, at + size);
  if (only) ids = ids.filter((id) => JSON.parse(only[1]).includes(id));
  const paths = /review_paths: (\\[[^\\n]*\\])/.exec(prompt);
  if (paths) ids = ids.filter((id) => JSON.parse(paths[1]).includes(_SLICE_FILES[id]));
  _calls[_calls.length - 1].ids = ids;
  return {
    prep: { slices: ids.map((id) => ({ id, files: [_SLICE_FILES[id]], diff_path: id + '.diff', sidecar_path: id + '.md', contract_blocks: 0 })), error: null, verdict: 'ok', product_files: 1 },
    review: { slice_id: ids.join('+'), verdict: 'CLEAN', findings: 0, applied: 0, sidecar_path: ids.join('+') + '.md' },
  };
};
(async () => {
%(region)s
console.log(JSON.stringify({ calls: _calls.map((c) => ({ label: c.label, ids: c.ids || null })) }));
})();
"""


def _agents_dispatched(gate: dict) -> list:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    script = _compose()
    consts = "\n".join(re.findall(r"^\s*const _[A-Z]{2}\d+ =.*;$", script, flags=re.M))
    consts += "\n" + "\n".join(re.findall(r"^const _SCH = `.*`;$", script, flags=re.M))
    thunks = "|".join([fn for _, fn in _SHARED_REVIEW_THUNKS] + [name for name, *_ in _PACKED_EXPRS])
    consts += "\n" + "\n".join(re.findall(rf"^\s*const (?:{thunks}) = .*;$", script, flags=re.M))
    start = script.index(_WAVE_START)
    end_at = script.index(_WAVE_END)
    region = script[start: script.index("\n", end_at)]
    reject = "_reviewRejects[_at] = String(e && e.message || e);"
    assert reject in region, "the review wave no longer records a thunk rejection where this harness hooks it"
    region = region.replace(reject, reject + " _calls.push({ label: 'REJECT:' + String(e && e.message || e) });")
    program = _HARNESS % {"gate": json.dumps(gate), "consts": consts, "region": region}
    out = subprocess.run(
        [node, "-"], input=program, capture_output=True, text=True, **no_console_creationflags(),
    )
    assert out.returncode == 0, out.stderr[-1500:]
    return json.loads(out.stdout.strip().splitlines()[-1])["calls"]


@pytest.fixture
def _pin_stale_gate(repo, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ask_gate, "_bind_run", lambda *a, **k: None)
    _halt(repo, "commit")
    record = repo / RECORD_DIR_ROOT / RUN
    halted_run.write_halt_marker(record, halted="commit", sizing_rel=REL, plan_rel=PLAN_REL, reason=_REASON)
    return _reply(repo)


def test_the_gate_reuses_execute_and_names_the_drifted_paths(_pin_stale_gate) -> None:
    phases = _pin_stale_gate["resume_phases"]
    assert "execute" in phases["reuse"] and "review" in phases["rerun"]
    assert phases["review_paths"] == _DRIFTED


def test_a_verdict_pin_stale_refire_dispatches_review_of_the_drifted_files_and_no_executor(_pin_stale_gate) -> None:
    calls = _agents_dispatched({"arm": "s", "resume_phases": _pin_stale_gate["resume_phases"]})
    executors = [c for c in calls if c["label"].startswith("work:")]
    reviewers = [c for c in calls if c["label"] == "review:coordinator:code-reviewer"]
    assert not any(c["label"].startswith("REJECT:") for c in calls), calls
    assert executors == []
    assert [r["ids"] for r in reviewers] == [["s2"]], calls
    assert [c["label"] for c in calls] == ["review:coordinator:code-reviewer", "review:coordinator:integrator"], calls


def test_a_fresh_run_still_reviews_every_slice_group(_pin_stale_gate) -> None:
    calls = _agents_dispatched({"arm": "m"})
    reviewers = [c for c in calls if c["label"] == "review:coordinator:code-reviewer"]
    assert sorted(i for r in reviewers for i in r["ids"]) == ["s1", "s2", "s3"], calls
    assert len(reviewers) == 3, calls
