"""Incident replay: rows revised into a live run after its plan point are judged in that run, or land on refire.

Case 1 (verify not yet staged): the late row is read, unioned into verify's ledger ids, and judged.
Case 2 (verify staged): the revise reply says `lands_on_refire`, and a refire after the halt stages both rows."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.win_portability import no_console_creationflags

from coordinator_core.ops.dispatch_emit import ask_gate, ask_stage
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.ask_contract import REGISTER_ROWS_UNCLAIMED_REFUSAL, record_dir
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import ACCEPTED, REL, _put
from coordinator_core.ops.dispatch_emit import live_run_index
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import repo as _bare_repo
from coordinator_core.ops.dispatch_emit.tests.test_plain_resume_refire_stages_current_rows import (
    PLAN_REL,
    _plan,
)
from pathlib import Path

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process, pytest.mark.usefixtures("readable_compose")]


@pytest.fixture(autouse=True)
def _literal_script(monkeypatch):
    """These tests cut named pieces out of the composed text, so it is composed unminified."""
    from coordinator_core.ops.dispatch_emit.tests._node_support import literal_script_text

    literal_script_text(monkeypatch)


@pytest.fixture(autouse=True)
def _no_runner_byte_cap(monkeypatch):
    from coordinator_core.ops.dispatch_emit import ask_compose

    monkeypatch.setattr(ask_compose._emit, "runner_byte_cap", lambda: None)

RUN = "ask-20261029T000000-aaa111"
_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"


@pytest.fixture
def repo(_bare_repo, monkeypatch: pytest.MonkeyPatch):
    (_bare_repo / ".git").mkdir()
    monkeypatch.setattr(ask_gate, "_bind_run", lambda *a, **k: None)
    monkeypatch.setattr(run_token, "is_live", lambda *_a, **_k: True)
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda *_a, **_k: True)
    _put(_bare_repo, tshirt="M", route="plan", accepted=ACCEPTED, plan=PLAN_REL)
    _plan(_bare_repo, {"C1": "open"})
    script = _bare_repo / "scratch" / "warp" / f"{RUN}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// run script without an inline slot\n", encoding="utf-8")
    rl.start(_bare_repo, RUN)
    rl.bind(_bare_repo, RUN, REL, ask_text="the first ask")
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_plan_phase

    stamp_plan_phase(_bare_repo, RUN)
    return _bare_repo


def _stage(root):
    params = {"run_id": RUN, "plan_path": PLAN_REL, "writes": ["pkg/C1.py"], "commit_sizing_path": REL}
    reply = ask_stage._handler(params, root)
    assert reply.get("manifest_handle"), reply
    return json.loads((record_dir(root, RUN) / "manifest.json").read_text(encoding="utf-8"))


def _revise(root, text):
    out = rl._handler({"run_id": RUN, "verbatim": text}, repo_root=root)
    assert out["ok"] is True and out["run_live"] is True, out
    return out


def _ledger_ids(root) -> list[str]:
    return [i.id for i in rl.read_ledger(root, record_dir(root, RUN)).items]


def _verdict(ids):
    return {"items": [{"id": i, "status": "met", "wired": True, "met_by": "pkg/C1.py"} for i in ids]}


def _compose() -> str:
    return compose_ask_script(
        repo_root="REPO", prompt="add a thing", sizing_rel=None, run_id="run-1", session_id=None,
        wrap_stage=lambda text: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub",
        in_run_commit=True, script_path="scratch/warp/a.workflow.mjs", **REVIEW_KW,
    )


def test_a_row_revised_before_verify_is_late_unioned_into_verify_and_judged(repo) -> None:
    manifest = _stage(repo)
    staged = list(manifest["ledger_item_ids"])
    assert staged and not rl.verify_staged(record_dir(repo, RUN))

    out = _revise(repo, "also cover Windows")
    added = out["item"]
    assert "lands_on_refire" not in out and "pre-verify late-row leg" in out["note"]
    assert rl.late_rows(repo, RUN) == [added]

    script = _compose()
    line = next(ln for ln in script.splitlines() if "const _ledgerIds =" in ln)
    assert "_verifyLateIds" in line
    verify_ids = [*staged, *rl.late_rows(repo, RUN)]
    assert added in verify_ids and sorted(verify_ids) == sorted(_ledger_ids(repo))

    ledger = rl.read_ledger(repo, record_dir(repo, RUN))
    judged = rl.judge(ledger, _verdict(verify_ids))
    assert not any("unjudged" in f["reason"] for f in judged["failures"]), judged
    skipped = rl.judge(ledger, _verdict(staged))
    assert [f["id"] for f in skipped["failures"] if f["reason"] == rl.JUDGEABLE_REASON] == [added]


def test_pre_verify_late_ids_run_one_bounded_executor_leg_before_the_verify_leg() -> None:
    script = _compose()
    assert script.count("_lateLeg = async (_ids) =>") == 1
    read = script.index("_verifyLateIds = await _lateRead(true);")
    leg = script.index("await _followUpLeg(_verifyNew, _reworkRows);")
    verify = script.index("const _runVerify = ")
    assert read < leg < verify
    assert script.count("await _followUpLeg(_verifyNew, _reworkRows);") == 1
    assert "!_lateIds.includes(i) || (Array.isArray(_reworkRows) && _reworkRows.includes(i))" in script
    assert "_ledgerIds = Array.isArray(_ledgerBase) ? [...new Set([..._ledgerBase, ..._verifyLateIds])]" in script


_DRIVER_JS = r"""
const S = { _halted: null, _lateIds: [], _verifyLateIds: [], _lateUnplanned: [], _lateLeg: null, _rows: {}, _verifications: [],
  _reworkRows: [], _noChangeRegs: [], _followUpDone: false,
  _stagedManifest: null, _relayGap: null, _diskHalt: null, _stageRefusal: null, _USAGE_LIMIT_RE: /usage limit/i,
  _manifest: { rows: [{ id: 'C1' }], review_declared_paths: [], test_targets: [], gated: [], owed: [] },
  _lateReads: READS, order: [], events: [] };
