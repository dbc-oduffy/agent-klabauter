"""Pins the warp --ask contract names and the StageManifest round trip."""

import json

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract as c
from coordinator_core.ops.dispatch_emit import commit_request
from pathlib import Path


def _manifest():
    rows = (
        c.ManifestRow("C1", "executor", "sonnet", "scratch/warp/r/C1.md", ("a.py", "b.py"), 0),
        c.ManifestRow("C2", "executor", "opus", "scratch/warp/r/C2.md", (), 1, ("C1",)),
    )
    return c.StageManifest("scratch/warp/r", rows, ("a.py",), "scratch/warp/r/req.json")


def test_manifest_round_trip() -> None:
    m = _manifest()
    assert c.StageManifest.from_json(json.loads(json.dumps(m.to_json()))) == m


def test_manifest_row_always_serialises_route_source_and_rag_calls() -> None:
    row = c.ManifestRow("C1", "executor", "sonnet", "b.md", (), 0)
    out = row.to_json()
    assert out["route_source"] == "default" and out["rag_calls"] is None
    set_row = c.ManifestRow("C1", "executor", "sonnet", "b.md", (), 0, route_source="overlay", rag_calls=3)
    back = c.ManifestRow.from_json(json.loads(json.dumps(set_row.to_json())))
    assert back == set_row
    legacy = {k: v for k, v in out.items() if k not in ("route_source", "rag_calls")}
    assert c.ManifestRow.from_json(legacy).route_source == "default"
    assert c.ManifestRow.from_json(legacy).rag_calls is None


def test_manifest_row_refuses_unknown_route_source() -> None:
    for ok in c.ROUTE_SOURCES:
        c.ManifestRow("C1", "executor", "sonnet", "b.md", (), 0, route_source=ok)
    with pytest.raises(ValueError):
        c.ManifestRow("C1", "executor", "sonnet", "b.md", (), 0, route_source="guess")


def test_owed_round_trip() -> None:
    owed = (c.OwedRow("C3", "em-performed", "EM runs it"), c.OwedRow("C4", "memo-send", "send memo"))
    m = _manifest()
    m = c.StageManifest(m.run_dir, m.rows, m.review_declared_paths, m.marker_path, owed=owed)
    out = json.loads(json.dumps(m.to_json()))
    assert out["owed"][1] == {"id": "C4", "reason": "memo-send", "detail": "send memo"}
    assert c.StageManifest.from_json(out) == m


def test_absent_owed_key_reads_empty() -> None:
    data = _manifest().to_json()
    del data["owed"]
    assert c.StageManifest.from_json(data).owed == ()


def test_ask_scout_schema_admits_acceptance_rows_and_grind_scout_does_not() -> None:
    rows = c.ASK_SCOUT_SCHEMA["properties"]["acceptance_rows"]
    assert rows["type"] == ["array", "null"]
    assert rows["items"]["required"] == ["statement", "writes", "check"]
    assert "acceptance_rows" not in c.SCOUT_SCHEMA["properties"]


def test_route_preference_record_file_and_override_reason_slot() -> None:
    assert "route-preference.json" in c.RUN_RECORD_FILES
    slot = c.ASK_SCOUT_SCHEMA["properties"]["route_override_reason"]
    assert slot["type"] == ["string", "null"]
    assert "route_override_reason" not in c.ASK_SCOUT_SCHEMA["required"]
    assert "route_override_reason" not in c.SCOUT_SCHEMA["properties"]


def test_route_verdict_slot_is_ask_only_and_optional() -> None:
    slot = c.ASK_SCOUT_SCHEMA["properties"]["route_verdict"]
    assert slot["type"] == ["object", "null"]
    assert "route_verdict" not in c.ASK_SCOUT_SCHEMA["required"]
    assert "route_verdict" not in c.SCOUT_SCHEMA["properties"]


def test_stop_after_key_and_value_domain() -> None:
    assert c.STOP_AFTER_KEY == "stop_after"
    assert c.STOP_AFTER_PLAN == "plan"
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as fc

    assert {"writes", c.STOP_AFTER_KEY} <= set(fc.ASKS_ITEM_KEYS)


def test_parked_next_action_text() -> None:
    tail = "; the sizing stages and runs it, no baton needed."
    assert c.parked_next_action("docs/plans/x.md") == "Plan landed: docs/plans/x.md" + tail
    expected = "No plan landed; nothing was built. The sizing refire continues the run."
    assert c.parked_next_action(None) == expected
    assert c.parked_next_action("") == expected
    assert "Plan landed" not in expected


def test_clear_value_and_sized_xs_names() -> None:
    assert c.STOP_AFTER_CLEAR == "none"
    assert c.SIZED_XS_FIELD == "sized_xs"
    assert c.SIZED_XS_REASON == "sized XS, so there is no plan to stop after; nothing was built"


def test_sized_xs_refire_next_action_clears_and_carries_writes() -> None:
    env = c.sized_xs_refire_next_action(run_id="ask-1", sizing_rel="state/sizings/s.yaml", writes=("a.py", "b.py"))
    assert env["stop_after"] == "none"
    assert '"stop_after": "none"' in env["call"] and '"resume_run_id": "ask-1"' in env["call"]
    assert '"writes": ["a.py", "b.py"]' in env["call"]
    assert env["resume"]["halted"] == c.HALT_PARKED
    assert "clears stop_after=plan and continues the same run" in env["detail"]
    bare = c.sized_xs_refire_next_action(run_id="ask-1", sizing_rel="state/sizings/s.yaml")
    assert '"writes"' not in bare["call"] and '"stop_after": "none"' in bare["call"]


