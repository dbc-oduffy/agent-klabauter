"""Guard: no emitted grind hands the PM a question an adjudicator has not ruled on."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import grind_compose as gc
from coordinator_core.ops.dispatch_emit import grind_profile as gp
from coordinator_core.ops.dispatch_emit import pm_adjudication as pa
from coordinator_core.ops.dispatch_emit.queue_select import Manifest, ManifestEntry
from coordinator_core.session import record_homes

from .conftest import REVIEW_KW
from .test_grind_compose import _compose, grind_only

_PROFILES = Path(__file__).parent / "fixtures" / "queue-profiles"


def _script() -> str:
    profile = gp.load_profile("fixture", _PROFILES)
    gp.validate_graph(profile)
    knobs = gp.resolve_appetite(profile, "standard")
    entries = (ManifestEntry(row_id="r0", path="state/x/r0.yaml", digest="0" * 64, batch_key="P0"),)
    manifest = Manifest(entries=entries, batch_sizes={"P0": 4}, source=None, digest="deadbeef")
    return gc.compose_grind_script(
        manifest, profile, knobs, run_dir=Path(record_homes.home_dir("", "queue-grind")) / "fixture" / "run-1",
        appetite="standard", agent_type_host=None, **REVIEW_KW,
    )


def test_pm_bound_types_are_adjudicated_before_the_result_returns():
    s = _script()
    assert "coordinator:apm" not in grind_only(s)
    assert s.index("await _adjudicatePmBound();") < s.index("const HANDBACK = {")
    for t in pa.PM_BOUND_HANDBACK_TYPES:
        assert f"'{t}'" in s
    assert {"needs-judgment", "unclear-direction"} <= set(pa.PM_BOUND_HANDBACK_TYPES)


def test_missing_verdict_fails_closed_with_an_adjudication_record():
    s = _script()
    assert "const pmOnly = !known || stated || gated;" in s
    assert "verdict: known ? v.verdict : 'unavailable'" in s
    assert "rulings.find((r) => r && r.row === h.row) || null" in s


def test_pm_only_false_cannot_clear_an_irreversible_gate():
    s = _script()
    gate = re.compile(pa.IRREVERSIBLE_GATE_SOURCE, re.IGNORECASE)
    for text in ("merge to main", "push to main", "publish the mirror",
                 "cross-repo commit assent", "force-push the branch"):
        assert gate.search(text), text
    assert not gate.search("should the row be parked")
    assert f"const IRREVERSIBLE_GATE = /{pa.IRREVERSIBLE_GATE_SOURCE}/i;" in s
    assert "const gated = known && IRREVERSIBLE_GATE.test(v.externalAction || '');" in s
    assert "h.reason, v && v.ruling" not in s


def test_gate_reads_the_declared_external_action_not_the_hand_back_text():
    s = _script()
    settle = s[s.index("function _settleAdjudication"):s.index("async function _adjudicateEntries")]
    assert "h.reason" not in settle and "v.ruling" not in settle.split("h.adjudication")[0]
    assert "actionable: known && v.verdict === 'ruled' && !!v.actionable && !pmOnly," in settle
    assert "verdict: known ? v.verdict : 'unavailable'" in settle
    item = pa._ADJUDICATION_SCHEMA["properties"]["rulings"]["items"]
    assert item["required"] == ["row", "verdict", "ruling", "externalAction", "actionable"]
    assert item["properties"]["externalAction"] == {"type": "string"}
    assert item["properties"]["actionable"] == {"type": "boolean"}
    assert item["properties"]["verdict"]["enum"] == ["ruled", "spin-out", "pm-only"]


def test_adjudicated_entry_is_not_re_asked():
    s = _script()
    assert "_adjudicateHandback" not in s
    assert "PM_BOUND_TYPES.includes(h.type) && !h.adjudication" in s
    assert "if (pending.length === 0) return;" in s
    assert "Promise.all" not in s[s.index("async function _adjudicatePmBound"):][:400]


def test_adjudicator_call_is_a_counted_sonnet_call_site():
    s = grind_only(_script())
    assert len(re.findall(r"\bagent\(", s)) == len(re.findall(r"_recordCall\('", s))
    assert "_recordCall('adjudicate');" in s


def test_adjudicate_is_one_sonnet_medium_call_for_any_number_of_hand_backs():
    block = pa.compose_adjudicate_block(agent_type_host=None)
    assert len(re.findall(r"\bagent\(", block)) == 1
    assert "agentType: 'coordinator:executor'" in block
    assert "model: 'sonnet'" in block and "effort: 'medium'" in block
    assert "coordinator:apm" not in block and "opus" not in block
    assert "pending.map(" in block


def test_ask_accept_keeps_the_apm_type():
    assert pa.APM_RULING_AGENT_TYPE == "coordinator:apm"
    assert pa.ADJUDICATOR_AGENT_TYPE != pa.APM_RULING_AGENT_TYPE


_STALE_HARNESS_JS = r"""
import fs from 'node:fs';
const [,, scriptPath, rulingsJson, fixJson, triageJson] = process.argv;
const triageVerdicts = JSON.parse(triageJson || '{}');
const rulings = JSON.parse(rulingsJson);
const fixOutcomes = JSON.parse(fixJson);
const src = fs.readFileSync(scriptPath, 'utf8').replace(/\r\n/g, '\n').replace(/export const meta = \{[\s\S]*?\n\};\n/, '');
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const rowOf = (prompt) => (/row\d+/.exec(prompt) || ['x'])[0];
const reply = (opts, prompt) => {
  const label = opts.label || '';
  const rows = [...new Set([...prompt.matchAll(/"row_id":"(row\d+)"/g)].map((m) => m[1]))];
  if (label === 'triage') return { rows: rows.map((r) => ({ row: r, verdict: triageVerdicts[r] || 'confirmed-bug', tshirt_size: 'S', has_tradeoff: false, evidence: 'e', fix_plan: 'p' })), stale: [] };
  if (label === 'fix') return { outcome: fixOutcomes[rowOf(prompt)] };
  if (label === 'adjudicate') return { rulings };
  if (label.startsWith('ledger-sweep')) return { outcome: 'recorded', swept: true };
  return {};
};
const agent = (prompt, opts = {}) => new Promise((res) => setTimeout(() => res(reply(opts, prompt)), 1));
const fn = new AsyncFunction('args', 'agent', 'phase', 'log', 'budget', 'parallel', src);
const handback = await fn(
  { run_stamp: '20261017T000000Z', script_path: 'x.mjs', profile_dir: 'pd', repo_root: '/r', run_token: 'tok' },
  agent, () => {}, () => {}, { spent: () => 0, remaining: () => null, total: null }, async (xs) => Promise.all(xs),
);
console.log(JSON.stringify({ handed_back: handback.handed_back, next_action: handback.next_action ?? null }));
"""

_STALE_RULING = "Stale: passes at current head (targeted run 6 passed); close as not reproducible, no change"


def _ruling(row: str, **over) -> dict:
    return {"row": row, "verdict": "ruled", "ruling": _STALE_RULING, "externalAction": "", "actionable": False, **over}


def _triage_judgment_profile(tmp_path: Path):
    """The fixture profile with a triage edge `needs-judgment` that hands the row back as `needs-judgment`."""
    text = (_PROFILES / "fixture.yaml").read_text(encoding="utf-8")
    text = text.replace("verdicts: [confirmed-bug, not-reproduced]", "verdicts: [confirmed-bug, not-reproduced, needs-judgment]")
    text = text.replace("      not-reproduced: refute_close\n", "      not-reproduced: refute_close\n      needs-judgment: needs-judgment\n", 1)
    (tmp_path / "profiles").mkdir()
    (tmp_path / "profiles" / "fixture.yaml").write_text(text, encoding="utf-8")
    profile = gp.load_profile("fixture", tmp_path / "profiles")
    gp.validate_graph(profile)
    return profile


def _run_stale(tmp_path: Path, fix: dict, rulings: list, triage: dict | None = None) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node absent")
    entries = tuple(
        ManifestEntry(row_id=rid, path=f"state/bug-backlog/{rid}.yaml", digest=f"{i:064x}", batch_key="P0")
        for i, rid in enumerate(sorted(fix))
    )
    manifest = Manifest(entries=entries, batch_sizes={"P0": 4}, source=None, digest="deadbeef")
    script = tmp_path / "grind.mjs"
    profile = _triage_judgment_profile(tmp_path) if triage else None
    script.write_bytes(_compose(manifest=manifest, window=1, profile=profile).encode("utf-8"))
    harness = tmp_path / "harness.mjs"
    harness.write_text(_STALE_HARNESS_JS, encoding="utf-8")
    out = subprocess.run(
        [node, str(harness), str(script), json.dumps(rulings), json.dumps(fix), json.dumps(triage or {})],
        capture_output=True, text=True, check=False, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_a_ruled_non_actionable_not_reproduced_hand_back_closes_in_the_runs_bookkeep(tmp_path: Path):
    seen = _run_stale(tmp_path, {"row0": "NOT_REPRODUCED"}, [_ruling("row0")])
    assert seen["handed_back"] == []
    params = seen["next_action"]["params"]
    assert seen["next_action"]["op"] == "dispatch.grind_bookkeep"
    (row,) = params["rows"]
    assert row["row_id"] == "row0" and row["touchedFiles"] == []
    assert row["evidence"] == _STALE_RULING and "not-reproduced" in row["verdict"]
    assert params["run_close_deferred"] is True and params["record"]["handed_back"] == []
    assert "state/bug-backlog/row0.yaml" in params["declared"]


def test_a_ruled_non_actionable_triage_needs_judgment_hand_back_closes_in_the_runs_bookkeep(tmp_path: Path):
    seen = _run_stale(tmp_path, {"row0": "NOT_REPRODUCED"}, [_ruling("row0")], {"row0": "needs-judgment"})
    assert seen["handed_back"] == []
    assert seen["next_action"]["op"] == "dispatch.grind_bookkeep"
    (row,) = seen["next_action"]["params"]["rows"]
    assert row["row_id"] == "row0" and row["touchedFiles"] == [] and row["evidence"] == _STALE_RULING


def test_a_pm_only_triage_needs_judgment_hand_back_stays_handed_back(tmp_path: Path):
    seen = _run_stale(tmp_path, {"row0": "NOT_REPRODUCED"}, [_ruling("row0", verdict="pm-only")], {"row0": "needs-judgment"})
    assert seen["next_action"] is None
    assert [(h["row"], h["reason"]) for h in seen["handed_back"]] == [("row0", "triage verdict needs-judgment")]


def test_every_other_adjudication_stays_handed_back(tmp_path: Path):
    fix = {"row0": "NOT_REPRODUCED", "row1": "NOT_REPRODUCED", "row2": "NOT_REPRODUCED",
           "row3": "NOT_REPRODUCED", "row4": "needs-judgment", "row5": "NOT_REPRODUCED"}
    rulings = [
        _ruling("row0"),
        _ruling("row1", verdict="pm-only"),
        _ruling("row3", externalAction="merge to main"),
        _ruling("row4"),
        _ruling("row5", ruling=" "),
    ]
    seen = _run_stale(tmp_path, fix, rulings)
    assert [r["row_id"] for r in seen["next_action"]["params"]["rows"]] == ["row0"]
    held = {h["row"]: h for h in seen["handed_back"]}
    assert set(held) == {"row1", "row2", "row3", "row4", "row5"}
    assert held["row2"]["adjudication"]["verdict"] == "unavailable"
    assert held["row4"]["reason"] == "fix outcome needs-judgment"


def test_routing_keys_on_the_structured_adjudication_fields_not_the_ruling_prose():
    s = _script()
    routed = s[s.index("function _routeStaleRuled"):s.index("function _routeStaleRuled") + 700]
    assert "h.adjudication.actionable === false" in routed and "h.adjudication.pmOnly === false" in routed
    assert "STALE_RULED_REASONS.includes(h.reason)" in routed
    assert "ruling.match" not in routed and "ruling.includes" not in routed and ".test(h.adjudication.ruling" not in routed
    assert s.index("await _continueRuled();\n_routeStaleRuled();") < s.index("const HANDBACK = {")
