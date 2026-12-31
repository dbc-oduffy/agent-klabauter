"""A plain or research sizing submission mints in the hook and hands the emit to the detached child."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core import warp_fire
from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.ops.ceremony import detached_spawn
from coordinator_core.ops.dispatch_emit import ask_compose, detached_emit, minted_run, op, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_mint_only_seam import (  # noqa: F401
    REL,
    _plain,
    _research,
    repo,
)

SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def spawned(monkeypatch) -> list:
    seen: list = []
    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda cwd, script, args, **kw: seen.append(args) or True)
    monkeypatch.setattr(mod, "_EMIT_HAND_OFF", None)
    return seen


def _sizing_rel(repo: Path, shape: str, monkeypatch) -> str:
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    if shape == "plain":
        _plain(repo)
        return REL
    return str(_research(repo, monkeypatch)["from_sizing"])


def _payload(repo: Path, sizing: str, **args) -> dict:
    return {
        "hook_event_name": "PreToolUse", "tool_name": "Workflow", "session_id": SID, "cwd": str(repo),
        "tool_use_id": "toolu_1",
        "tool_input": {"name": warp_fire.SUBMIT_WORKFLOW_NAME, "args": {"sizing": sizing, **args}},
    }


def _submit(repo: Path, sizing: str, **args) -> dict:
    return mod._handler(_payload(repo, sizing, **args), repo_root=repo)


def _ban_emit(monkeypatch) -> None:
    """The hook process may mint; it may not emit or finish a script."""
    real = op._dispatch_emit

    def mint_only(params, root=None, **kw):
        assert kw.get("_mint_only"), "the hook emitted inline"
        return real(params, root, **kw)

    def finish(*a, **k):
        raise AssertionError("the hook finished a script")

    monkeypatch.setattr(op, "_dispatch_emit", mint_only)
    monkeypatch.setattr(ask_compose, "_finish_script", finish)


def _run_id(envelope: dict) -> str:
    hso = envelope["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow", envelope
    assert Path(hso["updatedInput"]["scriptPath"]).name.startswith("minted-notice-"), envelope
    run_id = hso["updatedInput"]["scriptPath"] and hso["additionalContext"].split("as run ")[1].split(".")[0]
    return run_id


@pytest.mark.parametrize("shape", ["plain", "research"])
def test_a_sizing_mints_names_the_run_and_hands_off_once_with_holder_zero(repo, spawned, monkeypatch, shape):
    sizing = _sizing_rel(repo, shape, monkeypatch)
    _ban_emit(monkeypatch)

    env = _submit(repo, sizing)
    run_id = _run_id(env)

    assert minted_run.is_minted_only(repo / RECORD_DIR_ROOT / run_id)
    assert run_token.minted_at(repo, run_id) is not None
    assert not (repo / RUN_DIR_ROOT / f"{run_id}.workflow.mjs").exists()
    text = env["hookSpecificOutput"]["additionalContext"]
    assert "starts on its own" in text and "outran" not in text and "start or abandon" not in text.lower()
    assert len(spawned) == 1
    assert spawned[0][1] == run_id and spawned[0][2] == "0"
    assert spawned[0][3].endswith(detached_emit.HAND_OFF_SUFFIX)
    written = json.loads(Path(spawned[0][3]).read_text(encoding="utf-8"))
    assert written["preminted_run_id"] == run_id and "launcher_child" not in written


@pytest.mark.parametrize("shape", ["plain", "research"])
def test_the_child_writes_the_script_without_waiting_and_starts_the_run_once(repo, spawned, monkeypatch, shape):
    sizing = _sizing_rel(repo, shape, monkeypatch)
    run_id = _run_id(_submit(repo, sizing))
    _root, _run, holder, spill, _birth = spawned[0]
    fired: list = []

    code = detached_emit.run(
        repo, run_id, int(holder), Path(spill), wait_cap_s=0.0, fire=lambda *a, **k: fired.append(k["script"]),
    )

    assert code == 0, (repo / "state" / "housekeeping-failures.log").read_text(encoding="utf-8")
    assert len(fired) == 1 and Path(fired[0]).is_file(), fired


def _two_asks(repo: Path, monkeypatch) -> dict:
    from coordinator_core.ops import baton_pm_turns
    from coordinator_core.session_baton import store

    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    hub = repo.parent / "hub" / SID
    hub.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(store, "baton_dir", lambda s, cwd=None: repo.parent / "hub" / s)
    assert baton_pm_turns.append_turn("job 0 and job 1", session_id=SID)["ok"]
    asks = [{"ask": f"job {i}", "source": "relayed", "label": f"j{i}", "writes": [f"d{i}"]} for i in range(2)]
    return {
        "hook_event_name": "PreToolUse", "tool_name": "Workflow", "session_id": SID, "cwd": str(repo),
        "tool_use_id": "toolu_2",
        "tool_input": {"name": warp_fire.SUBMIT_WORKFLOW_NAME, "args": {"asks": asks}},
    }


def test_a_two_ask_call_mints_names_and_hands_off_each_run_once(repo, spawned, monkeypatch):
    payload = _two_asks(repo, monkeypatch)
    real_emit, real_finish = op._dispatch_emit, ask_compose._finish_script
    _ban_emit(monkeypatch)

    env = mod._handler(payload, repo_root=repo)

    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow", env
    assert Path(hso["updatedInput"]["scriptPath"]).name.startswith("minted-notice-")
    run_ids = [a[1] for a in spawned if len(a) == 5]
    assert len(run_ids) == 2 and len(set(run_ids)) == 2, spawned
    assert all(a[2] == "0" for a in spawned if len(a) == 5)
    assert all(run_id in hso["additionalContext"] for run_id in run_ids)
    assert "starts on its own" in hso["additionalContext"]
    monkeypatch.setattr(op, "_dispatch_emit", real_emit)
    monkeypatch.setattr(ask_compose, "_finish_script", real_finish)
    fired: list = []
    for args in [a for a in spawned if len(a) == 5]:
        assert "launcher_child" not in json.loads(Path(args[3]).read_text(encoding="utf-8"))
        assert _emit_child(repo, args, fired) == 0, (repo / "state" / "housekeeping-failures.log").read_text(encoding="utf-8")
    assert sorted(Path(p).name for p in fired) == sorted(f"{r}.workflow.mjs" for r in run_ids)


def test_a_two_ask_call_whose_hand_offs_did_not_start_names_each_run_and_its_resume_call(repo, spawned, monkeypatch):
    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda *a, **k: False)

    env = mod._handler(_two_asks(repo, monkeypatch), repo_root=repo)

    text = env["hookSpecificOutput"]["additionalContext"]
    assert text.count("did not start") == 2 and text.count('"action":"recompose"') == 2, text


def test_the_hook_records_the_submission_before_the_hand_off(repo, spawned, monkeypatch):
    from coordinator_core import warp_live

    order: list = []
    monkeypatch.setattr(warp_live, "record_submission", lambda root, run_id, **kw: order.append(("record", run_id, kw)))
    monkeypatch.setattr(mod, "_EMIT_HAND_OFF", lambda root, params, run_id: order.append(("hand-off", run_id)) or True)
    sizing = _sizing_rel(repo, "plain", monkeypatch)

    run_id = _run_id(_submit(repo, sizing))

    assert [o[:2] for o in order] == [("record", run_id), ("hand-off", run_id)]
    assert order[0][2]["script_path"].endswith(f"{run_id}.workflow.mjs") and order[0][2]["sizing_rel"] == REL


def test_a_predecessor_is_stamped_carried_and_marked_before_the_hand_off(repo, spawned, monkeypatch):
    from coordinator_core.ops.dispatch_emit import sibling_hold

    order: list = []
    monkeypatch.setattr(mod, "_resumed_predecessor", lambda root, sizing_rel, run_id: "warp-old")
    monkeypatch.setattr(mod, "_stamp_refire_successor", lambda root, retired, run_id: order.append("stamp"))
    monkeypatch.setattr(mod, "_carry_retired_revisions", lambda root, retired, run_id: order.append("carry") or "")
    monkeypatch.setattr(mod, "_carry_lineage", lambda root, old, run_id: "")
    monkeypatch.setattr(sibling_hold, "mark_superseded", lambda root, old, new: order.append("superseded"))
    monkeypatch.setattr(mod, "_supersedes", lambda tool_input: ("warp-older", None))
    monkeypatch.setattr(mod, "_EMIT_HAND_OFF", lambda root, params, run_id: order.append("hand-off") or True)
    sizing = _sizing_rel(repo, "plain", monkeypatch)

    _run_id(_submit(repo, sizing))

    assert order == ["carry", "superseded", "hand-off"] or order == ["stamp", "carry", "superseded", "hand-off"]


def test_a_hand_off_that_did_not_start_names_the_run_and_the_resume_call(repo, spawned, monkeypatch):
    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda *a, **k: False)
    sizing = _sizing_rel(repo, "plain", monkeypatch)
    real_emit, real_finish = op._dispatch_emit, ask_compose._finish_script
    _ban_emit(monkeypatch)

    env = _submit(repo, sizing)
    run_id = _run_id(env)
    monkeypatch.setattr(op, "_dispatch_emit", real_emit)
    monkeypatch.setattr(ask_compose, "_finish_script", real_finish)

    text = env["hookSpecificOutput"]["additionalContext"]
    assert "did not start" in text and '"action":"recompose"' in text and run_id in text
    reply = minted_run._handler({"run_id": run_id, "action": "recompose"}, repo_root=repo)
    assert reply.get("ok"), reply.get("refusal")
    assert (repo / RUN_DIR_ROOT / f"{run_id}.workflow.mjs").is_file()


def test_an_emit_passed_by_a_test_stays_inline(repo, spawned, monkeypatch):
    sizing = _sizing_rel(repo, "plain", monkeypatch)
    seen: list = []

    def emit(params, root):
        seen.append(params)
        return {"path": str(repo / "s.workflow.mjs"), "run_id": "warp-x", "fire_args": {}}

    env = mod.evaluate(_payload(repo, sizing), emit=emit)

    assert len(seen) == 1 and spawned == []
    assert env["hookSpecificOutput"]["updatedInput"]["scriptPath"].endswith("s.workflow.mjs")


def test_a_release_call_stays_inline(repo, spawned, monkeypatch):
    sizing = _sizing_rel(repo, "plain", monkeypatch)
    seen: list = []
    monkeypatch.setattr(mod, "_in_release", lambda: True)
    monkeypatch.setattr(
        mod, "_default_emit",
        lambda params, root: seen.append(params) or {"path": str(repo / "s.workflow.mjs"), "run_id": "warp-x"},
    )

    _submit(repo, sizing)

    assert len(seen) == 1 and spawned == []


def test_a_pending_publish_handover_spools_and_never_reaches_the_child(repo, spawned, monkeypatch):
    from coordinator_core.warm import breadcrumb

    sizing = _sizing_rel(repo, "plain", monkeypatch)
    monkeypatch.setattr(breadcrumb, "handover_pending_remaining_secs", lambda: 30.0)

    env = _submit(repo, sizing)

    assert spawned == [] and "spool" in json.dumps(env).lower(), env


def test_engine_ask_submit_emits_a_sizing_run_itself_and_answers_its_start_call(repo, spawned, monkeypatch):
    """The op starts the run with its caller's backend; a detached child would not know it."""
    from coordinator_core.ops import engine_ask_submit
    from coordinator_core.ops.workflow_fire import authority
    from coordinator_core.ops.workflow_fire import op as fire_op

    identity = {"session_id": SID, "caller": "claude-em", "cwd": str(repo)}
    monkeypatch.setattr(engine_ask_submit, "_with_bound_identity", lambda params, root: {**params, **identity})
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(SID, "em", {}))
    monkeypatch.setattr(authority, "require_submission_em", lambda *a, **k: None)
    monkeypatch.setattr(fire_op, "_workflow_fire", lambda params, cwd: {"fire_id": "f1"})
    sizing = _sizing_rel(repo, "plain", monkeypatch)

    reply = engine_ask_submit._engine_ask_submit(
        {"sizing": sizing, "writes": ["a.txt"], "session_id": SID, "cwd": str(repo)}, repo)

    assert "refused" not in reply and reply.get("run_id"), reply
    assert [args for args in spawned if len(args) == 5] == []
    assert Path(reply["script_path"]).name == f"{reply['run_id']}.workflow.mjs"
    assert Path(reply["script_path"]).is_file() and reply["run_id"] in str(reply["native_call"]), reply


