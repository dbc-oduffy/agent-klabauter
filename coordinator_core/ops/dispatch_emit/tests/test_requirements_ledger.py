"""requirements_ledger: the run's PM requirements as requirement_register rows -- bind, revise,
the view stages read, the one pass rule, and the write-back after the commit."""

from __future__ import annotations

import os
import subprocess
import time

import pytest
import yaml

from coordinator_core.session_hub_path import session_dir_for
from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

pytestmark = pytest.mark.complete

RUN = "ask-20261013T000000-abc123"
REL = "state/sizings/2026-10-13-ledger.yaml"


@pytest.fixture(autouse=True)
def _wired_commands_pass(monkeypatch):
    """The verdict's `wired` commands are placeholders; `apply_verdict` would demote them unrerunnable."""
    monkeypatch.setattr(
        rl, "_rerun_wired_commands",
        lambda repo_root, items: {i["command"]: {"passed": True, "reason": "", "output": ""} for i in items if i.get("command")},
    )


@pytest.mark.parametrize("successor_state", [None, "running", "exited"])
def test_fire_exit_reconciles_staged_child_and_checks_live_intake_successor(
    tmp_path, monkeypatch, successor_state
):
    from coordinator_core.ops.workflow_fire import fire

    staged = "warp-2026-11-19-w4-startup-single-enumeration-191581-20261119T223513-fbcfab"
    intake = "ask-20261119T223115-191581"
    script = tmp_path / "scratch" / "warp" / f"{staged}.workflow.mjs"
    records = [{"run_id": intake, "state": "exited", "child_workflows": [str(script)]}]
    if successor_state:
        records.append({"run_id": intake, "state": successor_state})
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd: tmp_path)
    monkeypatch.setattr(fire, "_list_records", lambda directory: records)

    assert rl._fire_worker_exited(tmp_path, staged) is (successor_state != "running")
    assert not rl._fire_worker_exited(tmp_path, staged + "-other")


def _sizing(**extra):
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "S", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}, {"turn": 2, "text": "keep it under 500ms"}],
    }
    doc.update(extra)
    return doc


@pytest.fixture
def repo(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / REL).write_text(yaml.safe_dump(_sizing(), sort_keys=False), encoding="utf-8")
    return tmp_path


@pytest.fixture
def run(repo):
    rl.start(repo, RUN, all_of_pm_ask=False)
    rl.bind(repo, RUN, REL, ask_text="a raw ask")
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_plan_phase

    stamp_plan_phase(repo, RUN)
    return repo, repo / RECORD_DIR_ROOT / RUN


def _rows(repo):
    return rr.read_register((repo / REL).read_text(encoding="utf-8")).rows


def _revise(root, **params):
    return rl._handler({"run_id": RUN, **params}, repo_root=root)


def test_bind_seeds_the_register_in_order_and_is_idempotent(run):
    repo, _d = run
    rl.bind(repo, RUN, REL, ask_text="a raw ask")
    rows = _rows(repo)
    assert [(r["id"], r["source_text"], r["anchor"], r["status"]) for r in rows] == [
        ("R1", "build the op", "pm_verbatims turn 1", "open"),
        ("R2", "keep it under 500ms", "pm_verbatims turn 2", "open"),
        ("R3", "a raw ask", "ask", "open"),
    ]
    ledger = rl.read_ledger(repo, run[1])
    assert ledger.sizing_rel == REL and ledger.all_of_pm_ask is True  # PM words held
    # One list of what the PM asked: no second store beside the register.
    assert not any(p.suffix == ".jsonl" for p in run[1].iterdir())


def test_a_run_emitted_without_a_ledger_is_left_alone(repo):
    assert rl.bind(repo, "other-run", REL) is None
    assert rr.read_register((repo / REL).read_text(encoding="utf-8")) is None
    assert rl.read_ledger(repo, repo / RECORD_DIR_ROOT / "other-run") is None


def test_revise_appends_a_stamped_row_and_rewrites_the_view(run):
    repo, d = run
    out = _revise(repo, verbatim="also cover Windows paths")
    assert out["ok"] is True and out["item"] == "R4" and out["items"] == 4 and out["sizing"] == REL
    assert out["ledger"] == f"{RECORD_DIR_ROOT}/{RUN}/{rl.LEDGER_VIEW_FILE}"
    row = _rows(repo)[-1]
    assert row["anchor"].startswith("revision@") and row["anchor"].endswith("Z")
    view = (d / rl.LEDGER_VIEW_FILE).read_text(encoding="utf-8")
    assert view.index("## R1") < view.index("## R4 (revision") and "> also cover Windows paths" in view


def test_a_revision_before_the_sizing_exists_joins_the_register_at_bind(repo):
    rl.start(repo, RUN)
    out = _revise(repo, verbatim="early revision")
    assert out["ok"] is True and out["item"] == "Q1" and out["sizing"] is None
    rl.bind(repo, RUN, REL, ask_text="the ask")
    rows = _rows(repo)
    assert [r["source_text"] for r in rows] == ["build the op", "keep it under 500ms", "the ask", "early revision"]
    assert rows[-1]["anchor"].startswith("revision@")
    assert not (repo / RECORD_DIR_ROOT / RUN / rl.INBOX_FILE).exists()


def _other_sizing(repo, name, *, age_s):
    """A second sizing whose mtime is `age_s` seconds after (negative: before) the run's bound one."""
    rel = f"state/sizings/{name}.yaml"
    (repo / rel).write_text(yaml.safe_dump(_sizing()), encoding="utf-8")
    base = (repo / REL).stat().st_mtime + age_s
    os.utime(repo / rel, (base, base))
    return rel