S.engineOp = async (op, params) => S.agent(JSON.stringify(params), { label: 'late-rows-read' });
S.log = () => {};
S.agent = async (prompt, opts) => {
  S.order.push(opts.label);
  if (opts.label === 'late-rows-read') return { late_rows: S._lateReads.shift() ?? [] };
  if (opts.label === 'ledger-late') return { added_rows: ADDED, stage_reply: {} };
  return 'DONE ' + opts.label;
};
S._adoptStageReply = async () => { S._stagedManifest = { rows: [{ id: 'C2', writes: ['pkg/C2.py'], deps: [] }] }; };
S._runRow = (id, deps, x, fn) => fn();
S._execRetryNull = (id, call) => call();
S._rowPrompt = (r) => 'brief ' + r.id;
S._groupRun = async () => null;
S.S = S;
const guard = { has: (t, k) => !(k in globalThis), get: (t, k) => (k in S ? S[k] : () => ''),
  set: (t, k, v) => { S[k] = v; return true; } };
const run = new Function('p', 'with (p) { return (async () => {' + BODY + '})(); }');
run(new Proxy({}, guard)).then(() => console.log(JSON.stringify({ order: S.order, rows: S._manifest.rows.map((r) => r.id),
  halted: S._halted, verifyIds: S._verifyLateIds, unplanned: S._lateUnplanned }))).catch((e) => { console.error(String(e && e.stack || e)); process.exit(1); });
