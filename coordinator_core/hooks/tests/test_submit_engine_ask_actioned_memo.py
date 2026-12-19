"""A submission whose context names a cross-repo memo, open or actioned, proceeds with no memo advice; the hook never opens it."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod


def _memo(root: Path, folder: str, name: str, status: str, extra: str = "") -> str:
    d = root / "state" / "cross-repo" / folder
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(f'---\ntitle: "t"\nstatus: {status}\n{extra}---\n\nbody\n', encoding="utf-8")
    return f"state/cross-repo/{folder}/{name}"


def _payload(root: Path, args: dict) -> dict:
    return {
        "tool_name": "Workflow",
        "cwd": str(root),
        "session_id": "s1",
        "tool_input": {"name": mod.SUBMIT_WORKFLOW_NAME, "args": args},
    }


def _emit(params: dict, root: Path) -> dict:
    return {"path": str(root / "run.js"), "run_id": "r1", "fire_args": {}}


def _text(env: dict) -> str:
    hso = env["hookSpecificOutput"]
    return f"{hso.get('permissionDecisionReason', '')} {hso.get('additionalContext', '')} {env}"


@pytest.fixture
def repo(tmp_path):
    (tmp_path / ".git").mkdir()
    return tmp_path


@pytest.mark.parametrize("folder, status", [("inbox", "open"), ("inbox", "actioned"), ("inbox", "closed"), ("archive", "closed")])
def test_a_context_memo_submits_with_no_memo_advice(repo, folder, status):
    rel = _memo(repo, folder, "m1.md", status, "actioned_commit: abc1234def\n")
    env = mod.evaluate(_payload(repo, {"ask": "do it", "source": "relayed", "context": rel}), emit=_emit)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert "Advisory: context memo" not in _text(env) and "m1.md is" not in _text(env)


def test_a_one_element_asks_item_with_an_actioned_memo_submits_with_no_memo_advice(repo):
    done = _memo(repo, "inbox", "done.md", "actioned")
    env = mod.evaluate(_payload(repo, {"asks": [{"ask": "b", "context": done}], "source": "relayed"}), emit=_emit)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert "done.md is" not in _text(env) and "Advisory: context memo" not in _text(env)


def test_the_hook_does_not_open_a_context_memo(repo, monkeypatch):
    rel = _memo(repo, "inbox", "closed.md", "closed")
    memo = (repo / rel).resolve()
    opened: list[str] = []
    real_open = open

    def watching_open(file, *a, **k):
        if Path(str(file)).resolve() == memo:
            opened.append(str(file))
        return real_open(file, *a, **k)

    monkeypatch.setattr("builtins.open", watching_open)
    real_read_text = Path.read_text

    def watching_read_text(self, *a, **k):
        if self.resolve() == memo:
            opened.append(str(self))
        return real_read_text(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", watching_read_text)
    env = mod.evaluate(_payload(repo, {"ask": "x", "source": "relayed", "context": rel}), emit=_emit)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert opened == []


@pytest.mark.parametrize("symbol", ["_resolved_memos", "_memo_commit", "_existing_research", "_slug_terms"])
def test_the_deleted_advice_helpers_stay_deleted(symbol):
    assert not hasattr(mod, symbol)
