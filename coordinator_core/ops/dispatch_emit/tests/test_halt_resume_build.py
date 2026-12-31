"""halt_resume_build: the halt-time producer writes the record the inline resume path would have computed."""

from __future__ import annotations

import json
import re
import threading
import time

import pytest
import yaml

from coordinator_core.git.git_objects import PackReadDeadline, PackReadStalled
from coordinator_core.ops.dispatch_emit import ask_compose, halt_resume_build as hrb, halt_resume_record as hrr, halted_run, op
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.session.core import SESSION_ENV_PRECEDENCE
from pathlib import Path

REL = "state/sizings/2026-10-16-refire-c2.yaml"
RUN = "warp-2026-10-16-refire-c2-20260101T000000-aaaaaa"
BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
BASE = "a" * 40


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    for name in SESSION_ENV_PRECEDENCE:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: BLITZ)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
        "interaction_mode": "pm", "deliverable_id": "dlv-refire-abc123",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-10-16", "mode": "pm"}},
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return tmp_path


def _halt(repo, monkeypatch) -> None:
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    halted_run.write_halt_marker(record_dir(repo, RUN), halted="criterion", sizing_rel=REL, run_base_sha=BASE)


def test_write_halt_marker_schedules_the_producer_through_the_spawner_seam(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: calls.append((root, run_id)))
    halted_run.write_halt_marker(record_dir(repo, RUN), halted="criterion", sizing_rel=REL)
    assert calls == [(repo, RUN)]