"""


def _between(script, start, end):
    """The script text from the literal `start` through the first match of regex `end` (indent-agnostic)."""
    i = script.index(start)
    return script[i: re.compile(end).search(script, i).end()]


def _run_composed_late_legs(reads, tmp_path, added=("C2",), *, final_replies=None, host_reads=False):
    """Run the composed `_lateRead`, `_lateLeg` and verify-block late snippet under node with stubbed agents."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    script = _compose()
    read = _between(script, "const _lateRead = async (_final) => {", r"\n\s*};")
    launch = _between(script, "const _launchRow = (r) => {", r"\n  };")
    leg = _between(script, "_lateLeg = async (_ids) => {", r"\n\s*};")
    verify = _between(script, "_verifyLateIds = await _lateRead(true);", r"await Promise\.all\(_verifications\); \} \}")
    followup = _between(script, "_followUpLeg = async (_ids, _rework) => {", r"\n\s*};")
    body = "\n".join([
        read, launch, leg, followup,
        "_lateIds = await _lateRead(); if (_lateIds.length) { await _lateLeg(_lateIds); }",
        verify,
        "S.order.push('verify');",
    ])
    source = _DRIVER_JS.replace("READS", json.dumps(reads)).replace("ADDED", json.dumps(list(added))).replace("BODY", json.dumps(body))
    if host_reads:
        source = source.replace("S.log = () => {};", """
          S.log = () => {};
          S._runId = 'retained-run';
          S._lateServedParam = () => ({ served: ['R1'] });
          S.engineOp = async (op, params) => {
            S.order.push({op, params});
            const reply = S._lateReads.shift();
            if (typeof reply === 'string') throw new Error(reply);
            return reply;
          };
          S.engineOp.directRun = true;
          S.engineOp.hostGateOwned = true;
        """)
    if final_replies is not None:
        source = source.replace("S.log = () => {};", "S.log = () => {}; S.finalReplies = " + json.dumps(final_replies) + ";")
        source = source.replace("if (opts.label === 'late-rows-read') return", """
          if (opts.label === 'late-rows-read' && prompt.includes('"verify_read":true')) {
            const reply = S.finalReplies.shift();
            if (typeof reply === 'string') throw new Error(reply);
            return reply;
          }
          if (opts.label === 'late-rows-read') return""")
    driver = tmp_path / "late_legs_driver.js"
    driver.write_text(source, encoding="utf-8")
    proc = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30,
                          **no_console_creationflags())
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("failure", [{}, {"late_rows": ["R2", 1]}, "receiver unavailable"])
def test_unavailable_final_read_retries_then_halts(tmp_path, failure):
    out = _run_composed_late_legs([[]], tmp_path, final_replies=[failure, failure])
    assert out["order"].count("late-rows-read") == 3
    assert out["halted"]["halted"] == "ledger-check"
    assert "unavailable at verify" in out["halted"]["reason"]


@pytest.mark.parametrize("unavailable", [False, True])
def test_direct_late_reads_observe_revision_or_halt(tmp_path, unavailable):
    replies = [{"late_rows": []}, *(["unavailable", {}] if unavailable else [{"late_rows": ["R2"]}])]
    result = _run_composed_late_legs(replies, tmp_path, host_reads=True)
    reads = [entry for entry in result["order"] if isinstance(entry, dict)]
    initial = {"run_id": "retained-run", "served": ["R1"]}
    final = {**initial, "verify_read": True}
    assert [entry["params"] for entry in reads] == ([initial, final, final] if unavailable else [initial, final])
    assert all(entry["op"] == "workflow.late_rows" for entry in reads)
    assert "late-rows-read" not in result["order"]
    if unavailable:
        assert result["halted"]["halted"] == "ledger-check"
    else:
        assert result["halted"] is None and result["verifyIds"] == ["R2"]
        assert result["rows"] == ["C1", "C2"]


def test_final_read_recovers_and_executes_the_owed_row(tmp_path):
    out = _run_composed_late_legs([[]], tmp_path, final_replies=["receiver unavailable", {"late_rows": ["R2"]}])
    assert out["halted"] is None and out["verifyIds"] == ["R2"]
    assert out["rows"] == ["C1", "C2"]


