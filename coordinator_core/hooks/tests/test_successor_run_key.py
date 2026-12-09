"""Tests for the typed successor run key and its reader in _engine_ask_gates."""

from coordinator_core.hooks._engine_ask_gates import SUCCESSOR_RUN_KEY, _reply_of, successor_run


def _envelope(tmp_path, **hso_extra):
    script = tmp_path / "launcher.py"
    script.write_text("print('x')\n")
    hso = {"permissionDecision": "allow", "updatedInput": {"scriptPath": str(script)}}
    hso.update(hso_extra)
    return {"hookSpecificOutput": hso}


def test_successor_run_reads_typed_key():
    assert SUCCESSOR_RUN_KEY == "successorRunId"
    assert successor_run({SUCCESSOR_RUN_KEY: " warp-child-1 "}) == "warp-child-1"


def test_successor_run_absent_or_malformed_is_none():
    assert successor_run({}) is None
    assert successor_run({SUCCESSOR_RUN_KEY: ""}) is None
    assert successor_run({SUCCESSOR_RUN_KEY: 7}) is None
    assert successor_run(None) is None


def test_predecessor_run_reads_typed_key():
    from coordinator_core.hooks._engine_ask_gates import PREDECESSOR_RUN_KEY, predecessor_run

    assert PREDECESSOR_RUN_KEY == "predecessorRunId"
    assert predecessor_run({PREDECESSOR_RUN_KEY: " warp-halted-1 "}) == "warp-halted-1"
    assert predecessor_run({SUCCESSOR_RUN_KEY: "x"}) is None


def test_predecessor_run_absent_or_malformed_is_none():
    from coordinator_core.hooks._engine_ask_gates import PREDECESSOR_RUN_KEY, predecessor_run

    assert predecessor_run({}) is None
    assert predecessor_run({PREDECESSOR_RUN_KEY: ""}) is None
    assert predecessor_run({PREDECESSOR_RUN_KEY: 7}) is None
    assert predecessor_run(None) is None


def test_reply_of_uses_typed_key_over_text(tmp_path):
    env = _envelope(
        tmp_path,
        additionalContext="Submitted to the engine as run text-run.",
        **{SUCCESSOR_RUN_KEY: "typed-run"},
    )
    assert _reply_of(env)["run_id"] == "typed-run"


def test_reply_of_typed_key_with_no_run_text(tmp_path):
    env = _envelope(tmp_path, permissionDecisionReason="launcher.py", **{SUCCESSOR_RUN_KEY: "warp-child"})
    assert _reply_of(env)["run_id"] == "warp-child"


def test_reply_of_legacy_text_fallback(tmp_path):
    env = _envelope(tmp_path, additionalContext="Submitted to the engine as run legacy-run.")
    assert _reply_of(env)["run_id"] == "legacy-run"


def test_reply_of_no_key_no_text_names_no_run(tmp_path):
    assert _reply_of(_envelope(tmp_path))["run_id"] is None


def _halted_repo(tmp_path):
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halted_run import write_halt_marker

    sizing, plan = "state/sizings/2026-10-29-rec.yaml", "docs/plans/2026-10-29-rec.md"
    run_id = "warp-2026-10-29-rec-20261029T010101-abc123"
    (tmp_path / ".git").mkdir()
    for rel, text in ((sizing, "schema: sizing-object\n"), (plan, "# plan\n")):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    write_halt_marker(record_dir(tmp_path, run_id), halted="ledger-check", sizing_rel=sizing, plan_rel=plan, run_base_sha="a" * 40)
    return sizing, run_id


def test_resume_route_launcher_envelope_names_the_halted_child(tmp_path, monkeypatch):
    from coordinator_core.hooks import submit_engine_ask as hook

    sizing, run_id = _halted_repo(tmp_path)
    monkeypatch.setattr(hook, "_spawn_recompose", lambda root, rid: True)
    launcher = tmp_path / "scratch" / "launcher.workflow.mjs"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text("// launcher\n", encoding="utf-8")
    payload = {"tool_input": {"name": hook.SUBMIT_WORKFLOW_NAME, "args": {"sizing": sizing}}}
    env, _result = hook._resume_route(tmp_path, sizing, payload, {}, "s1", lambda r, pid, kids, sid: launcher)
    hso = env["hookSpecificOutput"]
    assert hso[SUCCESSOR_RUN_KEY] == run_id
    assert run_id not in hso["permissionDecisionReason"]
    assert successor_run(hso) == run_id


def test_names_run_sets_the_key_only_for_one_run():
    from coordinator_core.hooks import submit_engine_ask as hook

    one = hook._names_run({"hookSpecificOutput": {}}, ["r1"])
    many = hook._names_run({"hookSpecificOutput": {}}, ["r1", "r2"])
    assert one["hookSpecificOutput"][SUCCESSOR_RUN_KEY] == "r1"
    assert SUCCESSOR_RUN_KEY not in many["hookSpecificOutput"]
