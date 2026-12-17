"""E2E: a blocker run's consume refires its stage-wait waiter into the spool, and one idle tick (no request) mints the waiter's resume run."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.ops.dispatch_emit import run_token, stage_wait, unlanded_ask
from coordinator_core.warm import breadcrumb, idle, lifecycle, server

SCRIPT = "scratch/warp/x.mjs"
SIZING = "state/sizings/x.yaml"
OWNER = "owner-session"


class _FakeVersionState:
    server_sha = "deadbeef"

    def is_skewed(self, client_token: str) -> bool:
        return False

    def is_token_skewed(self, client_token: str) -> bool:
        return False


class _StubEvaluate:
    """Stands in for the submit hook: allows the resume refire and names the resume run it minted."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.payloads: list = []

    def __call__(self, payload: dict) -> dict:
        self.payloads.append(payload)
        run_id = payload["tool_input"]["args"]["resume_run_id"]
        folder = self.root / "scratch" / "warp" / run_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "submission.json").write_text(
            json.dumps({"run_id": run_id, "session_id": payload["session_id"], "tool_use_id": payload["tool_use_id"]}),
            encoding="utf-8",
        )
        return {
            "hookSpecificOutput": {
                "permissionDecision": "allow",
                "updatedInput": {"scriptPath": "x"},
                "permissionDecisionReason": f"Submitted to the engine as run {run_id}.",
            }
        }


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from coordinator_core.warm import recovery_roots

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    path = tmp_path / "served"
    (path / ".git").mkdir(parents=True)
    (path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
    monkeypatch.setattr(recovery_roots, "registered_roots", lambda: frozenset({path}))
    (path / SIZING).parent.mkdir(parents=True)
    (path / SIZING).write_text("id: x\n", encoding="utf-8")
    return path



@pytest.fixture
def bridge(monkeypatch: pytest.MonkeyPatch) -> list:
    sent: list = []
    monkeypatch.setattr(unlanded_ask, "_wake", lambda target, entry: sent.append((target, entry)) or True)
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda root: [])
    return sent


@pytest.fixture
def evaluate(repo: Path, monkeypatch: pytest.MonkeyPatch) -> _StubEvaluate:
    stub = _StubEvaluate(repo)
    real_run = drain.run
    monkeypatch.setattr(drain, "run", lambda root, **kwargs: real_run(root, evaluate=stub, **kwargs))
    monkeypatch.setattr(server, "_prepare_fire_owners", lambda root: None)
    monkeypatch.setattr(server, "_spawn_background", lambda fn, *a: fn(*a))
    return stub


@pytest.fixture
def ctx(tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch):
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()
    monkeypatch.setattr(idle, "should_demote", lambda **kwargs: False)
    monkeypatch.setattr(idle, "demote_if_idle", lambda **kwargs: None)
    monkeypatch.setattr(breadcrumb, "svc_dir", lambda root=None: tmp_path / "svc")
    monkeypatch.setattr(server._ServerContext, "served_repos", lambda self: [repo])
    monkeypatch.setattr(drain, "held_tick", lambda repos, kick: False)
    yield server._ServerContext(name="pipe-e2e", sid="sid-e2e", version_state=_FakeVersionState(), engine_root=tmp_path)
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()


def _pending(repo: Path) -> list:
    spool = Path(record.spool_dir(str(repo)))
    return sorted(p.name for p in spool.iterdir() if p.name.endswith(record.PENDING_SUFFIX)) if spool.is_dir() else []


def _minted(repo: Path) -> list:
    spool = Path(record.spool_dir(str(repo)))
    return sorted(p.name for p in spool.iterdir() if p.name.endswith(record.MINTED_SUFFIX)) if spool.is_dir() else []


def test_consuming_the_blocker_then_one_idle_tick_mints_the_waiters_resume_run(repo, bridge, evaluate, ctx) -> None:
    run_token.mint(repo, "blocker", SCRIPT)
    run_token.mint(repo, "waiter", SCRIPT)
    stage_wait.park(repo, "waiter", ["blocker"], [], session_id=OWNER, sizing_rel=SIZING)

    run_token.consume(repo, "blocker")

    assert len(_pending(repo)) == 1 and _minted(repo) == []
    assert [target for target, _ in bridge] == [OWNER]
    assert "waiter" in bridge[0][1]["line"]
    assert evaluate.payloads == []

    ctx._idle_tick()

    assert _pending(repo) == [] and len(_minted(repo)) == 1
    assert len(evaluate.payloads) == 1
    args = evaluate.payloads[0]["tool_input"]["args"]
    assert args["resume_run_id"] == "waiter" and args["sizing"] == SIZING
    minted = Path(record.spool_dir(str(repo))) / _minted(repo)[0]
    assert "waiter" in minted.read_text(encoding="utf-8", errors="replace")
    assert len(bridge) == 1

    ctx._idle_tick()
    assert len(evaluate.payloads) == 1


def test_no_idle_tick_leaves_the_refire_pending_and_mints_nothing(repo, bridge, evaluate) -> None:
    run_token.mint(repo, "blocker", SCRIPT)
    run_token.mint(repo, "waiter", SCRIPT)
    stage_wait.park(repo, "waiter", ["blocker"], [], session_id=OWNER, sizing_rel=SIZING)

    run_token.consume(repo, "blocker")

    assert len(_pending(repo)) == 1 and evaluate.payloads == []