@pytest.mark.parametrize("reads", [[[], ["R2"]], [["R2"], ["R2"]]])
def test_a_row_revised_after_execute_is_executed_once_then_verify_runs_without_a_halt(reads, tmp_path: Path) -> None:
    out = _run_composed_late_legs(reads, tmp_path)
    executors = [lbl for lbl in out["order"] if lbl.endswith("C2")]
    assert len(executors) == 1, out["order"]
    assert out["order"].count("ledger-late") == 1, out["order"]
    assert out["order"].index(executors[0]) < out["order"].index("verify"), out["order"]
    assert out["rows"] == ["C1", "C2"] and out["halted"] is None
    assert out["verifyIds"] == ["R2"]


def test_a_late_row_the_replan_cannot_plan_is_not_blind_retried_then_recorded_unplanned(tmp_path: Path) -> None:
    out = _run_composed_late_legs([["R2"], ["R2"]], tmp_path, added=())
    assert out["order"].count("ledger-late") == 1, out["order"]
    assert out["unplanned"] == ["R2"] and out["rows"] == ["C1"] and out["halted"] is None
    assert out["order"][-1] == "verify"


def test_a_late_row_without_register_rows_serves_nothing_and_its_ids_are_recorded_unplanned(tmp_path: Path) -> None:
    out = _run_composed_late_legs([["R2"], []], tmp_path)
    assert out["rows"] == ["C1", "C2"] and out["unplanned"] == ["R2"], out


def test_the_ledger_check_rules_late_ids_rulable_and_names_unplanned_rows_by_refusal_token() -> None:
    script = _compose()
    assert "..._lateIds, ..._verifyLateIds])]" in _between(script, "const _rulable =", r";\n")
    ledger = script[script.index("{ halted: 'ledger-check'"):]
    assert "_lateUnplanned.length" in ledger and REGISTER_ROWS_UNCLAIMED_REFUSAL in ledger


def test_no_late_row_runs_no_extra_leg(tmp_path: Path) -> None:
    out = _run_composed_late_legs([[], []], tmp_path)
    assert "ledger-late" not in out["order"] and out["order"][-1] == "verify"


def test_a_row_revised_after_verify_is_judged_in_run_by_a_row_only_reopen(repo) -> None:
    manifest = _stage(repo)
    staged = list(manifest["ledger_item_ids"])
    rl.write_late_leg_witness(record_dir(repo, RUN), True)
    r2 = _revise(repo, "also cover Windows")["item"]
    read = rl._late_rows_handler({"run_id": RUN, "verify_read": True}, repo_root=repo)
    assert read["late_rows"] == [r2] and rl.verify_staged(record_dir(repo, RUN))

    out = _revise(repo, "and cover macOS")
    r3 = out["item"]
    assert out["judged_in_run"] is True and "lands_on_refire" not in out, out

    held = [*staged, r2]
    after = rl._late_rows_handler({"run_id": RUN, "after_verify": True, "judged": held}, repo_root=repo)
    assert after["late_rows"] == [r3]
    ledger = rl.read_ledger(repo, record_dir(repo, RUN))
    unjudged = rl.judge(ledger, _verdict(held))
    assert [f["id"] for f in unjudged["failures"] if f.get("judgeable")] == [r3]
    reopened = rl.judge(ledger, _verdict([*held, r3]))
    assert not [f for f in reopened["failures"] if f["id"] in (r3, *held)], reopened

    closed = rl._late_rows_handler({"run_id": RUN, "after_verify": True, "judged": [*held, r3], "close": True}, repo_root=repo)
    assert closed["late_rows"] == [] and rl.reopen_closed(record_dir(repo, RUN))
    r4 = _revise(repo, "and cover Linux")
    assert r4["lands_on_refire"] is True and "judged_in_run" not in r4