def test_park_discharged_is_false_for_a_sized_xs_halt() -> None:
    assert c.park_discharged({"halted": c.HALT_PARKED}) is True
    assert c.park_discharged({"halted": c.HALT_PARKED, c.SIZED_XS_FIELD: True}) is False
    assert c.park_discharged({"halted": "gate"}) is False


def test_parked_next_action_js_matches_python_form() -> None:
    js = c.parked_next_action_js("_planRel")
    plan_branch, none_branch = js[1:-1].split(" ? ", 1)[1].split(" : ", 1)
    assert plan_branch == '"Plan landed: " + _planRel + "; the sizing stages and runs it, no baton needed."'
    assert js.startswith("(_planRel ? ")
    assert json.loads(none_branch) == c.parked_next_action(None)
    assert "Plan landed" not in json.loads(none_branch)
    head, tail = plan_branch.split(" + _planRel + ")
    assert json.loads(head) + "X" + json.loads(tail) == c.parked_next_action("X")


def test_phase_order_and_names() -> None:
    assert c.ASK_PHASES == ("size", "gate", "accept", "plan", "stage", "execute", "review")
    assert (c.OP_ASK_GATE, c.OP_ASK_STAGE) == ("dispatch.ask_gate", "dispatch.ask_stage")
    assert (c.HALT_ROOM, c.HALT_TOUCHPOINT, c.HALT_REFUSAL) == ("room", "touchpoint", "refusal")


def test_tail_and_grouping_constants_are_pinned() -> None:
    assert (c.ASK_VERIFY_LABEL, c.ASK_VERIFY_PHASE) == ("verify", "Verify")
    assert c.ASK_STAGE_PHASE == c.ASK_FALSIFIER_PHASE == "stage"
    assert c.ASK_STAGE_PHASE in c.ASK_PHASES
    assert c.ASK_VERIFY_TEST_KEYS == ("status", "summary")
    assert c.ASK_VERIFY_JUDGE_KEYS == (
        "status", "observation", "differs_from_baseline", "baseline_output", "roots_read",
    )
    assert c.ASK_VERIFY_LEDGER_KEYS == ("items", "all_of_pm_ask", "conflicts")
    assert c.ASK_VERIFY_DOCS_KEYS == ("doc_paths", "note_path", "stale_docs")
    assert c.ASK_VERIFY_RETURN_KEYS == (
        "test", "judge", "items", "all_of_pm_ask", "conflicts", "doc_paths", "note_path", "stale_docs",
    )
    assert c.ASK_VERIFY_PHASE not in c.ASK_PHASES


def test_size_then_plan_names() -> None:
    assert c.STOP_AFTER_PLAN == "plan"
    assert c.SIZING_SCOUT_AGENT_TYPE == "coordinator:sizing-scout"
    assert c.NO_PLAN_HAND_OFF_FLAG == "--no-plan-hand-off"
    assert c.WARP_RUN_FLAG == "--warp-run"
    assert c.PM_EXIT_QUESTION_KEY == "pm_exit_question"
    assert c.STOP_AFTER_PLAN in c.ASK_PHASES


def test_marker_distinct_from_commit_request() -> None:
    assert c.ASK_MANIFEST_MARKER != commit_request.MARKER_PREFIX
    assert not c.ASK_MANIFEST_MARKER.startswith(commit_request.MARKER_PREFIX)
    assert not commit_request.MARKER_PREFIX.startswith(c.ASK_MANIFEST_MARKER)


def test_gate_verdict_to_json() -> None:
    v = c.GateVerdict(None, {"kind": c.HALT_ROOM, "reason": "x"})
    assert v.to_json() == {"arm": None, "halt": {"kind": "room", "reason": "x"}, "baton": None,
                           "resume_plan": None, "resume_rows": None}


def test_gate_verdict_to_json_omits_acceptance_when_unset() -> None:
    assert "acceptance" not in c.GateVerdict("s", None).to_json()
    stamp = {"by": "engine-size-rule"}
    assert c.GateVerdict("s", None, acceptance=stamp).to_json()["acceptance"] == stamp


def test_design_brief_absent_from_json_when_empty_and_present_when_set() -> None:
    assert "design_brief" not in c.GateVerdict("s", None).to_json()
    assert c.GateVerdict("s", None, design_brief="b").to_json()["design_brief"] == "b"


def test_resume_rows_null_when_unset_and_ordered_when_set() -> None:
    assert c.GateVerdict("s", None, resume_plan="p.md").to_json()["resume_rows"] is None
    out = c.GateVerdict("s", None, resume_plan="p.md", resume_rows=["M1", "A1"]).to_json()
    assert out["resume_rows"] == ["M1", "A1"]


def test_scout_schema_admits_resume_rows_array_or_null() -> None:
    prop = c.ASK_SCOUT_SCHEMA["properties"]["resume_rows"]
    assert set(prop["type"]) == {"array", "null"}
    assert prop["items"] == {"type": "string"}


def test_resume_plan_is_a_named_tuple() -> None:
    r = c.ResumePlan("docs/plans/p.md", ("A1", "M0"))
    plan_rel, incomplete, ledger, landed_open, _kept, _kept_run, held, *_rest = r
    assert (plan_rel, incomplete) == (r.plan_rel, r.incomplete) == ("docs/plans/p.md", ("A1", "M0"))
    assert ledger is r.ledger is None
    assert landed_open == r.landed_open == ()
    assert held == r.held == ()