def _halt(repo: Path, run_id: str) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, stamp_run_stage

    halted_run.write_halt_marker(record_dir(repo, run_id), halted="run_failed", sizing_rel=REL, reason="boom")
    stamp_run_stage(repo, run_id, "halted")
    run_token.consume(repo, run_id)


def _emit_child(repo: Path, args: list, fired: list) -> int:
    _root, run_id, holder, spill, _birth = args
    return detached_emit.run(
        repo, run_id, int(holder), Path(spill), wait_cap_s=0.0, fire=lambda *a, **k: fired.append(k["script"]),
    )


def _halted_run_of(repo: Path, spawned: list, monkeypatch) -> tuple:
    sizing = _sizing_rel(repo, "plain", monkeypatch)
    first = _run_id(_submit(repo, sizing))
    assert _emit_child(repo, spawned[0], []) == 0
    _halt(repo, first)
    spawned.clear()
    return sizing, first


@pytest.mark.parametrize("script_left", [True, False])
def test_a_refire_of_a_halted_run_hands_off_and_the_child_writes_and_starts_once(
    repo, spawned, monkeypatch, script_left
):
    sizing, first = _halted_run_of(repo, spawned, monkeypatch)
    script = repo / RUN_DIR_ROOT / f"{first}.workflow.mjs"
    base = op._recorded_run_base(repo, first)
    if script_left:
        script.write_text("// halted attempt\n", encoding="utf-8")
        os.utime(script, (1, 1))
    else:
        script.unlink()
    with monkeypatch.context() as m:
        _ban_emit(m)
        env = _submit(repo, sizing)
    run_id = _run_id(env)
    hand_offs = [a for a in spawned if len(a) == 5]
    assert len(hand_offs) == 1 and hand_offs[0][1] == run_id, spawned
    assert "launcher_child" not in json.loads(Path(hand_offs[0][3]).read_text(encoding="utf-8"))

    fired: list = []
    code = _emit_child(repo, hand_offs[0], fired)

    assert code == 0, (repo / "state" / "housekeeping-failures.log").read_text(encoding="utf-8")
    written = repo / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
    assert len(fired) == 1 and written.is_file() and written.read_text(encoding="utf-8") != "// halted attempt\n"
    assert op._recorded_run_base(repo, run_id) == base