def test_bind_of_a_newer_second_sizing_rebinds_and_records_the_earlier(run):
    repo, d = run
    other = _other_sizing(repo, "newer", age_s=1000)
    rl.bind(repo, RUN, other, ask_text="a raw ask")
    record = rl.read_run(d)
    assert record["sizing_rel"] == other and record[rl.EARLIER_SIZINGS_FIELD] == [REL]
    assert rl.read_ledger(repo, d).sizing_rel == other
    assert [r["source_text"] for r in rr.read_register((repo / other).read_text(encoding="utf-8")).rows][-1] == "a raw ask"
    assert (repo / REL).is_file()


def test_bind_of_an_older_sizing_keeps_the_newer_binding(run):
    repo, d = run
    newer = _other_sizing(repo, "newer", age_s=1000)
    rl.bind(repo, RUN, newer)
    older = _other_sizing(repo, "older", age_s=-1000)
    before = (repo / older).read_text(encoding="utf-8")
    rl.bind(repo, RUN, older, ask_text="a raw ask")
    record = rl.read_run(d)
    assert record["sizing_rel"] == newer and record[rl.EARLIER_SIZINGS_FIELD] == [REL, older]
    assert (repo / older).read_text(encoding="utf-8") == before
    assert rl.read_ledger(repo, d).sizing_rel == newer


def test_rebinding_the_bound_sizing_records_no_earlier_sizing(run):
    repo, d = run
    rl.bind(repo, RUN, REL.replace("/", "\\"))
    assert rl.EARLIER_SIZINGS_FIELD not in rl.read_run(d)


def test_bind_of_an_unreadable_second_sizing_still_refuses(run):
    repo, _d = run
    with pytest.raises(rl.LedgerRefused, match="not a file"):
        rl.bind(repo, RUN, "state/sizings/missing.yaml")


def test_start_keeps_the_earlier_sizings(run):
    repo, d = run
    rl.bind(repo, RUN, _other_sizing(repo, "newer", age_s=1000))
    rl.start(repo, RUN)
    assert rl.read_run(d)[rl.EARLIER_SIZINGS_FIELD] == [REL]


def test_start_holds_with_retry_after_and_leaves_no_run_dir_while_handover_pends(repo, tmp_path, monkeypatch):
    from coordinator_core.warm import breadcrumb

    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(tmp_path / "rt"))
    with breadcrumb.hold_handover_pending():
        with pytest.raises(rl.HandoverPending) as held:
            rl.start(repo, RUN)
    assert held.value.reply["status"] == "handover_pending"
    assert held.value.reply["retry_after"] >= 1
    assert not (repo / RECORD_DIR_ROOT / RUN).exists()
    d = rl.start(repo, RUN)
    assert (d / "run-stage.json").is_file()


def test_run_token_bind_sizing_follows_the_newest_sizing(run, monkeypatch):
    repo, _d = run
    session = "s-1"
    run_token.mint(repo, RUN, "scratch/warp/x.workflow.mjs", session_id=session)
    assert run_token.bind_sizing(repo, RUN, REL)
    newer = _other_sizing(repo, "newer", age_s=1000)
    rl.bind(repo, RUN, newer)
    assert run_token.bind_sizing(repo, RUN, newer) and run_token.run_owns_sizing(repo, session, newer)
    older = _other_sizing(repo, "older", age_s=-1000)
    rl.bind(repo, RUN, older)
    assert not run_token.bind_sizing(repo, RUN, older) and not run_token.run_owns_sizing(repo, session, older)


def test_revise_sets_all_of_pm_ask_alone(run):
    repo, d = run
    out = _revise(repo, all_of_pm_ask=True)
    assert out["ok"] is True and out["item"] is None and out["all_of_pm_ask"] is True
    assert "(all_of_pm_ask): yes" in (d / rl.LEDGER_VIEW_FILE).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "params, needle",
    [
        ({}, "needs a non-empty verbatim"),
        ({"verbatim": "   "}, "needs a non-empty verbatim"),
        ({"verbatim": 3}, "must be a string"),
        ({"run_id": "../x", "verbatim": "v"}, "safe path segment"),
        ({"run_id": "never-emitted", "all_of_pm_ask": True}, "emit it first"),
    ],
)
def test_revise_refusals_name_the_cause(run, params, needle):
    repo, _d = run
    out = rl._handler({"run_id": RUN, **params}, repo_root=repo)
    assert needle in out["error"]


def test_run_live_reports_the_unredeemed_run_token(run, monkeypatch):
    repo, _d = run
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda *_a, **_k: True)
    assert _revise(repo, verbatim="a")["run_live"] is False
    token = run_token.mint(repo, RUN, "s.mjs")
    assert _revise(repo, verbatim="b")["run_live"] is True
    assert run_token.redeem(repo, RUN, token, "s.mjs")
    assert _revise(repo, verbatim="c")["run_live"] is False


def test_a_non_live_run_replies_the_refire_next_and_a_live_one_does_not(run, monkeypatch):
    from coordinator_core.warp_fire import fire_command

    repo, _d = run
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda *_a, **_k: True)
    out = _revise(repo, verbatim="a")
    assert out["next"] == {"kind": "refire", "call": fire_command(REL)}
    assert "refire" in out["note"]
    run_token.mint(repo, RUN, "s.mjs")
    live = _revise(repo, verbatim="b")
    assert "next" not in live and "refire" not in live["note"]
    assert "late-row leg" in live["note"] and not live.get("lands_on_refire")