def test_record_dir_root_is_state_warp_and_run_dir_root_unchanged() -> None:
    assert c.RECORD_DIR_ROOT.endswith("/warp") and c.RECORD_DIR_ROOT.startswith("state")
    assert c.RUN_DIR_ROOT == "scratch/warp"


def test_record_dir_no_directory_on_disk(tmp_path: Path) -> None:
    assert c.record_dir(tmp_path, "r1") == (tmp_path / c.RECORD_DIR_ROOT / "r1").resolve()


def test_record_dir_prefers_state_when_present(tmp_path: Path) -> None:
    (tmp_path / c.RECORD_DIR_ROOT / "r1").mkdir(parents=True)
    (tmp_path / "scratch/warp/r1").mkdir(parents=True)
    (tmp_path / "scratch/warp/r1/manifest.json").write_text("{}")
    assert c.record_dir(tmp_path, "r1") == (tmp_path / c.RECORD_DIR_ROOT / "r1").resolve()


def test_record_dir_scratch_with_only_briefs_and_commit_request_is_state(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch/warp/r1"
    (scratch / "briefs").mkdir(parents=True)
    (scratch / "commit-request.txt").write_text("x")
    assert c.record_dir(tmp_path, "r1") == (tmp_path / c.RECORD_DIR_ROOT / "r1").resolve()


def test_record_dir_scratch_record_file_selects_scratch(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch/warp/r1"
    scratch.mkdir(parents=True)
    (scratch / c.RELAYED_ASK_FILE).write_text("x")
    assert c.record_dir(tmp_path, "r1") == scratch.resolve()


def test_record_dir_scratch_spine_only_selects_scratch(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch/warp/r1"
    scratch.mkdir(parents=True)
    (scratch / "r1.spine.md").write_text("x")
    assert c.record_dir(tmp_path, "r1") == scratch.resolve()


def test_record_dir_unsafe_run_id_raises(tmp_path: Path) -> None:
    for bad in ("..", "a/b", ""):
        with pytest.raises(ValueError):
            c.record_dir(tmp_path, bad)


def test_scout_and_assemble_schema_required_fields() -> None:
    assert set(c.SCOUT_SCHEMA["required"]) == {
        "tshirt", "intent", "name", "premise_provenance", "premise_evidence", "exit_criterion", "writes",
    }
    assert set(c.ASSEMBLE_SCHEMA["required"]) == {"exit_code", "stdout"}


def test_scout_schema_carries_the_closing_act_fields_as_optional() -> None:
    props = c.ASK_SCOUT_SCHEMA["properties"]
    for field in (
        "exit_code", "stdout", "arm", "halt", "baton", "resume_plan", "spine_plan", "tshirt", "route",
        "manifest", "falsifier",
    ):
        assert field in props, field
    assert c.ASK_SCOUT_SCHEMA["required"] == list(c.SCOUT_SCHEMA["required"])
    assert "exit_code" not in c.SCOUT_SCHEMA["properties"]
    assert not {"manifest", "falsifier"} & set(c.SCOUT_SCHEMA["properties"])


def test_ask_scout_schema_admits_a_refused_exec_without_an_exit_code() -> None:
    assert "exit_code" not in c.ASK_SCOUT_SCHEMA["required"]
    assert c.ASK_SCOUT_SCHEMA["properties"]["exit_code"] == {"type": "integer"}
    assert c.ASK_SCOUT_SCHEMA["properties"]["exec_status"]["enum"] == list(c.EXEC_STATUSES)
    jsonschema = pytest.importorskip("jsonschema")
    reply = {
        "tshirt": "S", "intent": "i", "name": "n", "premise_provenance": "read",
        "premise_evidence": "e", "exit_criterion": "x", "writes": [], "exit_code": 0,
    }
    jsonschema.validate(reply, c.ASK_SCOUT_SCHEMA)
    refused = {k: v for k, v in reply.items() if k != "exit_code"}
    jsonschema.validate({**refused, "exec_status": "refused", "exec_refusal": "denied"}, c.ASK_SCOUT_SCHEMA)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**reply, "exit_code": "126"}, c.ASK_SCOUT_SCHEMA)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**refused, "exec_status": "maybe"}, c.ASK_SCOUT_SCHEMA)


def test_shim_commands_name_settings_home() -> None:
    for cmd, tail in (
        (c.SIZING_ASSEMBLE_CMD, '/bin/sizing-assemble"'),
        (c.DOC_NEW_CMD, '/bin/coordinator-doc-new"'),
    ):
        assert cmd.endswith(tail)
        assert "COORDINATOR_SETTINGS_HOME" in cmd


def test_scout_return_clause_names_every_required_field() -> None:
    for field in c.SCOUT_SCHEMA["required"]:
        assert field in c.SCOUT_RETURN_CLAUSE
    assert c.SCOUT_RETURN_CLAUSE.startswith("Return its inputs:")
    assert c.SCOUT_RETURN_CLAUSE.endswith("never omit one.")


def test_scout_return_clause_forbids_suite_tier_names_and_states_the_phrasing() -> None:
    assert "never name a suite tier" in c.SCOUT_RETURN_CLAUSE
    assert "'tests covering touched files pass'" in c.SCOUT_RETURN_CLAUSE


def test_context_reference_clause_resolves_back_references_and_halts_needs_context() -> None:
    assert c.HALT_NEEDS_CONTEXT == "needs_context"
    assert c.HALT_NEEDS_CONTEXT not in (c.HALT_REFUSAL, c.HALT_ROOM, c.HALT_TOUCHPOINT)
    clause = c.CONTEXT_REFERENCE_CLAUSE
    assert "em_context" in clause
    assert "baton.pm_turns" in clause
    assert "never refused for that reason" in clause
    assert "kind: 'needs_context'" in clause
    assert "one line" in clause
    assert "never `refused`" in clause


