"""halt_pauses: unresolved halted runs are listed with one resume command each, and the resume op composes without launching."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, halt_pauses, halt_resume_build, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

REL = "state/sizings/2026-10-16-refire-c2.yaml"
RUN = "warp-2026-10-16-refire-c2-20260101T000000-aaaaaa"
RUN_B = "warp-2026-10-16-refire-c2-20260102T000000-bbbbbb"
BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
BASE = "a" * 40


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: BLITZ)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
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


def _halt(repo: Path, run_id: str = RUN, kind: str = "criterion_not_met") -> Path:
    rd = record_dir(repo, run_id)
    halted_run.write_halt_marker(rd, halted=kind, sizing_rel=REL, run_base_sha=BASE)
    return rd


def _listed(repo: Path) -> dict:
    return {p.run_id: p for p in halt_pauses.open_pauses(repo)}


def test_resume_command_is_exactly_the_run_id_keyed_op_call() -> None:
    assert halt_pauses.resume_command_for(RUN) == f"coordinator-invoke dispatch.resume_paused '{{\"run_id\":\"{RUN}\"}}'"


def test_a_halted_run_is_listed_with_kind_sizing_and_command(repo: Path) -> None:
    _halt(repo, kind="co_tenant_dependency")
    pause = _listed(repo)[RUN]
    assert (pause.halt_kind, pause.sizing_rel) == ("co_tenant_dependency", REL)
    assert pause.resume_command == halt_pauses.resume_command_for(RUN) and pause.halted_at


def test_a_halt_with_no_withheld_paths_is_absent_from_the_withheld_index_yet_listed(repo: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    _halt(repo)
    assert RUN not in idx.entries(repo)
    assert RUN in _listed(repo)


def test_a_resumed_run_drops_out_of_the_list(repo: Path) -> None:
    rd = _halt(repo)
    assert RUN in _listed(repo)
    assert halted_run.mark_resumed(rd)
    assert RUN not in _listed(repo)


def test_a_marker_that_is_not_halted_is_not_listed_even_with_an_index_entry(repo: Path) -> None:
    rd = _halt(repo)
    halted_run.mark_resumed(rd)
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    idx.add_run(repo, RUN, ["a.py"], sizing_rel=REL)
    assert RUN not in _listed(repo)


def test_a_stamped_resume_command_is_kept_and_a_bare_marker_gets_the_computed_one(repo: Path) -> None:
    rd = _halt(repo, RUN)
    stamped = "coordinator-invoke custom.resume '{}'"
    marker = json.loads((rd / "halted.json").read_text(encoding="utf-8"))
    halted_run.mark_halted(record_dir(repo, RUN_B), REL, {"status": "halted", "halted": "review_blocked", "sizing_rel": REL})
    halted_run.mark_halted(rd, REL, {**marker, "resume_command": stamped})
    pauses = _listed(repo)
    assert pauses[RUN].resume_command == stamped
    assert pauses[RUN_B].resume_command == halt_pauses.resume_command_for(RUN_B)


def test_an_unreadable_marker_still_surfaces(repo: Path) -> None:
    rd = _halt(repo)
    (rd / "halted.json").write_text("{not json", encoding="utf-8")
    pause = _listed(repo)[RUN]
    assert pause.halt_kind == halt_pauses.UNREADABLE_KIND
    assert pause.resume_command == halt_pauses.repair_hint_for(RUN)
    assert "coordinator-invoke" not in pause.resume_command


def test_render_lists_one_line_per_run_under_the_header_and_nothing_when_empty(repo: Path) -> None:
    _halt(repo, RUN, "review_blocked")
    _halt(repo, RUN_B, "criterion_not_met")
    lines = halt_pauses.render_pauses(halt_pauses.open_pauses(repo)).splitlines()
    assert lines[0] == "PAUSED RUNS (resume each):"
    assert lines[1:] == [f"{r} [{k}] {halt_pauses.resume_command_for(r)}" for r, k in ((RUN, "review_blocked"), (RUN_B, "criterion_not_met"))]
    assert halt_pauses.render_pauses([]) == ""


def test_paused_runs_op_returns_rows_for_every_halted_marker(repo: Path) -> None:
    rd = _halt(repo)
    reply = halt_pauses._paused_runs_handler({}, repo / ".git")
    assert reply["exit_code"] == 0 and reply["count"] == 1
    (pause,) = reply["pauses"]
    assert pause["run_id"] == RUN and pause["halt_kind"] == "criterion_not_met"
    assert pause["cause"] == "criterion_not_met" and pause["owner"] == "dispatch"
    assert Path(pause["evidence"]) == rd / "halted.json"


def test_resume_paused_returns_the_composed_script_path_without_launching_or_resuming(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rd = _halt(repo)

    def compose(root, run_id):
        (record_dir(root, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        return "// script\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    reply = halt_pauses._resume_paused_handler({"run_id": RUN}, repo / ".git")
    assert reply["exit_code"] == 0, reply
    script = Path(reply["script_path"])
    assert script == rd / halt_resume_build.COMPOSED_SCRIPT_FILE and script.is_file()
    assert json.loads((rd / "halted.json").read_text(encoding="utf-8"))["status"] == "halted"


def _stub_compose(monkeypatch: pytest.MonkeyPatch) -> None:
    def compose(root, run_id):
        (record_dir(root, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        return "// script\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)


def test_resume_paused_on_a_tokenless_run_mints_escrows_and_hands_back_the_token(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    _halt(repo)
    _stub_compose(monkeypatch)
    assert run_token.escrowed(repo, RUN) is None
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 0, reply
    token = run_token.escrowed(repo, RUN)
    assert token and reply["fire_args"] == {"repoRoot": repo.as_posix(), "runToken": token}


def test_the_minted_token_is_bound_to_the_script_path_the_resume_compose_embeds(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    _halt(repo)
    _stub_compose(monkeypatch)
    token = halt_pauses.resume_paused({"run_id": RUN}, repo)["fire_args"]["runToken"]
    embedded = f"{halt_resume_build.RUN_DIR_ROOT}/{RUN}.workflow.mjs"
    composed = f"{halt_resume_build.RUN_DIR_ROOT}/{RUN}/{halt_resume_build.COMPOSED_SCRIPT_FILE}"
    assert run_token.admits(repo, RUN, token, embedded)
    assert not run_token.admits(repo, RUN, token, composed)


def test_resume_paused_keeps_the_token_a_run_already_holds(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    _halt(repo)
    _stub_compose(monkeypatch)
    held = run_token.mint(repo, RUN, f"state/warp/{RUN}.workflow.mjs", sizing_rel=REL)
    assert run_token.escrow(repo, RUN, held)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["fire_args"]["runToken"] == held
    assert run_token.escrowed(repo, RUN) == held


def test_resume_paused_still_refuses_a_run_that_is_not_halted_without_minting(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    rd = _halt(repo)
    halted_run.mark_resumed(rd)
    _stub_compose(monkeypatch)
    assert halt_pauses.resume_paused({"run_id": RUN}, repo)["exit_code"] == 1
    assert run_token.escrowed(repo, RUN) is None


def test_resume_paused_refuses_a_run_that_is_not_halted(repo: Path) -> None:
    rd = _halt(repo)
    halted_run.mark_resumed(rd)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 1 and "no halted marker" in reply["error"]


@pytest.mark.parametrize("bad", [None, "", "../x", "a/b", 7])
def test_resume_paused_refuses_an_unsafe_run_id(repo: Path, bad) -> None:
    reply = halt_pauses.resume_paused({"run_id": bad}, repo)
    assert reply["exit_code"] == 1 and "safe path segment" in reply["error"]


def test_resume_paused_carries_the_compose_refusal_reason(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(repo)
    monkeypatch.setattr(halt_resume_build, "recompose_script", lambda root, run_id: (None, "the sizing gate refused"))
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 1 and "the sizing gate refused" in reply["error"]


def test_both_ops_are_registered_classified_and_scoped() -> None:
    from coordinator_core.authz.classification import OpClass, classify
    from coordinator_core.op_scopes import _OP_KEY_SCOPE
    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    for op in (halt_pauses.PAUSED_RUNS_OP, halt_pauses.RESUME_PAUSED_OP):
        assert OP_MODULE_MAP[op] == "coordinator_core.ops.dispatch_emit.halt_pauses"
        assert _OP_KEY_SCOPE[op] == "common_dir"
    assert classify(halt_pauses.PAUSED_RUNS_OP) is OpClass.COMPUTE_ONLY
    assert classify(halt_pauses.RESUME_PAUSED_OP) is OpClass.MUTATING


def _unstarted_run(repo: Path, script: str) -> None:
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    rl.start(repo, RUN)
    rl.bind(repo, RUN, REL, ask_text="a raw ask")
    rl._handler({"run_id": RUN, "verbatim": "first"}, repo_root=repo)
    rd = record_dir(repo, RUN)
    (rd / "manifest.json").write_text(json.dumps({"ledger_item_ids": []}), encoding="utf-8")
    (rd / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text(script, encoding="utf-8")


def test_verify_read_with_no_late_leg_leaves_a_listed_pause(repo: Path) -> None:
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    _unstarted_run(repo, "// no late leg\n")
    reply = rl._late_rows_handler({"run_id": RUN, "verify_read": True}, repo_root=repo)
    assert reply["late_rows"]
    assert _listed(repo)[RUN].halt_kind == "ledger_rows_unstarted"


def test_verify_read_with_a_late_leg_leaves_no_pause(repo: Path) -> None:
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    _unstarted_run(repo, "  _lateLeg = async (_ids) => {}\n")
    assert rl._late_rows_handler({"run_id": RUN, "verify_read": True}, repo_root=repo)["late_rows"]
    assert _listed(repo) == {}


def test_bound_quota_clear_still_requires_driver_release(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_run_stage, stamp_run_fire
    from coordinator_core.ops.workflow_fire import fire

    fire_id = "a" * 32
    stamp_run_stage(repo, RUN, "minted")
    assert stamp_run_fire(repo, RUN, fire_id)
    registry = fire._registry_dir(str(repo))
    binding = {"repo_root": str(repo), "fire_id": fire_id, "scope": "account-weekly", "provider": "claude"}
    record = {"repo_root": str(repo), "fire_id": fire_id, "run_id": RUN, "pid": 1234,
              "execution_started": True, "state": "running",
              "quota_limit": {**binding, "status": "rejected", "id": "refusal"},
              "quota_clear": {**binding, "status": "cleared", "id": "clear", "refusal_id": "refusal"}}
    fire._write_record(fire._record_path(registry, fire_id), record)
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: True)
    assert halt_pauses.quota_wait(repo, RUN, fire_id).cause == "driver release unverified"
    assert halt_pauses.quota_wait(repo, RUN, fire_id).witness is None
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: False)
    assert halt_pauses.quota_wait(repo, RUN, fire_id).witness["id"] == "clear"
    assert stamp_run_fire(repo, RUN, "b" * 32)
    assert halt_pauses.quota_wait(repo, RUN, fire_id) is None