_REOPEN_DRIVER_JS = r"""
const S = { _halted: null, _verifyLateIds: [], _verifications: [], _lateRows: [], asked: [], followed: [],
  _manifest: { rows: [{ id: 'C1', register_rows: ['R1'] }] }, _gate: {} };
S.log = () => {}; S.S = S;
S._lateReadAfter = async (judged, close) => { S.reads = (S.reads ?? []).concat([{ judged, close }]); return { ids: REOPEN_IDS, rework: [] }; };
S._followUpLeg = async (ids, rework) => { S.followed.push(ids); return true; };
const run = new Function('p', 'with (p) { return (async () => {' + BODY + '})(); }');
const guard = { has: (t, k) => !(k in globalThis), get: (t, k) => (k in S ? S[k] : () => ''),
  set: (t, k, v) => { S[k] = v; return true; } };
run(new Proxy({}, guard)).then(() => console.log(JSON.stringify({ ledger: S._ledger, asked: S.asked, followed: S.followed,
  reads: S.reads, verifyIds: S._verifyLateIds, verdict: S.verdict }))).catch((e) => { console.error(String(e && e.stack || e)); process.exit(1); });
"""


def _run_reopen(tmp_path, reopen_ids):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    script = _compose()
    defs = _between(script, "_reopenVerify = async (_ids) => {", r"(?s)\n    \};\n    _reopenPass = async \(_close\) => \{.*?\n    \};")
    carry = _between(script, "function _carryOwed(previous, fresh) {", r"\n  \}")
    body = "\n".join([
        carry,
        "let _verify = { all_of_pm_ask: true, conflicts: [], items: [{ id: 'R1', status: 'met' }, { id: 'R2', status: 'met' }] };",
        "let _vOnly = null; let _vMissing = '';",
        "const _vOwedIds = () => _vOnly ?? ['R1', 'R2'];",
        "const _runVerify = async () => { S.asked.push(_vOwedIds()); _verify = { items: _vOwedIds().map((id) => ({ id, status: 'met', reopened: true })) }; return _verify; };",
        "_ledger = { all_of_pm_ask: true, items: _verify.items, conflicts: [] };",
        defs,
        "const _ids = await _reopenPass(false);",
        "S.verdict = _verify;",
    ])
    source = _REOPEN_DRIVER_JS.replace("REOPEN_IDS", json.dumps(reopen_ids)).replace("BODY", json.dumps(body))
    driver = tmp_path / "reopen_driver.js"
    driver.write_text(source, encoding="utf-8")
    proc = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30, **no_console_creationflags())
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_the_post_verify_reopen_judges_only_the_new_row_and_leaves_every_other_item(tmp_path) -> None:
    out = _run_reopen(tmp_path, ["R3"])
    assert out["asked"] == [["R3"]]
    assert out["followed"] == [["R3"]]
    assert out["reads"] == [{"judged": ["R1", "R2"], "close": False}]
    by_id = {i["id"]: i for i in out["ledger"]["items"]}
    assert sorted(by_id) == ["R1", "R2", "R3"]
    assert by_id["R3"].get("reopened") is True
    assert not by_id["R1"].get("reopened") and not by_id["R2"].get("reopened")
    assert out["verdict"]["items"] == out["ledger"]["items"]
    assert out["verifyIds"] == ["R3"]


def test_no_late_row_after_verify_reopens_nothing(tmp_path) -> None:
    out = _run_reopen(tmp_path, [])
    assert out["asked"] == [] and out["followed"] == []
    assert [i["id"] for i in out["ledger"]["items"]] == ["R1", "R2"]


