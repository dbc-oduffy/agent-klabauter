"""halt_pauses: unresolved halted runs are listed with one resume command each, and the resume op composes without launching."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, halt_pauses, halt_resume_build, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir

REL = "state/sizings/2026-10-16-refire-c2.yaml"
RUN = "warp-2026-10-16-refire-c2-20260101T000000-aaaaaa"
RUN_B = "warp-2026-10-16-refire-c2-20260102T000000-bbbbbb"
BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
BASE = "a" * 40


@pytest.fixture(autouse=True)
def _no_ambient_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """The launching session's own id never stands in as the resuming EM."""
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)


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
    assert pause.resume_command == halted_run.read_strict(record_dir(repo, RUN))["next_action"]["call"] and pause.halted_at
    assert halt_pauses.RESUME_PAUSED_OP not in pause.resume_command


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
    assert halt_pauses.RESUME_PAUSED_OP not in pauses[RUN_B].resume_command
    assert pauses[RUN_B].resume_command == halt_pauses.recovery_command_for(repo, RUN_B, REL, halted="review_blocked")


def test_an_unreadable_marker_still_surfaces(repo: Path) -> None:
    rd = _halt(repo)
    (rd / "halted.json").write_text("{not json", encoding="utf-8")
    pause = _listed(repo)[RUN]
    assert pause.halt_kind == halt_pauses.UNREADABLE_KIND
    assert pause.resume_command == halt_pauses.repair_hint_for(RUN)
    assert "coordinator-invoke" not in pause.resume_command


def test_render_lists_one_line_per_run_under_the_header_and_nothing_when_empty(repo: Path) -> None:
    _halt(repo, RUN, "usage_limit")
    _halt(repo, RUN_B, "usage_limit")
    lines = halt_pauses.render_pauses(halt_pauses.open_pauses(repo)).splitlines()
    assert lines[0] == "PAUSED RUNS (resume each):"
    assert lines[1:] == [f"{r} [{k}] {halt_pauses.resume_command_for(r)}" for r, k in ((RUN, "usage_limit"), (RUN_B, "usage_limit"))]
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


PLAN_REL = "docs/plans/2026-10/2026-10-16-refire-c2.md"


def _plan_text(*rows: str) -> str:
    claimed = ", ".join(json.dumps(r) for r in rows)
    return f"---\ntitle: p\nstatus: executing\nregister_claims:\n  rows: [{claimed}]\n---\n\n# p\n"


