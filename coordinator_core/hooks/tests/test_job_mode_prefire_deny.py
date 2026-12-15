"""Pre-fire deny: an EM main thread (any mode or entrypoint) that never fired an engine-ask is refused
product writes (Edit door op, shell write), each with the one-line engine-ask remedy, while an Agent
spawn is admitted with an occasional engine-ask nag; a fire, a subagent, a non-product path and a hand-work admission
lift it. Driven through the registered op handlers and the Bash write guard."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from coordinator_core import launch_records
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
    agent_guard._PREFIRE_SPAWNS.clear()
    return root


def _fire(root: Path) -> None:
    path = launch_records.record_path(fl._tmpdir(), SID, "t1")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"run_id": "wf_8fd4e9da-2d4", "scriptPath": (root / "scratch/warp/run-1.workflow.mjs").as_posix()}, fh)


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


def _denied(result) -> bool:
    return ((result or {}).get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"


def _reason(result) -> str:
    return ((result or {}).get("hookSpecificOutput") or {}).get("permissionDecisionReason", "") or ""


def test_job_mode_before_fire_refuses_edit_with_one_line_remedy(repo: Path) -> None:
    out = door._handler(_edit(repo))
    assert _denied(out)
    reason = _reason(out)
    assert 'Workflow({name: "coordinator:engine-ask", args: {ask: "<the PM ask verbatim>"}})' in reason
    assert reason.count("coordinator:engine-ask") == 1


def _context(result) -> str:
    return ((result or {}).get("hookSpecificOutput") or {}).get("additionalContext", "") or ""


def test_job_mode_before_fire_agent_spawn_is_admitted_with_an_occasional_nag(repo: Path) -> None:
    outs = [agent_guard._handler(_spawn(repo)) for _ in range(agent_guard.NAG_EVERY * 2)]
    assert not any(_denied(o) for o in outs)
    nagged = [i for i, o in enumerate(outs) if "coordinator:engine-ask" in _context(o)]
    assert nagged == [0, agent_guard.NAG_EVERY]


def test_after_a_fire_spawn_carries_no_nag(repo: Path) -> None:
    _fire(repo)
    assert "coordinator:engine-ask" not in _context(agent_guard._handler(_spawn(repo)))


def test_after_a_fire_agent_spawn_is_allowed(repo: Path) -> None:
    _fire(repo)
    assert not _denied(agent_guard._handler(_spawn(repo)))


def test_after_a_fire_edit_is_not_refused_by_the_prefire_deny(repo: Path) -> None:
    _fire(repo)
    assert pf.prefire_write_deny(_edit(repo)) is None


def test_cli_session_without_job_mode_is_refused_pre_fire(repo: Path) -> None:
    assert _denied(door._handler(_edit(repo, env=None, **CLI)))
    assert not _denied(agent_guard._handler(_spawn(repo, env=None, **CLI)))
    assert _denied(door._handler(_edit(repo, env={"COORDINATOR_JOB_MODE": "interactive"}, **CLI)))


def test_cli_session_with_pm_hand_work_turn_or_after_fire_is_allowed(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pf, "pm_directed_hand_work", lambda *a, **k: True)
    assert not _denied(door._handler(_edit(repo, env=None, **CLI)))
    assert not _denied(agent_guard._handler(_spawn(repo, env=None, **CLI)))
    monkeypatch.setattr(pf, "pm_directed_hand_work", lambda *a, **k: False)
    _fire(repo)
    assert not _denied(agent_guard._handler(_spawn(repo, env=None, **CLI)))


def test_scratch_state_and_local_paths_stay_writable(repo: Path) -> None:
    for rel in ("scratch/note.txt", "state/x.yaml", ".coordinator-local/y.json"):
        assert not _denied(door._handler(_edit(repo, rel))), rel


def test_subagent_payload_is_not_gated(repo: Path) -> None:
    assert not _denied(door._handler(_edit(repo, agent_id="a1")))
    assert not _denied(agent_guard._handler(_spawn(repo, agent_id="a1")))


def test_pm_directed_hand_work_and_terminal_recovery_admit(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pf, "pm_directed_hand_work", lambda *a, **k: True)
    assert not _denied(door._handler(_edit(repo)))
    assert not _denied(agent_guard._handler(_spawn(repo)))
    monkeypatch.setattr(pf, "pm_directed_hand_work", lambda *a, **k: False)
    monkeypatch.setattr(pf, "terminal_recovery_authorized", lambda *a, **k: True)
    assert not _denied(door._handler(_edit(repo)))


def test_shell_product_write_refused_before_fire_and_reads_pass(repo: Path) -> None:
    payload = {"cwd": str(repo), "env": JOB_ENV}
    record = shell_guard.check(f"sed -i 's/a/b/' {PRODUCT}", SID, str(repo), payload)
    assert record is not None
    assert "coordinator:engine-ask" in str(record)
    assert shell_guard.check("echo hi > scratch/n.txt", SID, str(repo), payload) is None
    assert shell_guard.check(f"cat {PRODUCT} | grep a", SID, str(repo), payload) is None
    assert shell_guard.check("git commit -m x", SID, str(repo), payload) is None


def test_shell_product_write_refused_without_job_mode_and_allowed_after_fire(repo: Path) -> None:
    cmd = f"sed -i 's/a/b/' {PRODUCT}"
    assert shell_guard.check(cmd, SID, str(repo), {"cwd": str(repo), **CLI}) is not None
    _fire(repo)
    assert shell_guard.check(cmd, SID, str(repo), {"cwd": str(repo), "env": JOB_ENV}) is None
