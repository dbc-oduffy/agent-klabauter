"""apm.consult: submit returns a consult_id, result goes pending then done, and no warp run or handoff is minted.

No CLI is spawned: workflow._run_admitted writes a canned claude result envelope and the detached worker spawn is
replaced by a recorder.
"""
import asyncio
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core import run_scratch
from coordinator_core.testing import git_setup
from coordinator_core.codex_runner import workflow
from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.ops import apm_consult
from coordinator_core.ops.ceremony import detached_spawn
from coordinator_core.ops.dispatch_emit import em_family as em_family_mod
from coordinator_core.agent_pipe.model_tiers import model_for_agent
from coordinator_core.session import core as session_core
from coordinator_core.session.output_tree_layout import write_rel


@pytest.fixture
def env(tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    repo = tmp_path / "repo"
    repo.mkdir()
    spawned = []
    argvs = []
    envelope = {"is_error": False, "structured_output": {"verdict": "go", "rationale": "because"}}

    def run_admitted(argv, prompt, *, env, repo_root, stdout, stderr, **_kw):
        argvs.append(list(argv))
        stdout.write(json.dumps(envelope).encode())
        stdout.flush()
        child = subprocess.Popen([sys.executable, "-c", "raise SystemExit(0)"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        child.wait()
        return child

    def spawn(repo_root, script, args=None, **kw):
        spawned.append((repo_root, script, list(args or [])))
        return True

    caller = {"family": "claude"}
    monkeypatch.setattr(em_family_mod, "em_family", lambda repo_root: caller["family"])
    monkeypatch.setattr(apm_consult, "_installed", lambda family: True)
    monkeypatch.setattr(run_scratch, "configured", lambda key: str(scratch) if key == apm_consult.SCRATCH_KEY else None)
    monkeypatch.setattr(session_core, "attributable_session_id", lambda cwd=None: "sid-1")
    monkeypatch.setattr(detached_spawn, "spawn_detached", spawn)
    monkeypatch.setattr(workflow, "_run_admitted", run_admitted)
    monkeypatch.setattr(workflow, "_persona", lambda _agent_type: "")
    monkeypatch.setattr(workflow.shutil, "which", lambda name, path=None: f"/bin/{name}")
    return {"repo": repo, "scratch": scratch, "spawned": spawned, "argvs": argvs, "envelope": envelope,
            "caller": caller}


def _submit(env, **extra):
    return apm_consult._apm_consult({"verb": "submit", "question": "ship it?", **extra}, env["repo"])


def _result(consult_id):
    return apm_consult._apm_consult({"verb": "result", "consult_id": consult_id})


def test_submit_returns_consult_id_and_spawns_one_worker(env):
    out = _submit(env, context_paths=["a.md"])
    assert set(out) == {"consult_id", "packet_ref"}
    consult_id = out["consult_id"]
    request = env["scratch"] / "apm-consult" / f"{consult_id}.request.json"
    assert request.is_file()
    assert env["spawned"] == [(str(env["repo"]), str(apm_consult.__file__), [str(request)])]
    body = json.loads(request.read_text(encoding="utf-8"))
    assert "ship it?" in body["prompt"] and "- a.md" in body["prompt"]


def _month_memo(consult_id):
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    return write_rel("state/apm-rulings", f"{consult_id}.md", month)


def _month_packet(consult_id):
    return write_rel("state/run-evidence", f"{consult_id}.md", datetime.now(timezone.utc).date())


def test_result_is_pending_until_the_worker_runs_then_done(env):
    consult_id = _submit(env)["consult_id"]
    assert _result(consult_id) == {"status": "pending"}
    request = env["scratch"] / "apm-consult" / f"{consult_id}.request.json"
    assert apm_consult.run_worker(request) == 0
    out = _result(consult_id)
    assert out == {"status": "done", "verdict": "go", "rationale": "because",
                   "ruling_ref": _month_memo(consult_id)}


def test_done_result_names_an_existing_repo_relative_ruling_memo_carrying_the_turn_verbatim(env):
    env["envelope"]["structured_output"] = {"verdict": "ship it, one condition", "rationale": "line one\nline two"}
    consult_id = _submit(env)["consult_id"]
    apm_consult.run_worker(env["scratch"] / "apm-consult" / f"{consult_id}.request.json")
    out = _result(consult_id)
    ref = out["ruling_ref"]
    assert not Path(ref).is_absolute() and "\n" not in ref
    text = (env["repo"] / ref).read_text(encoding="utf-8")
    assert text.startswith("# APM ruling — ship it?\n")
    assert f"- Consult: `{consult_id}`" in text and "- Family: claude" in text
    assert "## Verdict\n\nship it, one condition\n" in text
    assert "## Rationale\n\nline one\nline two\n" in text
    assert out["verdict"] == "ship it, one condition" and out["rationale"] == "line one\nline two"


def test_codex_caller_runs_the_worker_on_codex_with_the_codex_apm_model(env, monkeypatch):
    env["caller"]["family"] = "codex"
    calls = []
    monkeypatch.setattr(workflow, "run_agent", lambda prompt, options, **kw: calls.append((options, kw))
                        or {"verdict": "go", "rationale": "r"})
    consult_id = _submit(env)["consult_id"]
    request = env["scratch"] / "apm-consult" / f"{consult_id}.request.json"
    assert json.loads(request.read_text(encoding="utf-8"))["family"] == "codex"
    assert apm_consult.run_worker(request) == 0
    (options, kw), = calls
    assert kw["backend"] == "codex"
    assert options["codexModel"] == model_for_agent("codex", "coordinator:apm")
    assert "model" not in options and options["read_only"] is True
    assert "- Family: codex" in (env["repo"] / _result(consult_id)["ruling_ref"]).read_text(encoding="utf-8")


@pytest.mark.parametrize("caller", ["mistral", "grok", "agy", "muse"])
def test_a_caller_without_a_read_only_family_never_runs_mistral_or_its_own_backend(env, monkeypatch, caller):
    env["caller"]["family"] = caller
    backends = []
    monkeypatch.setattr(workflow, "run_agent", lambda prompt, options, **kw: backends.append(kw["backend"])
                        or {"verdict": "go", "rationale": "r"})
    consult_id = _submit(env)["consult_id"]
    apm_consult.run_worker(env["scratch"] / "apm-consult" / f"{consult_id}.request.json")
    assert backends == ["claude"]


def test_a_caller_without_a_read_only_family_falls_through_to_codex_when_claude_is_absent(env, monkeypatch):
    env["caller"]["family"] = "mistral"
    monkeypatch.setattr(apm_consult, "_installed", lambda family: family == "codex")
    consult_id = _submit(env)["consult_id"]
    request = env["scratch"] / "apm-consult" / f"{consult_id}.request.json"
    assert json.loads(request.read_text(encoding="utf-8"))["family"] == "codex"


def test_unresolved_family_refuses_before_writing_request_or_spawning(env):
    env["caller"]["family"] = None
    with pytest.raises(CallerFacingValidationError, match="caller model family is unresolved"):
        _submit(env)
    assert env["spawned"] == []
    assert not env["scratch"].exists()


def test_no_installed_read_only_cli_is_a_typed_refusal_and_spawns_nothing(env, monkeypatch):
    env["caller"]["family"] = "mistral"
    monkeypatch.setattr(apm_consult, "_installed", lambda family: False)
    with pytest.raises(CallerFacingValidationError, match="no installed"):
        _submit(env)
    assert env["spawned"] == []


def test_worker_turn_is_read_only_and_pins_the_apm_model(env):
    consult_id = _submit(env)["consult_id"]
    apm_consult.run_worker(env["scratch"] / "apm-consult" / f"{consult_id}.request.json")
    argv, = env["argvs"]
    allowed = [argv[i + 1] for i, a in enumerate(argv) if a == "--allowedTools"]
    denied = [argv[i + 1] for i, a in enumerate(argv) if a == "--disallowedTools"]
    assert allowed == ["Read", "Grep", "Glob"]
    assert {"Write", "Edit", "Bash"} <= set(denied)
    assert argv[argv.index("--model") + 1] == model_for_agent("claude", "coordinator:apm")


def test_a_flag_to_the_pm_verdict_is_returned_verbatim(env):
    env["envelope"]["structured_output"] = {"verdict": "flag to PM: needs a human ruling", "rationale": "r"}
    consult_id = _submit(env)["consult_id"]
    apm_consult.run_worker(env["scratch"] / "apm-consult" / f"{consult_id}.request.json")
    assert _result(consult_id)["verdict"] == "flag to PM: needs a human ruling"


def test_a_failed_turn_reaches_result_as_failed(env):
    env["envelope"].clear()
    env["envelope"].update({"is_error": True, "result": "boom"})
    consult_id = _submit(env)["consult_id"]
    assert apm_consult.run_worker(env["scratch"] / "apm-consult" / f"{consult_id}.request.json") == 1
    out = _result(consult_id)
    assert out["status"] == "failed" and "boom" in out["error"]


def test_a_corrupt_request_file_reaches_result_as_failed(env):
    consult_id = _submit(env)["consult_id"]
    request = env["scratch"] / "apm-consult" / f"{consult_id}.request.json"
    request.write_text("{not json", encoding="utf-8")
    assert apm_consult.run_worker(request) == 1
    out = _result(consult_id)
    assert out["status"] == "failed" and "JSONDecodeError" in out["error"]


def test_no_warp_run_or_handoff_is_minted(env):
    consult_id = _submit(env)["consult_id"]
    apm_consult.run_worker(env["scratch"] / "apm-consult" / f"{consult_id}.request.json")
    assert {p.relative_to(env["repo"]).as_posix() for p in env["repo"].rglob("*") if p.is_file()} == {
        _month_memo(consult_id), _month_packet(consult_id)}
    assert not list(env["repo"].rglob("warp*"))
    assert {p.name for p in env["scratch"].iterdir()} == {"apm-consult"}


def test_the_packet_holds_the_question_before_the_answer_and_after_a_failure(env, tmp_path):
    contexts = [
        "docs/a.md",
        str(env["repo"] / "docs" / "b.md"),
        str(env["scratch"] / "run" / "c.md"),
        str(tmp_path / "elsewhere" / "d.md"),
        "Z:\\someone\\e.md",
    ]
    out = _submit(env, context_paths=contexts)
    consult_id = out["consult_id"]
    assert out["packet_ref"] == _month_packet(consult_id)
    packet = env["repo"] / out["packet_ref"]
    text = packet.read_text(encoding="utf-8")
    for needle in (
        "ship it?",
        "- `docs/a.md`",
        "- `docs/b.md`",
        "- `paths.scratch_root/run/c.md`",
        "- `d.md (outside the repo)`",
        "- `e.md (outside the repo)`",
        _month_memo(consult_id),
    ):
        assert needle in text
    assert str(tmp_path) not in text and "someone" not in text and "sid-1" not in text
    assert "Verdict" not in text
    assert not (env["repo"] / "state" / "apm-rulings").exists()
    request = env["scratch"] / "apm-consult" / f"{consult_id}.request.json"
    assert f"- {contexts[1]}" in json.loads(request.read_text(encoding="utf-8"))["prompt"]

    env["envelope"].clear()
    env["envelope"].update({"is_error": True, "result": "boom"})
    assert apm_consult.run_worker(request) == 1
    assert packet.read_text(encoding="utf-8") == text


def test_the_ruling_memo_names_the_packet(env):
    consult_id = _submit(env)["consult_id"]
    apm_consult.run_worker(env["scratch"] / "apm-consult" / f"{consult_id}.request.json")
    ruling = (env["repo"] / _result(consult_id)["ruling_ref"]).read_text(encoding="utf-8")
    assert f"- Packet: `{_month_packet(consult_id)}`" in ruling


def test_a_consult_ruled_after_the_month_turned_keeps_both_links(env, monkeypatch):
    monkeypatch.setattr(apm_consult, "_utc_today", lambda: "2026-11-30")
    out = _submit(env)
    consult_id = out["consult_id"]
    monkeypatch.setattr(apm_consult, "_utc_today", lambda: "2026-12-01")
    apm_consult.run_worker(env["scratch"] / "apm-consult" / f"{consult_id}.request.json")

    ruling_ref = _result(consult_id)["ruling_ref"]
    packet = (env["repo"] / out["packet_ref"]).read_text(encoding="utf-8")
    ruling = (env["repo"] / ruling_ref).read_text(encoding="utf-8")
    assert ruling_ref == f"state/apm-rulings/2026-11/{consult_id}.md"
    assert f"- Ruling, once given: `{ruling_ref}`" in packet
    assert f"- Packet: `{out['packet_ref']}`" in ruling and "- Ruled on: 2026-12-01" in ruling


def test_submit_claims_the_packet_it_writes(env, monkeypatch):
    claimed = []
    monkeypatch.setattr(apm_consult, "declare_write", claimed.append)
    out = _submit(env)
    assert claimed == [str(env["repo"] / out["packet_ref"])]


def test_unknown_consult_id_and_bad_verb_are_refused(env):
    with pytest.raises(CallerFacingValidationError, match="unknown consult_id"):
        _result("apm-000000000000")
    with pytest.raises(CallerFacingValidationError, match="consult_id"):
        _result("../x")
    with pytest.raises(CallerFacingValidationError, match="verb"):
        apm_consult._apm_consult({"verb": "dispatch"})


@pytest.mark.parametrize("params", [{}, {"question": "  "}, {"question": "q", "context_paths": "a"}])
def test_submit_refuses_malformed_params_and_spawns_nothing(env, params):
    with pytest.raises(CallerFacingValidationError):
        apm_consult._apm_consult({"verb": "submit", **params}, env["repo"])
    assert env["spawned"] == []


def test_unset_scratch_root_is_a_typed_refusal(env, monkeypatch):
    monkeypatch.setattr(run_scratch, "configured", lambda key: None)
    with pytest.raises(CallerFacingValidationError, match=apm_consult.SCRATCH_KEY):
        _submit(env)


def test_warm_dispatch_resolves_the_caller_worktree_for_the_ruling(env, monkeypatch):
    from coordinator_core.ipc import _dispatch_message_impl

    repo = env["repo"]
    engine_cwd = repo.parent / "warm-engine"
    engine_cwd.mkdir()
    git_setup.run(["git", "init", "--quiet", str(repo)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    monkeypatch.chdir(engine_cwd)

    def call(params):
        reply = asyncio.run(_dispatch_message_impl({
            "jsonrpc": "2.0", "id": 1, "method": "apm.consult", "params": params,
            "_origin_worktree": str(repo), "_caller_cwd": str(repo),
        }))
        assert "result" in reply, reply
        return reply["result"]

    consult_id = call({"verb": "submit", "question": "Which worktree owns this ruling?"})["consult_id"]
    request = env["scratch"] / "apm-consult" / f"{consult_id}.request.json"
    assert env["spawned"][0][0] == str(repo)
    assert apm_consult.run_worker(request) == 0
    answer = call({"verb": "result", "consult_id": consult_id})
    assert (repo / answer["ruling_ref"]).is_file()
    assert not (engine_cwd / answer["ruling_ref"]).exists()


def test_a_failed_worker_spawn_leaves_no_request_file(env, monkeypatch):
    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda *a, **k: False)
    with pytest.raises(RuntimeError, match="worker spawn failed"):
        _submit(env)
    assert list((env["scratch"] / "apm-consult").glob("*.request.json")) == []
    assert list(env["repo"].rglob("*.md")) == []


def test_a_failed_packet_write_leaves_no_request_file(env, monkeypatch):
    def _boom(*args):
        raise OSError("disk full")

    monkeypatch.setattr(apm_consult, "_write_packet", _boom)
    with pytest.raises(OSError, match="disk full"):
        _submit(env)
    assert list((env["scratch"] / "apm-consult").glob("*.request.json")) == []
    assert env["spawned"] == []


def test_real_dispatch_scopes_the_op_to_the_caller_checkout_not_the_engine_cwd(env, monkeypatch, tmp_path):
    import asyncio

    from coordinator_core import ipc
    from coordinator_core.op_scopes import _OP_KEY_SCOPE

    assert _OP_KEY_SCOPE["apm.consult"] == "show_top"
    caller = tmp_path / "caller"
    caller.mkdir()
    git_setup.run(["git", "init", "-q"], cwd=caller, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    engine_cwd = tmp_path / "engine"
    engine_cwd.mkdir()
    monkeypatch.chdir(engine_cwd)
    msg = {"jsonrpc": "2.0", "id": 1, "method": "apm.consult",
           "params": {"verb": "submit", "question": "ship it?"}, "_origin_worktree": str(caller)}
    response = asyncio.run(ipc.dispatch_message(msg))
    assert "error" not in response, response
    spawned_root = Path(env["spawned"][0][0]).resolve()
    assert spawned_root == caller.resolve()
    assert spawned_root != engine_cwd.resolve()