def test_resume_paused_recomposes_after_the_plan_gains_claims_and_reuses_an_unchanged_plan(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr

    monkeypatch.setattr(hrr, "engine_sha", lambda: "e" * 40)

    sizing = yaml.safe_load((repo / REL).read_text(encoding="utf-8"))
    sizing["plan"] = PLAN_REL
    (repo / REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    plan = repo / PLAN_REL
    plan.parent.mkdir(parents=True)
    plan.write_text(_plan_text("R1"), encoding="utf-8")
    rd = _halt(repo)

    first = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert first["exit_code"] == 0, first
    script = Path(first["script_path"])
    first_hash = hrr.read(rd, 1000)["fingerprint"]["plan_sha256"]
    from coordinator_core.ops.dispatch_emit import emission_receipt

    named = {"inventory_sha256": emission_receipt._read_receipt(script)["inventory_sha256"]}
    script.write_text(script.read_text(encoding="utf-8") + "\n// kept marker\n", encoding="utf-8")
    assert emission_receipt._write_emission_receipt(script, None, {}, extras=named)

    again = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert again["exit_code"] == 0 and "// kept marker" in Path(again["script_path"]).read_text(encoding="utf-8")

    plan.write_text(_plan_text("R1", "R3", "R4"), encoding="utf-8")
    recomposed = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert recomposed["exit_code"] == 0, recomposed
    assert "// kept marker" not in Path(recomposed["script_path"]).read_text(encoding="utf-8")
    assert hrr.read(rd, 1000)["fingerprint"]["plan_sha256"] == hrr._sha256_file(plan) != first_hash


def test_resume_paused_records_the_resuming_session_as_a_driver_the_landing_counts_as_own(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import land_run

    rd = _halt(repo)
    _stub_compose(monkeypatch)
    sess_a, sess_b = "sess-a", "sess-b"
    (rd / "run-stage.json").write_text(json.dumps({"stage": "commit", "session_id": sess_a}), encoding="utf-8")
    assert sess_b not in land_run._firing_sessions(repo, RUN, None)
    reply = halt_pauses.resume_paused({"run_id": RUN, "session_id": sess_b}, repo)
    assert reply["exit_code"] == 0, reply
    assert json.loads((rd / "run-stage.json").read_text(encoding="utf-8"))["driver_session_ids"] == [sess_b]
    assert {sess_a, sess_b} <= land_run._firing_sessions(repo, RUN, None)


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
    original = f"{RUN_DIR_ROOT}/{RUN}.workflow.mjs"
    composed = f"state/warp/{RUN}/{halt_resume_build.COMPOSED_SCRIPT_FILE}"
    assert run_token.admits(repo, RUN, token, composed)
    assert not run_token.admits(repo, RUN, token, original)


def test_resume_paused_keeps_the_token_a_run_already_holds(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    _halt(repo)
    _stub_compose(monkeypatch)
    held = run_token.mint(repo, RUN, f"state/warp/{RUN}/{halt_resume_build.COMPOSED_SCRIPT_FILE}", sizing_rel=REL)
    assert run_token.escrow(repo, RUN, held)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["fire_args"]["runToken"] == held
    assert run_token.escrowed(repo, RUN) == held


def test_resume_paused_still_refuses_a_run_that_is_not_halted_without_minting(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    rd = _halt(repo)
    halted_run.mark_resumed(rd)
    (rd / "run-stage.json").write_text(json.dumps({"stage": "executing"}), encoding="utf-8")
    _stub_compose(monkeypatch)
    assert halt_pauses.resume_paused({"run_id": RUN}, repo)["exit_code"] == 1
    assert run_token.escrowed(repo, RUN) is None


def test_resume_paused_refuses_a_run_that_is_not_halted(repo: Path) -> None:
    rd = _halt(repo)
    halted_run.mark_resumed(rd)
    (rd / "run-stage.json").write_text(json.dumps({"stage": "executing"}), encoding="utf-8")
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 1 and "no halted marker" in reply["error"]


def _non_executing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: False)


def _rewrite_marker(rd: Path, **fields) -> None:
    marker = json.loads((rd / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    marker = {key: value for key, value in marker.items() if fields.get(key, 0) is not None}
    marker.update({key: value for key, value in fields.items() if value is not None})
    (rd / halted_run.HALTED_FILE).write_text(json.dumps(marker), encoding="utf-8")


@pytest.mark.parametrize("shape", ["superseded-no-evidence", "superseded-self-successor", "status-absent"])
def test_resume_paused_admits_a_non_executing_halt_whose_status_is_not_halted(repo: Path, monkeypatch: pytest.MonkeyPatch, shape: str) -> None:
    rd = _halt(repo, kind="run_failed")
    _non_executing(monkeypatch)
    _stub_compose(monkeypatch)
    if shape == "status-absent":
        _rewrite_marker(rd, status=None)
    else:
        extra = {}
        if shape == "superseded-self-successor":
            extra[halted_run.SUPERSEDED_EVIDENCE_FIELD] = {"kind": halted_run.SUPERSEDED_BY_REFIRE, "at": "t", "kept_credit": False, "prior_status": "halted", "successor": RUN}
        _rewrite_marker(rd, status=halted_run.STATUS_SUPERSEDED, **extra)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 0, reply
    marker = halted_run._read(rd)
    assert marker["status"] == halted_run.STATUS_HALTED and halted_run.SUPERSEDED_EVIDENCE_FIELD not in marker


def test_resume_paused_still_refuses_a_non_halted_marker_while_a_fire_is_live(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rd = _halt(repo, kind="run_failed")
    _rewrite_marker(rd, status=halted_run.STATUS_SUPERSEDED)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: True)
    _stub_compose(monkeypatch)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 1 and "no halted marker" in reply["error"]
    assert halted_run._read(rd)["status"] == halted_run.STATUS_SUPERSEDED


def test_resume_paused_refuses_a_run_superseded_behind_another_successor_naming_the_abandon_call(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_exit

    rd = _halt(repo, kind="run_failed")
    evidence = {"kind": halted_run.SUPERSEDED_BY_REFIRE, "at": "t", "kept_credit": False, "prior_status": "halted", "successor": RUN_B}
    _rewrite_marker(rd, status=halted_run.STATUS_SUPERSEDED, **{halted_run.SUPERSEDED_EVIDENCE_FIELD: evidence})
    _non_executing(monkeypatch)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 1 and "no halted marker" in reply["error"]
    assert run_exit.abandon_command_for(RUN) in reply["error"]
    assert halted_run._read(rd)["status"] == halted_run.STATUS_SUPERSEDED


def test_an_unsized_halt_stays_off_resume_paused_and_the_refusal_names_the_abandon_call(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_exit

    rd = _halt(repo, kind="run_failed")
    _non_executing(monkeypatch)
    _rewrite_marker(rd, sizing_rel=None)
    monkeypatch.setattr(halted_run, "repair_marker", lambda record_dir, root=None: None)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 1 and "names no sizing" in reply["error"]
    assert run_exit.abandon_command_for(RUN) in reply["error"]


@pytest.mark.parametrize("bad", [None, "", "../x", "a/b", 7])
def test_resume_paused_refuses_an_unsafe_run_id(repo: Path, bad) -> None:
    reply = halt_pauses.resume_paused({"run_id": bad}, repo)
    assert reply["exit_code"] == 1 and "safe path segment" in reply["error"]


@pytest.mark.parametrize("kind", ["pack", "publication"])
def test_resume_paused_counts_no_attempt_for_a_stall(repo, monkeypatch, kind):
    rd = _halt(repo)
    hrb = halt_resume_build
    prefix = hrb.STALL_REASON_PREFIX if kind == "pack" else hrb.PUBLICATION_STALL_PREFIX
    monkeypatch.setattr(hrb, "recompose_script", lambda *a: (None, prefix + " busy"))
    halt_pauses._journaled_provider_hash(repo, RUN)
    before = {p.name: p.read_bytes() for p in rd.iterdir() if p.is_file()}
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["retryable"] and not reply["applied"] and reply["exit_code"] == 1
    assert "Retry the same call" in reply["error"] and "Clear that cause" not in reply["error"]
    assert {p.name: p.read_bytes() for p in rd.iterdir() if p.is_file()} == before


def test_resume_paused_carries_the_compose_refusal_reason(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(repo)
    monkeypatch.setattr(halt_resume_build, "recompose_script", lambda root, run_id: (None, "the sizing gate refused"))
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 1 and "the sizing gate refused" in reply["error"]


@pytest.fixture(autouse=True)
def _headless_route(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda s, a, r: {"native": False, "no_native_path": "headless"})


def test_resume_handoff_offers_takeover_for_ended_owner(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
    from coordinator_core.session import liveness

    _halt(repo)
    _stub_compose(monkeypatch)
    route = {"version": 1, "session_id": "prior-em", "provider": "claude"}
    ledger.start(repo, RUN, verified_em_route=route)
    monkeypatch.setattr(liveness, "session_live", lambda _sid: False)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda *_: {
        "native": True, "native_call": "visible Workflow",
    })
    out = halt_pauses.resume_paused({"run_id": RUN, "session_id": "next-em"}, repo)
    assert out["exit_code"] == 0 and out["native"] is False
    assert "native_call" not in out
    params = out["fire_params"]
    assert params["takeover"] is True and "backend" not in params
    assert params["script_path"] == out["script_path"] and params["args"] == out["fire_args"]
    assert ledger.route_from_lineage(repo, RUN) == route


def test_native_resume_refuses_when_journaled_providers_were_composed_under_another_hash(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr

    rd = _halt(repo)
    _stub_compose(monkeypatch)
    monkeypatch.setattr(hrr, "read", lambda d, ms: {"fingerprint": {"provider_prompt_sha256": "stale"}})
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda s, a, r: {"native": True, "native_call": "x"})
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 1 and "native" not in reply
    assert "fresh-fire route" in reply["error"] and "headless runner" in reply["error"]
    (rd / halt_pauses.JOURNAL_PROVIDER_PIN_FILE).unlink()
    monkeypatch.setattr(hrr, "read", lambda d, ms: {"fingerprint": {"provider_prompt_sha256": hrr.provider_prompt_sha256()}})
    assert halt_pauses.resume_paused({"run_id": RUN}, repo)["native"] is True
    (rd / halt_pauses.JOURNAL_PROVIDER_PIN_FILE).unlink()
    monkeypatch.setattr(hrr, "read", lambda d, ms: {"fingerprint": {"provider_prompt_sha256": "stale"}})
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda s, a, r: {"native": False, "no_native_path": "grok"})
    assert halt_pauses.resume_paused({"run_id": RUN}, repo)["exit_code"] == 0
    assert rd.is_dir()


def test_native_resume_refuses_when_no_provider_hash_was_journaled(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr

    rd = _halt(repo)
    _stub_compose(monkeypatch)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda s, a, r: {"native": True, "native_call": "x"})
    for record in (None, {}, {"fingerprint": {}}):
        (rd / halt_pauses.JOURNAL_PROVIDER_PIN_FILE).unlink(missing_ok=True)
        monkeypatch.setattr(hrr, "read", lambda d, ms, record=record: record)
        reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
        assert reply["exit_code"] == 1 and "fresh-fire route" in reply["error"]
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda s, a, r: {"native": False, "no_native_path": "grok"})
    assert halt_pauses.resume_paused({"run_id": RUN}, repo)["exit_code"] == 0


def test_second_resume_after_a_recompose_still_refuses_the_native_route(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr

    _halt(repo)
    current = hrr.provider_prompt_sha256()
    state = {"hash": "stale"}
    monkeypatch.setattr(hrr, "read", lambda d, ms: {"fingerprint": {"provider_prompt_sha256": state["hash"]}})

    def compose(root, run_id):
        state["hash"] = current  # the build overwrites the resume record with the current hash
        (record_dir(root, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        return "// script\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda s, a, r: {"native": True, "native_call": "x"})
    for _ in range(2):
        reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
        assert reply["exit_code"] == 1 and "native" not in reply and "fresh-fire route" in reply["error"]


def test_second_resume_refuses_when_the_first_found_no_provider_hash(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr

    _halt(repo)
    current = hrr.provider_prompt_sha256()
    state = {"record": None}
    monkeypatch.setattr(hrr, "read", lambda d, ms: state["record"])

    def compose(root, run_id):
        state["record"] = {"fingerprint": {"provider_prompt_sha256": current}}
        (record_dir(root, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        return "// script\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda s, a, r: {"native": True, "native_call": "x"})
    assert all(halt_pauses.resume_paused({"run_id": RUN}, repo)["exit_code"] == 1 for _ in range(2))


def test_compose_refusal_names_the_recompose_route(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(repo)
    monkeypatch.setattr(halt_resume_build, "recompose_script", lambda root, run_id: (None, "boom"))
    error = halt_pauses.resume_paused({"run_id": RUN}, repo)["error"]
    assert "boom" in error and f"rerun `{halt_pauses.resume_command_for(RUN)}` to recompose" in error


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

    _unstarted_run(repo, "// no late leg text\n")
    rl.write_late_leg_witness(record_dir(repo, RUN), True)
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


def _head(monkeypatch: pytest.MonkeyPatch, sha: str) -> None:
    from coordinator_core.git import git_state

    monkeypatch.setattr(git_state, "head_sha", lambda root: sha)


def _test_leg(repo: Path, **fields) -> None:
    leg = {"status": "pass", "tests_failed": 0, "tests_run": 3, "head_sha": "b" * 40, **fields}
    (record_dir(repo, RUN) / "test-leg.json").write_text(json.dumps(leg), encoding="utf-8")


def test_retest_green_clears_only_on_a_green_leg_at_current_head(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(repo, kind="targeted-tests-failed")
    _head(monkeypatch, "b" * 40)
    assert halt_pauses.halt_clearance(repo, RUN, "targeted-tests-failed") is None
    _test_leg(repo, tests_failed=1)
    assert halt_pauses.halt_clearance(repo, RUN, "targeted-tests-failed") is None
    _test_leg(repo, head_sha="c" * 40)
    assert halt_pauses.halt_clearance(repo, RUN, "targeted-tests-failed") is None
    _test_leg(repo, tests_run=0)
    assert halt_pauses.halt_clearance(repo, RUN, "targeted-tests-failed") is None
    _test_leg(repo)
    assert halt_pauses.halt_clearance(repo, RUN, "targeted-tests-failed") == {
        "kind": "retest_green", "ref": RUN, "sha": "b" * 40}


def test_head_moved_clears_only_when_head_differs_from_the_run_base(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(repo, kind="stale-retest-freshness")
    _head(monkeypatch, BASE)
    assert halt_pauses.halt_clearance(repo, RUN, "stale-retest-freshness") is None
    _head(monkeypatch, "b" * 40)
    assert halt_pauses.halt_clearance(repo, RUN, "stale-retest-freshness")["kind"] == "head_moved"
    _head(monkeypatch, "")
    assert halt_pauses.halt_clearance(repo, RUN, "stale-retest-freshness") is None


def test_co_tenant_gone_needs_a_moved_head_and_released_paths(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import pause_resume

    _halt(repo, kind="co_tenant_wait")
    released = {"value": False}
    monkeypatch.setattr(pause_resume, "wait_released", lambda root, run_id, paths: released["value"])
    _head(monkeypatch, BASE)
    released["value"] = True
    assert halt_pauses.halt_clearance(repo, RUN, "co_tenant_wait") is None
    _head(monkeypatch, "b" * 40)
    released["value"] = False
    assert halt_pauses.halt_clearance(repo, RUN, "co_tenant_wait") is None
    released["value"] = True
    assert halt_pauses.halt_clearance(repo, RUN, "co_tenant_wait")["kind"] == "co_tenant_gone"


def test_a_human_answer_halt_clears_only_on_an_unconsumed_revision(repo: Path) -> None:
    rd = _halt(repo, kind="touchpoint")
    assert halt_pauses.halt_clearance(repo, RUN, "touchpoint") is None
    assert halted_run.mark_revised(rd, "2026-12-04T00:00:00Z")
    assert halt_pauses.halt_clearance(repo, RUN, "touchpoint") == {
        "kind": "halt_revised", "ref": RUN, "revision": "2026-12-04T00:00:00Z"}


def test_halt_clearance_refuses_an_unmapped_quota_or_foreign_kind(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(repo, kind="touchpoint")
    _head(monkeypatch, "b" * 40)
    assert halt_pauses.halt_clearance(repo, RUN, "usage_limit") is None
    assert halt_pauses.halt_clearance(repo, RUN, "not-a-kind") is None
    assert halt_pauses.halt_clearance(repo, RUN, "targeted-tests-failed") is None
    assert halt_pauses.halt_clearance(repo, "warp-2026-10-16-absent-20260101T000000-cccccc", "touchpoint") is None


def test_quota_wait_with_no_fire_receipt_is_none_unless_the_run_is_marked(repo: Path) -> None:
    assert halt_pauses.quota_wait(repo, RUN, "a" * 32) is None
    wait = halt_pauses.quota_wait(repo, RUN, "a" * 32, marked=True)
    assert (wait.owner, wait.cause, wait.witness) == ("workflow-fire launcher", "quota clearance unverified", None)


def test_quota_wait_on_a_native_handoff_names_the_em_workflow_tool(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(halt_pauses, "_native_handoff_attached", lambda root, run_id: True)
    wait = halt_pauses.quota_wait(repo, RUN, None)
    assert (wait.owner, wait.witness) == ("native workflow handoff", None)


@pytest.mark.parametrize("basis, cleared", [
    ("terminal-receipt", True), ("host-gone", True), ("recency-window", False), ("unknown", False),
])
def test_halt_clearance_none_kind_reads_terminal_receipt_as_a_positive_dead_witness(
    repo: Path, monkeypatch: pytest.MonkeyPatch, basis: str, cleared: bool,
) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_run_stage
    from coordinator_core.session import liveness

    stamp_run_stage(repo, RUN, "minted", session_id="sess-1")
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda sid, cwd=None: (False, basis))
    got = halt_pauses.halt_clearance(repo, RUN, None)
    if cleared:
        assert got == {"kind": "host_gone", "ref": RUN, "session_id": "sess-1", "basis": basis}
    else:
        assert got is None


ASK_TEXT = "Fix the unsized halt recovery guidance."
UNSIZED = "warp-2026-12-08-unsized-20261208T000000-cccccc"


def _unsized_halt(repo: Path, run_id: str = UNSIZED, **extra) -> Path:
    rd = record_dir(repo, run_id)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "relayed-ask.md").write_text(ASK_TEXT, encoding="utf-8")
    halted_run.write_halt_marker(rd, halted="criterion_not_met", sizing_rel=None, **extra)
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    idx.add_run(repo, run_id, ["a.py"])
    return rd


def _stage(rd: Path, **fields) -> None:
    (rd / "run-stage.json").write_text(json.dumps(fields), encoding="utf-8")


def test_an_unsized_halt_lists_the_resubmit_guidance_with_provenance_and_never_resume_paused(repo: Path) -> None:
    import hashlib

    rd = _unsized_halt(repo)
    _stage(rd, stage="halted", fire_id="f" * 32, session_id="worker-1", submitter_session_id="sender-1")
    pause = _listed(repo)[UNSIZED]
    digest = hashlib.sha256(ASK_TEXT.encode("utf-8")).hexdigest()
    assert halt_pauses.RESUME_PAUSED_OP not in pause.resume_command
    assert "engine_ask.submit" in pause.resume_command and ASK_TEXT in pause.resume_command
    assert f"source=relayed sender=sender-1 record=state/warp/{UNSIZED}/relayed-ask.md sha256={digest}" in pause.resume_command
    assert "fresh authorization" in pause.resume_command and "Advisory only" in pause.resume_command
    assert f"fire_id={'f' * 32} worker=worker-1" in pause.resume_command


def test_the_unsized_halt_writer_never_stamps_resume_paused(repo: Path) -> None:
    rd = _unsized_halt(repo)
    stamped = halted_run.read_strict(rd)["resume_command"]
    assert halt_pauses.RESUME_PAUSED_OP not in stamped and "engine_ask.submit" in stamped


def test_an_unsized_halt_with_an_approved_plan_names_the_plan_and_no_refused_bind(repo: Path) -> None:
    _unsized_halt(repo, plan_rel="docs/plans/2026-12/p.md")
    command = _listed(repo)[UNSIZED].resume_command
    assert "docs/plans/2026-12/p.md" in command and "engine_ask.submit" in command
    assert "workflow.revise" not in command
    assert halt_pauses.RESUME_PAUSED_OP not in command


def test_an_older_stamped_resume_paused_on_an_unsized_marker_is_rewritten_on_read(repo: Path) -> None:
    rd = _unsized_halt(repo)
    marker = json.loads((rd / "halted.json").read_text(encoding="utf-8"))
    marker["resume_command"] = halt_pauses.resume_command_for(UNSIZED)
    (rd / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    command = _listed(repo)[UNSIZED].resume_command
    assert halt_pauses.RESUME_PAUSED_OP not in command and "engine_ask.submit" in command


def test_a_sized_halt_still_lists_a_working_resume_paused(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(repo, kind="usage_limit")
    _stub_compose(monkeypatch)
    assert _listed(repo)[RUN].resume_command == halt_pauses.resume_command_for(RUN)
    assert halt_pauses.resume_paused({"run_id": RUN}, repo)["exit_code"] == 0


def test_paused_runs_rows_name_the_exact_fire_and_worker(repo: Path) -> None:
    rd = _halt(repo)
    _stage(rd, stage="halted", fire_id="a" * 32, session_id="worker-1")
    (row,) = halt_pauses.paused_runs(repo)["pauses"]
    assert (row["fire_id"], row["worker"]) == ("a" * 32, "worker-1")


def test_a_present_sizing_keeps_the_resume_line_byte_for_byte(repo: Path) -> None:
    _halt(repo, kind="usage_limit")
    expected = f"coordinator-invoke dispatch.resume_paused '{{\"run_id\":\"{RUN}\"}}'"
    assert _listed(repo)[RUN].resume_command == expected
    assert halt_pauses.recovery_command_for(repo, RUN, REL, halted="usage_limit") == expected
    assert halt_pauses.recovery_command_for(repo, RUN, REL) == expected


def test_a_missing_sizing_lists_the_new_linked_ask_route_and_never_resume_paused(repo: Path) -> None:
    _halt(repo)
    (repo / REL).unlink()
    command = _listed(repo)[RUN].resume_command
    assert command == halted_run.missing_sizing_route(repo, RUN, REL)
    assert "is missing" in command and f'supersedes: "{RUN}"' in command
    assert halt_pauses.RESUME_PAUSED_OP not in command
    assert halt_pauses.recovery_command_for(repo, RUN, REL) == command


def test_a_stamped_resume_command_does_not_hide_a_missing_sizing(repo: Path) -> None:
    rd = _halt(repo)
    marker = json.loads((rd / "halted.json").read_text(encoding="utf-8"))
    halted_run.mark_halted(rd, REL, {**marker, "resume_command": halt_pauses.resume_command_for(RUN)})
    (repo / REL).unlink()
    assert halt_pauses.RESUME_PAUSED_OP not in _listed(repo)[RUN].resume_command


def test_an_archived_sizing_is_not_missing(repo: Path) -> None:
    _halt(repo, kind="usage_limit")
    archived = repo / "archive" / "sizings" / "2026-10" / Path(REL).name
    archived.parent.mkdir(parents=True)
    (repo / REL).replace(archived)
    assert _listed(repo)[RUN].resume_command == halt_pauses.resume_command_for(RUN)


def test_an_archived_sizing_is_found_by_its_month_folder_without_a_walk(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from coordinator_core.git import call_io_scope

    archived = repo / "archive" / "sizings" / Path(REL).name[:7] / Path(REL).name
    archived.parent.mkdir(parents=True)
    (repo / REL).replace(archived)

    def refuse(*_a, **_k):
        raise AssertionError("the archive was walked")

    monkeypatch.setattr(os, "walk", refuse)
    monkeypatch.setattr(Path, "rglob", refuse)
    with call_io_scope.call_io_scope():
        assert halt_pauses._sizing_missing(repo, REL) is False


def test_a_sizing_absent_everywhere_is_missing_and_one_filed_under_another_month_is_not_a_hit(repo: Path) -> None:
    from coordinator_core.git import call_io_scope

    name = Path(REL).name
    (repo / REL).unlink()
    with call_io_scope.call_io_scope():
        assert halt_pauses._archived_in_month_folder(str(repo), REL) is False
        assert halt_pauses._sizing_missing(repo, REL) is True
    wrong = repo / "archive" / "sizings" / "1999-01" / name
    wrong.parent.mkdir(parents=True)
    wrong.write_text("x", encoding="utf-8")
    assert halt_pauses._archived_in_month_folder(str(repo), REL) is False
    right = repo / "archive" / "sizings" / name[:7] / name
    right.parent.mkdir(parents=True)
    right.write_text("x", encoding="utf-8")
    assert halt_pauses._archived_in_month_folder(str(repo), REL) is True


def test_a_fire_or_worker_that_does_not_match_the_halt_record_is_refused_by_name(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rd = _halt(repo)
    _stage(rd, stage="halted", fire_id="a" * 32, session_id="worker-1")
    _stub_compose(monkeypatch)
    wrong_fire = halt_pauses.resume_paused({"run_id": RUN, "fire_id": "b" * 32}, repo)
    wrong_worker = halt_pauses.resume_paused({"run_id": RUN, "worker": "worker-2"}, repo)
    assert wrong_fire["exit_code"] == 1 and "fire_id" in wrong_fire["error"] and "does not match" in wrong_fire["error"]
    assert wrong_worker["exit_code"] == 1 and "worker" in wrong_worker["error"] and "does not match" in wrong_worker["error"]
    assert "script_path" not in wrong_fire and "script_path" not in wrong_worker
    matched = halt_pauses.resume_paused({"run_id": RUN, "fire_id": "a" * 32, "worker": "worker-1"}, repo)
    assert matched["exit_code"] == 0, matched


def _terminality(repo: Path, run_id: str = RUN) -> dict:
    from coordinator_core.ops.dispatch_emit import run_terminality

    return run_terminality._handler({"run_id": run_id}, repo)


def test_a_fire_ended_halt_that_terminality_marks_non_resumable_emits_a_refire_never_resume_paused(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.ops.dispatch_emit import halt_refire
    from coordinator_core.ops.dispatch_emit.halt_driver_liveness import GONE

    rd = _halt(repo, kind="fire_ended")
    monkeypatch.setattr(
        "coordinator_core.ops.dispatch_emit.halt_driver_liveness.halt_driver_state",
        lambda root, run_id, marker: {"state": GONE, "fire_id": None, "reason": ""},
    )
    verdict = _terminality(repo)
    assert verdict["terminal"] is True and verdict["resumable"] is False
    marker = halted_run.read_strict(rd)
    assert halt_refire.is_refire_next_action(marker["next_action"])
    assert REL in marker["next_action"]["call"] and RUN in marker["next_action"]["call"]
    assert halt_pauses.RESUME_PAUSED_OP not in marker["resume_command"]
    assert marker["resume_command"] == marker["next_action"]["call"]
    assert halt_pauses.RESUME_PAUSED_OP not in _listed(repo)[RUN].resume_command


@pytest.mark.parametrize("kind", ["judge_missing", "executor_error", "criterion_not_met", "review_blocked", "fire_ended"])
def test_every_non_resumable_halt_kind_writes_the_refire_on_both_surfaces(repo: Path, kind: str) -> None:
    rd = _halt(repo, kind=kind)
    marker = halted_run.read_strict(rd)
    assert not halted_run.halt_is_resumable(kind)
    assert marker["next_action"]["call"] == marker["resume_command"]
    assert halt_pauses.RESUME_PAUSED_OP not in marker["resume_command"]
    assert _listed(repo)[RUN].resume_command == marker["resume_command"]


def test_a_legacy_stamped_resume_paused_on_a_non_resumable_halt_is_recomputed_on_read(repo: Path) -> None:
    rd = _halt(repo, kind="criterion_not_met")
    marker = halted_run.read_strict(rd)
    halted_run.mark_halted(rd, REL, {**marker, "resume_command": halt_pauses.resume_command_for(RUN)})
    assert halt_pauses.RESUME_PAUSED_OP not in _listed(repo)[RUN].resume_command


def test_a_usage_limit_halt_stays_resumable_and_names_resume_paused(repo: Path) -> None:
    rd = _halt(repo, kind="usage_limit")
    assert halted_run.halt_is_resumable("usage_limit") and not halted_run.halt_is_resumable("fire_ended")
    assert halted_run.read_strict(rd)["resume_command"] == halt_pauses.resume_command_for(RUN)


def test_a_rehalted_resumed_run_names_the_refire_not_the_earlier_resume_paused(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rd = _halt(repo, kind="usage_limit")
    marker = halted_run.read_strict(rd)
    assert marker["resume_command"] == halt_pauses.resume_command_for(RUN)
    halted_run.mark_resumed(rd)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)
    assert halted_run.rehalt_if_resumer_dead(repo, RUN, "the fire ended") is True
    rehalted = halted_run.read_strict(rd)
    assert rehalted["halted"] == "fire_ended"
    assert rehalted["next_action"]["kind"] == "refire"
    assert halt_pauses.RESUME_PAUSED_OP not in rehalted["resume_command"]


def test_changing_or_unavailable_evidence_reports_indeterminate_and_never_resumes(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rd = _halt(repo)
    _stub_compose(monkeypatch)
    absent = halt_pauses.resume_paused({"run_id": RUN, "fire_id": "a" * 32}, repo)
    assert absent["exit_code"] == 1 and "indeterminate" in absent["error"] and "fire_id" in absent["error"]
    _stage(rd, stage="running", fire_id="a" * 32, session_id="worker-1")
    changing = halt_pauses.resume_paused({"run_id": RUN, "fire_id": "a" * 32}, repo)
    assert changing["exit_code"] == 1 and "indeterminate" in changing["error"] and "changing" in changing["error"]
    assert "script_path" not in absent and "script_path" not in changing


def test_the_gate_refuses_what_resume_paused_refuses_with_the_same_reason_and_writes_nothing(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rd = _halt(repo)
    _non_executing(monkeypatch)
    _rewrite_marker(rd, sizing_rel=None)
    monkeypatch.setattr(halted_run, "repair_marker", lambda record_dir, root=None: None)
    before = (rd / "halted.json").read_bytes()
    reason = halt_pauses.resume_gate_refusal(repo, RUN)
    assert reason and "names no sizing" in reason
    assert (rd / "halted.json").read_bytes() == before
    assert halt_pauses.resume_paused({"run_id": RUN}, repo)["error"] == reason
    assert halt_pauses.resume_gate_refusal(repo, "../x") and halt_pauses.resume_gate_refusal(repo, "warp-absent")


def test_the_gate_accepts_a_sized_halt_and_a_listed_resume_paused_row_is_always_accepted(repo: Path) -> None:
    _halt(repo)
    _halt(repo, RUN_B)
    assert halt_pauses.resume_gate_refusal(repo, RUN) is None
    for pause in halt_pauses.open_pauses(repo):
        if halt_pauses.RESUME_PAUSED_OP in pause.resume_command:
            assert halt_pauses.resume_gate_refusal(repo, pause.run_id) is None


def test_a_halt_advertising_resume_paused_that_the_gate_refuses_is_not_listed(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(repo, kind="usage_limit")
    _halt(repo, RUN_B, "usage_limit")
    monkeypatch.setattr(halt_pauses, "resume_gate_refusal", lambda base, run_id, params=None: "refused" if run_id == RUN else None)
    assert set(_listed(repo)) == {RUN_B}
    assert {row["run_id"] for row in halt_pauses.paused_runs(repo)["pauses"]} == {RUN_B}


def test_an_unsized_halt_advertises_another_route_so_it_stays_listed_though_resume_paused_refuses_it(repo: Path) -> None:
    _unsized_halt(repo)
    assert halt_pauses.resume_gate_refusal(repo, UNSIZED)
    assert halt_pauses.RESUME_PAUSED_OP not in _listed(repo)[UNSIZED].resume_command


def _park_launcher(repo: Path, run_id: str, age_s: float) -> None:
    import time

    from coordinator_core.ops.dispatch_emit import halt_resume_record

    rd = record_dir(repo, run_id)
    launched = time.time() - age_s
    (rd / halt_resume_record.REFIRE_PENDING_FILE).write_text(
        json.dumps({"script_path": f"scratch/warp/resume-{run_id}-abc123.workflow.mjs", "launched_at": launched, "kind": "launcher"}) + "\n",
        encoding="utf-8",
    )


def test_a_launcher_that_never_fired_past_grace_is_listed_with_a_note_and_an_accepted_action(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import warp_live

    rd = _halt(repo)
    halted_run.mark_resumed(rd)
    _stage(rd, stage="staged")
    _park_launcher(repo, RUN, warp_live.UNLAUNCHED_GRACE_SECONDS + 60)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)
    monkeypatch.setattr("coordinator_core.warm.live_runs.run_owner_holds", lambda root, run_id: False)
    rows = {row["run_id"]: row for row in halt_pauses.paused_runs(repo)["pauses"]}
    assert rows[RUN]["note"].startswith("launcher_never_fired resume-")
    assert halt_pauses.resume_gate_refusal(repo, RUN) is None
    assert halt_pauses.RESUME_PAUSED_OP in rows[RUN]["resume_command"]


def test_a_launcher_inside_its_grace_or_with_a_live_fire_is_not_reported(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import warp_live

    rd = _halt(repo)
    halted_run.mark_resumed(rd)
    _stage(rd, stage="staged")
    _park_launcher(repo, RUN, 5)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)
    assert halt_pauses._never_fired_launchers(repo) == {}
    _park_launcher(repo, RUN, warp_live.UNLAUNCHED_GRACE_SECONDS + 60)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: True)
    assert halt_pauses._never_fired_launchers(repo) == {}


def _halted_epoch(repo: Path) -> float:
    from coordinator_core.ops.dispatch_emit import pause_resume

    return pause_resume._epoch(halted_run.read_strict(record_dir(repo, RUN))[halted_run.HALTED_AT_FIELD])


def test_a_test_halt_after_the_cut_off_restarts_on_a_moved_head(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import pause_resume

    _halt(repo, kind="targeted-tests-failed")
    at = _halted_epoch(repo)
    pause_resume.stamp_retest_since(repo, at - 1)
    _head(monkeypatch, BASE)
    assert halt_pauses.halt_clearance(repo, RUN, "targeted-tests-failed") is None
    _head(monkeypatch, "b" * 40)
    first = halt_pauses.halt_clearance(repo, RUN, "targeted-tests-failed")
    assert first["kind"] == "retest_due" and first["ref"] == RUN
    _head(monkeypatch, "c" * 40)
    assert halt_pauses.halt_clearance(repo, RUN, "targeted-tests-failed") == first


def test_a_test_halt_after_the_cut_off_restarts_after_its_backoff(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import pause_resume

    _halt(repo, kind="targeted-tests-failed")
    at, marker = _halted_epoch(repo), halted_run.read_strict(record_dir(repo, RUN))
    pause_resume.stamp_retest_since(repo, at)
    _head(monkeypatch, BASE)
    assert not pause_resume.retest_due(repo, marker, at + pause_resume.RETEST_BACKOFF_SECONDS - 1)
    assert pause_resume.retest_due(repo, marker, at + pause_resume.RETEST_BACKOFF_SECONDS)


@pytest.mark.parametrize("stamp", [None, "later"])
def test_a_test_halt_older_than_the_cut_off_stays_held(repo: Path, monkeypatch: pytest.MonkeyPatch, stamp) -> None:
    from coordinator_core.ops.dispatch_emit import pause_resume

    _halt(repo, kind="targeted-tests-failed")
    at, marker = _halted_epoch(repo), halted_run.read_strict(record_dir(repo, RUN))
    if stamp:
        pause_resume.stamp_retest_since(repo, at + 1)
        pause_resume.stamp_retest_since(repo, at - 1)
    _head(monkeypatch, "b" * 40)
    assert not pause_resume.retest_due(repo, marker, at + 1e6)
    assert halt_pauses.halt_clearance(repo, RUN, "targeted-tests-failed") is None


def test_the_queue_verifies_a_retest_due_witness(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import pause_resume, pending_oracle

    _halt(repo, kind="targeted-tests-failed")
    pause_resume.stamp_retest_since(repo, _halted_epoch(repo) - 1)
    _head(monkeypatch, "b" * 40)
    witness = halt_pauses.halt_clearance(repo, RUN, "targeted-tests-failed")
    marker = halted_run.read_strict(record_dir(repo, RUN))
    assert pending_oracle._verified_halt_witness(repo, RUN, {"plan": None}, marker, witness) == witness
