"""dispatch.ask_gate queues example-retrieval-repo's refresh for a stale index when it binds a run, and never waits on it."""

from __future__ import annotations

import pytest

import coordinator_core._settings_home as settings_home_mod
from coordinator_core.ops import rag_freshness
from coordinator_core.ops.dispatch_emit import ask_gate
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_stamps_plan_phase import (  # noqa: F401
    REL,
    RUN,
    _minted_run,
    repo,
)

REMEDY = ["project-rag", "refresh"]


@pytest.fixture
def spawned(repo, monkeypatch: pytest.MonkeyPatch, tmp_path_factory) -> list:
    """Real `freshness_precondition` and `queue_refresh`; the verdict, the detached spawn and the marker home are stubbed."""
    home = tmp_path_factory.mktemp("settings-home")
    monkeypatch.setattr(settings_home_mod, "settings_home", lambda: home)
    calls: list = []
    monkeypatch.setattr(rag_freshness, "default_spawn_fn", lambda argv, cwd: calls.append((list(argv), cwd)))
    monkeypatch.setattr(
        rag_freshness, "default_verdict_fn",
        lambda repo_root, **kw: rag_freshness.FreshnessVerdict(state="stale", remedy=REMEDY, source="stub"),
    )
    return calls


def _gate(repo, monkeypatch: pytest.MonkeyPatch, *, armed: bool = True) -> dict:
    """Pytest re-sets PYTEST_CURRENT_TEST at the start of the call phase, so the opt-outs clear in the body."""
    _minted_run(repo)
    if armed:
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        monkeypatch.delenv(ask_gate._INDEX_REFRESH_OPT_OUT_ENV, raising=False)
    return ask_gate._handler({"sizing_path": REL, "run_id": RUN}, repo_root=repo)


def test_stale_with_no_live_marker_launches_one_refresh_for_the_root(repo, spawned, monkeypatch) -> None:
    out = _gate(repo, monkeypatch)
    assert out["halt"] is None
    assert spawned == [(REMEDY, str(repo))]


def test_a_refire_under_a_live_marker_launches_none(repo, spawned, monkeypatch) -> None:
    _gate(repo, monkeypatch)
    ask_gate._handler({"sizing_path": REL, "run_id": RUN}, repo_root=repo)
    assert len(spawned) == 1


def test_a_fresh_index_launches_none(repo, spawned, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        rag_freshness, "default_verdict_fn",
        lambda repo_root, **kw: rag_freshness.FreshnessVerdict(state="fresh", source="stub"),
    )
    _gate(repo, monkeypatch)
    assert spawned == []


def test_the_precondition_is_called_once_with_the_root(repo, spawned, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list = []
    monkeypatch.setattr(rag_freshness, "freshness_precondition", lambda root, **kw: seen.append(root) or {})
    _gate(repo, monkeypatch)
    assert seen == [str(repo)]


def test_a_raising_precondition_leaves_the_reply_unchanged(repo, spawned, monkeypatch: pytest.MonkeyPatch) -> None:
    baseline = _gate(repo, monkeypatch)
    spawned.clear()

    def boom(root, **kw):
        raise RuntimeError("freshness blew up")

    monkeypatch.setattr(rag_freshness, "freshness_precondition", boom)
    out = ask_gate._handler({"sizing_path": REL, "run_id": RUN}, repo_root=repo)
    assert out["halt"] == baseline["halt"] and out["arm"] == baseline["arm"]


def test_a_refused_bind_calls_nothing(repo, spawned, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask_gate, "_bind_run", lambda *a, **k: "requirements: refused")
    out = _gate(repo, monkeypatch)
    assert out["halt"]["kind"] == "refusal"
    assert spawned == []


def test_a_call_without_a_run_id_calls_nothing(repo, spawned, monkeypatch) -> None:
    _minted_run(repo)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv(ask_gate._INDEX_REFRESH_OPT_OUT_ENV, raising=False)
    ask_gate._handler({"sizing_path": REL}, repo_root=repo)
    assert spawned == []


def test_the_opt_out_env_launches_nothing(repo, spawned, monkeypatch: pytest.MonkeyPatch) -> None:
    _minted_run(repo)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv(ask_gate._INDEX_REFRESH_OPT_OUT_ENV, "0")
    ask_gate._handler({"sizing_path": REL, "run_id": RUN}, repo_root=repo)
    assert spawned == []


def test_running_under_pytest_launches_nothing(repo, spawned, monkeypatch: pytest.MonkeyPatch) -> None:
    _gate(repo, monkeypatch, armed=False)
    assert spawned == []


def test_a_cold_cache_gate_makes_exactly_one_detached_verdict_spawn(repo, monkeypatch, tmp_path_factory) -> None:
    """Real `default_verdict_fn` and marker; only the detached spawn is stubbed, so the production spawn count is pinned."""
    from types import SimpleNamespace

    from coordinator_core.install import rag_fleet_registration as reg

    home = tmp_path_factory.mktemp("settings-home")
    monkeypatch.setattr(settings_home_mod, "settings_home", lambda: home)
    monkeypatch.setattr(reg, "detect_example_retrieval_repo", lambda: SimpleNamespace(root=home, interpreter="py"))
    monkeypatch.setattr(rag_freshness, "_slugs_for", lambda root: ["slug"])
    verdict_spawns: list = []
    monkeypatch.setattr(rag_freshness, "default_verdict_spawn_fn", lambda argv, cwd: verdict_spawns.append((list(argv), cwd)))
    monkeypatch.setattr(rag_freshness, "default_spawn_fn", lambda argv, cwd: pytest.fail("remedy spawned on a cold cache"))
    _gate(repo, monkeypatch)
    ask_gate._handler({"sizing_path": REL, "run_id": RUN}, repo_root=repo)
    assert len(verdict_spawns) == 1
    assert verdict_spawns[0][0][1:5] == ["-P", "-m", "coordinator_core.ops.rag_freshness", "--fetch"]
    assert verdict_spawns[0][1] == str(repo)