def test_research_flags_js_appends_one_quoted_seed_flag_per_seed() -> None:
    js = c.research_assemble_flags_js("s", "q")
    assert "(s.research.seeds || []).map(function (v) { return ' --research-seed ' + q(v); })" in js
    assert js.index("--research-target") < js.index("--research-seed") < js.index("--research-question")


def test_research_clause_names_the_accepted_repo_target_forms() -> None:
    clause = c.RESEARCH_CLASSIFY_CLAUSE
    assert "`repo=<ref>`" in clause
    assert "filesystem path" in clause
    assert "research key" in clause
    assert "registered in the machine-local repos registry" in clause


_TARGET_REFUSAL = (
    "sizing-assemble: --research-target repo=example-game-workbench-repo: not a registered research target; "
    "pass a path or one of: research_example_retrieval_repo"
)


def test_research_target_refusal_marker_matches_the_refusal_and_not_other_failures() -> None:
    import re

    pattern = c.RESEARCH_TARGET_REFUSAL_RE
    assert pattern.startswith("/") and pattern.endswith("/i")
    rx = re.compile(pattern[1:-2], re.IGNORECASE)
    assert rx.search(_TARGET_REFUSAL)
    assert not rx.search("sizing-assemble: --exit-criterion names a suite tier")


@pytest.fixture
def _literal_ask_script(monkeypatch):
    """The composed ask script stays readable text (not minified) for the tests that read its literal source."""
    from coordinator_core.ops.dispatch_emit import ask_compose, emit

    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)


def test_a_research_target_refusal_halts_with_the_refusal_and_a_remedy_naming_the_forms(_literal_ask_script) -> None:
    from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
    from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

    script = compose_ask_script(
        repo_root="REPO", prompt="x", sizing_rel=None, run_id="run-1", session_id=None,
        wrap_stage=lambda _t: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size"]),
        plan_blitz_text="stub", **REVIEW_KW,
    )
    assert c.RESEARCH_TARGET_REFUSAL_RE in script
    assert "sizing-assemble refused a research target" in script
    assert "machine-local repos registry" in c.RESEARCH_TARGET_REFUSAL_REMEDY
    assert "research_<name>" in c.RESEARCH_TARGET_REFUSAL_REMEDY
    assert c.RESEARCH_TARGET_REFUSAL_REMEDY.split(";")[0] in script
    assert script.index("sizing-assemble refused a research target") < script.index("sizing-assemble failed (exit ")
    refusal = script[script.index("sizing-assemble refused a research target"):script.index("sizing-assemble failed (exit ")]
    assert f"{c.SCOUT_VALUES_ARG}: Object.fromEntries(" in refusal
    assert c.SCOUT_VALUES_RESUME_NOTE.strip().split(" ")[0] in refusal
    assert f"_scoutHasValues(args.{c.SCOUT_VALUES_ARG})" in script
    assert "_keptScout ?? await" in script


def test_manifest_row_group_serialises_only_when_set_and_round_trips() -> None:
    solo = c.ManifestRow("C1", "executor", "sonnet", "b.md", (), 0)
    grouped = c.ManifestRow("C2", "executor", "sonnet", "b.md", (), 0, (), "g0-C2")
    assert "group" not in solo.to_json()
    assert grouped.to_json()["group"] == "g0-C2"
    assert c.ManifestRow.from_json(json.loads(json.dumps(grouped.to_json()))) == grouped
    legacy = {k: v for k, v in grouped.to_json().items() if k != "group"}
    assert c.ManifestRow.from_json(legacy).group == ""


def test_stage_manifest_fanout_serialises_only_when_set_and_round_trips() -> None:
    base = c.StageManifest("r", (), (), "m")
    assert "fanout" not in base.to_json()
    assert c.StageManifest.from_json(base.to_json()).fanout is None
    fan = {"expectedAgents": 3, "basis": "exact", "units": 6}
    m = c.StageManifest("r", (), (), "m", fanout=fan)
    assert m.to_json()["fanout"] == fan
    assert c.StageManifest.from_json(json.loads(json.dumps(m.to_json()))) == m


def test_stage_manifest_memo_close_serialises_only_when_set_and_round_trips() -> None:
    base = c.StageManifest("r", (), (), "m")
    assert "memo_close" not in base.to_json()
    assert c.StageManifest.from_json(base.to_json()).memo_close == ()
    closes = ({"id": "X1", "memo": "state/cross-repo/inbox/a.md"},)
    m = c.StageManifest("r", (), (), "m", memo_close=closes)
    assert m.to_json()["memo_close"] == list(closes)
    assert c.StageManifest.from_json(json.loads(json.dumps(m.to_json()))) == m


def test_scout_schema_seeds_pattern_admits_only_seed_kinds() -> None:
    import re

    items = c.ASK_SCOUT_SCHEMA["properties"]["research"]["properties"]["seeds"]["items"]
    pat = re.compile(items["pattern"])
    assert pat.match("repo=https://x/y.git") and pat.match("video=https://v?a=b")
    assert not pat.match("blog=https://x") and not pat.match("doc=") and not pat.match("doc=a b")


