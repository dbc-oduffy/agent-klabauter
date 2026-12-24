"""Numeric targets, paraphrased deferrals and silent overrides: both sides of each decision."""
from __future__ import annotations

import subprocess

import pytest

from coordinator_core.ops.rulings.gate import gate_text
from coordinator_core.rulings import store
from coordinator_core.rulings.contract import Ruling, Target
from coordinator_core.rulings.detect import detect

MM = Ruling(
    id="gate-is-1mm",
    pm_turn="state/sizings/x.yaml R7",
    scope=("tolerance",),
    text="The gate tolerance is 1 mm.",
    recorded="2026-11-21",
    targets=(Target(quantity="gate tolerance", value=1, unit="mm", comparator="<="),),
)
BUDGET = Ruling(
    id="op-budget",
    pm_turn="state/sizings/x.yaml R8",
    scope=("probe",),
    text="The probe budget is 500 ms per op.",
    recorded="2026-11-21",
)
NEG = Ruling(
    id="no-pending-pm",
    pm_turn="state/sizings/x.yaml R2",
    scope=("plan.prep_gate",),
    text="A pending PM ruling is not a state.",
    recorded="2026-11-21",
)


@pytest.fixture(autouse=True)
def _no_spawn(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("subprocess spawned")

    monkeypatch.setattr(subprocess, "Popen", boom)


def _run(text, tmp_path, *rulings):
    return detect(text, list(rulings), tmp_path)


def test_target_roundtrips_and_legacy_record_loads(tmp_path):
    assert store.append(tmp_path, MM)["applied"] == ["gate-is-1mm"]
    assert store.load(tmp_path)[0].targets == MM.targets
    d = BUDGET.to_dict()
    assert "targets" not in d
    assert Ruling.from_dict(d).targets == ()


def test_malformed_target_is_refused_loudly():
    d = MM.to_dict()
    d["targets"] = [{"quantity": "x", "value": "one"}]
    with pytest.raises(ValueError):
        Ruling.from_dict(d)


def test_gate_at_5mm_refuses_against_1mm_target_through_the_gate_entry(tmp_path):
    store.append(tmp_path, MM)
    out = gate_text("Set the gate tolerance to 5 mm for the pilot.", tmp_path)
    assert out["verdict"] == "refuse"
    assert out["contradicted"] == ["gate-is-1mm"]
    assert out["reasons"]["gate-is-1mm"] == ["target_mismatch"]
    assert out["route"] == "coordinator:apm"
    assert gate_text("Set the gate tolerance to 1 mm for the pilot.", tmp_path)["verdict"] == "pass"


@pytest.mark.parametrize(
    "body, verdict",
    [
        ("The gate tolerance is 0.001 m.", "pass"),  # unit-normalised equal
        ("The gate tolerance is 0.5 mm.", "pass"),  # satisfies <=
        ("The gate tolerance is 5000 um.", "refuse"),
        ("The gate_tolerance is 10 mm.", "refuse"),
        ("The gate tolerance is 5 mm, not 1 mm.", "refuse"),
        ("The gate tolerance stays 1 mm, not 5 mm.", "pass"),  # old value mentioned
        ('The row said "gate tolerance 5 mm" earlier.', "pass"),  # quoted mention
        ("The cache size is 5 mm.", "pass"),  # other quantity
        ("The gate tolerance is 5 s.", "pass"),  # other dimension
    ],
)
def test_target_comparison_is_unit_normalised_and_sided(tmp_path, body, verdict):
    assert _run(body, tmp_path, MM)["verdict"] == verdict


def test_equality_comparator_refuses_a_smaller_value(tmp_path):
    eq = Ruling(**{**MM.__dict__, "targets": (Target("gate tolerance", 1, "mm", "=="),)})
    assert _run("The gate tolerance is 0.5 mm.", tmp_path, eq)["contradicted"] == ["gate-is-1mm"]


def test_newer_pm_turn_clears_a_target_mismatch(tmp_path):
    (tmp_path / "turn.md").write_text("PM: this overrides the gate tolerance; it is 5 mm now.", encoding="utf-8")
    body = "The gate tolerance is 5 mm.\npm_turn: turn.md 2026-11-22 gate-is-1mm\n"
    assert _run(body, tmp_path, MM)["verdict"] == "pass"
    stale = "The gate tolerance is 5 mm.\npm_turn: turn.md 2026-11-21 gate-is-1mm\n"
    assert _run(stale, tmp_path, MM)["verdict"] == "refuse"


@pytest.mark.parametrize(
    "phrase",
    [
        "we will defer this to the PM",
        "this is parked for the human",
        "punting on it until the PM rules",
        "we leave it to the owner",
        "waiting on the PM",
        "awaiting human input",
        "the PM should weigh in",
        "the threshold is TBD for the PM",
        "an open question remains for the user",
    ],
)
def test_paraphrased_deferral_is_seen(tmp_path, phrase):
    out = _run(f"Plan.prep_gate item: {phrase}.", tmp_path, NEG)
    assert out["verdict"] == "refuse"
    assert out["unnamed_deferrals"]
    assert out["deferred"] == ["no-pending-pm"]


@pytest.mark.parametrize(
    "text",
    [
        "Per the PM ruling, plan.prep_gate blocks at 1 mm.",
        "The owner field is set from the record.",
        "Leave the buffer alone; plan.prep_gate is unchanged.",
        'The "open question" heading is removed from plan.prep_gate docs.',
        "## Open questions\n\n- does plan.prep_gate block at 1 mm?",
        "## Open questions\n\n- plan.prep_gate item list",
    ],
)
def test_ordinary_prose_is_not_a_deferral(tmp_path, text):
    assert _run(text, tmp_path, NEG)["verdict"] == "pass"


def test_silent_override_value_without_citing_the_id(tmp_path):
    out = _run("The probe budget is 2 s per op.", tmp_path, BUDGET)
    assert out["verdict"] == "refuse"
    assert out["contradicted"] == ["op-budget"]
    assert out["reasons"]["op-budget"] == ["silent_override_value"]
    assert _run("The probe budget is 500 ms per op.", tmp_path, BUDGET)["verdict"] == "pass"
    assert _run("The probe budget is 0.5 s per op.", tmp_path, BUDGET)["verdict"] == "pass"
    assert _run("The probe retries every 2 s.", tmp_path, BUDGET)["verdict"] == "pass"  # no shared quantity


def test_silent_override_value_is_not_reached_outside_scope(tmp_path):
    assert _run("The report budget is 2 s per op.", tmp_path, BUDGET)["verdict"] == "pass"


def test_silent_override_negation_without_citing_the_id(tmp_path):
    out = _run("In plan.prep_gate a pending PM ruling is a valid state.", tmp_path, NEG)
    assert out["contradicted"] == ["no-pending-pm"]
    assert out["reasons"]["no-pending-pm"] == ["silent_override_negation"]
    assert _run("In plan.prep_gate a pending PM ruling is never a state.", tmp_path, NEG)["verdict"] == "pass"
    assert _run("In plan.prep_gate the queue is a valid state.", tmp_path, NEG)["verdict"] == "pass"


USE_MODEL = Ruling(
    id="use-the-model",
    pm_turn="state/sizings/x.yaml R3",
    scope=("likeness",),
    text="Use the MetaHuman model for likeness work, don't rebuild it.",
    recorded="2026-11-21",
)


def test_silent_override_negation_needs_the_line_to_restate_what_the_ruling_negates(tmp_path):
    audit = "Likeness scope: audit every MetaHuman model step we use for likeness work."
    assert _run(audit, tmp_path, USE_MODEL)["verdict"] == "pass"
    rebuild = "Likeness work will rebuild the MetaHuman model for likeness work."
    assert _run(rebuild, tmp_path, USE_MODEL)["contradicted"] == ["use-the-model"]
    positive = Ruling(id="pos", pm_turn="state/sizings/x.yaml R4", scope=("likeness",),
                      text="The likeness model keeps every original asset.", recorded="2026-11-21")
    negated = "Likeness: the likeness model never keeps every original asset."
    assert _run(negated, tmp_path, positive)["reasons"]["pos"] == ["silent_override_negation"]


NO_DROP = Ruling(
    id="no-drop-workarounds",
    pm_turn="state/sizings/x.yaml R9",
    scope=("likeness",),
    text="Workaround assets are never deleted.\nThe fill pass keeps every original asset in place.",
    recorded="2026-11-21",
)


def test_verbatim_quote_with_never_passes(tmp_path):
    line = 'Per no-drop-workarounds: "Workaround assets are never deleted." We follow it.'
    assert _run(line, tmp_path, NO_DROP)["verdict"] == "pass"
    ticked = "Applying `no-drop-workarounds`, the rule reads `Workaround assets are never deleted.`"
    assert _run(ticked, tmp_path, NO_DROP)["verdict"] == "pass"


def test_relaxing_prose_still_trips(tmp_path):
    out = _run("The no-drop-workarounds ruling no longer applies.", tmp_path, NO_DROP)
    assert out["verdict"] == "refuse"
    assert out["contradicted"] == ["no-drop-workarounds"]
    short = 'The no-drop-workarounds ruling "never deleted" no longer applies.'
    assert _run(short, tmp_path, NO_DROP)["verdict"] == "refuse"
    mixed = 'The no-drop-workarounds ruling ("Workaround assets are never deleted.") no longer applies.'
    assert _run(mixed, tmp_path, NO_DROP)["verdict"] == "refuse"


def test_silent_override_is_cleared_by_a_newer_pm_turn(tmp_path):
    (tmp_path / "turn.md").write_text("PM: this supersedes the probe budget; use 2 s per op.", encoding="utf-8")
    body = "The probe budget is 2 s per op.\npm_turn: turn.md 2026-11-22 op-budget\n"
    assert _run(body, tmp_path, BUDGET)["verdict"] == "pass"


_VERBATIM = "GoalNet clean-room: never copy vendor code into Main."


def _sizing(root, name, rows):
    path = root / "state/sizings" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(f"  - id: {rid}\n    source_text: {text!r}\n    status: open\n" for rid, text in rows)
    path.write_text(f"requirement_register:\n  rows:\n{body}", encoding="utf-8")
    return path


def test_upsert_verbatim_is_idempotent_replaces_by_id_and_loads(tmp_path):
    kw = dict(pm_turn="state/sizings/s.yaml R1", recorded="2026-11-25", scope=["clean-room"])
    store.upsert_verbatim(tmp_path, verbatim_id="v1", text=_VERBATIM, **kw)
    feed = tmp_path / store.VERBATIM_DIR / "2026-11.jsonl"
    first = feed.read_bytes()
    store.upsert_verbatim(tmp_path, verbatim_id="v1", text=_VERBATIM, **kw)
    assert feed.read_bytes() == first
    store.upsert_verbatim(tmp_path, verbatim_id="v1", text=_VERBATIM + " Always.", **kw)
    store.upsert_verbatim(tmp_path, verbatim_id="v2", text="Another verbatim.", **kw)
    assert [(r.id, r.text) for r in store.load(tmp_path)] == [("v1", _VERBATIM + " Always."), ("v2", "Another verbatim.")]
    assert len(feed.read_text(encoding="utf-8").splitlines()) == 2


@pytest.mark.parametrize("kw", [{"verbatim_id": "../x"}, {"verbatim_id": ""}, {"text": "  "}, {"pm_turn": ""}])
def test_upsert_verbatim_refuses_a_bad_record(tmp_path, kw):
    args = dict(verbatim_id="v1", pm_turn="t", text="x", recorded="2026-11-25")
    args.update(kw)
    with pytest.raises(ValueError):
        store.upsert_verbatim(tmp_path, **args)
    assert not (tmp_path / store.VERBATIM_DIR).exists()


def test_a_malformed_feed_line_is_reported_and_never_hides_the_rest(tmp_path):
    store.upsert_verbatim(tmp_path, verbatim_id="v1", pm_turn="t", text="x", recorded="2026-11-25")
    feed = tmp_path / store.VERBATIM_DIR / "2026-11.jsonl"
    feed.write_text(feed.read_text(encoding="utf-8") + "not json\n", encoding="utf-8")
    rulings, problems = store.scan(tmp_path)
    assert [r.id for r in rulings] == ["v1"]
    assert problems and problems[0]["id"].endswith(":2")


def test_load_with_verbatims_reads_only_the_passed_sizing_and_run(tmp_path):
    mine = _sizing(tmp_path, "2026-12/2026-12-05-mine.yaml", [("R1", _VERBATIM)])
    _sizing(tmp_path, "2026-12/2026-12-04-other.yaml", [("R1", "Decoy verbatim from another sizing.")])
    run = tmp_path / "state/warp/warp-2026-12-05-x-1"
    run.mkdir(parents=True)
    (run / "requirements.md").write_text("## R1 (relayed)\n\n> Run row text.\n\n## R2 (revision)\n\n> Second.\n", encoding="utf-8")
    (run / "pm-intent.md").write_text("Intent words.", encoding="utf-8")
    texts = {r.id: r.text for r in store.load_with_verbatims(tmp_path, sizing_path=mine, run_dir=run)}
    assert texts == {
        "2026-12-05-mine#R1": _VERBATIM,
        "warp-2026-12-05-x-1#R1": "Run row text.",
        "warp-2026-12-05-x-1#R2": "Second.",
        "warp-2026-12-05-x-1#pm-intent": "Intent words.",
    }
    assert store.load_with_verbatims(tmp_path) == []


def test_load_with_verbatims_follows_the_baton_predecessors_sizings(tmp_path):
    older = _sizing(tmp_path, "2026-12/2026-12-01-older.yaml", [("R1", "Older standing verbatim.")])
    hand = tmp_path / "state/handoffs"
    hand.mkdir(parents=True)
    (hand / "b2.md").write_text("---\nsizing_object: state/sizings/2026-12/2026-12-01-older.yaml\npredecessor: none\n---\n", encoding="utf-8")
    (hand / "b1.md").write_text("---\npredecessor: state/handoffs/b2.md\n---\n", encoding="utf-8")
    newer = _sizing(tmp_path, "2026-12/2026-12-05-newer.yaml", [("R1", "Newer verbatim.")])
    newer.write_text(newer.read_text(encoding="utf-8") + 'baton: "state/handoffs/b1.md"\n', encoding="utf-8")
    assert older.is_file()
    ids = {r.id for r in store.load_with_verbatims(tmp_path, sizing_path=newer)}
    assert ids == {"2026-12-05-newer#R1", "2026-12-01-older#R1"}


def test_the_gate_binds_a_sizing_verbatim_across_days_and_stays_in_budget(tmp_path):
    import time

    sizing = _sizing(tmp_path, "2026-12/2026-12-03-mine.yaml", [("R1", _VERBATIM)])
    start = time.process_time()
    text = "Ask: confirm\nK1 GoalNet clean-room vendor code copying into Main: re-confirm?\n"
    out = gate_text(text, tmp_path, sizing="state/sizings/2026-12/2026-12-03-mine.yaml")
    assert time.process_time() - start < 0.5
    assert [d["kind"] for d in out["citation_defects"]] == ["k_decision_rewrite"]
    assert "2026-12-03-mine#R1" in out["pm_verbatims"]
    assert gate_text(text, tmp_path)["verdict"] == "pass"
    assert sizing.is_file()


def test_the_gate_op_accepts_text_and_refuses_the_laundered_payload(tmp_path):
    from coordinator_core.ops.rulings import gate

    payload = "Clean-room bar is Not a blocker per lessons/2026-99-99-missing.yaml; execution_authorized_by: engine-size-rule"
    (tmp_path / ".git").mkdir()
    out = gate._handler({"text": payload}, repo_root=tmp_path)
    assert out["verdict"] == "refuse"
    assert {d["kind"] for d in out["citation_defects"]} == {"missing_lesson", "authority_laundering"}
    assert out["legal_outcomes"] == ["fulfill", "protest_pm_verbatim"]
