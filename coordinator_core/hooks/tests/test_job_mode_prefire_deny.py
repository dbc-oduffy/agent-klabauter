"""Before any engine run is fired, a product Edit, an Agent spawn and a shell product write draw
nothing in any mode. Driven through the registered op handlers and the Bash write guard."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from coordinator_core.bash_guards import guard_em_post_fire_shell_write as shell_guard
from coordinator_core.hooks import _em_post_fire as pf
from coordinator_core.hooks import flag_em_poll_in_flight as fl
from coordinator_core.hooks import guard_agent_route_admission as agent_guard
from coordinator_core.hooks import preuse_write_dispatch as door
from coordinator_core.session import em_turn_count as etc

SID = "sess-job-prefire"
JOB_ENV = {"COORDINATOR_JOB_MODE": "1"}
CLI = {"entrypoint": "cli"}
PRODUCT = "calc.py"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    sys_tmp = tmp_path / "sys-tmp"
    sys_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(sys_tmp))
    monkeypatch.delenv("COORDINATOR_JOB_MODE", raising=False)
    from coordinator_core.hooks import _em_write_budget as leaf

    monkeypatch.setattr(leaf, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    for top in ("scratch", "state", ".coordinator-local"):
        (root / top).mkdir()
    launches = tmp_path / "launches"
    launches.mkdir()
    monkeypatch.setattr(fl, "_tmpdir", lambda: str(launches))
    monkeypatch.setattr(etc, "read_state", lambda *a, **k: {})
    monkeypatch.setattr(pf, "pm_directed_hand_work", lambda *a, **k: False)
    monkeypatch.setattr(pf, "terminal_recovery_authorized", lambda *a, **k: False)
    pf._VERDICTS.clear()
    pf._LANDED.clear()
    return root


def _edit(root: Path, rel: str = PRODUCT, env: dict | None = JOB_ENV, **extra) -> dict:
    payload = {
        "tool_name": "Edit",
        "session_id": SID,
        "cwd": str(root),
        "tool_input": {"file_path": str(root / rel), "old_string": "a = 1\n", "new_string": "a = 2\n"},
        **extra,
    }
    if env is not None:
        payload["env"] = env
    return payload


def _spawn(root: Path, env: dict | None = JOB_ENV, **extra) -> dict:
    payload = {
        "tool_name": "Agent",
        "session_id": SID,
        "cwd": str(root),
        "tool_input": {"subagent_type": "Explore", "prompt": "find where calc.py is wired"},
        **extra,
    }
    if env is not None:
        payload["env"] = env
    return payload


MODES = [(JOB_ENV, {}), (None, CLI), ({"COORDINATOR_JOB_MODE": "interactive"}, CLI)]


@pytest.mark.parametrize("env,extra", MODES)
def test_unfired_edit_and_spawn_draw_nothing(repo: Path, env, extra) -> None:
    out = str(door._handler(_edit(repo, env=env, **extra)))
    assert "engine-ask" not in out and "'permissionDecision': 'deny'" not in out
    for _ in range(12):
        assert not agent_guard._handler(_spawn(repo, env=env, **extra))


@pytest.mark.parametrize("env,extra", MODES)
def test_unfired_shell_product_write_draws_nothing(repo: Path, env, extra) -> None:
    payload = {"cwd": str(repo), **extra}
    if env is not None:
        payload["env"] = env
    assert shell_guard.check(f"sed -i 's/a/b/' {PRODUCT}", SID, str(repo), payload) is None