def test_a_refire_whose_child_was_killed_is_halted_again_and_the_next_submission_hands_it_off(repo, spawned, monkeypatch):
    import subprocess
    import sys

    from coordinator_core.ops.dispatch_emit import halted_run, minted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, stamp_run_stage

    sizing, first = _halted_run_of(repo, spawned, monkeypatch)
    stamp_run_stage(repo, first, "staged")
    script = repo / RUN_DIR_ROOT / f"{first}.workflow.mjs"
    script.write_text("// halted attempt\n", encoding="utf-8")
    os.utime(script, (1, 1))
    assert _run_id(_submit(repo, sizing)) == first
    assert halted_run._read(record_dir(repo, first))["status"] == "resumed"
    gone = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    gone.wait()
    record = minted_run._emit_record_path(repo, first)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps(
        {"pid": gone.pid, "tid": 1, "run_id": first, "token": "t", "birth": 1000.0, "kind": "refire"}), encoding="utf-8")
    spawned.clear()

    env = _submit(repo, sizing)

    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env["hookSpecificOutput"]["permissionDecisionReason"]
    assert "ended without writing its script" in (repo / "state" / "housekeeping-failures.log").read_text(encoding="utf-8")
    (hand_off,) = [a for a in spawned if len(a) == 5]
    fired: list = []
    assert _emit_child(repo, hand_off, fired) == 0
    assert len(fired) == 1
    written = repo / RUN_DIR_ROOT / f"{_run_id(env)}.workflow.mjs"
    assert written.read_text(encoding="utf-8") != "// halted attempt\n"