_NO_CHANGE_DRIVER_JS = r"""
const S = { _halted: null, _manifest: { rows: ROWS }, _rows: {} };
S.S = S;
for (const [id, text] of Object.entries(REPLIES)) S._rows[id] = Promise.resolve(text);
const run = new Function('p', 'with (p) { return (async () => {' + BODY + '})(); }');
const guard = { has: (t, k) => !(k in globalThis), get: (t, k) => (k in S ? S[k] : () => ''),
  set: (t, k, v) => { S[k] = v; return true; } };
run(new Proxy({}, guard)).then(() => console.log(JSON.stringify(S.out))).catch((e) => { console.error(String(e && e.stack || e)); process.exit(1); });
"""


def test_rework_is_a_register_id_whose_every_serving_row_recorded_no_change(tmp_path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    script = _compose()
    body = "\n".join([
        "const _resumeLedger = false; let _noChangeRegs = [];",
        _between(script, "const _NO_CHANGE_REPLY_RE =", r";\n"),
        _between(script, "const _lateServedParam = () => {", r"\n\s*};"),
        _between(script, "const _noteNoChange = async () => {", r"\n  \};"),
        "await _noteNoChange(); S.out = { regs: _noChangeRegs, param: _lateServedParam() };",
    ])
    rows = [
        {"id": "C1", "register_rows": ["R1"]}, {"id": "C2", "register_rows": ["R2"]},
        {"id": "C3", "register_rows": ["R3"]}, {"id": "C4", "register_rows": ["R3"]},
        {"id": "C5", "register_rows": ["R5"]},
    ]
    replies = {
        "C1": "DONE: C1\nFiles changed: none\n", "C2": "DONE: C2\nFiles changed: a.py\n",
        "C3": "DONE: C3 produced no change", "C4": "DONE: C4\nFiles changed: b.py",
        "C5": "",
    }
    source = _NO_CHANGE_DRIVER_JS.replace("ROWS", json.dumps(rows)).replace("REPLIES", json.dumps(replies)).replace("BODY", json.dumps(body))
    driver = tmp_path / "no_change_driver.js"
    driver.write_text(source, encoding="utf-8")
    proc = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30, **no_console_creationflags())
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert sorted(out["regs"]) == ["R1", "R5"]
    assert sorted(out["param"]["rework"]) == ["R1", "R5"] and out["param"]["served"] == ["R1", "R2", "R3", "R5"]


def _run_late_served_param(tmp_path, manifest) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    body = "\n".join([
        "const _resumeLedger = false; let _noChangeRegs = [];",
        _between(_compose(), "const _lateServedParam = () => {", r"\n\s*};"),
        "S.out = _lateServedParam();",
    ])
    source = _NO_CHANGE_DRIVER_JS.replace("{ rows: ROWS }", json.dumps(manifest)).replace("REPLIES", "{}").replace("BODY", json.dumps(body))
    driver = tmp_path / "served_param_driver.js"
    driver.write_text(source, encoding="utf-8")
    proc = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30, **no_console_creationflags())
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_late_served_param_includes_register_ids_of_engine_rows(tmp_path) -> None:
    manifest = {"rows": [{"id": "C1", "register_rows": ["R1"]}], "engine_rows": [{"id": "C5", "register_rows": ["R2"]}, {"id": "C6"}]}
    assert sorted(_run_late_served_param(tmp_path, manifest)["served"]) == ["R1", "R2"]


def test_late_served_param_still_omits_a_register_id_no_row_carries(tmp_path) -> None:
    manifest = {"rows": [{"id": "C1", "register_rows": ["R1"]}], "engine_rows": [{"id": "C5"}]}
    assert _run_late_served_param(tmp_path, manifest) == {"served": ["R1"]}
    assert _run_late_served_param(tmp_path, {"rows": [], "engine_rows": [{"id": "C5"}]}) == {}


