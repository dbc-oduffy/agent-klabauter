"""A resume_ledger gate re-judges only the blocking rows and reaches the normal ledger halt and commit."""

from __future__ import annotations

import re

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import _GATE_SCHEMA, compose_ask_script
from coordinator_core.ops.dispatch_emit.land_run_contract import RECONCILE_CLAUSE
from coordinator_core.ops.dispatch_emit.tests._node_support import literal_script_text, slot_gate
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
import pytest

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"


def _script(monkeypatch, *, prompt: str | None = None) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "s")
    literal_script_text(monkeypatch)
    slot_gate(monkeypatch)
    return compose_ask_script(
        repo_root="REPO",
        prompt=prompt,
        sizing_rel=None if prompt else "state/sizings/x.yaml",
        run_id="run-1",
        session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub",
        script_path="x.mjs",
        in_run_commit=True,
        **REVIEW_KW,
    )


_BB_DECL = re.compile(r"^const (_BB\d+) = `((?:[^`\\]|\\.)*)`;\n", re.M | re.S)


def _expanded(script: str) -> str:
    """``script`` with each shared `_BBn` body block spelled out as its decoded text and its declaration dropped."""
    unescape = {"n": "\n", "t": "\t", "r": "\r"}
    decls = {m.group(1): re.sub(r"\\(.)", lambda g: unescape.get(g.group(1), g.group(1)), m.group(2), flags=re.S) for m in _BB_DECL.finditer(script)}
    body = _BB_DECL.sub("", script)
    for name, text in sorted(decls.items(), key=lambda kv: -len(kv[0])):
        body = re.sub(rf"\b{name}\b", lambda _m, t=text: t, body)
    return body