def test_a_stage_receipt_or_a_live_sizing_launch_reads_live_and_names_no_refire(run, monkeypatch):
    from coordinator_core.warm import live_runs

    repo, _d = run
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda *_a, **_k: True)
    assert "next" in _revise(repo, verbatim="idle")
    monkeypatch.setattr(live_runs, "run_is_live", lambda root, run_id: True)
    stage = _revise(repo, verbatim="stage")
    assert stage["run_live"] is True and "next" not in stage
    monkeypatch.setattr(live_runs, "run_is_live", lambda root, run_id: False)
    run_token.mint(repo, "ask-refire", "s.mjs", sizing_rel=REL)
    refire = _revise(repo, verbatim="refire driver")
    assert refire["run_live"] is True and "next" not in refire


def test_a_halted_run_whose_only_live_signal_is_its_own_token_reads_not_live(run, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halted_run

    repo, _d = run
    run_token.mint(repo, RUN, "s.mjs", sizing_rel=REL)
    monkeypatch.setattr(halted_run, "revised_halt", lambda d: {"halted": "x"})
    out = _revise(repo, verbatim="after halt")
    assert out["run_live"] is False and out["next"]["kind"] == "refire"


def test_a_non_live_run_with_no_sizing_names_the_raw_ask_form(repo):
    rl.start(repo, RUN)
    out = _revise(repo, verbatim="early")
    assert out["sizing"] is None and '"ask"' in out["next"]["call"] and '"sizing"' not in out["next"]["call"]


def test_revise_spawns_nothing_and_holds_the_bar(run, monkeypatch):
    repo, _d = run

    def _boom(*_a, **_k):
        raise AssertionError("workflow.revise spawned a process")

    monkeypatch.setattr(subprocess, "Popen", _boom)
    started = time.process_time()
    for n in range(20):
        assert _revise(repo, verbatim=f"revision {n}")["ok"] is True
    assert (time.process_time() - started) / 20 < 0.5


WIRED_EVIDENCE = {"command": "python -m consumer --run", "observed": "consumer reached the output"}


def _verdict(*rows):
    """Items for `rows`; a `wired: True` extra carries the consumer command and output a wired row owes."""
    def item(r):
        extra = r[2] if len(r) > 2 else {}
        met_by = {"met_by": "coordinator_core/ops/dispatch_emit/requirements_ledger.py"} if r[1] == "met" else {}
        return dict(zip(("id", "status"), r[:2]), **met_by, **(WIRED_EVIDENCE if extra.get("wired") is True else {}), **extra)
    return {"items": [item(r) for r in rows]}


def _ledger(run):
    return rl.read_ledger(run[0], run[1])


def test_judge_passes_every_item_met(run):
    assert rl.judge(_ledger(run), _verdict(("R1", "met"), ("R2", "met"), ("R3", "met"))) == {"pass": True, "failures": [], "open": []}


def test_judge_fails_drift_and_an_unjudged_revision(run):
    _revise(run[0], verbatim="late revision")
    out = rl.judge(_ledger(run), _verdict(("R1", "met"), ("R2", "drifted"), ("R3", "met")))
    assert not out["pass"]
    assert {f["id"] for f in out["failures"]} == {"R2", "R4"}


def test_an_omitted_row_is_judgeable_before_the_reopen_closed_marker_and_unjudged_after_it(run):
    _revise(run[0], verbatim="late revision")
    ledger = _ledger(run)
    omitted = _verdict(("R1", "met"), ("R2", "met"), ("R3", "met"))
    arrival = next(i.at for i in ledger.items if i.id == "R4")
    for closed_at in (None, "9999-12-31T23:59:59Z"):
        out = rl.judge(ledger, omitted, reopen_closed_at=closed_at)
        assert out["pass"] is False
        assert out["failures"] == [{"id": "R4", "reason": rl.JUDGEABLE_REASON, "judgeable": True}]
    for closed_at in (arrival, "1970-01-01T00:00:00Z"):
        out = rl.judge(ledger, omitted, reopen_closed_at=closed_at)
        assert out["failures"] == [{"id": "R4", "reason": rl.UNJUDGED_REASON}]


def test_a_judged_row_never_carries_the_judgeable_flag(run):
    _revise(run[0], verbatim="late revision")
    out = rl.judge(_ledger(run), _verdict(("R1", "met"), ("R2", "drifted"), ("R3", "met"), ("R4", "met")))
    assert [f["id"] for f in out["failures"]] == ["R2"] and "judgeable" not in out["failures"][0]


def test_later_revision_cannot_supersede_original_pm_requirement(run):
    _revise(run[0], verbatim="drop the 500ms bar")
    ledger = _ledger(run)
    ok = _verdict(("R1", "met"), ("R2", "superseded", {"superseded_by": "R4"}), ("R3", "met"), ("R4", "met"))
    assert not rl.judge(ledger, ok)["pass"]
    out = rl.judge(ledger, _verdict(("R1", "superseded", {"superseded_by": "R3"}), ("R2", "met"), ("R3", "met"), ("R4", "met")))
    assert [f["id"] for f in out["failures"]] == ["R1"]


def test_original_pm_row_is_mandatory_with_either_all_of_setting(run):
    verdict = _verdict(("R1", "met"), ("R2", "not_met", {"essential": False}), ("R3", "met"))
    assert rl.judge(_ledger(run), verdict)["pass"] is False
    _revise(run[0], all_of_pm_ask=True)
    out = rl.judge(_ledger(run), verdict)
    assert not out["pass"] and "all_of_pm_ask" in out["failures"][0]["reason"]


@pytest.fixture
def run_without_pm_words(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / REL).write_text(yaml.safe_dump(_sizing(pm_verbatims=[]), sort_keys=False), encoding="utf-8")
    rl.start(tmp_path, RUN, all_of_pm_ask=False)
    rl.bind(tmp_path, RUN, REL, ask_text="a raw ask")
    _revise(tmp_path, verbatim="second thing")
    _revise(tmp_path, verbatim="third thing")
    return tmp_path, tmp_path / RECORD_DIR_ROOT / RUN


def test_a_non_essential_item_passes_and_is_listed_open_when_no_pm_words_are_held(run_without_pm_words):
    run = run_without_pm_words
    ledger = _ledger(run)
    assert ledger.all_of_pm_ask is False
    verdict = _verdict(("R1", "met"), ("R2", "not_met", {"essential": False}), ("R3", "met"))
    out = rl.judge(ledger, verdict)
    assert out["pass"] is True and out["open"] == [{"id": "R2", "reason": "non-essential"}]
    _revise(run[0], all_of_pm_ask=True)
    out = rl.judge(_ledger(run), verdict)
    assert not out["pass"] and "all_of_pm_ask" in out["failures"][0]["reason"]
    _revise(run[0], all_of_pm_ask=True)
    out = rl.judge(_ledger(run), verdict)
    assert not out["pass"] and "all_of_pm_ask" in out["failures"][0]["reason"]


def test_not_met_defaults_to_essential(run):
    assert not rl.judge(_ledger(run), _verdict(("R1", "met"), ("R2", "not_met"), ("R3", "met")))["pass"]


@pytest.mark.parametrize(
    "row,expected",
    [
        ({"status": "not_met"}, True),
        ({"status": "not_met", "remaining": []}, True),
        ({"status": "not_met", "remaining": ["", " "]}, True),
        ({"status": "not_met", "remaining": ["tests ran zero tests"]}, False),
        ({"status": "met", "remaining": []}, False),
    ],
)
def test_not_met_without_remaining_reads_the_remaining_line(row, expected):
    assert rl.not_met_without_remaining(row) is expected


def test_not_met_with_no_remaining_and_evidence_reads_met(run):
    row = ("R2", "not_met", {"evidence": "scoped tests pass-with-skips", "remaining": []})
    assert rl.judge(_ledger(run), _verdict(("R1", "met"), row, ("R3", "met")))["pass"]


def test_not_met_with_no_remaining_and_no_evidence_blocks_with_the_reason(run):
    out = rl.judge(_ledger(run), _verdict(("R1", "met"), ("R2", "not_met", {"remaining": []}), ("R3", "met")))
    assert not out["pass"]
    assert out["failures"][0]["reason"].startswith(rl.NOT_MET_NO_REMAINING_REASON + " and no evidence recorded")


def test_not_met_with_a_remaining_line_still_refuses_despite_evidence(run):
    row = ("R2", "not_met", {"evidence": "scoped tests fail", "remaining": ["scoped tests fail"]})
    out = rl.judge(_ledger(run), _verdict(("R1", "met"), row, ("R3", "met")))
    assert not out["pass"] and out["failures"][0]["reason"].startswith("not met")


@pytest.mark.parametrize("all_of", [False, True])
def test_a_gated_pm_row_stays_open_and_prevents_completion(run, all_of):
    if all_of:
        _revise(run[0], all_of_pm_ask=True)
    verdict = _verdict(("R1", "met"), ("R2", "not_met", {"withheld_by": "C9"}), ("R3", "met"))
    out = rl.judge(_ledger(run), verdict, gated={"C9"})
    assert not out["pass"]
    assert out["failures"] == out["open"] == [{"id": "R2", "reason": "withheld_by C9"}]


@pytest.mark.parametrize("gated", [None, [], {"C1"}])
def test_withheld_by_naming_no_gated_chunk_fails(run, gated):
    verdict = _verdict(("R1", "met"), ("R2", "not_met", {"withheld_by": "C7"}), ("R3", "met"))
    out = rl.judge(_ledger(run), verdict, gated=gated)
    assert not out["pass"] and out["open"] == []
    assert out["failures"] == [
        {"id": "R2", "reason": "withheld_by C7 names no gated chunk of the run's manifest"}
    ]


def test_mended_still_withholding_names_only_chunks_a_not_met_row_still_cites():
    verdict = _verdict(
        ("R1", "met", {"withheld_by": "C2"}), ("R2", "not_met", {"withheld_by": "C1"}), ("R3", "not_met"),
    )
    assert rl.mended_still_withholding({"C1", "C2", "C3"}, verdict) == {"C1"}
    assert rl.mended_still_withholding(set(), verdict) == set()
    assert rl.mended_still_withholding({"C1"}, None) == set()
    assert rl.mended_still_withholding({"C1"}, _verdict(("R1", "met"))) == set()
    listed = _verdict(("R1", "not_met", {"withheld_by": ["C1"]}), ("R2", "not_met", {"withheld_by": {"C1": 1}}))
    assert rl.mended_still_withholding({"C1"}, listed) == set()


def test_an_essential_not_met_row_still_fails_beside_a_withheld_one(run):
    verdict = _verdict(("R1", "not_met"), ("R2", "not_met", {"withheld_by": "C9"}), ("R3", "met"))
    out = rl.judge(_ledger(run), verdict, gated={"C9"})
    assert [f["id"] for f in out["failures"]] == ["R1", "R2"]
    assert out["open"] == [{"id": "R2", "reason": "withheld_by C9"}]


def test_open_lists_withheld_and_non_essential_rows_in_ledger_order(run):
    verdict = _verdict(("R3", "met"), ("R2", "not_met", {"withheld_by": "C9"}), ("R1", "met"))
    out = rl.judge(_ledger(run), verdict, gated=("C9",))
    assert not out["pass"]
    assert out["failures"] == [{"id": "R2", "reason": "withheld_by C9"}]
    assert out["open"] == [{"id": "R2", "reason": "withheld_by C9"}]


def test_judge_refuses_unknown_and_duplicate_ids_and_a_shapeless_verdict(run):
    ledger = _ledger(run)
    out = rl.judge(ledger, _verdict(("R1", "met"), ("R1", "met"), ("R2", "met"), ("R3", "met"), ("R9", "met")))
    assert {(f["id"], f["reason"]) for f in out["failures"]} == {("R1", "judged twice")}
    assert [a["id"] for a in out["advisory"]] == ["R9"]
    assert not rl.judge(ledger, None)["pass"]


def test_a_verdict_id_naming_a_gated_chunk_is_ignored_not_judged(run):
    ledger = _ledger(run)
    verdict = _verdict(("R1", "met"), ("R2", "met"), ("R3", "met"), ("X1", "met"))
    assert rl.judge(ledger, verdict, gated=("X1",)) == {"pass": True, "failures": [], "open": []}
    out = rl.judge(ledger, verdict)
    assert out["failures"] == [] and [a["id"] for a in out["advisory"]] == ["X1"]


def test_apply_verdict_writes_met_wired_and_superseded_rows(run):
    repo, _d = run
    _revise(repo, verbatim="drop the 500ms bar")
    verdict = _verdict(
        ("R1", "met", {"wired": True}), ("R2", "superseded", {"superseded_by": "R4"}),
        ("R3", "met", {"wired": False}), ("R4", "met", {"wired": True}),
    )
    rl.apply_verdict(repo, REL, verdict, run_id=RUN, sha="abc1234")
    rows = {r["id"]: r for r in _rows(repo)}
    assert rows["R1"]["status"] == "met" and rows["R1"]["met_by"] == [f"{RUN}@abc1234"]
    assert rows["R2"]["status"] == "open" and "ruling" not in rows["R2"]
    assert rows["R3"]["status"] == "partial" and rows["R3"]["wired"] is False
    assert [i.id for i in _ledger(run).items] == ["R1", "R2", "R3", "R4"]


def test_judge_passes_a_post_commit_item_and_the_landing_writes_it_back(run):
    repo, _d = run
    assert "post_commit" in rl.STATUSES and rl.POST_COMMIT_ACTS == (
        "commit", "sha_reply", "sha_memo", "baton_archive", "plan_implemented", "bug_close",
        "published_check", "installed_build_proof", "index_untrack")
    verdict = _verdict(
        ("R1", "post_commit", {"post_commit_acts": ["commit", "sha_reply"], "wired": True}),
        ("R2", "met", {"wired": True}), ("R3", "met", {"wired": True}),
    )
    assert rl.judge(_ledger(run), verdict) == {"pass": True, "failures": [], "open": []}
    rl.apply_verdict(repo, REL, verdict, run_id=RUN, sha="abc1234")
    rows = {r["id"]: r for r in _rows(repo)}
    assert rows["R1"]["status"] == "met" and rows["R1"]["met_by"] == [f"{RUN}@abc1234"]


@pytest.mark.parametrize("extra,needle", [
    ({}, "no post-commit act"),
    ({"post_commit_acts": []}, "no post-commit act"),
    ({"post_commit_acts": ["push"]}, "'push'"),
])
def test_judge_refuses_a_post_commit_item_without_a_valid_act(run, extra, needle):
    out = rl.judge(_ledger(run), _verdict(("R1", "post_commit", extra), ("R2", "met"), ("R3", "met")))
    assert not out["pass"] and needle in out["failures"][0]["reason"]


def test_a_sha_memo_item_is_written_partial_and_owed(run):
    repo, _d = run
    verdict = _verdict(
        ("R1", "post_commit", {"post_commit_acts": ["commit", "sha_memo"], "wired": True}),
        ("R2", "met", {"wired": True}), ("R3", "met", {"wired": True}),
    )
    assert rl.judge(_ledger(run), verdict)["pass"]
    rl.apply_verdict(repo, REL, verdict, run_id=RUN, sha="abc1234")
    rows = {r["id"]: r for r in _rows(repo)}
    assert rows["R1"]["status"] == "partial" and not rows["R1"].get("met_by")
    assert rl.post_commit_owed(verdict, "abc1234") == [
        {"id": "R1", "acts": ["commit", "sha_memo"], "sha": "abc1234"}
    ]


def test_not_met_with_only_a_commit_remaining_passes_and_lands_met(run):
    repo, _d = run
    verdict = _verdict(
        ("R1", "not_met", {"essential": True, "remaining": ["commit"], "wired": True}),
        ("R2", "met", {"wired": True}), ("R3", "met", {"wired": True}),
    )
    assert rl.judge(_ledger(run), verdict) == {"pass": True, "failures": [], "open": []}
    assert verdict["items"][0]["status"] == "not_met"
    rl.apply_verdict(repo, REL, verdict, run_id=RUN, sha="abc1234")
    rows = {r["id"]: r for r in _rows(repo)}
    assert rows["R1"]["status"] == "met" and rows["R1"]["met_by"] == [f"{RUN}@abc1234"]


def test_not_met_with_a_sha_memo_remaining_lands_partial_and_owed(run):
    repo, _d = run
    verdict = _verdict(
        ("R1", "not_met", {"remaining": ["commit", "sha_memo"], "wired": True}),
        ("R2", "met", {"wired": True}), ("R3", "met", {"wired": True}),
    )
    assert rl.judge(_ledger(run), verdict)["pass"]
    rl.apply_verdict(repo, REL, verdict, run_id=RUN, sha="abc1234")
    assert {r["id"]: r for r in _rows(repo)}["R1"]["status"] == "partial"
    assert rl.post_commit_owed(verdict, "abc1234") == [
        {"id": "R1", "acts": ["commit", "sha_memo"], "sha": "abc1234"}
    ]


@pytest.mark.parametrize("extra", [
    {"remaining": ["commit", "the test is red"]},
    {"remaining": []},
    {},
])
def test_not_met_with_a_pre_commit_gap_or_no_remaining_stays_not_met(run, extra):
    verdict = _verdict(("R1", "not_met", extra), ("R2", "met"), ("R3", "met"))
    assert rl.normalize_verdict(verdict)["items"][0]["status"] == "not_met"
    assert [f["id"] for f in rl.judge(_ledger(run), verdict)["failures"]] == ["R1"]


def test_pm_words_prefers_verbatims_and_never_takes_an_em_paraphrase():
    assert rl.pm_words({"pm_verbatims": [{"text": " a "}, {"text": ""}], "intent": "x"}) == ["a"]
    assert rl.pm_words({"intent": "do x", "intent_source": "pm-verbatim"}) == ["do x"]
    assert rl.pm_words({"intent": "do x", "intent_source": "em-elaborated"}) == []


def test_a_relayed_row_is_a_requirement_and_never_supersedes_a_pm_verbatim(repo):
    rl.start(repo, RUN, all_of_pm_ask=False)
    rl.bind(repo, RUN, REL, relayed_text="relayed words")
    rows = _rows(repo)
    assert [(r["source_text"], r["anchor"]) for r in rows] == [("relayed words", "relayed")]
    ledger = rl.read_ledger(repo, repo / RECORD_DIR_ROOT / RUN)
    assert ledger.items[-1].origin == "relayed"
    assert "relayed" in (repo / RECORD_DIR_ROOT / RUN / rl.LEDGER_VIEW_FILE).read_text(encoding="utf-8")


def test_a_relayed_bind_seeds_no_pm_verbatim_rows(repo):
    rl.start(repo, RUN, all_of_pm_ask=False)
    rl.bind(repo, RUN, REL, relayed_text="relayed words")
    assert not [r for r in _rows(repo) if r["anchor"].startswith("pm_verbatims")]
    assert len(rl.read_ledger(repo, repo / RECORD_DIR_ROOT / RUN).items) == 1


def test_a_relayed_row_never_supersedes_a_pm_verbatim_row(run):
    repo, d = run
    ledger = rl.read_ledger(repo, d)
    out = rl.judge(ledger, {"items": [
        {"id": "R1", "status": "superseded", "superseded_by": "R3"},
        {"id": "R2", "status": "met"}, {"id": "R3", "status": "met"},
    ]})
    assert not out["pass"] and out["failures"][0]["id"] == "R1"


def test_routed_item_must_name_the_engine_root_it_read(run, tmp_path):
    engine = tmp_path / "engine"
    engine.mkdir()
    ledger = _ledger(run)
    routed = {"R1": str(engine)}
    base = [("R2", "met"), ("R3", "met")]
    ok = rl.judge(ledger, _verdict(("R1", "met", {"root_read": [str(engine), "cwd"]}), *base), routed)
    assert ok["pass"]
    assert rl.judge(ledger, _verdict(("R1", "met", {"root_read": str(engine)}), *base), routed)["pass"]
    for extra in ({"root_read": str(run[0])}, {}):
        out = rl.judge(ledger, _verdict(("R1", "met", extra), *base), routed)
        assert [f["id"] for f in out["failures"]] == ["R1"]
        assert "owed the engine root" in out["failures"][0]["reason"]


def test_gated_withheld_not_met_row_passes_without_the_owed_root(run, tmp_path):
    engine = tmp_path / "engine"
    engine.mkdir()
    base = [("R2", "met"), ("R3", "met")]
    verdict = _verdict(("R1", "not_met", {"withheld_by": "G1", "root_read": "elsewhere"}), *base)
    out = rl.judge(_ledger(run), verdict, {"R1": str(engine)}, ["G1"])
    assert not out["pass"] and out["open"] == [{"id": "R1", "reason": "withheld_by G1"}]
    ungated = rl.judge(_ledger(run), verdict, {"R1": str(engine)}, ["G2"])
    assert not ungated["pass"] and {f["id"] for f in ungated["failures"]} == {"R1"}


def test_annotated_root_read_entry_names_the_owed_root(run, tmp_path):
    engine = tmp_path / "engine"
    engine.mkdir()
    base = [("R2", "met"), ("R3", "met")]
    owed = str(engine).replace("\\", "/")
    ledger = _ledger(run)
    for entry in (f"{owed} (engine, read-only)", f"{owed}: read", f"{owed}   "):
        out = rl.judge(ledger, _verdict(("R1", "met", {"root_read": [entry]}), *base), {"R1": str(engine)})
        assert out["pass"], entry
    for entry in (f"{owed}-old (x)", f"{owed}/sub (x)", "elsewhere (x)"):
        out = rl.judge(ledger, _verdict(("R1", "met", {"root_read": [entry]}), *base), {"R1": str(engine)})
        assert not out["pass"], entry


def test_cockpit_r1_shape_gated_withheld_with_annotated_klabauter_root(run):
    owed = "E:/agent-klabauter"  # abs-path-ok: fixture data reproducing the reported verdict
    verdict = _verdict(
        ("R1", "not_met", {"withheld_by": "C2", "root_read": [owed + " (engine repo, owed)"]}),
        ("R2", "met"), ("R3", "met"),
    )
    out = rl.judge(_ledger(run), verdict, {"R1": owed}, ["C2"])
    assert not out["pass"] and out["failures"] == [{"id": "R1", "reason": "withheld_by C2"}]
    annotated_met = _verdict(("R1", "met", {"root_read": [owed + " (engine repo, owed)"]}), ("R2", "met"), ("R3", "met"))
    assert rl.judge(_ledger(run), annotated_met, {"R1": owed})["pass"]


def test_met_row_naming_no_owed_root_is_still_refused(run):
    verdict = _verdict(("R1", "met", {"withheld_by": "C2"}), ("R2", "met"), ("R3", "met"))
    out = rl.judge(_ledger(run), verdict, {"R1": "owed-root"}, ["C2"])
    assert [f["id"] for f in out["failures"]] == ["R1"]
    assert "no root named" in out["failures"][0]["reason"]


def test_unrouted_judgment_ignores_root_read(run):
    verdict = _verdict(("R1", "met", {"root_read": "anywhere"}), ("R2", "met"), ("R3", "met"))
    assert rl.judge(_ledger(run), verdict) == rl.judge(_ledger(run), verdict, {}) == {"pass": True, "failures": [], "open": []}


def _declared(fn):
    from coordinator_core.session import declared_writes

    with declared_writes.collecting() as paths:
        fn()
    return {str(p) for p in paths}


def test_revise_declares_the_run_dir_files_it_wrote(run):
    repo, d = run
    assert _declared(lambda: rl.revise(repo, RUN, verbatim="more")) >= {str(d / "requirements.md")}
    both = _declared(lambda: rl.revise(repo, RUN, verbatim="again", all_of_pm_ask=True))
    assert both >= {str(d / "requirements.md"), str(d / "run.json")}


def test_revise_on_an_unbound_run_declares_the_inbox(repo):
    d = rl.start(repo, RUN)
    got = _declared(lambda: rl.revise(repo, RUN, verbatim="early"))
    assert got >= {str(d / "revisions.jsonl"), str(d / "requirements.md")}


def test_workflow_revise_leaves_the_session_owning_a_current_requirements_md(run, monkeypatch):
    import asyncio

    from coordinator_core.ipc import dispatch_message
    from coordinator_core.session import touch_record

    repo, d = run
    sid = "sid-revise"
    for var in ("CLAUDE_CODE_SESSION_ID", "COORDINATOR_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDE_SESSION_ID", sid)
    rel = f"{RECORD_DIR_ROOT}/{RUN}/requirements.md"
    sink = session_dir_for(repo / ".git", sid) / "touch-record.jsonl"
    sink.parent.mkdir(parents=True)
    touch_record.append_event(
        sink, session_id=sid, agent_id=None, verb=touch_record.VERB_TOUCH, path=rel,
        timestamp=1.0, content_hash="0" * 64,
    )
    msg = {
        "jsonrpc": "2.0", "id": 1, "method": "workflow.revise",
        "params": {"run_id": RUN, "verbatim": "a late revision"}, "_origin_worktree": str(repo),
    }
    assert "error" not in asyncio.run(dispatch_message(msg))
    events = [touch_record.decode_line(line) for line in touch_record.iter_complete_lines(sink.read_bytes())]
    mine = [e for e in events if e.path == rel]
    assert mine[-1].verb == touch_record.VERB_TOUCH and mine[-1].session_id == sid
    assert mine[-1].content_hash in (None, touch_record.compute_content_hash(d / "requirements.md"))
    assert len(mine) > 1


def _spine_plan(body: str) -> str:
    return f"---\ntitle: t\n---\n\n## Tasks\n\n```yaml plan-tasks\n{body}\n```\n"


def test_spine_rows_reads_a_clean_spine_through_the_process_memo_not_a_fresh_parse(monkeypatch):
    def _refuse(*_a, **_k):
        raise AssertionError("fresh yaml parse of a clean spine")

    monkeypatch.setattr(yaml, "safe_load", _refuse)
    plan = _spine_plan("- id: M1\n  writes:\n  - a/b.py\n- id: M2\n  writes:\n  - c/d.py\n")

    rows = rl._spine_rows(plan)

    assert [r["id"] for r in rows] == ["M1", "M2"]
    assert rl._spine_rows(plan) is rl._spine_rows(plan)


def test_spine_rows_keeps_its_historic_result_for_absent_empty_and_malformed_spines():
    assert rl._spine_rows("# no spine here\n") is None
    assert rl._spine_rows(_spine_plan("")) is None
    assert rl._spine_rows(_spine_plan("title: [unclosed")) is None
    assert rl._spine_rows(_spine_plan("key: value")) is None
    mixed = rl._spine_rows(_spine_plan("- id: X1\n- just a string\n"))
    assert mixed == [{"id": "X1"}, "just a string"]


def test_plan_row_writes_unions_every_row_through_the_shared_spine_read(repo):
    plan_rel = "docs/plans/2026-10-13-p.md"
    (repo / "docs" / "plans").mkdir(parents=True)
    (repo / plan_rel).write_text(
        _spine_plan("- id: P1\n  writes:\n  - a\\b.py\n  writes_under:\n  - out/\n- id: P2\n  writes:\n  - c.py\n"),
        encoding="utf-8",
    )
    (repo / REL).write_text(yaml.safe_dump(_sizing(plan=plan_rel), sort_keys=False), encoding="utf-8")

    files, dirs = rl._plan_row_writes(repo, REL)

    assert files == {"a/b.py", "c.py"}
    assert dirs == ["out"]


def test_out_of_scope_of_a_pm_row_without_a_pm_ruling_is_refused_and_names_row_and_ruling(run):
    repo, _d = run
    out = _revise(repo, verbatim="R1 is not needed", out_of_scope=["R1"])
    assert "error" in out and "R1" in out["error"] and "PM verbatim" in out["error"]
    assert "out_of_scope" in out["error"] and _rows(repo)[0]["status"] == "open"


def _pm_ruling_row(text):
    return {
        rr.ROW_ID: "R9", rr.ROW_TEXT: text, rr.ROW_ANCHOR: "pm_verbatims turn 3", rr.ROW_SURFACE: rl.ROW_SURFACE,
        rr.ROW_STATUS: rr.STATUS_DEFERRED, rr.ROW_CLAIMED_BY: [],
        rr.ROW_RULING: {rr.RULING_SOURCE: "pm", rr.RULING_QUOTE: text, rr.RULING_REF: "T3", rr.RULING_ON: "2026-10-13"},
    }


def test_register_quote_on_another_row_cannot_waive_the_pm_requirement(run):
    repo, _d = run
    ruling = "drop the op, it is out of scope"
    rl._mutate_register(repo, REL, lambda rows: [*rows, _pm_ruling_row(ruling)])
    out = _revise(repo, verbatim=ruling, out_of_scope=["R1"])
    assert rr.PM_DISPOSITION_REASON in out["error"]
    assert _rows(repo)[0]["status"] == "open"


def test_out_of_scope_of_a_pm_row_with_a_too_short_quote_is_refused(run):
    repo, _d = run
    out = _revise(repo, verbatim="500ms", out_of_scope=["R1"])
    assert "error" in out and _rows(repo)[0]["status"] == "open"


def test_out_of_scope_of_a_pm_row_with_a_stray_fragment_of_a_long_pm_turn_is_refused(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    long_turn = "keep every one of the likeness swaps in this run and never drop a single one of them"
    doc = _sizing(pm_verbatims=[{"turn": 1, "text": "build the op"}, {"turn": 2, "text": long_turn}])
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    rl.start(tmp_path, RUN, all_of_pm_ask=False)
    rl.bind(tmp_path, RUN, REL, ask_text="a raw ask")
    out = _revise(tmp_path, verbatim="likeness swaps in this run", out_of_scope=["R1"])
    assert "error" in out and "R1" in out["error"] and _rows(tmp_path)[0]["status"] == "open"
    rl._mutate_register(tmp_path, REL, lambda rows: [*rows, _pm_ruling_row(long_turn)])
    out = _revise(tmp_path, verbatim=long_turn, out_of_scope=["R1"])
    assert rr.PM_DISPOSITION_REASON in out["error"]
    assert _rows(tmp_path)[0]["status"] == "open"


def test_out_of_scope_of_original_ask_preserves_r3(run):
    repo, _d = run
    before = _rows(repo)
    refused = _revise(repo, verbatim="the raw ask is out", out_of_scope=["R3"])
    assert rr.PM_DISPOSITION_REASON in refused["error"]
    assert _rows(repo) == before


def _halt(d, halted, **extra):
    import json
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import STATUS_HALTED

    (d / halted_run.HALTED_FILE).write_text(json.dumps({"status": STATUS_HALTED, "halted": halted, **extra}), encoding="utf-8")


def test_revise_of_a_run_halted_for_another_cause_is_not_refused_as_failed(run):
    repo, d = run
    _halt(d, "refusal", sizing_rel=REL)
    out = _revise(repo, verbatim="a later word")
    assert "failed (halted" not in str(out.get("error", ""))


def _revise_by_sizing(root, **params):
    return rl._handler(params, repo_root=root)


def _halt_indexed(d):
    from coordinator_core.ops.dispatch_emit import halted_run

    halted_run.write_halt_marker(d, halted="refusal", sizing_rel=REL)


def test_revise_by_sizing_resolves_the_halted_run(run):
    repo, d = run
    _halt_indexed(d)
    out = _revise_by_sizing(repo, sizing=REL, verbatim="a word sent by sizing")
    assert out["ok"] is True and out["run_id"] == RUN and out["sizing"] == REL
    assert _rows(repo)[-1]["source_text"] == "a word sent by sizing"


def test_revise_by_sizing_with_no_halted_run_refuses_by_name(run):
    repo, _d = run
    out = _revise_by_sizing(repo, sizing=REL, verbatim="a word")
    assert "no halted run for sizing" in out["error"] and REL in out["error"]


def test_revise_by_sizing_with_run_id_refuses(run):
    repo, d = run
    _halt_indexed(d)
    out = _revise_by_sizing(repo, sizing=REL, run_id=RUN, verbatim="a word")
    assert "`run_id` or `sizing`" in out["error"]


def test_revise_by_sizing_refuses_an_ambiguous_sizing_naming_the_runs(run, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halted_run

    repo, d = run
    other = "ask-20261013T000100-def456"
    _halt_indexed(d)

    def _ambiguous(*_a, **_k):
        raise halted_run.AmbiguousHaltedRuns(REL, (RUN, other))

    monkeypatch.setattr(halted_run, "halted_run_to_resume", _ambiguous)
    out = _revise_by_sizing(repo, sizing=REL, verbatim="a word")
    assert RUN in out["error"] and other in out["error"] and "pass `run_id`" in out["error"]
    assert len(_rows(repo)) == 3
