"""The `post_landing` proof class: judge lists it owed, apply_verdict records owed on the landed sha, revise stamps it."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
import yaml

from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

pytestmark = pytest.mark.complete

RUN = "ask-20261211T000000-abc123"
REL = "state/sizings/2026-12-11-post-landing.yaml"
SHA = "a" * 40
MET = {"status": "met", "met_by": "a.py", "wired": True, "command": "c", "observed": "o"}


@pytest.fixture
def run(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "S", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}, {"turn": 2, "text": "canary it live"}],
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    rl.start(tmp_path, RUN, all_of_pm_ask=True)
    rl.bind(tmp_path, RUN, REL, ask_text="a raw ask")
    return tmp_path, tmp_path / RECORD_DIR_ROOT / RUN


@pytest.fixture(autouse=True)
def _wired_commands_pass(monkeypatch):
    monkeypatch.setattr(
        rl, "_rerun_wired_commands",
        lambda repo_root, items: {i["command"]: {"passed": True, "reason": "", "output": ""} for i in items if i.get("command")},
    )


def _rows(repo):
    return {r["id"]: r for r in rr.read_register((repo / REL).read_text(encoding="utf-8")).rows}


def _revise(run, **params):
    return rl._handler({"run_id": RUN, **params}, repo_root=run[0])


def _owed_run(run, ids=("R2",)):
    reply = _revise(run, post_landing=list(ids))
    assert reply["ok"] is True, reply
    return rl.read_ledger(run[0], run[1])


def _verdict(**r2):
    return {"items": [{"id": "R1", **MET}, {"id": "R2", **r2}, {"id": "R3", **MET}]}


def test_revise_stamps_proof_class_and_the_ledger_carries_the_row(run) -> None:
    ledger = _owed_run(run)
    assert _rows(run[0])["R2"][rr.ROW_PROOF_CLASS] == rr.PROOF_POST_LANDING
    assert rr.ROW_PROOF_CLASS not in _rows(run[0])["R1"]
    assert ledger.post_landing == ("R2",)
    assert rl.post_landing_owed(ledger, SHA) == [{"id": "R2", "sha": SHA}]


def test_revise_post_landing_unknown_id_refuses_and_writes_nothing(run) -> None:
    before = (run[0] / REL).read_text(encoding="utf-8")
    reply = _revise(run, post_landing=["R2", "R99"])
    assert "R99" in reply["error"]
    assert (run[0] / REL).read_text(encoding="utf-8") == before


def test_revise_post_landing_and_out_of_scope_on_one_id_refuses(run) -> None:
    before = (run[0] / REL).read_text(encoding="utf-8")
    reply = _revise(run, post_landing=["R2"], out_of_scope=["R2"], verbatim="drop it")
    assert "both name R2" in reply["error"]
    assert (run[0] / REL).read_text(encoding="utf-8") == before


@pytest.mark.parametrize("status", ["met", "post_commit"])
def test_judge_lists_a_post_landing_row_owed_never_met(run, status) -> None:
    ledger = _owed_run(run)
    extra = {"post_commit_acts": ["commit"]} if status == "post_commit" else {}
    out = rl.judge(ledger, _verdict(**{**MET, **extra, "status": status}))
    assert out["pass"] is True and out["failures"] == []
    assert out["open"] == [{"id": "R2", "reason": "owed-post-landing", "post_landing": True}]


@pytest.mark.parametrize("extra", [{"remaining": ["the op crashes"]}, {"evidence": "the op crashes"}, {}])
def test_judge_fails_a_post_landing_row_judged_not_met(run, extra) -> None:
    ledger = _owed_run(run)
    out = rl.judge(ledger, _verdict(status="not_met", **extra))
    assert out["pass"] is False
    assert {f["id"] for f in out["failures"]} == {"R2"}


def test_judge_owes_a_post_landing_row_that_lacks_only_post_commit_acts(run) -> None:
    ledger = _owed_run(run)
    out = rl.judge(ledger, _verdict(status="not_met", remaining=[rl.INSTALLED_BUILD_PROOF_ACT]))
    assert out["pass"] is True
    assert out["open"] == [{"id": "R2", "reason": "owed-post-landing", "post_landing": True}]


def test_judge_owes_a_post_landing_row_the_verdict_omits(run) -> None:
    ledger = _owed_run(run)
    out = rl.judge(ledger, {"items": [{"id": "R1", **MET}, {"id": "R3", **MET}]})
    assert out["pass"] is True
    assert out["open"] == [{"id": "R2", "reason": "owed-post-landing", "post_landing": True}]


def test_judge_still_fails_a_plain_row_the_verdict_omits(run) -> None:
    ledger = _owed_run(run)
    out = rl.judge(ledger, {"items": [{"id": "R2", **MET}, {"id": "R3", **MET}]})
    assert out["pass"] is False
    assert [f["id"] for f in out["failures"]] == ["R1"]


def test_judge_does_not_owe_a_discharged_post_landing_row(run) -> None:
    _owed_run(run)
    rows = _rows(run[0])
    rows["R2"][rr.ROW_STATUS] = rr.STATUS_MET
    ledger = rl._ledger_of(list(rows.values()), True, REL)
    assert ledger.post_landing == ()


@pytest.mark.parametrize("named", [True, False])
def test_apply_verdict_records_owed_on_the_landed_sha_never_met(run, named) -> None:
    _owed_run(run)
    verdict = _verdict(**MET) if named else {"items": [{"id": "R1", **MET}, {"id": "R3", **MET}]}
    rl.apply_verdict(run[0], REL, verdict, run_id=RUN, sha=SHA)
    rows = _rows(run[0])
    assert rows["R1"][rr.ROW_STATUS] == rr.STATUS_MET
    assert rows["R2"][rr.ROW_STATUS] == rr.STATUS_PARTIAL
    assert rows["R2"][rr.ROW_OWED]["sha"] == SHA and rows["R2"][rr.ROW_OWED]["run_id"] == RUN
    assert not rows["R2"].get(rr.ROW_MET_BY)


def test_apply_verdict_leaves_an_already_owed_row_unchanged_for_the_same_sha(run) -> None:
    _owed_run(run)
    rl.apply_verdict(run[0], REL, _verdict(**MET), run_id=RUN, sha=SHA)
    first = _rows(run[0])["R2"]
    rl.apply_verdict(run[0], REL, _verdict(**MET), run_id=RUN, sha=SHA)
    assert _rows(run[0])["R2"] == first


def test_apply_verdict_does_not_touch_a_deferred_post_landing_row(run) -> None:
    _owed_run(run)
    rows = _rows(run[0])
    assert rows["R2"][rr.ROW_STATUS] == rr.STATUS_OPEN
    rl.apply_verdict(
        run[0], REL,
        _verdict(status="deferred", deferred_by="G-EM", deferral_reason="waits", blocking_run_ids=["x1"]),
        run_id=RUN, sha=SHA,
    )
    row = _rows(run[0])["R2"]
    assert row[rr.ROW_STATUS] == rr.STATUS_DEFERRED and rr.ROW_OWED not in row


def test_apply_verdict_leaves_a_discharged_post_landing_row_met(run) -> None:
    _owed_run(run)
    rl.apply_verdict(run[0], REL, _verdict(**MET), run_id=RUN, sha=SHA)

    def discharge(rows):
        for r in rows:
            if r["id"] == "R2":
                r[rr.ROW_STATUS] = rr.STATUS_MET
                r.pop(rr.ROW_OWED, None)
        return rows

    rl._mutate_register(run[0], REL, discharge)
    rl.apply_verdict(run[0], REL, _verdict(**MET), run_id=RUN, sha="b" * 40)
    row = _rows(run[0])["R2"]
    assert row[rr.ROW_STATUS] == rr.STATUS_MET and rr.ROW_OWED not in row


def test_the_plan_claim_writer_never_marks_a_post_landing_row_met(run) -> None:
    _owed_run(run)
    judged = [
        {"id": rid, "status": "met", "wired": True, "command": "c", "observed": "o"} for rid in ("R1", "R2")
    ]
    out = rr.apply_verdicts(
        (run[0] / REL).read_text(encoding="utf-8"), judged, "docs/plans/p.md", SHA,
        datetime(2026, 1, 1, tzinfo=timezone.utc), claim_ids=["R1", "R2"],
    )
    rows = {r["id"]: r for r in rr.read_register(out).rows}
    assert rows["R1"][rr.ROW_STATUS] == rr.STATUS_MET
    assert rows["R2"][rr.ROW_STATUS] == rr.STATUS_PARTIAL and not rows["R2"].get(rr.ROW_MET_BY)


def test_a_plain_row_still_lands_met(run) -> None:
    rl.apply_verdict(run[0], REL, _verdict(**MET), run_id=RUN, sha=SHA)
    rows = _rows(run[0])
    assert rows["R1"][rr.ROW_STATUS] == rows["R2"][rr.ROW_STATUS] == rr.STATUS_MET
