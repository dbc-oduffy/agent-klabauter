"""A raw ask matching a live or recently landed run in the same repo is refused with that run's id; a distinct ask mints."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.hooks import _engine_ask_gates as gates
from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.ops.dispatch_emit import live_run_index, run_token

ASK = "engine_ask.submit must refuse a near-duplicate of a live ask in coordinator_core/hooks/submit_engine_ask.py"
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


def _run_dir(root: Path, run_id: str, text: str, footprint: list | None = None) -> None:
    rd = root / "state" / "warp" / run_id
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "relayed-ask.md").write_text(text, encoding="utf-8")
    (rd / "run-stage.json").write_text('{"stage": "staged"}', encoding="utf-8")
    if footprint is not None:
        import json

        (rd / "manifest.json").write_text(json.dumps({"rows": [{"writes": footprint}]}), encoding="utf-8")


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


def _denied_id(env: dict) -> str:
    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny", env
    return hso[gates.EXISTING_RUN_KEY]


def test_ask_matching_a_live_run_returns_its_id_and_mints_nothing(repo) -> None:
    _live(repo)
    seen: list = []
    env = _submit(repo, {"ask": ASK.upper() + "  ", "source": "relayed"}, seen)
    assert _denied_id(env) == LIVE
    assert LIVE in env["hookSpecificOutput"]["permissionDecisionReason"]
    assert seen == []


def test_ask_matching_a_recently_landed_run_returns_its_id(repo) -> None:
    _landed(repo)
    seen: list = []
    env = _submit(repo, {"ask": ASK, "source": "relayed"}, seen)
    assert _denied_id(env) == LANDED
    assert seen == []


def test_reworded_ask_over_the_same_target_paths_is_a_near_duplicate(repo) -> None:
    _landed(repo)
    reworded = ASK.replace("must refuse", "must refuse or link") + " please"
    env = _submit(repo, {"ask": reworded, "source": "relayed"}, [])
    assert _denied_id(env) == LANDED


def test_submit_ask_door_names_the_existing_run(repo) -> None:
    _live(repo)
    reply = gates.submit_ask(ask=ASK, ask_source="relayed", session_id="s-new", caller="t", cwd=str(repo), evaluate=mod.evaluate)
    assert reply["refused"] == "gate-refused" and reply["existing_run_id"] == LIVE


def test_distinct_ask_still_mints(repo) -> None:
    _live(repo)
    _landed(repo)
    seen: list = []
    env = _submit(repo, {"ask": "remove the unused gadget cache from tools/gadget.py", "source": "relayed"}, seen)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert len(seen) == 1


def test_same_words_over_disjoint_declared_paths_still_mints(repo) -> None:
    _landed(repo, "tidy the module in pkg/a.py")
    seen: list = []
    env = _submit(repo, {"ask": "tidy the module in pkg/b.py", "source": "relayed"}, seen)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert len(seen) == 1


def test_fresh_flag_mints_beside_the_match(repo) -> None:
    _live(repo)
    seen: list = []
    env = _submit(repo, {"ask": ASK, "source": "relayed", "fresh": True}, seen)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert len(seen) == 1


def test_missing_index_and_receipts_deny_nothing(repo) -> None:
    seen: list = []
    env = _submit(repo, {"ask": ASK, "source": "relayed"}, seen)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert len(seen) == 1


def test_stalled_read_denies_nothing(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(repo)
    monkeypatch.setattr(mod, "_near_dup_candidates", lambda root: (_ for _ in ()).throw(OSError("stalled")))
    seen: list = []
    env = _submit(repo, {"ask": ASK, "source": "relayed"}, seen)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert len(seen) == 1


def test_halted_run_is_not_a_duplicate(repo) -> None:
    _live(repo)
    (repo / "state" / "warp" / LIVE / "halted.json").write_text('{"status": "halted"}', encoding="utf-8")
    seen: list = []
    env = _submit(repo, {"ask": ASK, "source": "relayed"}, seen)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"


def test_landed_run_whose_stage_reads_halted_is_not_a_duplicate(repo) -> None:
    _landed(repo)
    (repo / "state" / "warp" / LANDED / "run-stage.json").write_text('{"stage": "halted"}', encoding="utf-8")
    seen: list = []
    env = _submit(repo, {"ask": ASK, "source": "relayed"}, seen)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert len(seen) == 1


def test_staged_run_no_workflow_holds_is_not_a_duplicate(repo) -> None:
    _run_dir(repo, LIVE, ASK)
    live_run_index.add(repo, LIVE, 1.0)
    seen: list = []
    env = _submit(repo, {"ask": ASK, "source": "relayed"}, seen)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert len(seen) == 1


def test_landed_run_older_than_the_window_is_not_a_duplicate(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _landed(repo)
    monkeypatch.setattr(gates, "RECENT_LANDED_SECS", -1.0)
    seen: list = []
    env = _submit(repo, {"ask": ASK, "source": "relayed"}, seen)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert len(seen) == 1


def test_runs_beyond_the_candidate_cap_are_not_read(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(repo)
    monkeypatch.setattr(mod, "_NEAR_DUP_MAX_RUNS", 0)
    seen: list = []
    env = _submit(repo, {"ask": ASK, "source": "relayed"}, seen)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert len(seen) == 1


def test_near_text_just_under_the_threshold_over_the_same_paths_mints(repo) -> None:
    _landed(repo)
    drifted = ASK + " alongside widget gadget sprocket flange bracket"
    assert gates._jaccard(gates.ask_paths(ASK), gates.ask_paths(drifted)) == 1.0
    from coordinator_core.ops.dispatch_emit.extant_work import _tokens

    a, b = _tokens(ASK), _tokens(drifted)
    assert len(a & b) / len(a | b) < gates.NEAR_TEXT_MIN
    seen: list = []
    env = _submit(repo, {"ask": drifted, "source": "relayed"}, seen)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert len(seen) == 1


def test_near_text_over_paths_just_under_the_path_threshold_mints() -> None:
    cand = "refactor the shared helper module in pkg/a.py pkg/b.py pkg/c.py"
    own = "refactor the shared helper module in pkg/a.py pkg/d.py pkg/e.py pkg/f.py"
    paths, cand_paths = gates.ask_paths(own), gates.ask_paths(cand)
    assert gates._jaccard(paths, cand_paths) < gates.NEAR_PATHS_MIN
    assert gates.near_duplicate(own, paths, [("r1", cand, cand_paths)]) is None


def test_briefed_ask_needs_overlapping_paths_for_an_equal_text_match() -> None:
    text = "tidy the shared helper module"
    cand_paths = gates.ask_paths("tidy the shared helper module in pkg/a.py")
    cands = [("r1", text, cand_paths)]
    assert gates.near_duplicate(text, frozenset(), cands, paths_required=False) == "r1"
    assert gates.near_duplicate(text, frozenset(), cands, paths_required=True) is None
    own = frozenset({"pkg/a.py"})
    assert gates.near_duplicate(text, own, cands, paths_required=True) == "r1"
