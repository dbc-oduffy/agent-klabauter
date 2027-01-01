"""dispatch.emit code_lookup: resolved once, passed to the composers, reported, and refused off the research routes."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import coordinator_core.ops.dispatch_emit as _pkg
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import op as op_module
from coordinator_core.ops.dispatch_emit import pipeline_compose
from coordinator_core.ops.dispatch_emit.code_lookup import CODE_LOOKUP_MARK

_FIXTURE = Path(__file__).parent / "fixtures" / "pipeline_research"
_ENGINE = "engine_corpus_only"


class _Admitted:
    @staticmethod
    def await_admission(start_dir, *, hold_allowed):
        return {"verdict": "disabled"}


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=root, check=True,
        capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


@pytest.fixture
def repo(monkeypatch, tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "one")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_pkg, "admission", _Admitted, raising=False)
    monkeypatch.setattr(op_module, "_pipeline_content_root", lambda: _FIXTURE)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-research")
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    return tmp_path


@pytest.fixture
def composed(monkeypatch):
    """The `code_lookup` each chain composition was handed; a missing key means it was not passed."""
    seen: list[dict] = []
    real = pipeline_compose.compose_chain_parts

    def spy(*args, **kwargs):
        seen.append({k: v for k, v in kwargs.items() if k == "code_lookup"})
        return real(*args, **kwargs)

    monkeypatch.setattr(pipeline_compose, "compose_chain_parts", spy)
    return seen


def _set_repo(root: Path, value: str) -> None:
    (root / "coordinator.local.md").write_text(f"---\ncode_lookup: {value}\n---\n", encoding="utf-8")


def _emit(root: Path, **extra) -> dict:
    return op_module._dispatch_emit({
        "research": True, "ask": "What is X?", "target_root": str(root), "session_id": "sess-research", **extra,
    })


def _script(reply: dict) -> str:
    return Path(reply["path"]).read_text(encoding="utf-8")


@pytest.mark.parametrize("source", ["param", "repo", "both"])
def test_engine_corpus_only_is_passed_on_and_reported(repo, composed, source):
    if source != "param":
        _set_repo(repo, _ENGINE)
    reply = _emit(repo, **({} if source == "repo" else {"code_lookup": _ENGINE}))

    head = _git(repo, "rev-parse", "HEAD")
    block = reply["code_lookup"]
    assert (block["mode"], block["commit"], block["applied"]) == (_ENGINE, head, True)
    assert block["source"] == ("repo" if source == "repo" else "param")
    assert block["prefetch"] in ("skipped", "not_applicable")
    assert set(block["enforcement"]) == {"claude_code", "headless_claude", "codex_and_other_backends"}
    assert composed[0]["code_lookup"].commit == head
    assert CODE_LOOKUP_MARK in _script(reply)
    receipt = json.loads(Path(reply["receipt"]).read_text(encoding="utf-8"))
    assert receipt["code_lookup"] == block
    assert _ENGINE in _script(reply)  # the close params carry the mode


def test_without_the_setting_nothing_is_passed_or_reported(repo, composed):
    reply = _emit(repo)

    assert "code_lookup" not in reply and composed == [{}]
    assert "engine_corpus_only" not in _script(reply)


@pytest.mark.parametrize("repo_value,param", [
    (None, "nonsense"),
    ("nonsense", None),
    (_ENGINE, "project_rag_first"),
])
def test_a_bad_value_is_an_error_reply_and_writes_nothing(repo, composed, repo_value, param):
    if repo_value:
        _set_repo(repo, repo_value)
    reply = _emit(repo, **({"code_lookup": param} if param else {}))

    assert "code_lookup" in reply["error"]
    assert composed == [] and not (repo / "scratch").exists()


def test_another_route_refuses_the_param(repo):
    reply = op_module._dispatch_emit({
        "ask": "build it", "target_root": str(repo), "session_id": "sess-research", "code_lookup": _ENGINE,
    })

    assert "research and pipeline routes only" in reply["error"]
    assert not (repo / "state").exists()


def test_another_route_with_only_the_repo_setting_says_it_was_not_applied(repo, monkeypatch):
    _set_repo(repo, _ENGINE)

    def body(params, repo_root=None, *, _writes, **kwargs):
        lookup, refusal = op_module._resolve_code_lookup(params, repo_root, None, routed=False)
        assert refusal is None and lookup.mode == _ENGINE
        _writes.code_lookup_unapplied = {"mode": lookup.mode, "applied": False, "reason": "r"}
        return {"path": "p"}

    monkeypatch.setattr(op_module, "_dispatch_emit_body", body)
    reply = op_module._dispatch_emit({"plan_path": "docs/p.md", "target_root": str(repo)})

    assert reply["code_lookup"] == {"mode": _ENGINE, "applied": False, "reason": "r"}


def test_the_skipped_belts_are_named_with_their_slot_and_reason(repo):
    from types import SimpleNamespace

    from coordinator_core.ops.dispatch_emit.code_lookup import CodeLookup

    belts = SimpleNamespace(pre=({"plugin": "a"},), end=({"plugin": "b"},))
    block = op_module._code_lookup_report(CodeLookup(_ENGINE, "f" * 40, "param"), repo, belts)

    assert [(b["provider"], b["slot"], b["status"]) for b in block["belts"]] == [
        ("a", "pre-planning", "skipped"), ("b", "end-of-run", "skipped")]
    assert all(b["reason"] for b in block["belts"])


@pytest.mark.parametrize("mode,gated", [(_ENGINE, False), ("", True)])
def test_the_close_gate_skips_only_an_engine_corpus_only_run(repo, monkeypatch, mode, gated):
    from coordinator_core.ops import research_close
    from coordinator_core.ops.dispatch_emit import stage_rag_gate_op

    called: list = []
    monkeypatch.setattr(stage_rag_gate_op, "_handler", lambda *a, **k: called.append(a) or {"verdict": "x"})
    research_close._rag_gate(repo, "run", "sess", code_lookup=mode)

    assert bool(called) is gated


@pytest.fixture
def unbelted(repo, monkeypatch):
    """`repo` as a UE repo with no plugin installed, so no belt slot has a provider."""
    from coordinator_core.ops.dispatch_emit import research_belts, ue_mandatory_belt

    (repo / "Game.uproject").write_text("{}", encoding="utf-8")
    for module in (research_belts, ue_mandatory_belt):
        monkeypatch.setattr(module, "installed_plugin_roots", lambda: [])
    return repo


@pytest.mark.parametrize("source", ["param", "repo"])
def test_a_ue_repo_with_no_belt_installed_emits_and_names_each_owed_slot_skipped(unbelted, source):
    if source == "repo":
        _set_repo(unbelted, _ENGINE)
    reply = _emit(
        unbelted, scout_questions=["What is X?"], **({"code_lookup": _ENGINE} if source == "param" else {}))

    assert reply.get("ok"), reply
    belts = reply["code_lookup"]["belts"]
    assert [(b["provider"], b["slot"], b["status"]) for b in belts] == [
        (None, "pre-planning", "skipped"), (None, "end-of-run", "skipped")]
    assert all(_ENGINE in b["reason"] for b in belts)


@pytest.mark.parametrize("extra", [{}, {"code_lookup": "project_rag_first"}])
def test_a_ue_repo_with_no_belt_installed_is_still_refused_without_the_mode(unbelted, composed, extra):
    reply = _emit(unbelted, **extra)

    assert "blocked for" in reply["error"]
    assert composed == [] and not (unbelted / "scratch").exists()


def test_the_repo_setting_does_not_lift_the_refusal_off_the_research_routes(unbelted):
    _set_repo(unbelted, _ENGINE)
    reply = op_module._dispatch_emit({"ask": "build it", "target_root": str(unbelted), "session_id": "sess-research"})

    assert "blocked for" in reply["error"]
    assert not (unbelted / "state").exists()


def test_a_bad_value_on_a_blocked_repo_names_the_value_and_writes_nothing(unbelted, composed):
    reply = _emit(unbelted, code_lookup="nonsense")

    assert "code_lookup" in reply["error"]
    assert composed == [] and not (unbelted / "scratch").exists()


def test_the_mode_does_not_lift_the_ue_research_routing_refusal(unbelted):
    from coordinator_core.ops.dispatch_emit.pipeline_contract import PipelineEmitRefused

    with pytest.raises(PipelineEmitRefused, match="cannot route"):
        _emit(unbelted, ask="Which Unreal movement APIs does this repo call?", code_lookup=_ENGINE)


def test_a_pipeline_emit_on_a_ue_repo_with_no_belt_installed_names_each_slot_skipped(unbelted):
    (unbelted / "brief.md").write_text("study X", encoding="utf-8")
    reply = op_module._dispatch_emit({
        "pipeline": "web", "brief": "brief.md", "target_root": str(unbelted), "session_id": "sess-research",
        "code_lookup": _ENGINE,
    })

    assert [(b["provider"], b["slot"]) for b in reply["code_lookup"]["belts"]] == [
        (None, "pre-planning"), (None, "end-of-run")]