def test_kept_work_fields_absent_at_defaults_and_present_when_set() -> None:
    assert "resume_ready" not in c.GateVerdict("s", None).to_json()
    assert c.GateVerdict("s", None, resume_ready=True).to_json()["resume_ready"] is True
    row = _manifest().rows[0]
    assert "kept_from" not in row.to_json()
    kept = c.ManifestRow.from_json({**row.to_json(), "kept_from": "ask-1"})
    assert kept.kept_from == "ask-1" and kept.to_json()["kept_from"] == "ask-1"
    assert c.ManifestRow.from_json(row.to_json()).kept_from == ""
    plan = c.ResumePlan("p.md", ("C1",))
    assert plan.kept == () and plan.kept_run is None


def test_measured_rev_constants_and_record_path(tmp_path: Path) -> None:
    assert c.MEASURED_REV_OP == "dispatch.measured_rev"
    assert c.MEASURED_REV_ENV == "COORDINATOR_MEASURED_REV"
    assert c.MEASURED_REV_RECORD == "measured-rev.json"
    assert c.MEASURED_REV_KEYS == ("sha", "base_sha", "paths", "removed", "blobs", "tree")
    path = c.measured_rev_record_path(tmp_path, "rid")
    assert path.parent == tmp_path / f"{c.RECORD_DIR_ROOT}/rid"
    assert path.name == c.MEASURED_REV_RECORD
    assert c.RUN_DIR_ROOT not in path.relative_to(tmp_path).as_posix()
    for bad in ("../x", "a/b", ""):
        with pytest.raises(ValueError):
            c.measured_rev_record_path(tmp_path, bad)


def test_ask_verify_return_keys_unchanged_by_measured_rev() -> None:
    assert not set(c.MEASURED_REV_KEYS) & set(c.ASK_VERIFY_RETURN_KEYS)


def test_parked_halt_carries_one_refire_call_not_a_hand_step() -> None:
    from coordinator_core.ops.dispatch_emit import halt_refire

    env = c.parked_refire_next_action("docs/plans/x.md", run_id="ask-1", sizing_rel="state/sizings/s.yaml")
    assert halt_refire.is_refire_next_action(env)
    assert env["resume"]["halted"] == c.HALT_PARKED and env["resume"]["sizing"] == "state/sizings/s.yaml"
    assert "coordinator:engine-ask" in env["call"] and "state/sizings/s.yaml" in env["call"]
    assert env["detail"] == c.parked_next_action("docs/plans/x.md")


def test_dependents_unstarted_halt_carries_one_refire_call_with_the_hold_reason() -> None:
    from coordinator_core.ops.dispatch_emit import halt_refire

    env = c.dependents_unstarted_refire_next_action("C2 held on C1", run_id="ask-1", sizing_rel="state/sizings/s.yaml")
    assert halt_refire.is_refire_next_action(env)
    assert env["resume"]["halted"] == c.HALT_DEPENDENTS_UNSTARTED and env["detail"].startswith("C2 held on C1") and c.ACCEPT_PARTIAL_FORM.format(run_id="ask-1") in env["detail"]


def test_delivery_note_rel_shards_ask_and_warp_ids_and_keeps_undated_flat() -> None:
    assert c.delivery_note_rel("ask-20261103T072223-8a7c52") == "docs/delivery/2026-11/ask-20261103T072223-8a7c52.md"
    assert c.delivery_note_rel("warp-2026-11-03-387be4-1-x-20261103T072122-bc1f3d").startswith("docs/delivery/2026-11/")
    assert c.delivery_note_rel("run-1") == "docs/delivery/run-1.md"


def test_delivery_note_locate_resolves_flat_and_sharded(tmp_path: Path) -> None:
    rid = "ask-20261103T072223-8a7c52"
    assert c.delivery_note_locate(tmp_path, rid) == f"docs/delivery/2026-11/{rid}.md"
    (tmp_path / "docs/delivery").mkdir(parents=True)
    (tmp_path / f"docs/delivery/{rid}.md").write_text("x", encoding="utf-8")
    assert c.delivery_note_locate(tmp_path, rid) == f"docs/delivery/{rid}.md"
    assert c.delivery_note_locate(tmp_path, "run-1") == "docs/delivery/run-1.md"


def test_halted_naming_existing_plan_drops_missing_plan_from_trailer(tmp_path: Path) -> None:
    missing = {"halted": "commit", c.HALT_PLAN_FIELD: "docs/plans/gone.md"}
    assert c.HALT_PLAN_TRAILER not in c.halted_record_message("r", c.halted_naming_existing_plan(tmp_path, missing))
    assert f"{c.HALT_PLAN_TRAILER}: docs/plans/gone.md" in c.halted_record_message("r", missing)


def _reason_line(halted: dict) -> str:
    return next(l for l in c.halted_record_message("r", halted).split("\n") if l.startswith("Halt-Reason:"))


def test_review_blocked_failing_tests_name_their_ids_in_the_trailer() -> None:
    ids = [f"coordinator_core/tests/test_x.py::test_{n}" for n in range(8)]
    line = _reason_line({"halted": "review_blocked", "blocker": "failing_test", "failing": ids})
    assert line.startswith("Halt-Reason: 8 failing tests: coordinator_core/tests/test_x.py::test_0, ")
    assert c.HALT_NO_REASON_TEXT not in line


def test_review_blocked_failing_node_id_objects_name_their_ids() -> None:
    line = _reason_line({"halted": "review_blocked", "failing": [{"node_id": "t::a", "message": ""}]})
    assert line == "Halt-Reason: 1 failing test: t::a"


