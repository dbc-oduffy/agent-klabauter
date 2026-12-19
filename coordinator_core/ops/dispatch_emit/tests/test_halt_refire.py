"""halt_refire: envelope builder, validator, and the emitted finaliser body."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import halt_refire as hr
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path

_CALL = "Workflow({ script: 'x' })"
_RESUME_CALL = "Workflow({ resumeFromRunId: 'r1' })"


def _env(**kw):
    base = dict(call=_CALL, run_id="r1", sizing="s.yaml", halted="review_blocked")
    base.update(kw)
    return hr.refire_next_action(**base)


def test_adopt_route_accepted_and_unknown_route_refused() -> None:
    ok = hr.exit_next_action(reason="orphan", route=hr.ROUTE_ADOPT, call="coordinator-invoke dispatch.adopt_orphaned_run '{}'")
    assert hr.ROUTE_ADOPT == "adopt" and hr.is_exit_next_action(ok)
    assert not hr.is_exit_next_action({**ok, "route": "resurrect"})
    assert not hr.is_exit_next_action({**ok, "call": "Workflow({ script: 'x' })"})


def test_orphaned_envelopes_carry_resume_phase() -> None:
    assert _env(halted="orphaned_staged")["resume"]["phase"] == "execute"
    assert _env(halted="orphaned_planned")["resume"]["phase"] == "plan_review"
    assert "phase" not in _env(halted="orphaned")["resume"]


def test_builder_output_passes_validator() -> None:
    assert hr.is_refire_next_action(_env())


def test_each_legacy_kind_maps_into_input_with_fields_intact() -> None:
    for legacy_kind, mapped in hr.LEGACY_INPUT_KIND.items():
        legacy = {"kind": legacy_kind, "rulings": [{"id": "J1"}], "x": 1}
        inp = hr.legacy_input(legacy)
        assert inp["kind"] == mapped and inp["legacy_kind"] == legacy_kind
        assert inp["rulings"] == [{"id": "J1"}] and inp["x"] == 1
        assert hr.is_refire_next_action(_env(input=inp))


def test_hand_repair_text_fails_validator() -> None:
    assert not hr.is_refire_next_action(_env(detail="Fix the unapplied findings"))
    assert not hr.is_refire_next_action(_env(call=_CALL + " then fix the file"))


def test_two_workflow_calls_fail() -> None:
    assert not hr.is_refire_next_action(_env(call=_CALL + "; " + _CALL))


def test_stage_defaults_none_and_passes_through() -> None:
    assert _env()["resume"]["stage"] is None
    handle = {"opaque": [1, 2]}
    assert _env(stage=handle)["resume"]["stage"] is handle


def test_stage_js_lands_verbatim() -> None:
    js = hr.refire_next_action_js("C", "L", "K", "D", stage_js="_halted.hnd_x")
    assert "stage: _halted.hnd_x" in js
    assert "stage: null" in hr.refire_next_action_js("C", "L", "K", "D")


_ASK_CALL = 'Workflow({name: "coordinator:engine-ask", args: {"sizing": "state/sizings/s.yaml", "resume_run_id": "r1"}})'
_NATIVE = 'coordinator-invoke engine_ask.submit \'{"sizing":"state/sizings/s.yaml","resume_run_id":"r1","caller":"codex-em"}\''


def test_codex_host_refire_is_the_cli_submit_with_no_workflow_call() -> None:
    env = _env(call=_ASK_CALL, host="codex")
    assert env["call"] == _NATIVE and "Workflow" not in env["call"]
    assert hr.is_refire_next_action(env, host="codex")


def test_claude_host_refire_is_unchanged_and_codex_validator_refuses_it() -> None:
    env = _env(call=_ASK_CALL, host=None)
    assert env["call"] == _ASK_CALL and hr.is_refire_next_action(env)
    assert not hr.is_refire_next_action(env, host="codex")


def test_detect_host_reads_the_launcher_identity_env() -> None:
    assert hr.detect_host({"CODEX_THREAD_ID": "t1"}) == "codex"
    assert hr.detect_host({"CLAUDECODE": "1"}) is None and hr.detect_host({}) is None
    assert _env(call=_ASK_CALL)["call"] == _ASK_CALL


def test_workflow_resume_call_is_not_rewritten() -> None:
    assert hr.host_native_call(_RESUME_CALL, "codex") == _RESUME_CALL


def test_js_host_native_only_for_a_workflowless_host() -> None:
    assert "_hostNativeCall" not in hr.refire_next_action_js("C", "L", "K", "D", host=None)
    assert "call: _hostNativeCall(_withFootprint(C))" in hr.refire_next_action_js("C", "L", "K", "D", host="codex")


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
def test_js_host_native_call_matches_python(tmp_path: Path) -> None:
    js = hr.refire_next_action_js(json.dumps(_ASK_CALL), "_halted.next_action", "'refusal'", "'why'", host="codex")
    script = (
        "let _runId='r1', _sizingRel='s';\nlet _halted={refused:'', next_action:'x'};\n" + js
        + "\n_refireNextAction();\nconsole.log(_halted.next_action.call);"
    )
    f = tmp_path / "t.js"
    f.write_text(script)
    out = subprocess.run(["node", str(f)], capture_output=True, text=True, check=True, **no_console_creationflags()).stdout
    assert out.strip() == _NATIVE


def test_usage_limit_workflow_resume_passes() -> None:
    assert hr.is_refire_next_action(_env(op=hr.OP_WORKFLOW_RESUME, call="resume with resumeFromRunId r1 via Workflow"))
    assert not hr.is_refire_next_action(_env(op=hr.OP_WORKFLOW_RESUME, call="no handle here"))


def test_ruling_input_quoting_fix_the_still_passes() -> None:
    inp = {"kind": "rule", "rulings": [{"id": "J1", "ask": "Fix the thing?"}]}
    assert hr.is_refire_next_action(_env(input=inp))


def test_all_owed_prefix_in_js_maps_to_em_discharge() -> None:
    js = hr.refire_next_action_js("C", "L", "K", "D")
    assert json.dumps(hr.ALL_OWED_PREFIX) in js and "em-discharge" in js


def test_exempt_and_fanned_sets() -> None:
    assert hr.ENVELOPE_EXEMPT_KINDS == ("parked", "no-op", "partial-delivery")
    assert hr.FANNED_KINDS == ("split", "research")
    assert hr.INPUT_BY_HALT == {"design-review": "touchpoint", "usage_limit": "wait"}


def test_usage_limit_spelling_matches_ask_compose() -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose

    assert hr.HALT_USAGE_LIMIT == ask_compose.HALT_USAGE_LIMIT


def test_bad_shapes_fail() -> None:
    assert not hr.is_refire_next_action("a string")
    assert not hr.is_refire_next_action(_env(run_id=""))
    assert not hr.is_refire_next_action(_env(input={"kind": "bogus"}))
    assert not hr.is_refire_next_action(_env(op="other"))


def test_js_embeds_each_constant_and_is_idempotent() -> None:
    js = hr.refire_next_action_js("C", "L", "K", "D")
    for const in (hr.ENVELOPE_EXEMPT_KINDS, hr.FANNED_KINDS, hr.LEGACY_INPUT_KIND, hr.INPUT_BY_HALT):
        assert json.dumps(list(const) if isinstance(const, tuple) else const) in js
    assert js.index("_legacy.kind === " + json.dumps(hr.REFIRE_KIND)) < js.index("_halted.next_action =")


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
def test_js_runs_under_node(tmp_path: Path) -> None:
    js = hr.refire_next_action_js("'CALL'", "_halted.next_action", "_halted.halted", "'why'")
    script = (
        "let _runId='r', _sizingRel='s';\n"
        "let _halted={halted:'usage_limit', next_action:'Everything left is EM or operator work: x'};\n"
        + js
        + "\n_refireNextAction(); const a=JSON.stringify(_halted.next_action); _refireNextAction();"
        "\nconsole.log(JSON.stringify([JSON.parse(a), JSON.stringify(_halted.next_action)===a]));"
        "\nlet p={halted:'parked',next_action:'x'};_halted=p;_refireNextAction();"
        "\nconsole.log(p.next_action);"
    )
    f = tmp_path / "t.js"
    f.write_text(script)
    out = subprocess.run(["node", str(f)], capture_output=True, text=True, check=True, **no_console_creationflags()).stdout.splitlines()
    env, idem = json.loads(out[0])
    assert idem and env["op"] == "workflow-resume" and env["input"]["kind"] == "em-discharge"
    assert env["detail"].startswith(hr.ALL_OWED_PREFIX) and out[1] == "x"


_CHAIN_RUN = "ask-20261128T000000-aaaaaa"


def _chain_repo(tmp_path: Path) -> Path:
    from coordinator_core.ops.dispatch_emit.tests._git_fixture import _git, seed_repo

    root = seed_repo(tmp_path / "repo")
    (root / ".gitignore").write_text("state/\nscratch/\n", encoding="utf-8")
    (root / "mod.py").write_text("HEAD = 1\n", encoding="utf-8", newline="\n")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "mod"], root)
    return root


def _evict(root: Path, run_id: str, text: str) -> None:
    from coordinator_core.ops.dispatch_emit import halt_tree_evict
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    (root / "mod.py").write_text(text, encoding="utf-8", newline="\n")
    halt_tree_evict.evict(root, record_dir(root, run_id), ["mod.py"])


def _reset_tree(root: Path) -> None:
    (root / "mod.py").write_text("HEAD = 1\n", encoding="utf-8", newline="\n")


def _rec(root: Path, run_id: str) -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    rdir = record_dir(root, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    return rdir


def test_a_predecessor_evicted_blob_differing_from_head_is_listed(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import land_run

    root = _chain_repo(tmp_path)
    _evict(root, _CHAIN_RUN, "HEAD = 2  # own delta\n")
    _reset_tree(root)

    assert land_run.chain_blobs_off_head(root, _CHAIN_RUN) == ["mod.py"]


def test_a_predecessor_evicted_blob_equal_to_head_is_not_listed(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import land_run

    root = _chain_repo(tmp_path)
    _evict(root, _CHAIN_RUN, "HEAD = 1\n")

    assert land_run.chain_blobs_off_head(root, _CHAIN_RUN) == []
    assert land_run.chain_blobs_off_head(root, "no-such-run") == []
    assert land_run.chain_blobs_off_head(root, "../escape") == []


def test_a_kept_json_chunk_path_differing_from_head_is_listed(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import kept_work, land_run

    root = _chain_repo(tmp_path)
    (root / "mod.py").write_text("HEAD = 3  # kept\n", encoding="utf-8", newline="\n")
    kept = {"chunks": {"C1": {"paths": {"mod.py": kept_work.fingerprint(root, "mod.py")}}}}
    (_rec(root, _CHAIN_RUN) / "kept.json").write_text(json.dumps(kept), encoding="utf-8")
    _reset_tree(root)

    assert land_run.chain_blobs_off_head(root, _CHAIN_RUN) == ["mod.py"]


@pytest.mark.parametrize("name", ["evicted.json", "kept.json", "run.json"])
def test_a_present_chain_record_that_does_not_parse_is_off_head_never_empty(tmp_path: Path, name: str) -> None:
    from coordinator_core.ops.dispatch_emit import land_run

    root = _chain_repo(tmp_path)
    (_rec(root, _CHAIN_RUN) / name).write_text("{not json", encoding="utf-8")

    assert land_run.chain_blobs_off_head(root, _CHAIN_RUN) == [f"<unreadable chain record of {_CHAIN_RUN}>"]


def test_an_unreadable_predecessor_record_is_named_by_its_run(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import land_run, requirements_ledger as rl

    root = _chain_repo(tmp_path)
    prev = "ask-20261127T000000-bbbbbb"
    (_rec(root, _CHAIN_RUN) / rl.RUN_FILE).write_text(json.dumps({rl.RESUMED_FROM_FIELD: prev}), encoding="utf-8")
    (_rec(root, prev) / "evicted.json").write_text("[]", encoding="utf-8")

    assert land_run.chain_blobs_off_head(root, _CHAIN_RUN) == [f"<unreadable chain record of {prev}>"]


def test_a_failed_head_lookup_is_off_head_never_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import git_state
    from coordinator_core.ops.dispatch_emit import land_run

    root = _chain_repo(tmp_path)
    _evict(root, _CHAIN_RUN, "HEAD = 1\n")

    def _boom(*_a, **_k):
        raise OSError("object store unreadable")

    monkeypatch.setattr(git_state, "head_blobs", _boom)

    assert land_run.chain_blobs_off_head(root, _CHAIN_RUN) == [f"<unreadable chain record of {_CHAIN_RUN}>"]


def _base_and_peer_head(root: Path, peer_text: str) -> str:
    from coordinator_core.ops.dispatch_emit.tests._git_fixture import _git

    base = _git(["rev-parse", "HEAD"], root).strip()
    (root / "mod.py").write_text(peer_text, encoding="utf-8", newline="\n")
    _git(["commit", "-qam", "peer"], root)
    return base


def test_kept_hunks_already_in_head_beside_peer_content_are_at_head(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import land_run

    root = _chain_repo(tmp_path)
    _evict(root, _CHAIN_RUN, "HEAD = 2\n")
    base = _base_and_peer_head(root, "HEAD = 2\nPEER = 9\n")
    (_rec(root, _CHAIN_RUN) / "halted.json").write_text(json.dumps({"run_base_sha": base}), encoding="utf-8")

    assert land_run.chain_blobs_off_head(root, _CHAIN_RUN) == []


def test_kept_hunks_absent_from_head_beside_peer_content_stay_off_head(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import land_run

    root = _chain_repo(tmp_path)
    _evict(root, _CHAIN_RUN, "HEAD = 2\n")
    base = _base_and_peer_head(root, "HEAD = 1\nPEER = 9\n")
    (_rec(root, _CHAIN_RUN) / "halted.json").write_text(json.dumps({"run_base_sha": base}), encoding="utf-8")

    assert land_run.chain_blobs_off_head(root, _CHAIN_RUN) == ["mod.py"]


def test_an_unreadable_base_counts_as_off_head(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import land_run

    root = _chain_repo(tmp_path)
    _evict(root, _CHAIN_RUN, "HEAD = 2\n")
    _base_and_peer_head(root, "HEAD = 2\nPEER = 9\n")

    assert land_run.chain_blobs_off_head(root, _CHAIN_RUN) == ["mod.py"]


def _in_run_close(root: Path, run_id: str, **extra) -> dict:
    from coordinator_core.ops.dispatch_emit import halted_run_landed as op

    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout.strip()
    rdir = _rec(root, run_id)
    (rdir / "manifest.json").write_text(
        json.dumps({"head_sha": head, "review_declared_paths": ["mod.py"]}), encoding="utf-8"
    )
    return op._handler({"run_id": run_id, "sha": head, "in_run": True, **extra}, root)


def test_in_run_close_refuses_already_at_head_while_a_kept_blob_differs(tmp_path: Path) -> None:
    root = _chain_repo(tmp_path)
    _evict(root, _CHAIN_RUN, "HEAD = 2  # own delta\n")
    _reset_tree(root)

    out = _in_run_close(root, _CHAIN_RUN)

    assert out["ok"] is False and "not at HEAD" in out["error"] and "mod.py" in out["error"], out


def test_in_run_close_admits_when_the_evicted_blob_equals_head(tmp_path: Path) -> None:
    root = _chain_repo(tmp_path)
    _evict(root, _CHAIN_RUN, "HEAD = 1\n")

    out = _in_run_close(root, _CHAIN_RUN)

    assert out["ok"] is True, out


@pytest.mark.parametrize("route", ["foreign", "dropped"])
def test_in_run_close_admits_a_path_the_caller_names_foreign_or_dropped(tmp_path: Path, route: str) -> None:
    root = _chain_repo(tmp_path)
    _evict(root, _CHAIN_RUN, "HEAD = 2  # own delta\n")
    _reset_tree(root)

    out = _in_run_close(root, _CHAIN_RUN, **{route: ["MOD.py"]})

    assert out["ok"] is True, out


def test_an_unreadable_chain_record_refuses_the_in_run_close(tmp_path: Path) -> None:
    root = _chain_repo(tmp_path)
    (_rec(root, _CHAIN_RUN) / "evicted.json").write_text("{not json", encoding="utf-8")

    out = _in_run_close(root, _CHAIN_RUN)

    assert out["ok"] is False and "unreadable chain record" in out["error"], out


def test_a_markerless_refusal_names_only_routes_that_work_and_the_release_refusal_names_dropped(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import release_halted_path

    root = _chain_repo(tmp_path)
    _evict(root, _CHAIN_RUN, "HEAD = 2  # own delta\n")
    _reset_tree(root)

    refusal = _in_run_close(root, _CHAIN_RUN)["error"]
    released = release_halted_path.release_path(root, _CHAIN_RUN, "mod.py", "superseded by a reviewed commit")

    assert released["ok"] is False
    assert "release_halted_path" not in refusal and "dropped=[" in refusal, refusal
    # 67f376d5d9: a markerless run is refused with no dropped= hint (record_halted_run_landed cannot help it).
    assert "neither halted nor landed" in released["error"], released
    assert "dropped=" not in released["error"] and "record_halted_run_landed" not in released["error"], released


def test_a_halted_refusal_still_names_the_release_route(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run, halted_run_landed as op

    root = _chain_repo(tmp_path)
    _evict(root, _CHAIN_RUN, "HEAD = 2  # own delta\n")
    _reset_tree(root)
    halted_run._write(_rec(root, _CHAIN_RUN), {"run_id": _CHAIN_RUN, "status": halted_run.STATUS_HALTED, "halted": "x"})
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout.strip()

    assert "release_halted_path" in op._handler({"run_id": _CHAIN_RUN, "sha": head}, root)["error"]


def test_a_halted_marker_close_refuses_while_a_kept_blob_differs(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run, halted_run_landed as op

    root = _chain_repo(tmp_path)
    _evict(root, _CHAIN_RUN, "HEAD = 2  # own delta\n")
    _reset_tree(root)
    halted_run._write(_rec(root, _CHAIN_RUN), {"run_id": _CHAIN_RUN, "status": halted_run.STATUS_HALTED, "halted": "x"})
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout.strip()

    out = op._handler({"run_id": _CHAIN_RUN, "sha": head}, root)

    assert out["ok"] is False and "not at HEAD" in out["error"] and "mod.py" in out["error"], out


def _already_landed(monkeypatch: pytest.MonkeyPatch, paths: list) -> None:
    from coordinator_core.ops.dispatch_emit import land_run, run_token

    monkeypatch.setattr(run_token, "redeem_claim", lambda *_a, **_k: None)
    monkeypatch.setattr(land_run, "_readmitted_reviewed", lambda *_a, **_k: False)
    monkeypatch.setattr(
        land_run, "already_landed_reply",
        lambda *_a, **_k: {"committed": True, "sha": "a" * 40, "paths": paths, "error": None, "refused": None},
    )


def test_land_run_already_landed_claim_refuses_a_kept_blob_off_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import land_run

    root = _chain_repo(tmp_path)
    _evict(root, _CHAIN_RUN, "HEAD = 2  # own delta\n")
    _reset_tree(root)
    _already_landed(monkeypatch, ["other.py"])

    out = land_run._redeem_or_answer(root, _CHAIN_RUN, "tok", "script.py")

    assert out["refused"] == "chain-kept-off-head" and "mod.py" in out["error"], out


def test_land_run_already_landed_claim_exempts_the_paths_the_receipt_commit_carries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import land_run

    root = _chain_repo(tmp_path)
    _evict(root, _CHAIN_RUN, "HEAD = 2  # own delta\n")
    _reset_tree(root)
    _already_landed(monkeypatch, ["mod.py"])

    out = land_run._redeem_or_answer(root, _CHAIN_RUN, "tok", "script.py")

    assert out["committed"] is True and out["refused"] is None, out


def _gate_reply(root: Path, run_id: str) -> dict:
    from coordinator_core.ops.dispatch_emit import ask_gate
    from coordinator_core.ops.dispatch_emit.ask_contract import LedgerHalt

    halt = LedgerHalt(
        run_id=run_id, plan_rel="docs/plans/p.md", sizing_rel="state/sizings/s.yaml", blocking=(),
        halt_sha="a" * 40, remaining={}, unlanded=(),
    )
    return ask_gate._resume_ledger({"requirement_register": {"rows": []}}, halt, root)


def test_the_gate_reply_reports_a_chain_kept_blob_off_head(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import ask_gate

    root = _chain_repo(tmp_path)
    _evict(root, _CHAIN_RUN, "HEAD = 2  # own delta\n")
    _reset_tree(root)

    assert _gate_reply(root, _CHAIN_RUN)[ask_gate.CHAIN_KEPT_DIFFERS_KEY] is True


def test_the_gate_reply_reports_no_chain_kept_blob_off_head_when_the_record_equals_head(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import ask_gate

    root = _chain_repo(tmp_path)
    _evict(root, _CHAIN_RUN, "HEAD = 1\n")

    assert _gate_reply(root, _CHAIN_RUN)[ask_gate.CHAIN_KEPT_DIFFERS_KEY] is False


def test_the_gate_reply_reports_an_unreadable_chain_record_as_off_head(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import ask_gate

    root = _chain_repo(tmp_path)
    (_rec(root, _CHAIN_RUN) / "kept.json").write_text("{not json", encoding="utf-8")

    assert _gate_reply(root, _CHAIN_RUN)[ask_gate.CHAIN_KEPT_DIFFERS_KEY] is True


def test_the_review_rejected_halt_is_not_read_as_the_no_slices_halt() -> None:
    from coordinator_core.ops.review_mint.execute_review import REVIEW_REJECTED_HALT

    assert not REVIEW_REJECTED_HALT.startswith(hr.NO_SLICES_HALT_PREFIX)
    assert hr.replan_halt_kind(f"{REVIEW_REJECTED_HALT} (1 distinct of 3 wave agents): boom") is None