def test_the_stored_script_is_a_top_level_run_that_keeps_its_stage_reader(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """The hook returns the stored script as the emit result (a top-level start), never as a launcher child, so it
    keeps the one-level `workflow()` stage reader a launcher child must not hold."""
    _halt(repo, monkeypatch)
    stored = hrr.read(record_dir(repo, RUN), 1000) or hrb.build(repo, RUN)
    script = (repo / stored["composed_script_rel"]).read_text(encoding="utf-8")
    assert "workflow({ scriptPath: reader })" in script


def test_row_resume_leaves_restore_to_stage_after_row_selection(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import sizing_fire
    from coordinator_core.ops.dispatch_emit.ask_contract import ResumePlan
    from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE

    _halt(repo, monkeypatch)
    record = record_dir(repo, RUN)
    (record / "evicted.json").write_text("{}", encoding="utf-8")
    (record / WITHHELD_OWN_DELTA_FILE).write_text("{}", encoding="utf-8")
    monkeypatch.setattr(sizing_fire, "resumable_plan", lambda *a, **kw: ResumePlan("docs/plans/resume.md", ("C1",)))

    result = hrb.build(repo, RUN)

    script = (repo / result["composed_script_rel"]).read_text(encoding="utf-8")
    assert "await engineOp('dispatch.restore_evicted'" not in script


def test_a_halt_without_a_sizing_schedules_nothing(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: calls.append(run_id))
    halted_run.write_halt_marker(record_dir(repo, RUN), halted="criterion", sizing_rel=None)
    assert calls == []


def test_build_writes_a_record_whose_script_and_verdict_equal_the_inline_path(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(repo, monkeypatch)
    rd = record_dir(repo, RUN)
    record = hrb.build(repo, RUN)
    stored = hrr.read(rd, 1000)
    launch = stored.pop(hrr.LAUNCH_IDENTITY_FIELD)
    assert launch["sha"] == hrr.engine_sha()
    assert stored == json.loads(json.dumps(record))
    script = (repo / stored["composed_script_rel"]).read_text(encoding="utf-8")
    assert script and "phases" in script
    inline = op._gate_sizing_at_emit(repo, REL, [])
    assert stored["gate_verdict"]["ask_sizing"] == json.loads(json.dumps(inline))
    expected = {**hrr.fingerprint_of(repo, None, REL, None), "halt_head": stored["fingerprint"]["halt_head"]}
    assert {k: stored["fingerprint"][k] for k in expected} == expected
    assert stored["fingerprint"]["sizing_sha256"]
    assert stored["fingerprint"]["landed_state_sha"] == stored["landed_state_sha"]
    assert stored["retry_not_before"] is None


@pytest.mark.parametrize("halted", ["cancelled", "criterion"])
def test_build_after_a_halt_mints_no_token_for_a_run_nobody_refired(repo, monkeypatch: pytest.MonkeyPatch, halted) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    token = run_token.mint(repo, RUN, "scratch/warp/first.workflow.mjs", session_id="s1", sizing_rel=REL)
    assert run_token.escrow(repo, RUN, token)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    halted_run.write_halt_marker(record_dir(repo, RUN), halted=halted, sizing_rel=REL, run_base_sha=BASE)
    before = run_token.minted_at(repo, RUN)

    assert hrb.build(repo, RUN)["composed_script_rel"]

    assert run_token.minted_at(repo, RUN) == before
    assert RUN not in {r["run_id"] for r in run_token.held_records(repo)}


def test_build_rebinds_the_token_a_refire_already_issued(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    _halt(repo, monkeypatch)
    future = time.time() + 10
    monkeypatch.setattr(time, "time", lambda: future)
    token = run_token.mint(repo, RUN, "scratch/warp/first.workflow.mjs", session_id="s1", sizing_rel=REL)
    assert run_token.escrow(repo, RUN, token)

    script_rel = hrb.build(repo, RUN)["composed_script_rel"]

    assert run_token.admits(repo, RUN, run_token.escrowed(repo, RUN), script_rel)


def test_build_records_a_gate_refusal_without_a_script(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(repo, monkeypatch)
    doc = yaml.safe_load((repo / REL).read_text(encoding="utf-8"))
    doc["exit_criterion"] = {"statement": "done", "accepted": None}
    doc["interaction_mode"] = "pm"
    doc["estimate"] = {"tshirt": "M", "provisional": False}
    (repo / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    record = hrb.build(repo, RUN)
    assert record["composed_script_rel"] is None
    assert record["gate_verdict"].get("refused")
    assert record["gate_verdict"]["halt"]["kind"]
    import time

    assert hrr.in_backoff(record, time.time())
    assert not hrr.in_backoff(record, time.time() + hrb.REFUSAL_BACKOFF_S + 1)
    rd = record_dir(repo, RUN)
    current = hrr.fingerprint_for_run(repo, rd, REL, record["resume_plan_rel"])
    assert hrr.matches(hrr.read(rd, 1000), current)


def test_build_ignores_a_run_that_is_not_halted(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(repo, monkeypatch)
    halted_run.mark_resumed(record_dir(repo, RUN))
    assert hrb.build(repo, RUN) is None
    assert hrr.read(record_dir(repo, RUN), 1000) is hrr.MISSING


SID = "7f8efcbc-1111-4222-8333-444455556666"


def _dispatched_session_ids(text: str) -> set[str]:
    """Every session id the script hands its agents; the const that also holds it has no fixed name."""
    return set(re.findall(r"Dispatching Session-Id: ([0-9a-f-]{36})", text))


def _stage(repo, session_id) -> None:
    rd = record_dir(repo, RUN)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run-stage.json").write_text(json.dumps({"session_id": session_id, "stage": "halted"}), encoding="utf-8")


def test_build_threads_the_run_records_canonical_session_id_into_script_and_receipt(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(repo, monkeypatch)
    _stage(repo, SID)
    record = hrb.build(repo, RUN)
    script = repo / record["composed_script_rel"]
    text = script.read_text(encoding="utf-8")
    assert _dispatched_session_ids(text) == {SID}
    receipt = json.loads(script.with_name(script.name + ".emitted.json").read_text(encoding="utf-8"))
    assert receipt["session_id"] == SID


@pytest.mark.parametrize("bad", [None, "", "not-a-uuid"])
def test_build_omits_an_absent_or_non_canonical_session_id(repo, monkeypatch: pytest.MonkeyPatch, bad) -> None:
    _halt(repo, monkeypatch)
    _stage(repo, bad)
    record = hrb.build(repo, RUN)
    script = repo / record["composed_script_rel"]
    text = script.read_text(encoding="utf-8")
    assert _dispatched_session_ids(text) == set()
    assert SID not in text and "not-a-uuid" not in text
    receipt = json.loads(script.with_name(script.name + ".emitted.json").read_text(encoding="utf-8"))
    assert receipt["session_id"] == ""


def _spy_compose(monkeypatch):
    seen = []
    real = ask_compose.compose_ask_script
    monkeypatch.setattr(ask_compose, "compose_ask_script", lambda **kw: (seen.append(kw.get("stop_after")), real(**kw))[1])
    return seen


def test_build_composes_with_the_lineage_stop_after_and_records_it(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import STOP_AFTER_PLAN, write_stop_after_marker

    parent = record_dir(repo, "ask-parent")
    parent.mkdir(parents=True)
    write_stop_after_marker(parent, STOP_AFTER_PLAN)
    rd = record_dir(repo, RUN)
    rd.mkdir(parents=True)
    (rd / "run.json").write_text(json.dumps({"chain_parent": "ask-parent"}))
    seen = _spy_compose(monkeypatch)
    _halt(repo, monkeypatch)
    record = hrb.build(repo, RUN)
    assert seen == [STOP_AFTER_PLAN]
    assert record["stop_after"] == STOP_AFTER_PLAN and record["fingerprint"]["stop_after"] == STOP_AFTER_PLAN
    script = (repo / record["composed_script_rel"]).read_text(encoding="utf-8")
    assert "parked after plan: stop_after=plan" in script


def test_build_without_a_parked_lineage_composes_with_no_stop_after(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _spy_compose(monkeypatch)
    _halt(repo, monkeypatch)
    record = hrb.build(repo, RUN)
    assert seen == [None] and record["stop_after"] is None


@pytest.mark.parametrize("cloud", [False, True])
def test_the_stored_script_carries_the_approval_of_its_venue(repo, monkeypatch: pytest.MonkeyPatch, cloud) -> None:
    if cloud:
        monkeypatch.setenv("CLAUDE_CODE_REMOTE", "true")
    composed = []
    real = ask_compose.compose_ask_script
    monkeypatch.setattr(ask_compose, "compose_ask_script", lambda **kw: (composed.append(real(**kw)), composed[-1])[1])
    _halt(repo, monkeypatch)
    assert hrb.build(repo, RUN)["composed_script_rel"]
    assert [f"const _crossRepoApproved = {str(cloud).lower()};" in script for script in composed] == [True]


def test_a_parked_xs_run_stages_only_once_its_stop_is_cleared(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import (
        HALT_PARKED, STOP_AFTER_PLAN, write_stop_after_clear, write_stop_after_marker,
    )

    rd = record_dir(repo, RUN)
    rd.mkdir(parents=True)
    write_stop_after_marker(rd, STOP_AFTER_PLAN)
    seen = _spy_compose(monkeypatch)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    halted_run.write_halt_marker(rd, halted=HALT_PARKED, sizing_rel=REL, run_base_sha=BASE)
    record = hrb.build(repo, RUN)
    assert seen == [STOP_AFTER_PLAN] and record["stop_after"] == STOP_AFTER_PLAN
    write_stop_after_clear(repo, rd)
    record = hrb.build(repo, RUN)
    assert seen[-1] is None and record["stop_after"] is None


def test_a_park_of_a_planned_run_is_used_up_by_its_own_halt(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PARKED, STOP_AFTER_PLAN, write_stop_after_marker

    doc = yaml.safe_load((repo / REL).read_text(encoding="utf-8"))
    doc["estimate"] = {"tshirt": "M", "provisional": False}
    (repo / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    rd = record_dir(repo, RUN)
    rd.mkdir(parents=True)
    write_stop_after_marker(rd, STOP_AFTER_PLAN)
    assert hrr.inherited_stop_after(repo, rd) == STOP_AFTER_PLAN
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    halted_run.write_halt_marker(rd, halted=HALT_PARKED, sizing_rel=REL, run_base_sha=BASE)
    assert hrr.inherited_stop_after(repo, rd) is None


def test_main_rejects_a_wrong_argument_count() -> None:
    assert hrb.main(["only-one"]) == 2


def test_build_writes_a_receipt_the_fire_guards_accept_and_a_bare_script_is_still_refused(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib

    from coordinator_core.hooks import allow_emitted_workflow_fire as allow
    from coordinator_core.hooks.block_workflow_foreign_emission import evaluate

    _halt(repo, monkeypatch)
    record = hrb.build(repo, RUN)
    script = repo / record["composed_script_rel"]
    receipt = json.loads(script.with_name(script.name + ".emitted.json").read_text(encoding="utf-8"))
    assert receipt["sha256"] == hashlib.sha256(script.read_bytes()).hexdigest()
    payload = {"tool_name": "Workflow", "tool_input": {"scriptPath": str(script)}, "cwd": str(repo)}
    assert allow._decide(payload) is not None
    assert evaluate(payload, env={}) == {}
    hand = repo / "hand.workflow.mjs"
    hand.write_text("await agent({prompt: 'x'});", encoding="utf-8")
    hand_payload = {**payload, "tool_input": {"scriptPath": str(hand)}}
    assert allow._decide(hand_payload) is None
    assert evaluate(hand_payload, env={}) != {}


@pytest.mark.twin_needs_script
def test_recompose_script_runs_the_real_build_and_ensure_twin_stages_from_it(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib

    from coordinator_core.ops.dispatch_emit import launcher_staged_twin as twin

    _halt(repo, monkeypatch)
    text, why = hrb.recompose_script(repo, RUN)
    assert why == "" and text and (record_dir(repo, RUN) / hrb.COMPOSED_SCRIPT_FILE).read_text(encoding="utf-8") == text
    assert not (repo / "scratch" / "warp" / f"{RUN}.workflow.mjs").exists()
    raw = b'{"rows":[]}'
    handle = {"path": f"state/warp/{RUN}/manifest.json", "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
    rel = twin.ensure_twin(repo, handle["path"], raw, handle, max_bytes=10_000_000, refuse=ValueError)
    assert rel is None  # the composed top-level script has no inline slot: recomposed, read, and nothing refused
    assert (record_dir(repo, RUN) / hrb.COMPOSED_SCRIPT_FILE).is_file()


def _stamp_script(kept: Path, text: str) -> None:
    from coordinator_core.ops.dispatch_emit import emission_receipt

    binding = emission_receipt._read_receipt(kept)["inventory_sha256"]
    kept.write_text(text, encoding="utf-8")
    assert emission_receipt._write_emission_receipt(kept, None, {}, extras={"inventory_sha256": binding})


def _kept_script_run(repo, monkeypatch, engine) -> Path:
    monkeypatch.setattr(hrr, "engine_sha", lambda: engine)
    _halt(repo, monkeypatch)
    hrb.build(repo, RUN)
    return record_dir(repo, RUN) / hrb.COMPOSED_SCRIPT_FILE


def test_recompose_script_serves_a_kept_script_composed_by_the_running_engine(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    kept = _kept_script_run(repo, monkeypatch, "e" * 40)
    original = kept.read_text(encoding="utf-8")
    monkeypatch.setattr(hrb, "build", lambda *a: pytest.fail("rebuilt a current script"))
    assert hrb.recompose_script(repo, RUN) == (original, "")


@pytest.mark.parametrize("holder", ["builder", "reader"])
def test_reader_waits_for_publication_and_reuses_the_complete_script(repo, monkeypatch, holder):
    from concurrent.futures import ThreadPoolExecutor
    from coordinator_core import locked_write

    kept = _kept_script_run(repo, monkeypatch, "e" * 40)
    acquired, contended = threading.Event(), threading.Event()
    real_read, real_write = hrr.read, hrr.write
    try_lock = locked_write._plat_try_lock
    build = hrb.build
    deliver = hrb.deliver_script

    def hold():
        acquired.set()
        assert contended.wait(2)

    def read(*args, **kwargs):
        if holder == "reader" and not acquired.is_set():
            hold()
        return real_read(*args, **kwargs)

    def write(rd, record):
        if record.get("composed_script_rel"):
            hold()
        return real_write(rd, record)

    def observe(fd):
        ok = try_lock(fd)
        if not ok and acquired.is_set():
            contended.set()
        return ok

    monkeypatch.setattr(hrr, "read", read)
    monkeypatch.setattr(hrr, "write", write)
    monkeypatch.setattr(locked_write, "_plat_try_lock", observe)
    monkeypatch.setattr(hrb, "build", lambda *a: pytest.fail("reader started a second build"))
    monkeypatch.setattr(hrb, "deliver_script", lambda s: "// new generation\n" + deliver(s))
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(build if holder == "builder" else hrb.recompose_script, repo, RUN)
        try:
            assert acquired.wait(3)
            result = hrb.recompose_script(repo, RUN)
            assert contended.is_set()
        finally:
            contended.set()
        published = first.result(timeout=3)
    expected = kept.read_bytes().decode("utf-8")
    assert result == (expected, "")
    if holder == "builder":
        assert published["composed_script_rel"] and expected.startswith("// new generation")
    else:
        assert published == result


def test_generation_lock_timeout_during_build_is_retryable(repo, monkeypatch):
    _halt(repo, monkeypatch)

    def busy(*args):
        raise hrb.LockTimeout("held")

    monkeypatch.setattr(hrb, "build", busy)
    text, why = hrb.recompose_script(repo, RUN)
    assert text is None and why.startswith(hrb.PUBLICATION_STALL_PREFIX)
    assert hrr.read(record_dir(repo, RUN), 1000) is hrr.MISSING


def test_recompose_script_rebuilds_after_the_session_is_recorded(repo, monkeypatch):
    kept = _kept_script_run(repo, monkeypatch, "e" * 40)
    previous = hrr.read(kept.parent, 1000)
    assert previous["fingerprint"]["session_id"] == ""
    _stage(repo, SID)
    current = hrr.fingerprint_for_run(repo, kept.parent, REL, previous["resume_plan_rel"])
    assert not hrr.matches(previous, current)
    text, reason = hrb.recompose_script(repo, RUN)
    assert reason == "" and SID in text
    assert hrr.matches(hrr.read(kept.parent, 1000), current)


def test_recompose_script_rebuilds_a_kept_script_after_a_revise_and_then_serves_it(repo, monkeypatch):
    kept = _kept_script_run(repo, monkeypatch, "e" * 40)
    _stamp_script(kept, "// kept")
    assert halted_run.mark_revised(kept.parent, "2026-12-17T10:00:00Z")
    text, reason = hrb.recompose_script(repo, RUN)
    assert reason == "" and text != "// kept"
    assert hrr.read(kept.parent, 1000)["fingerprint"]["revised_at"] == "2026-12-17T10:00:00Z"
    monkeypatch.setattr(hrb, "build", lambda *a: pytest.fail("rebuilt a script that carries the revision"))
    assert hrb.recompose_script(repo, RUN) == (text, "")


def _stage_full(repo, **fields) -> None:
    rd = record_dir(repo, RUN)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run-stage.json").write_text(json.dumps({"stage": "halted", **fields}), encoding="utf-8")


def _turnover_case(repo, monkeypatch, first: dict, second: dict) -> None:
    monkeypatch.setattr(hrr, "engine_sha", lambda: "e" * 40)
    _halt(repo, monkeypatch)
    _stage_full(repo, **first)
    record = hrb.build(repo, RUN)
    assert record["fingerprint"]["fire_id"] == first["fire_id"] and record["fingerprint"]["worker"] == first["session_id"]
    kept = record_dir(repo, RUN) / hrb.COMPOSED_SCRIPT_FILE
    _stamp_script(kept, "// fire A script")
    assert hrb.recompose_script(repo, RUN) == ("// fire A script", "")
    _stage_full(repo, **second)
    text, why = hrb.recompose_script(repo, RUN)
    assert why == "" and text != "// fire A script"
    assert hrr.read(record_dir(repo, RUN), 1000)["fingerprint"]["fire_id"] == second["fire_id"]


def test_recompose_script_never_reuses_a_kept_script_composed_for_another_fire(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _turnover_case(repo, monkeypatch, {"fire_id": "fire-A", "session_id": SID}, {"fire_id": "fire-B", "session_id": SID})


def test_recompose_script_never_reuses_a_kept_script_composed_for_another_worker(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    other = "8a9efcbc-1111-4222-8333-444455556666"
    _turnover_case(repo, monkeypatch, {"fire_id": "fire-A", "session_id": SID}, {"fire_id": "fire-A", "session_id": other})


def test_recompose_script_rebuilds_a_kept_script_whose_record_predates_fire_and_worker(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    kept = _kept_script_run(repo, monkeypatch, "e" * 40)
    _stamp_script(kept, "// old record")
    record = hrr.read(kept.parent, 1000)
    for key in ("fire_id", "worker"):
        record["fingerprint"].pop(key)
    hrr.write(kept.parent, record)
    text, why = hrb.recompose_script(repo, RUN)
    assert why == "" and text != "// old record"


PLAN_REL = "docs/plans/2026-10/2026-10-16-refire-c2.md"


def _plan_text(*rows: str) -> str:
    claimed = ", ".join(json.dumps(r) for r in rows)
    return f"---\ntitle: p\nstatus: executing\nregister_claims:\n  rows: [{claimed}]\n---\n\n# p\n"


def _bind_plan_edge(repo, *rows: str) -> Path:
    sizing = yaml.safe_load((repo / REL).read_text(encoding="utf-8"))
    sizing["plan"] = PLAN_REL
    (repo / REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    plan = repo / PLAN_REL
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(_plan_text(*rows), encoding="utf-8")
    return plan


def test_recompose_script_rebuilds_a_kept_script_when_the_plan_gained_register_claims(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = _bind_plan_edge(repo, "R1")
    kept = _kept_script_run(repo, monkeypatch, "e" * 40)
    stored = hrr.read(record_dir(repo, RUN), 1000)["fingerprint"]["plan_sha256"]
    assert stored == hrr._sha256_file(plan) and stored is not None
    original = kept.read_text(encoding="utf-8")
    real_build = hrb.build
    monkeypatch.setattr(hrb, "build", lambda *a: pytest.fail("rebuilt an unchanged plan"))
    assert hrb.recompose_script(repo, RUN) == (original, "")
    plan.write_text(_plan_text("R1", "R3", "R4"), encoding="utf-8")
    calls = []
    monkeypatch.setattr(hrb, "build", lambda *a: (calls.append(a), real_build(*a))[1])
    text, why = hrb.recompose_script(repo, RUN)
    assert calls and why == "" and text == kept.read_text(encoding="utf-8")
    assert hrr.read(record_dir(repo, RUN), 1000)["fingerprint"]["plan_sha256"] == hrr._sha256_file(plan) != stored


def test_recompose_script_rebuilds_a_kept_script_whose_record_lacks_the_plan_hash(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    kept = _kept_script_run(repo, monkeypatch, "e" * 40)
    _stamp_script(kept, "// legacy")
    path = record_dir(repo, RUN) / hrr.RESUME_FILE
    record = json.loads(path.read_text(encoding="utf-8"))
    del record["fingerprint"]["plan_sha256"]
    path.write_text(json.dumps(record), encoding="utf-8")
    text, why = hrb.recompose_script(repo, RUN)
    assert why == "" and text != "// legacy"


def test_recompose_script_rebuilds_a_kept_script_composed_by_another_engine(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    kept = _kept_script_run(repo, monkeypatch, "e" * 40)
    _stamp_script(kept, "// old engine")
    monkeypatch.setattr(hrr, "engine_sha", lambda: "f" * 40)
    text, why = hrb.recompose_script(repo, RUN)
    assert why == "" and text != "// old engine" and kept.read_text(encoding="utf-8") == text
    assert hrr.read(record_dir(repo, RUN), 1000)["fingerprint"]["engine_sha"] == "f" * 40


def test_build_stores_the_workflow_text_hash_taken_before_compose(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    state = {"hash": "a" * 64}
    monkeypatch.setattr(hrr, "workflow_text_sha256", lambda: state["hash"])
    real = ask_compose.compose_ask_script

    def compose(**kwargs):
        state["hash"] = "b" * 64
        return real(**kwargs)

    monkeypatch.setattr(ask_compose, "compose_ask_script", compose)
    _halt(repo, monkeypatch)
    record = hrb.build(repo, RUN)
    assert record["fingerprint"]["workflow_text_sha256"] == "a" * 64
    assert not hrr.matches(record, hrr.fingerprint_for_run(repo, record_dir(repo, RUN), REL, record["resume_plan_rel"]))


def test_recompose_script_rebuilds_when_an_installed_provider_agent_file_was_edited(repo, tmp_path_factory, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = tmp_path_factory.mktemp("plug")
    (plugin / "agents").mkdir()
    (plugin / "pre-planning-stage.json").write_text(json.dumps({"selects": "plug:belt"}), encoding="utf-8")
    (plugin / "agents" / "belt.md").write_text("old role", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_PLUGIN_ROOTS", str(plugin))
    kept = _kept_script_run(repo, monkeypatch, "e" * 40)
    stored = hrr.read(record_dir(repo, RUN), 1000)["fingerprint"]["provider_prompt_sha256"]
    assert stored == hrr.provider_prompt_sha256(roots=[plugin])
    original = kept.read_text(encoding="utf-8")
    real_build = hrb.build
    monkeypatch.setattr(hrb, "build", lambda *a: pytest.fail("rebuilt an unchanged provider prompt"))
    assert hrb.recompose_script(repo, RUN) == (original, "")
    (plugin / "agents" / "belt.md").write_text("new role with format clause", encoding="utf-8")
    calls = []
    monkeypatch.setattr(hrb, "build", lambda *a: (calls.append(a), real_build(*a))[1])
    text, why = hrb.recompose_script(repo, RUN)
    assert calls and why == "" and text == kept.read_text(encoding="utf-8")
    now = hrr.read(record_dir(repo, RUN), 1000)["fingerprint"]["provider_prompt_sha256"]
    assert now == hrr.provider_prompt_sha256(roots=[plugin]) and now != stored


def test_build_stores_the_provider_hash_taken_before_compose(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    state = {"hash": "a" * 64}
    monkeypatch.setattr(hrr, "provider_prompt_sha256", lambda *a, **k: state["hash"])
    real = ask_compose.compose_ask_script

    def compose(**kwargs):
        state["hash"] = "b" * 64
        return real(**kwargs)

    monkeypatch.setattr(ask_compose, "compose_ask_script", compose)
    _halt(repo, monkeypatch)
    record = hrb.build(repo, RUN)
    assert record["fingerprint"]["provider_prompt_sha256"] == "a" * 64


def test_recompose_script_rebuilds_a_kept_script_whose_record_lacks_the_provider_hash(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    kept = _kept_script_run(repo, monkeypatch, "e" * 40)
    _stamp_script(kept, "// legacy")
    path = record_dir(repo, RUN) / hrr.RESUME_FILE
    record = json.loads(path.read_text(encoding="utf-8"))
    del record["fingerprint"]["provider_prompt_sha256"]
    path.write_text(json.dumps(record), encoding="utf-8")
    text, why = hrb.recompose_script(repo, RUN)
    assert why == "" and text != "// legacy"


def test_recompose_script_rebuilds_a_kept_script_with_no_record(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    kept = _kept_script_run(repo, monkeypatch, "e" * 40)
    _stamp_script(kept, "// orphan")
    (record_dir(repo, RUN) / hrr.RESUME_FILE).unlink()
    text, why = hrb.recompose_script(repo, RUN)
    assert why == "" and text != "// orphan"


def test_recompose_script_names_a_run_with_no_halt_marker(repo) -> None:
    text, why = hrb.recompose_script(repo, RUN)
    assert text is None and why


def _fail_reads(monkeypatch, excs):
    """Make the sizing load raise each exception in `excs` in turn, then read normally."""
    from coordinator_core.ops.dispatch_emit import sizing_fire

    real, queue, calls = sizing_fire.load_sizing_effective, list(excs), []

    def flaky(*a, **kw):
        calls.append(1)
        if queue:
            raise queue.pop(0)
        return real(*a, **kw)

    monkeypatch.setattr(sizing_fire, "load_sizing_effective", flaky)
    return calls


@pytest.mark.parametrize("exc", [PackReadDeadline("wall"), PackReadStalled("stalled")])
def test_recompose_script_retries_one_pack_read_stall(repo, monkeypatch: pytest.MonkeyPatch, exc) -> None:
    _halt(repo, monkeypatch)
    calls = _fail_reads(monkeypatch, [exc])
    text, why = hrb.recompose_script(repo, RUN)
    assert why == "" and text and len(calls) >= 2  # the sizing load is also read inside the gate


def test_recompose_script_reports_a_persistent_stall_as_retryable_not_a_refusal(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(repo, monkeypatch)
    _fail_reads(monkeypatch, [PackReadStalled("a"), PackReadStalled("b")])
    text, why = hrb.recompose_script(repo, RUN)
    assert text is None and why.startswith(hrb.STALL_REASON_PREFIX)
    assert hrr.read(record_dir(repo, RUN), 1000) is hrr.MISSING


def _children_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import engine_children as ec

    home = tmp_path.parent / (tmp_path.name + "-settings")
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.delenv(ec.OWNER_ENV, raising=False)


def _sleeper(owner: str):
    import subprocess
    import sys

    from coordinator_core.ops import engine_children as ec

    quiet = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    return ec.spawn_recorded([sys.executable, "-c", "import time; time.sleep(120)"], owner, **quiet)


@pytest.mark.parametrize("fails", [False, True], ids=["success", "exception"])
def test_main_reaps_its_recorded_children_in_finally(repo, tmp_path, monkeypatch: pytest.MonkeyPatch, fails) -> None:
    from coordinator_core.ops import engine_children as ec

    _children_home(tmp_path, monkeypatch)
    _halt(repo, monkeypatch)
    children: list = []

    def fake_build(root, run_id):
        children.append(_sleeper(ec.owner_key()))
        if fails:
            raise RuntimeError("boom")

    monkeypatch.setattr(hrb, "build", fake_build)
    monkeypatch.setattr("coordinator_core.ops.ceremony.detached_spawn.record_child_failure", lambda *a, **k: None)
    try:
        assert hrb.main([str(repo), RUN]) == (1 if fails else 0)
        children[0].wait(timeout=10)
        assert not ec._alive(children[0].pid)
        assert ec.owner_key() is None
    finally:
        for proc in children:
            proc.kill()
            proc.wait(timeout=5)


def test_a_builder_whose_claim_was_reclaimed_never_removes_its_successors_claim(repo, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    _children_home(tmp_path, monkeypatch)
    _halt(repo, monkeypatch)
    rd = record_dir(repo, RUN)
    assert hrr.claim_recompose(rd, 1000.0, hrr.RECOMPOSE_TTL_S)
    successor_at = time.time()

    def fake_build(root, run_id):
        assert hrr.reclaim_recompose(rd, 1000.0 + hrr.RECLAIM_DEADLINE_S + 1) is not None
        assert hrr.claim_recompose(rd, successor_at, hrr.RECOMPOSE_TTL_S)

    monkeypatch.setattr(hrb, "build", fake_build)
    assert hrb.main([str(repo), RUN]) == 0
    assert hrr.claim_stamp(rd) == successor_at


def test_main_stamps_its_owner_record_and_releases_its_own_claim(repo, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    _children_home(tmp_path, monkeypatch)
    _halt(repo, monkeypatch)
    rd = record_dir(repo, RUN)
    assert hrr.claim_recompose(rd, 1000.0, hrr.RECOMPOSE_TTL_S)
    seen: list = []
    monkeypatch.setattr(hrb, "build", lambda root, run_id: seen.append(json.loads((rd / hrr.BUILDING_FILE).read_text())))
    assert hrb.main([str(repo), RUN]) == 0
    assert seen[0]["pid"] == os.getpid() and seen[0]["owner"].startswith(f"{os.getpid()}:")
    assert not (rd / hrr.BUILDING_FILE).exists()


def test_the_scheduler_reclaims_a_stale_claim_then_spawns_once(repo, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.ceremony import detached_spawn

    _children_home(tmp_path, monkeypatch)
    _halt(repo, monkeypatch)
    rd = record_dir(repo, RUN)
    (rd / hrr.BUILDING_FILE).write_text(json.dumps({"at": 1.0, "deadline_at": 2.0, "owner": None}))
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", None)
    monkeypatch.setattr(halted_run, "own_repo", lambda root: True)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    spawned: list = []
    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda *a, **k: spawned.append(a) or True)
    halted_run._schedule_resume_build(rd)
    assert len(spawned) == 1
    receipts = (rd / hrr.RECLAIM_RECEIPTS_FILE).read_text().splitlines()
    assert [json.loads(r)["reason"] for r in receipts] == ["expired"]
    halted_run._schedule_resume_build(rd)
    assert len(spawned) == 1


def _legacy_parked_halt(repo, monkeypatch) -> None:
    """The cbf9a7 shape: a `parked` halt marker naming `waits_on`, no stage-wait record file."""
    from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PARKED

    rd = record_dir(repo, RUN)
    rd.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    halted_run.write_halt_marker(rd, halted=HALT_PARKED, sizing_rel=REL, run_base_sha=BASE)
    marker = halted_run._read(rd)
    marker["waits_on"] = ["warp-2026-12-10-holder-20261211T022443-e08da7"]
    halted_run._write(rd, marker)


def _timed_lookups(monkeypatch) -> list:
    from coordinator_core.ops.dispatch_emit import ask_gate

    spent: list = []
    real = ask_gate._bounded_orphan_lookup

    def timed(*a, **k):
        t0 = time.monotonic()
        try:
            return real(*a, **k)
        finally:
            spent.append(time.monotonic() - t0)

    monkeypatch.setattr(ask_gate, "_bounded_orphan_lookup", timed)
    return spent


@pytest.mark.deliberate_wall_clock(reason="bounds a stalled orphan lookup worker that must not hold the compose")
def test_a_stalled_orphan_lookup_never_holds_the_legacy_parked_compose_past_its_bound(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import ask_gate

    _legacy_parked_halt(repo, monkeypatch)
    monkeypatch.setattr(ask_compose, "compose_ask_script", lambda **kw: "export const meta = {};\n")
    warm = hrb.build(repo, RUN)
    assert "orphan_lookup" not in warm["gate_verdict"]
    release = threading.Event()
    monkeypatch.setattr(ask_gate, "_newest_run_binding", lambda *a, **k: release.wait(30))
    spent = _timed_lookups(monkeypatch)
    cpu0 = time.process_time()
    try:
        record = hrb.build(repo, RUN)
    finally:
        release.set()
    assert time.process_time() - cpu0 < 0.5
    assert len(spent) == 1 and spent[0] < ask_gate.ORPHAN_LOOKUP_WALL_S + 0.25
    assert record["gate_verdict"]["orphan_lookup"] == "timed_out"
    assert record["composed_script_rel"]


@pytest.mark.deliberate_wall_clock(reason="a second lookup behind a stalled worker must answer at once")
def test_a_second_lookup_behind_a_stalled_worker_answers_at_once_and_says_so(repo, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import ask_gate

    release = threading.Event()
    monkeypatch.setattr(ask_gate, "_newest_run_binding", lambda *a, **k: release.wait(30))
    try:
        assert ask_gate._bounded_orphan_lookup(repo, REL, None, "s") is None
        t0 = time.monotonic()
        with ask_gate.orphan_lookup_notes() as note:
            assert ask_gate._bounded_orphan_lookup(repo, REL, None, "s") is None
        assert time.monotonic() - t0 < 0.1
    finally:
        release.set()
    assert note == {"orphan_lookup": "timed_out"}
    assert "orphan_lookup: timed_out" in capsys.readouterr().err


def test_a_lookup_that_answers_in_time_leaves_no_timeout_note(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import ask_gate

    monkeypatch.setattr(ask_gate, "_newest_run_binding", lambda *a, **k: None)
    with ask_gate.orphan_lookup_notes() as note:
        assert ask_gate._bounded_orphan_lookup(repo, REL, None, lambda: "s") is None
    assert note == {}


@pytest.mark.spawns_process
def test_the_composed_resume_script_path_is_accepted_by_the_launcher_and_a_foreign_run_stays_refused(repo, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The record-dir resume script a halted run composes passes the fan launcher's path predicate for its own run."""
    from coordinator_core.ops.dispatch_emit.run_script import RESUME_SCRIPT_FILE
    from coordinator_core.ops.dispatch_emit.tests.test_fan_launcher import _node_eval, _refusal, _write

    _halt(repo, monkeypatch)
    rel = hrb.build(repo, RUN)["composed_script_rel"]
    assert rel == f"state/warp/{RUN}/{RESUME_SCRIPT_FILE}"
    _, launcher = _write(tmp_path / "launcher")
    assert _refusal(launcher, RUN, {"path": rel, "run_id": RUN, "fire_args": {}}) is None
    assert _node_eval(launcher, f"_pathRunId({json.dumps(rel)})") == RUN
    foreign = {"path": rel, "run_id": "warp-other-run", "fire_args": {}}
    assert _refusal(launcher, "warp-other-run", foreign) is not None