def test_a_rework_row_the_post_execute_read_handled_runs_one_follow_up_wave_then_is_judged(tmp_path) -> None:
    first = {"late_rows": ["R2"]}
    out = _run_composed_late_legs([first, {"late_rows": ["R2"], "rework_rows": ["R2"]}], tmp_path, host_reads=True)
    labels = [e for e in out["order"] if isinstance(e, str)]
    assert labels.count("ledger-late") == 2 and len([x for x in labels if x.endswith("C2")]) == 2, labels
    assert out["halted"] is None and out["verifyIds"] == ["R2"] and out["rows"] == ["C1", "C2"]
    plain = _run_composed_late_legs([first, {"late_rows": ["R2"]}], tmp_path, host_reads=True)
    assert [e for e in plain["order"] if isinstance(e, str)].count("ledger-late") == 1


def test_the_script_carries_one_reopen_before_commit_and_the_judgeable_refusal_route() -> None:
    script = _compose()
    assert script.count("_followUpLeg = async (_ids, _rework) =>") == 1
    assert script.count("_followUpDone = true;") == 1
    assert script.count("_reopenVerify = async (_ids) =>") == 1
    assert script.count("await _reopenVerify(_r.ids);") == 1
    commit = script.index("const _commitStage = ")
    assert script.index("await _reopenPass(true)") > commit
    assert script.index("await _reopenPass(true)") < script.index("_commit = await _commitStage();")
    refusal = script.index("_commit.refused === 'ledger-row-judgeable' && !_jrd")
    assert script.count("await _reopenVerify(_jids)") == 1 and refusal > commit
    assert "UNJUDGED" not in script[refusal:refusal + 600].upper()


def test_a_row_revised_after_the_final_read_lands_on_refire_and_the_refire_stages_both_rows(repo) -> None:
    manifest = _stage(repo)
    rl.write_late_leg_witness(record_dir(repo, RUN), True)
    r2 = _revise(repo, "also cover Windows")["item"]
    read = rl._late_rows_handler({"run_id": RUN, "verify_read": True}, repo_root=repo)
    assert read["late_rows"] == [r2]
    assert rl.verify_staged(record_dir(repo, RUN))
    closed = rl._late_rows_handler(
        {"run_id": RUN, "after_verify": True, "judged": [*manifest["ledger_item_ids"], r2], "close": True}, repo_root=repo,
    )
    assert closed["late_rows"] == []

    out = _revise(repo, "and cover macOS")
    r3 = out["item"]
    assert out["lands_on_refire"] is True and out["next"]["kind"] == "refire"
    assert "next stage claims" not in json.dumps(out)
    assert r2 not in manifest["ledger_item_ids"] and r3 not in manifest["ledger_item_ids"]

    # The refire follows the first run's end, which drops its staged footprint; while it lived,
    # the refire would rightly park behind it at stage-wait.
    live_run_index.remove(repo, RUN)
    (repo / "pkg").mkdir(exist_ok=True)
    refire = ask_gate._handler({"sizing_path": REL, "run_id": "refire1", "writes": ["pkg/C1.py"]}, repo)
    assert refire["halt"] is None, refire
    (repo / "scratch" / "warp" / "refire1.workflow.mjs").write_text("// run script without an inline slot\n", encoding="utf-8")
    params = {"run_id": "refire1", "plan_path": PLAN_REL, "writes": ["pkg/C1.py"], "commit_sizing_path": REL}
    reply = ask_stage._handler(params, repo)
    assert reply.get("manifest_handle"), reply
    restaged = json.loads((record_dir(repo, "refire1") / "manifest.json").read_text(encoding="utf-8"))
    assert {r2, r3} <= set(restaged["ledger_item_ids"]), restaged["ledger_item_ids"]


def test_the_composed_script_with_the_reopen_and_follow_up_legs_parses(tmp_path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    script = tmp_path / "composed.mjs"
    script.write_text("async function composed() {\n" + _compose().replace("export const", "const") + "\n}\n", encoding="utf-8")
    proc = subprocess.run([node, "--check", str(script)], capture_output=True, text=True, timeout=60, **no_console_creationflags())
    assert proc.returncode == 0, proc.stderr[:1500]
