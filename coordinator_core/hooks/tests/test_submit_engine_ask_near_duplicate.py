"""An exact resend of a live ask answers with the holder's run id; a reworded ask mints, and no other run's ask text is read."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.hooks import _engine_ask_gates as gates
from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.ops.dispatch_emit import live_run_index, run_token

ASK = "engine_ask.submit must answer an exact resend of a live ask in coordinator_core/hooks/submit_engine_ask.py"
LIVE = "ask-20261201T100000-aaaaaa"
LANDED = "ask-20261201T090000-bbbbbb"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID", "CLAUDE_CODE_CONTAINER_ID",
                 "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PLUGIN_ROOT", "DELIVERABLE_ID"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "repo"
    (root / "state" / "sizings").mkdir(parents=True)
    git = root / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs").mkdir()
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    return root


def _run_dir(root: Path, run_id: str, text: str) -> None:
    rd = root / "state" / "warp" / run_id
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "relayed-ask.md").write_text(text, encoding="utf-8")
    (rd / "run-stage.json").write_text('{"stage": "staged"}', encoding="utf-8")


def _live(root: Path, text: str = ASK) -> None:
    _run_dir(root, LIVE, text)
    live_run_index.add(root, LIVE, 1.0)
    run_token.mint(root, LIVE, str(root / "scratch" / "live.workflow.mjs"), session_id="s0")


def _landed(root: Path, text: str = ASK) -> None:
    _run_dir(root, LANDED, text)
    run_token.mint(root, LANDED, str(root / "scratch" / "x.workflow.mjs"), session_id="s0")
    run_token.consume(root, LANDED, landed={"sha": "abc", "rows": [], "paths": []})


def _submit(root: Path, args: dict, seen: list) -> dict:
    def emit(params: dict, r: Path) -> dict:
        seen.append(params)
        return {"path": str(root / "run.js"), "run_id": "ask-20261201T110000-cccccc", "fire_args": {}}

    return mod.evaluate(
        {"tool_name": "Workflow", "cwd": str(root), "session_id": "s-new",
         "tool_input": {"name": mod.SUBMIT_WORKFLOW_NAME, "args": args}},
        emit=emit,
    )


def test_an_exact_resend_of_a_live_ask_is_left_to_the_emit_op_to_answer(repo) -> None:
    _live(repo)
    seen: list = []
    env = _submit(repo, {"ask": ASK, "source": "relayed"}, seen)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert len(seen) == 1


def test_a_reworded_ask_over_the_same_paths_mints(repo) -> None:
    _live(repo)
    seen: list = []
    env = _submit(repo, {"ask": ASK.replace("must answer", "must answer or link") + " please", "source": "relayed"}, seen)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert len(seen) == 1


def test_the_same_words_after_the_first_run_landed_mint(repo) -> None:
    _landed(repo)
    seen: list = []
    env = _submit(repo, {"ask": ASK, "source": "relayed"}, seen)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert len(seen) == 1


def test_no_run_dir_of_another_ask_is_read(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(repo)
    _landed(repo)
    opened: list[str] = []
    real_open = open

    def spy(file, *a, **k):
        if "relayed-ask.md" in str(file) and (LIVE in str(file) or LANDED in str(file)):
            opened.append(str(file))
        return real_open(file, *a, **k)

    monkeypatch.setattr("builtins.open", spy)
    seen: list = []
    _submit(repo, {"ask": "remove the unused gadget cache from tools/gadget.py", "source": "relayed"}, seen)
    assert opened == []
    assert len(seen) == 1


def test_the_near_duplicate_denial_is_gone() -> None:
    assert not hasattr(mod, "_near_dup_candidates") and not hasattr(mod, "_near_duplicate_run")
    assert not hasattr(gates, "near_duplicate") and not hasattr(gates, "EXISTING_RUN_KEY")