@pytest.mark.parametrize("args", [{}, {"writes": ["a.txt"]}], ids=["plain", "writes"])
def test_a_refire_child_script_equals_an_inline_emit_in_base_lineage_and_notes(repo, spawned, monkeypatch, tmp_path, args):
    import shutil

    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    sizing, first = _halted_run_of(repo, spawned, monkeypatch)
    (record_dir(repo, first) / rl.NOTES_FILE).write_text(
        json.dumps({"note": "keep the old flag", "at": "2026-10-01T09:00:00Z"}) + "\n", encoding="utf-8")
    twin = tmp_path / "twin"
    shutil.copytree(repo, twin)

    env = _submit(repo, sizing, **args)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env["hookSpecificOutput"]["permissionDecisionReason"]
    run_id = _run_id(env)
    hand_off =[a for a in spawned if len(a) == 5][0]
    params = json.loads(Path(hand_off[3]).read_text(encoding="utf-8"))
    assert _emit_child(repo, hand_off, []) == 0
    params = {k: v for k, v in params.items() if k not in ("preminted_run_id", "emit_kind")}

    def observed(rid: str) -> tuple:
        staged = "".join(p.read_text(encoding="utf-8") for p in sorted((record_dir(repo, rid) / "prompts").glob("*.md")))
        script = (repo / RUN_DIR_ROOT / f"{rid}.workflow.mjs").read_text(encoding="utf-8")
        ledger = json.loads((record_dir(repo, rid) / "run.json").read_text(encoding="utf-8"))
        return script, op._recorded_run_base(repo, rid), ledger.get(rl.RESUMED_FROM_FIELD), "keep the old flag" in script + staged

    child = observed(run_id)
    # trap: the inline emit needs the same root; prompt names are hashes of text that holds it.
    for path in [*repo.iterdir(), *(repo / ".git").iterdir()]:
        if path.name not in (".git", "objects"):
            shutil.rmtree(path) if path.is_dir() else path.unlink()
    shutil.copytree(twin, repo, dirs_exist_ok=True, ignore=shutil.ignore_patterns("objects"))
    inline = mod._default_emit(params, repo)

    assert inline["run_id"] == run_id
    assert child[3], "the carried note is missing"
    seen = observed(inline["run_id"])
    import difflib

    # The mint has already registered the carried note as a row, so the child's script names it among the rows.
    note_row = ', N1: "keep the old flag"'
    assert child[0].count(note_row) == 1 and note_row not in seen[0]
    composed = child[0].replace(note_row, "")
    delta = difflib.unified_diff(seen[0].splitlines(), composed.splitlines(), "inline", "child", n=0, lineterm="")
    delta = "\n".join(list(delta)[:60])
    assert not delta, delta
    assert child[1:] == seen[1:]


