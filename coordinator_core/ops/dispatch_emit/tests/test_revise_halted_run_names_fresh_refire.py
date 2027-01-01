"""workflow.revise on a run holding a `halted` marker: not live, stamps the marker, names the fresh refire."""

from __future__ import annotations

import json
import re

import yaml

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RELAYED_ASK_FILE, record_dir, write_stop_after_marker
from coordinator_core.ops.dispatch_emit.halt_refire import host_native_call
from coordinator_core.warp_fire import fire_command
from pathlib import Path

RUN = "ask-20261015T000000-abc123"
REL = "state/sizings/2026-10-15-revise.yaml"


def _repo(tmp_path, *, emit: bool = True):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    sizing = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "M", "provisional": True},
        "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
    }
    (tmp_path / REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    if emit:
        rl.start(tmp_path, RUN)
        rl.bind(tmp_path, RUN, REL, ask_text="a raw ask")
    return tmp_path


ASK = "build the op, relayed by an EM"


def _revise(root, **extra):
    return rl._handler({"run_id": RUN, "verbatim": "also cover Windows", **extra}, repo_root=root)


def _named_args(call: str) -> dict:
    match = re.fullmatch(r'Workflow\(\{name: "coordinator:engine-ask", args: (\{.*\})\}\)', call, re.S)
    assert match, call
    return json.loads(match.group(1))


def _record_relayed_ask(root) -> None:
    dir_ = record_dir(root, RUN)
    dir_.mkdir(parents=True, exist_ok=True)
    (dir_ / RELAYED_ASK_FILE).write_text(ASK + "\n", encoding="utf-8")


def test_halted_marker_makes_the_run_not_live_and_names_the_named_refire(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _record_relayed_ask(root)
    dir_ = record_dir(root, RUN)
    halted_run.write_halt_marker(dir_, halted="stalled", sizing_rel=REL)
    out = _revise(root)
    assert out["run_live"] is False
    assert out["next"]["kind"] == "refire"
    assert _named_args(out["next"]["call"]) == {
        "ask": ASK, "source": "relayed", "resume_run_id": RUN, "resume_in_place": True,
    }
    assert "resumeFromRunId" in out["note"] and "never reads this revision" in out["note"]
    assert halted_run.revised_halt(dir_)


def test_a_revise_on_a_resumed_marker_is_recorded_unread_and_names_the_named_refire(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _record_relayed_ask(root)
    dir_ = record_dir(root, RUN)
    halted_run.write_halt_marker(dir_, halted="stalled", sizing_rel=REL)
    halted_run.mark_resumed(dir_)
    assert halted_run.revised_halt(dir_) is None
    out = _revise(root, stop_after="plan")
    assert halted_run.revised_halt(dir_)
    assert halted_run._read(dir_)["status"] == "resumed"
    assert out["run_live"] is False
    args = _named_args(out["next"]["call"])
    assert args == {
        "ask": ASK, "source": "relayed", "resume_run_id": RUN, "resume_in_place": True, "stop_after": "plan",
    }
    assert "sizing" not in args and "fresh" not in args
    assert "never reads this revision" in out["note"]


def test_a_live_park_marker_rides_into_the_named_refire_without_a_revise_param(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _record_relayed_ask(root)
    dir_ = record_dir(root, RUN)
    write_stop_after_marker(dir_, "plan", "em")
    halted_run.write_halt_marker(dir_, halted="stalled", sizing_rel=REL)
    assert _named_args(_revise(root)["next"]["call"])["stop_after"] == "plan"


def test_the_named_refire_carries_the_native_codex_submit(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _record_relayed_ask(root)
    halted_run.write_halt_marker(record_dir(root, RUN), halted="stalled", sizing_rel=REL)
    call = _revise(root, stop_after="plan")["next"]["call"]
    native = host_native_call(call, "codex")
    assert native != call and not native.startswith("Workflow(")
    assert f'"resume_run_id":"{RUN}"' in native and '"resume_in_place":true' in native


def test_a_halted_run_with_no_recorded_ask_keeps_the_sizing_refire(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    halted_run.write_halt_marker(record_dir(root, RUN), halted="stalled", sizing_rel=REL)
    assert _revise(root)["next"] == {"kind": "refire", "call": fire_command(REL)}


def test_a_finished_run_keeps_the_sizing_refire(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _record_relayed_ask(root)
    out = _revise(root)
    assert out["next"] == {"kind": "refire", "call": fire_command(REL)}


def test_a_finished_marker_is_left_alone(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    dir_ = record_dir(root, RUN)
    halted_run.write_halt_marker(dir_, halted="stalled", sizing_rel=REL)
    halted_run.mark_closed(dir_, "done", "2026-10-15T00:00:00Z")
    _revise(root)
    assert halted_run.revised_halt(dir_) is None
    assert halted_run.REVISED_AT_FIELD not in halted_run._read(dir_)


def test_no_marker_keeps_the_unchanged_reply(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    out = _revise(root)
    assert "resumeFromRunId" not in out.get("note", "")
    assert not (record_dir(root, RUN) / halted_run.HALTED_FILE).exists()


def test_a_held_run_writes_no_marker(tmp_path: Path) -> None:
    root = _repo(tmp_path, emit=False)
    out = _revise(root)
    assert "error" in out or out.get("held") is True
    assert not (record_dir(root, RUN) / halted_run.HALTED_FILE).exists()


def _bind_research(root, research) -> None:
    doc = yaml.safe_load((root / REL).read_text(encoding="utf-8"))
    doc["research"] = research
    (root / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def test_a_halted_run_bound_to_a_research_sizing_names_the_sizing_form(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _record_relayed_ask(root)
    _bind_research(root, {"value_class": "scouts", "appetite": "medium", "questions": ["Alpha?"]})
    halted_run.write_halt_marker(record_dir(root, RUN), halted="stalled", sizing_rel=REL)
    out = _revise(root)
    assert out["next"]["kind"] == "refire"
    assert _named_args(out["next"]["call"]) == {"sizing": REL}
    assert out["next"]["call"] == fire_command(REL)


def test_a_research_sizing_refire_keeps_stop_after_plan(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _record_relayed_ask(root)
    _bind_research(root, {"value_class": "scouts", "appetite": "medium"})
    halted_run.write_halt_marker(record_dir(root, RUN), halted="stalled", sizing_rel=REL)
    assert _named_args(_revise(root, stop_after="plan")["next"]["call"]) == {"sizing": REL, "stop_after": "plan"}


def test_a_build_or_unreadable_sizing_keeps_the_ask_form(tmp_path: Path) -> None:
    """A sizing with no research block, a missing sizing and no sizing at all keep the ask form."""
    root = _repo(tmp_path)
    _record_relayed_ask(root)
    dir_ = record_dir(root, RUN)
    want = {"ask": ASK, "source": "relayed", "resume_run_id": RUN, "resume_in_place": True}
    for sizing_rel in (REL, "state/sizings/missing.yaml", None):
        assert _named_args(rl._named_refire_call(dir_, RUN, None, root, sizing_rel)) == want


def test_a_run_cancelled_before_its_sizing_and_reopened_names_a_call_that_submit_accepts(tmp_path: Path) -> None:
    """Gipsy ask-20261225T023405-56644e: the reopen named a resume that submit refused with "records no sizing"."""
    from coordinator_core.ops.dispatch_emit import run_cancel

    root = _repo(tmp_path, emit=False)
    rl.start(root, RUN)
    _record_relayed_ask(root)
    dir_ = record_dir(root, RUN)
    halted_run.write_halt_marker(dir_, halted=run_cancel.CANCELLED, sizing_rel=None)
    out = _revise(root, reopen="continue after the update")
    assert out["reopened"] is True
    assert halted_run.named_halt_sizing(root, RUN)[0] is None
    assert _named_args(out["next"]["call"]) == {"ask": ASK, "source": "relayed"}
    assert "new run" in out["note"] and "resumed run" not in out["note"]