def test_review_blocked_unapplied_findings_name_count_and_slices() -> None:
    halted = {"halted": "review_blocked", "unapplied_findings": 3, "slices": [{"slice_id": "S1"}, {"slice_id": "S2"}]}
    assert _reason_line(halted) == "Halt-Reason: 3 unapplied review findings in slices S1, S2"


def test_review_blocked_items_name_their_remaining() -> None:
    halted = {"halted": "review_blocked", "items": [{"id": "R1", "remaining": ["t::a", "t::b"]}]}
    assert _reason_line(halted) == "Halt-Reason: R1: t::a, t::b"


def test_explicit_reason_still_outranks_failing_tests() -> None:
    assert _reason_line({"halted": "review_blocked", "reason": "why", "failing": ["t::a"]}) == "Halt-Reason: why"


def test_causeless_halt_message_keeps_fallback_text() -> None:
    assert _reason_line({"halted": "review_blocked", "failing": [], "unapplied_findings": 0}) == f"Halt-Reason: {c.HALT_NO_REASON_TEXT}"


def test_halt_names_no_cause_pins_both_sides() -> None:
    assert c.halt_names_no_cause({"halted": "review_blocked"})
    assert c.halt_names_no_cause({"halted": "review_blocked", "failing": [""], "items": [{}]})
    assert not c.halt_names_no_cause({"halted": "review_blocked", "failing": ["t::a"]})
    assert not c.halt_names_no_cause({"halted": "review_blocked", "unapplied_findings": 1})
    assert not c.halt_names_no_cause({"halted": "ledger-check"})