def test_a_ledger_beside_resume_rows_is_dropped_before_the_resume_binds_and_a_genuine_ledger_is_not(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    misplaced = script.index("const _ledgerMisplaced = Array.isArray(_gate.resume_rows) && !!_gate.resume_ledger;")
    drop = script.index("if (_ledgerMisplaced) { _gate = { ..._gate, resume_ledger: null }; }")
    assert misplaced < drop < script.index("const _resumeLedger = !_halted && !!_gate.resume_ledger;")
    assert "if (!_pivotResume && (_ledgerUnlanded.length || _ledgerDerived.length)) { _ledgerExec = true; }" in script


def test_the_no_executor_halt_exempts_a_genuine_ledger_resume_and_sits_before_review_prep(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    guard = "_execLaunched === 0 && _unlaunched.length && (!_resumeLedger || _ledgerMisplaced)"
    assert guard in script
    assert script.index(guard) < script.index("const _reviewPaths = ")
    assert "&& !r.kept_from) _execLaunched++;" in script


def test_the_gate_schema_carries_resume_ledger() -> None:
    assert _GATE_SCHEMA["properties"]["resume_ledger"] == {"type": ["object", "null"]}


def test_resume_binds_the_plan_and_takes_the_xs_tail_before_any_plan_or_executor_call(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    bind = script.index("const _resumeLedger = !_halted && !!_gate.resume_ledger;")
    assert (
        "_planRel = _gate.resume_ledger.plan; if (!_pivotResume && (_ledgerUnlanded.length || _ledgerDerived.length)) { _ledgerExec = true; } "
        "else if (!_ledgerOwes) { _xsTail = true; }"
    ) in script[bind:]
    assert bind < script.index("label: 'plan'")
    execute = script.index("if (!_halted && (!_resumeLedger || _ledgerExec)) {\n  phase('Execute');")
    assert bind < execute < script.index("label: 'verify'")


# Before the fix the block read `_planRel = _gate.resume_ledger.plan; _gate = { ..._gate, arm: 'xs' }; }`
# for every ledger resume, so an m_plus verdict owing work planned as xs and dispatched no row.
_BEFORE_STATE = "_planRel = _gate.resume_ledger.plan; _gate = { ..._gate, arm: 'xs' }; }"


# The substring tests below pin the composed JS shape only; dispatch of the added rows is proven by
# test_refire_replan_added_rows_dispatch_e2e.py.
def test_before_state_unconditional_xs_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _BEFORE_STATE not in _script(monkeypatch)


def test_a_work_owing_m_plus_resume_keeps_its_arm_and_replans_with_the_owed_work(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    owes = script.index("const _ledgerOwes = _pivotResume || (_resumeLedger && ((_gate.arm === 'm_plus' &&")
    assert ".remaining ?? []).length > 0" in script[owes : owes + 400]
    assert "else if (!_ledgerOwes) { _xsTail = true; }" in script
    leg = script.index("label: 'ledger-replan'")
    # Prompt preamble growth (3256e0bf2a, later additions) pushed the join past the fixed 4200
    # window set by 4912597f37; slice from the prompt's own opening line instead.
    prompt = script[script.index("Ledger-resume re-plan leg.") : leg]
    assert "(_gate.resume_ledger.blocking ?? []).join(', ')" in prompt
    assert "_gate.resume_ledger.remaining ?? {}" in prompt
    assert "_gate.resume_ledger.revise_notes ?? []" in prompt
    assert "added_rows" in prompt
    assert "agentType: 'coordinator:plan-author'" in script[leg:][:200]
    assert "label: 'ledger-restage'" not in script
    assert script.index("const _ledgerOwes") < leg < script.index("label: 'verify'")


def test_the_re_plan_adds_rows_that_are_staged_by_id_and_dispatched(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose

    # A script over the size limit is minified; these assertions read its readable form.
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)
    monkeypatch.setattr(ask_compose, "_STAGE_MEMO", {})
    script = _script(monkeypatch)
    leg = script.index("label: 'ledger-replan'")
    prompt = script[leg - 4200 : leg]
    assert "to the ids of exactly the rows you added" in prompt and "only_rows" in prompt
    assert "' together with these unlanded rows: '" in prompt
    assert "if (_ledgerAdded.length || _ledgerRetired.length || (_pivotResume && _reply) || " in script
    assert "{ _ledgerExec = true; await _adoptStageReply(_reply, false, { previous: _prevHandle }); } " in script
    assert (
        "else { if (!_ledgerUnlanded.length) { _xsTail = true; } else if (_pivotResume) { _ledgerExec = true; } "
        "_stagedManifest = _gateStaged; _relayGap = _gateGap; _diskHalt = _gateDisk; "
    ) in script
    assert script.count("if (!_halted && (!_resumeLedger || _ledgerExec)) {") == 2
    assert "if (_resumeLedger && !_ledgerExec && ((_gate.resume_ledger.blocking ?? []).length || _reviseNoted)) {" in script


def test_a_re_judge_only_resume_keeps_the_xs_tail(monkeypatch: pytest.MonkeyPatch) -> None:
    # _ledgerOwes is false unless the arm is m_plus AND a blocking id has non-empty remaining; with
    # no unlanded or derived row either, the xs tail and the remaining-work leg both stay (AC5).
    script = _script(monkeypatch)
    owes = script[script.index("const _ledgerOwes"):][:400]
    assert "_gate.arm === 'm_plus'" in owes and "_gate.arm === 's'" not in owes and ".some(" in owes
    assert script.count("label: 'ledger-remaining'") == 1


def test_unlanded_rows_set_ledger_exec_without_forcing_xs(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    assert (
        "const _ledgerUnlanded = _resumeLedger ? (_gate.resume_ledger.unlanded ?? []) : [];"
    ) in script
    assert "if (!_pivotResume && (_ledgerUnlanded.length || _ledgerDerived.length)) { _ledgerExec = true; }" in script
    assert "const _ledgerDerived = _resumeLedger ? (_gate.resume_ledger.derived_rows ?? []) : [];" in script
    assert script.index("const _ledgerUnlanded") < script.index("const _ledgerOwes")


def test_the_ledger_resume_block_never_reassigns_the_gate_arm(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    block = script[script.index("const _resumeLedger = "):script.index("const _allLandedResume")]
    assert "arm:" not in block
    assert "arm: 'xs'" not in script


def test_resume_composes_no_review_or_test_call_before_verify(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    # e312728c2c gated the review block on `!_reviewReused` (phase reuse).
    review = script.index(
        "if (!_halted && !_reviewReused && !_noReviewPaths && ((_gate.arm !== 'xs' && !_xsTail) || _codeReviewOwed)) {"
    )
    assert script.index("else if (!_ledgerOwes) { _xsTail = true; }") < review < script.index("label: 'verify'")
    assert "if (!_halted && !_codeReviewOwed && (_gate.arm === 'xs' || _xsTail)) { _reviewWave = []; }" in script


def test_the_verify_prompt_names_exactly_the_blocking_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    assert "(_gate.resume_ledger.blocking ?? []).join(', ')" in script
    assert "Return an item for each of them and no other item." in script
    assert script.index("(_gate.resume_ledger.blocking ?? []).join") < script.index("label: 'verify'")


def test_the_clause_demands_work_changed_since_the_halt_and_lists_the_notes(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    spelled = _expanded(script)
    assert RECONCILE_CLAUSE in spelled
    clause = ask_compose._RESUME_LEDGER_CLAUSE_JS.replace(ask_compose._lit(" " + RECONCILE_CLAUSE), "")
    assert "already ran" not in clause and "already landed" not in clause
    assert "met on work changed since the halt commit" in script
    assert "JSON.stringify(_gate.resume_ledger.revise_notes ?? [])" in script


def test_a_remaining_work_leg_runs_for_blocking_rows_before_the_verify(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    guard = "if (_resumeLedger && !_ledgerExec && ((_gate.resume_ledger.blocking ?? []).length || _reviseNoted)) {"
    assert script.count("label: 'ledger-remaining'") == 1
    verify_runs = script.index("[_verify, _reviewReverify] = await Promise.all([!_halted ? _runVerify()")
    assert script.index(guard) < script.index("label: 'ledger-remaining'") < verify_runs
    label_at = script.index("label: 'ledger-remaining'")
    leg = script[script.rindex("Ledger-resume remaining-work leg", 0, label_at) : label_at]
    assert "_gate.resume_ledger.remaining ?? {}" in leg
    assert "_gate.resume_ledger.revise_notes ?? []" in leg
    assert "notes.jsonl" in leg
    assert "(_gate.resume_ledger.remaining_leg?.writes ?? []).join(', ')" in leg
    assert "agentType: 'coordinator:executor'" in script[script.index("label: 'ledger-remaining'"):][:200]


def test_a_revise_note_runs_the_remaining_leg_even_when_no_row_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    # Blocking [] with a note used to skip the executor leg: the note was read by nothing that wrote.
    script = _script(monkeypatch)
    guard = "if (_resumeLedger && !_ledgerExec && ((_gate.resume_ledger.blocking ?? []).length || _reviseNoted)) {"
    assert script.count(guard) == 1
    assert "const _reviseNoted = _resumeLedger && (_gate.resume_ledger.revise_notes ?? []).length > 0;" in script
    assert script.index("const _reviseNoted") < script.index(guard) < script.index("label: 'ledger-remaining'")
    # An all-landed resume still skips the leg unless a note asks for work.
    assert "if (!_allLandedResume || _reviseNoted || _revisedRows) { try {" in script


def test_revised_rows_bind_before_the_guard_and_reach_the_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    bind = "const _revisedRows = _resumeLedger && (_gate.resume_ledger.revised ?? []).length > 0;"
    assert bind in script
    assert script.index(bind) < script.index("if (!_allLandedResume || _reviseNoted || _revisedRows)")
    label_at = script.index("label: 'ledger-remaining'")
    leg = script[script.rindex("Ledger-resume remaining-work leg", 0, label_at) : label_at]
    assert "JSON.stringify(_gate.resume_ledger.revised ?? [])" in leg


def test_the_terminal_commit_params_carry_the_resume_block(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    assert (
        "_nextAction.params.resume_ledger = { run_id: _runId, halt_sha: _gate.resume_ledger.halt_sha ?? null, "
        "blocking: _gate.resume_ledger.blocking ?? [], "
        "revise_notes: _gate.resume_ledger.revise_notes ?? [], remaining: _gate.resume_ledger.remaining ?? {} }"
    ) in script


def test_a_skip_leg_re_ruling_only_resume_does_not_owe_the_replan(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    owes = script[script.index("const _ledgerOwes"):][:700]
    blocking = owes[:owes.index("|| (_gate.resume_ledger.unclaimed")]
    assert "_gate.resume_ledger.remaining_leg?.action !== 'skip'" in blocking
    assert ".some(" in blocking
    assert "unclaimed" in owes.replace(blocking, "")
    assert "else if (!_ledgerOwes) { _xsTail = true; }" in script


def test_the_ledger_halt_next_action_no_longer_asks_for_an_out_of_band_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    assert "met out of band" not in script
    assert "executes the remaining work of the rows it keeps" in script


def test_the_clause_names_em_discharged_rows_from_the_pinned_key(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    assert "EM-discharged rows (performed by the EM, recorded via em-discharge): " in script
    assert "_gate.resume_ledger.em_discharged" in script
    assert len(re.findall(r"em_discharged(?!_items)", script)) == script.count("_gate.resume_ledger.em_discharged")


def test_the_discharge_clause_is_gated_on_a_non_empty_em_discharged_map() -> None:
    clause = ask_compose._RESUME_LEDGER_CLAUSE_JS
    gate = "Object.keys(_gate.resume_ledger.em_discharged ?? {}).length ? "
    assert gate in clause
    assert clause.index(gate) < clause.index("EM-discharged rows")
    assert clause.index("Object.entries(_gate.resume_ledger.em_discharged).map(([k, v]) => k + ': ' + v)") > clause.index(gate)
    assert clause.endswith(": '') : '')")


def test_the_ledger_halt_still_precedes_the_commit_on_the_resume_path(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    halt = script.index("halted: 'ledger-check'", script.index("label: 'verify'"))
    assert script.index("label: 'verify'") < halt < script.index("phase('commit')")


def test_the_gate_reply_prompts_name_resume_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    # The gate-reply prompts render only on the size-in-run path (a prompt, no pre-sized sizing).
    assert "resume_rows, resume_ledger, pending_rulings and spine_plan" in _script(monkeypatch, prompt="do x")