def test_a_refire_of_a_halted_ask_run_keeps_its_predecessor_in_the_child_emit(repo, spawned, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    sizing = _sizing_rel(repo, "plain", monkeypatch)
    old = "ask-20261001T000000-abcdef"
    record_dir(repo, old).mkdir(parents=True)
    halted_run.write_halt_marker(record_dir(repo, old), halted="run_failed", sizing_rel=REL, reason="boom")
    run_id = _run_id(_submit(repo, sizing))
    priors: list = []
    real = ask_compose.compose_ask_script
    monkeypatch.setattr(
        ask_compose, "compose_ask_script", lambda **kw: priors.append(kw["prior_run_ids"]) or real(**kw))

    assert _emit_child(repo, spawned[-1], []) == 0

    assert run_id != old and priors == [(old,)], (run_id, priors)


def test_a_refire_whose_hand_off_did_not_start_puts_the_halt_back_and_the_resume_call_works(
    repo, spawned, monkeypatch
):
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    sizing, first = _halted_run_of(repo, spawned, monkeypatch)
    (repo / RUN_DIR_ROOT / f"{first}.workflow.mjs").unlink()
    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda *a, **k: False)

    env = _submit(repo, sizing)

    text = env["hookSpecificOutput"]["additionalContext"]
    assert "did not start" in text and '"action":"recompose"' in text, text
    assert halted_run._read(record_dir(repo, first))["status"] == halted_run.STATUS_HALTED
    reply = minted_run._handler({"run_id": _run_id(env), "action": "recompose"}, repo_root=repo)
    assert reply.get("ok"), reply.get("refusal")
    assert (repo / RUN_DIR_ROOT / f"{_run_id(env)}.workflow.mjs").is_file()