def test_commit_halted_record_refuses_causeless_review_blocked_halt(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.halted_record_commit import commit_halted_record

    reply = commit_halted_record(tmp_path, tmp_path, {"halted_by": {"halted": "review_blocked"}, "run_id": "warp-x"})
    assert reply["committed"] is False and reply["refused"] == c.HALT_NO_CAUSE_REFUSAL
    assert not (tmp_path / c.RECORD_DIR_ROOT).exists()


def _stage_file(tmp_path: Path, run_id: str) -> Path:
    return c.record_dir(tmp_path, run_id) / c.RUN_STAGE_FILE


def test_stamp_run_fire_binds_a_live_stage_and_drops_a_prior_generation(tmp_path: Path) -> None:
    c.write_run_stage_at(c.record_dir(tmp_path, "run-a"), "minted", session_id="s")
    assert c.stamp_run_fire(tmp_path, "run-a", "f1", "g1") is True
    data = json.loads(_stage_file(tmp_path, "run-a").read_text())
    assert (data["fire_id"], data["registration_generation"], data["stage"]) == ("f1", "g1", "minted")
    assert c.stamp_run_fire(tmp_path, "run-a", "f2") is True
    data = json.loads(_stage_file(tmp_path, "run-a").read_text())
    assert data["fire_id"] == "f2" and "registration_generation" not in data


def test_stamp_run_fire_refuses_absent_unsafe_and_terminal_stages(tmp_path: Path) -> None:
    assert c.stamp_run_fire(tmp_path, "absent", "f1", "g1") is False
    assert c.stamp_run_fire(tmp_path, "../escape", "f1", "g1") is False
    c.write_run_stage_at(c.record_dir(tmp_path, "run-h"), "halted", session_id="s")
    before = _stage_file(tmp_path, "run-h").read_bytes()
    assert c.stamp_run_fire(tmp_path, "run-h", "f1", "g1") is False
    assert _stage_file(tmp_path, "run-h").read_bytes() == before


def test_stamp_run_fire_leaves_a_run_failed_halt_of_another_origin_halted(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import emit_failure, halted_run

    c.write_run_stage_at(c.record_dir(tmp_path, "run-x"), "minted", session_id="s")
    script = tmp_path / c.RUN_DIR_ROOT / "run-x.workflow.mjs"
    script.parent.mkdir(parents=True)
    script.write_text("// s\n", encoding="utf-8")
    assert emit_failure.record(tmp_path, "run-x", sizing_rel=None, refusal="emit-failed: boom", session_id=None)
    assert c.stamp_run_fire(tmp_path, "run-x", "f1", "g1") is False
    assert halted_run._read(c.record_dir(tmp_path, "run-x"))["status"] == halted_run.STATUS_HALTED


def test_resume_restamp_over_a_halted_stage_drops_the_superseded_fire_binding(tmp_path: Path) -> None:
    c.write_run_stage_at(c.record_dir(tmp_path, "run-r"), "minted", session_id="s")
    c.stamp_run_fire(tmp_path, "run-r", "f1", "g1")
    c.write_run_stage_at(c.record_dir(tmp_path, "run-r"), "halted")
    c.write_run_stage_at(c.record_dir(tmp_path, "run-r"), "minted")
    data = json.loads(_stage_file(tmp_path, "run-r").read_text())
    assert "fire_id" not in data and "registration_generation" not in data and data["stage"] == "minted"
    c.write_run_stage_at(c.record_dir(tmp_path, "run-r"), "staged")
    c.stamp_run_fire(tmp_path, "run-r", "f2", "g2")
    c.write_run_stage_at(c.record_dir(tmp_path, "run-r"), "staged")
    assert json.loads(_stage_file(tmp_path, "run-r").read_text())["fire_id"] == "f2"


_LEDGER_VIEW = (
    "# Requirements -- run run-q\n\n"
    "## T43 (source document)\n\n> the engine should be fixed.\n\n"
    "## R2 (revision, 2026-12-01T21:57:35Z, from PM)\n\n> engine runs should not stop on a failing test\n\n"
    "## Revise notes\n\n"
    "ask-1-fc0d3b N3 at 2026-12-01T21:16:50Z:\n\n> the ledger leg must read requirements.md itself\n"
)


def _write_requirements(root: Path, run_id: str, text: str = _LEDGER_VIEW) -> None:
    rd = root / "state" / "warp" / run_id
    rd.mkdir(parents=True)
    (rd / "requirements.md").write_text(text, encoding="utf-8")


def test_a_requirement_absent_from_the_verify_item_is_read_from_requirements_md(tmp_path: Path) -> None:
    _write_requirements(tmp_path, "run-q")
    assert c.requirement_line(tmp_path, "run-q", "R2", item_text="") == "engine runs should not stop on a failing test"
    assert c.requirement_line(tmp_path, "run-q", "N3") == "the ledger leg must read requirements.md itself"
    assert c.requirement_first_lines(tmp_path, "run-q")["T43"] == "the engine should be fixed."


def test_the_verify_items_own_text_wins_and_a_missing_ledger_file_reads_empty(tmp_path: Path) -> None:
    _write_requirements(tmp_path, "run-q")
    assert c.requirement_line(tmp_path, "run-q", "R2", item_text="own text\nsecond") == "own text"
    assert c.requirement_line(tmp_path, "run-none", "R2") == ""
    assert c.requirement_line(tmp_path, "../escape", "R2") == ""
    assert c.requirement_line(tmp_path, "run-q", "R9") == ""


def test_the_compose_req_text_map_carries_the_run_ledger_rows_the_register_lacks(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose

    _write_requirements(tmp_path, "run-q")
    with_run = ask_compose._req_text_by_row(str(tmp_path), None, "run-q")
    assert with_run["N3"] == "the ledger leg must read requirements.md itself"
    assert ask_compose._req_text_by_row(str(tmp_path), None) == {}
    assert ask_compose._req_text_by_row(str(tmp_path), None, "run-none") == {}


def test_an_already_satisfied_holder_is_accepted_and_an_owing_one_is_not() -> None:
    satisfied = "PARTIAL: C7\nwrites already in the tree; no edits needed\n"
    assert c.row_already_satisfied(satisfied)
    assert c.row_already_satisfied("BLOCKED: nothing\nalready-satisfied: hunks present\n")
    assert not c.row_already_satisfied("PARTIAL: C7\nstill owed: the wiring edit\n")
    assert not c.row_already_satisfied("PARTIAL: C7\nalready satisfied for a.py; FAILED test_x\n")
    assert not c.row_already_satisfied("PARTIAL: C7\nedits left in b.py\n") and not c.row_already_satisfied(None)
    assert c.satisfied_holders_accepted({"C7": satisfied, "C8": "PARTIAL: x"}) == {"C7": c.ALREADY_SATISFIED_REASON}


_SATISFIED_HARNESS = r"""
(async () => {
  const _incompleteChunks = [], _blockedChunks = [], _unansweredBriefs = [], _stoppedBy = [],
    _notStarted = [], _verifications = [], _landed = {};
  const _gateOwed = {}, _chunkReason = {};
  let _halted = null;
  const _rowPlan = {};
  const _planHeld = {};
  const _haltedPlans = new Set(), _haltedPlanReasons = new Map();
  const _ROW_VERIFY_SCHEMA = {};
  const agent = () => { throw new Error('no agent'); };
%(helper)s
  const calls = [];
  const replies = %(replies)s;
  const run = (id) => async () => { calls.push(id); return replies[id] ?? ('DONE: ' + id); };
  const _rows = {};
  _rows.H = _runRow('H', [], null, run('H'));
  _rows.D = _runRow('D', [_rows.H], null, run('D'));
  for (const id of Object.keys(_rows)) await _rows[id];
  console.log(JSON.stringify({ calls, heldBy: _heldBy }));
})();
"""


def _run_satisfied_script(replies, satisfied_seed=None):
    import shutil
    import subprocess

    from coordinator_core.ops.dispatch_emit import emit
    from coordinator_core.win_portability import no_console_creationflags

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    helper = emit._run_row_helper_js(satisfied_seed=satisfied_seed)
    proc = subprocess.run(
        [node, "-"],
        input=_SATISFIED_HARNESS % {"helper": helper, "replies": json.dumps(replies)},
        capture_output=True, text=True, encoding="utf-8", timeout=60,
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.spawns_process
def test_an_already_satisfied_blocked_holder_releases_its_dependent_in_the_composed_script() -> None:
    out = _run_satisfied_script({"H": "BLOCKED: H\nwrites already in the tree; no edits needed\n"})
    assert out["calls"] == ["H", "D"] and out["heldBy"] == {}


@pytest.mark.spawns_process
def test_a_holder_that_still_owes_or_claims_nothing_keeps_its_dependent_held() -> None:
    owing = _run_satisfied_script({"H": "BLOCKED: H\nwrites already in the tree; still owed: the wiring edit\n"})
    assert owing["calls"] == ["H"] and owing["heldBy"] == {"D": "H"}
    silent = _run_satisfied_script({"H": "BLOCKED: H\nthe sidecar is unwritable\n"})
    assert silent["calls"] == ["H"] and silent["heldBy"] == {"D": "H"}


@pytest.mark.spawns_process
def test_a_seeded_satisfied_holder_releases_its_dependent_on_the_refire() -> None:
    seed = {"H": c.ALREADY_SATISFIED_REASON}
    assert _run_satisfied_script({"H": "BLOCKED: H\nnothing recorded"}, satisfied_seed=seed)["calls"] == ["H", "D"]


def test_the_satisfied_seed_reads_the_resumed_runs_returns_and_skips_owing_rows(tmp_path) -> None:
    from coordinator_core.ops.dispatch_emit import emit

    returns = {
        "C7": {"text": "PARTIAL: C7\nwrites already in the tree; no edits needed\n"},
        "C8": {"text": "PARTIAL: C8\nstill owed: edit\n"},
    }
    (tmp_path / "returns.json").write_text(json.dumps(returns), encoding="utf-8")
    assert list(emit._satisfied_seed(tmp_path, None, None)) == ["C7"]
    assert emit._satisfied_seed(None, None, None) == {}
    assert emit._satisfied_seed(tmp_path / "absent", None, None) == {}


def test_compose_script_seeds_the_satisfied_holder_from_the_resumed_runs_record(tmp_path) -> None:
    from coordinator_core.ops.dispatch_emit import emit
    from coordinator_core.ops.dispatch_emit.emit import WaveRow
    from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

    returns = {"C7": {"text": "PARTIAL: C7\nwrites already in the tree; no edits needed\n"}}
    (tmp_path / "returns.json").write_text(json.dumps(returns), encoding="utf-8")
    rows = [
        [WaveRow(id="C7", title="t", surface="s", writes=["a.py"], reads=[], depends_on=[], body="")],
        [WaveRow(id="C8", title="t", surface="s", writes=["b.py"], reads=[], depends_on=["C7"], body="")],
    ]
    script = emit.compose_script(
        rows, name="n", description="d", plan_path="docs/plans/example.md",
        widen_run_dir=tmp_path, **REVIEW_KW,
    )
    assert f"const _satisfiedSeed = {json.dumps({'C7': c.ALREADY_SATISFIED_REASON})};" in script
    bare = emit.compose_script(
        rows, name="n", description="d", plan_path="docs/plans/example.md", **REVIEW_KW,
    )
    assert "const _satisfiedSeed = {};" in bare


def test_the_composed_helper_carries_the_contracts_satisfied_patterns() -> None:
    from coordinator_core.ops.dispatch_emit import emit

    claim, refusal = c.already_satisfied_js_regexes()
    helper = emit._run_row_helper_js()
    assert claim in helper and refusal in helper


def test_a_research_target_refusal_halt_resumes_from_its_scout_values_without_the_scout(tmp_path, _literal_ask_script) -> None:
    import re
    import shutil
    import subprocess

    import pytest

    from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_scout_values_assemble as m

    if not shutil.which("node"):
        pytest.skip("node not installed")

    def run(args_js: str, replies: list[dict]) -> dict:
        prog = (
            "let _halted = null, _writes = [], _gated = [], _sizingRel = null;\n"
            "const _runId = 'run-1', REPO_ROOT = '/r', _SESSION_ID = null, _crossRepoApproved = false;\n"
            "const _agentDefsClause = () => ''; const _agentHead = () => ''; const _agentRead = () => ''; "
            "const _briefPrecedenceTail = '';\nconst _refireCmd = () => 'refire';\nconst phase = () => {};\nconst _ragGate = async () => {};\n"
            f"const args = {args_js};\n"
            + m._prelude(m._compose())
            + "\nlet _ragBlock = '';\n"
            f"const _replies = {json.dumps(replies)};\nconst _calls = [];\n"
            "const agent = async (p, o) => { _calls.push(o.label); return _replies.shift(); };\n"
            "(async () => {\n" + m._span(m._compose())
            + "\nconsole.log(JSON.stringify({ halted: _halted, calls: _calls, gate: _gate }));\n"
            "})().catch((e) => { console.log(JSON.stringify({ error: String(e && e.stack) })); });\n"
        )
        f = tmp_path / f"t{len(args_js)}.js"
        f.write_text(prog, encoding="utf-8")
        out = subprocess.run(
            ["node", str(f)], capture_output=True, text=True, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
        result = json.loads(out.strip().splitlines()[-1])
        assert "error" not in result, result.get("error")
        return result

    refused = {**m._FULL, "exit_code": 1, "exec_status": "ran", "stdout": "", "stderr": _TARGET_REFUSAL}
    first = run("undefined", [refused])
    halted = first["halted"]
    assert halted["halted"] == "refusal" and "refused a research target" in halted["reason"]
    kept = halted[c.SCOUT_VALUES_ARG]
    assert kept["tshirt"] == "M"
    assert not set(kept) & set(c.SCOUT_EXEC_RESULT_KEYS)

    resumed = run(json.dumps({c.SCOUT_VALUES_ARG: kept}), [m._RETRY_OK])
    assert resumed["calls"] == ["size-retry"]
    assert resumed["halted"] is None


def test_xs_stop_after_refusal_pins_both_sides() -> None:
    from coordinator_core.ops.dispatch_emit import sizing_fire as sf

    xs = {"estimate": {"tshirt": "XS"}, "status": "sized"}
    m = {"estimate": {"tshirt": "M"}, "status": "sized"}
    text = sf.xs_stop_after_refusal(xs, "plan")
    assert text and "recorded XS" in text and "'none'" in text
    assert sf.xs_stop_after_refusal(m, "plan") is None
    assert sf.xs_stop_after_refusal(xs, None) is None
    assert sf.xs_stop_after_refusal(xs, "none") is None
    assert sf.xs_stop_after_refusal({**xs, "status": "draft"}, "plan") is None
    assert sf.xs_stop_after_refusal({"estimate": {"tshirt": "??"}}, "plan") is None
