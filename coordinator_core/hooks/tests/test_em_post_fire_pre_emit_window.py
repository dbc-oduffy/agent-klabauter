"""`block-em-post-fire-product-write` covers the window between an engine-ask launch and its emit: a
session whose only launch evidence is a deferred-emit carry script (`scratch/warp/defer-<hex12>`),
or a minted run with no manifest, owns every repo product path until the run lands or halts.
Driven through the write door op `hooks.preuse_write_dispatch` and the Bash dispatch."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from coordinator_core import launch_records, machine_profile
from coordinator_core.bash_guards import dispatch
from coordinator_core.hooks import _em_post_fire as pf
from coordinator_core.hooks import _em_write_budget as leaf
from coordinator_core.hooks import flag_em_poll_in_flight as fl
from coordinator_core.hooks import nudge_em_code_dispatch as mod
from coordinator_core.hooks import preuse_write_dispatch as door
from coordinator_core.session import em_turn_count as etc

SID = "sess-pre-emit"
CARRY = "defer-ad238cf07cbc"
PRODUCT = "calc.py"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    sys_tmp = tmp_path / "sys-tmp"
    sys_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(sys_tmp))
    for target in (mod, leaf):
        monkeypatch.setattr(target, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "scratch" / "warp").mkdir(parents=True)
    (root / "state").mkdir()
    launches = tmp_path / "launches"
    launches.mkdir()
    monkeypatch.setattr(fl, "_tmpdir", lambda: str(launches))
    monkeypatch.setattr(etc, "read_state", lambda *a, **k: {})
    monkeypatch.setattr(pf, "pm_directed_hand_work", lambda *a, **k: False)
    monkeypatch.setattr(pf, "terminal_recovery_authorized", lambda *a, **k: False)
    pf._VERDICTS.clear()
    pf._LANDED.clear()
    return root


def _launch(root: Path, script: str) -> None:
    path = launch_records.record_path(fl._tmpdir(), SID, "t1")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"run_id": "wf_8fd4e9da-2d4", "scriptPath": (root / script).as_posix()}, fh)


def _launch_carry(root: Path) -> None:
    _launch(root, f"scratch/warp/{CARRY}.workflow.mjs")


def _mark(root: Path, run_id: str, status: str) -> None:
    run_dir = root / "state" / "warp" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "halted.json").write_text(json.dumps({"status": status}), encoding="utf-8")
    pf._VERDICTS.clear()


def _edit(root: Path, rel: str) -> dict:
    return {
        "tool_name": "Edit",
        "session_id": SID,
        "cwd": str(root),
        "tool_input": {"file_path": str(root / rel), "old_string": "a = 1\n", "new_string": "a = f(1)\n"},
    }


def _door_advised(root: Path, rel: str = PRODUCT) -> bool:
    hso = (door._handler(_edit(root, rel)) or {}).get("hookSpecificOutput") or {}
    assert hso.get("permissionDecision") != "deny"
    return pf._POST_FIRE_DENY in hso.get("additionalContext", "")


def _door_flagged(root: Path, rel: str) -> bool:
    """True when the post-fire guard records a fire; its text shows only once per session."""
    fires: list[str] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(machine_profile, "_record_log", lambda name, sid, cwd: fires.append(name))
        door._handler(_edit(root, rel))
    return pf.GUARD_NAME in fires


def _shell_flagged(root: Path, cmd: str) -> bool:
    """True when the post-fire guard records a fire for `cmd`; the shell chain never denies it."""
    fires: list[str] = []
    raw = json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}, "session_id": SID, "cwd": str(root)})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(machine_profile, "_record_log", lambda name, sid, cwd: fires.append(name))
        out = dispatch.evaluate_payload_json(raw)
    assert ((out or {}).get("hookSpecificOutput") or {}).get("permissionDecision") != "deny"
    return pf.GUARD_NAME in fires


def test_edit_right_after_launch_before_any_emit_record_is_advised(repo) -> None:
    _launch_carry(repo)
    assert pf.live_run_ids(SID, str(repo)) == []
    assert pf._live_launches(SID, str(repo)) == ([], [CARRY])
    assert _door_advised(repo) is True


def test_edit_after_the_run_halts_is_allowed(repo) -> None:
    _launch_carry(repo)
    assert _door_advised(repo) is True
    _mark(repo, CARRY, "halted")
    assert _door_advised(repo) is False


def test_edit_after_the_run_lands_is_allowed(repo) -> None:
    _launch_carry(repo)
    assert _door_advised(repo) is True
    _mark(repo, CARRY, "landed")
    assert _door_advised(repo) is False


@pytest.mark.parametrize("status", ["landed", "halted"])
def test_edit_after_the_emitted_run_ends_is_allowed(repo, monkeypatch: pytest.MonkeyPatch, status) -> None:
    _launch_carry(repo)
    assert _door_advised(repo) is True
    monkeypatch.setattr(etc, "read_state", lambda *a, **k: {"last_engine_run_id": "ask-20261211T055842-48ad34"})
    _mark(repo, "ask-20261211T055842-48ad34", status)
    assert _door_advised(repo) is False


def test_shell_write_right_after_launch_is_flagged_and_quiet_after_halt(repo) -> None:
    _launch_carry(repo)
    assert _shell_flagged(repo, f"echo x > {PRODUCT}") is True
    _mark(repo, CARRY, "halted")
    assert _shell_flagged(repo, f"echo x > {PRODUCT}") is False


def test_session_without_a_launch_is_not_advised(repo) -> None:
    assert _door_advised(repo) is False
    assert _shell_flagged(repo, f"echo x > {PRODUCT}") is False


def test_reads_are_not_flagged_in_the_window(repo) -> None:
    _launch_carry(repo)
    assert _shell_flagged(repo, f"cat {PRODUCT}") is False


@pytest.mark.parametrize("rel", ["scratch/notes.py", "scratch/warp/x.py", ".coordinator-local/x.py", "state/x.py"])
def test_scratch_and_local_paths_stay_admitted_in_the_window(repo, rel) -> None:
    _launch_carry(repo)
    assert _door_advised(repo, rel) is False


def test_terminal_engine_failure_recovery_stays_admitted_in_the_window(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _launch_carry(repo)
    assert _door_advised(repo) is True
    monkeypatch.setattr(pf, "terminal_recovery_authorized", lambda *a, **k: True)
    assert _door_advised(repo) is False
    assert _shell_flagged(repo, f"echo x > {PRODUCT}") is False


def test_pm_turn_directing_hand_work_stays_admitted_in_the_window(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _launch_carry(repo)
    assert _door_advised(repo) is True
    monkeypatch.setattr(pf, "pm_directed_hand_work", lambda *a, **k: True)
    assert _door_advised(repo) is False
    assert _shell_flagged(repo, f"echo x > {PRODUCT}") is False


def test_minted_run_with_no_manifest_owns_product_paths_until_it_emits(repo) -> None:
    run_dir = repo / "state" / "warp" / "ask-20261211T055842-48ad34"
    run_dir.mkdir(parents=True)
    _launch(repo, "scratch/warp/ask-20261211T055842-48ad34.workflow.mjs")
    assert pf.live_run_ids(SID, str(repo)) == ["ask-20261211T055842-48ad34"]
    assert _door_advised(repo) is True
    (run_dir / "manifest.json").write_text(
        json.dumps({"rows": [{"id": "C1", "writes": ["other.py"]}], "doc_writes": []}), encoding="utf-8")
    pf._VERDICTS.clear()
    assert _door_advised(repo) is False
    assert _door_flagged(repo, "other.py") is True


def test_an_emitted_live_run_owns_only_what_it_declares(repo) -> None:
    run_dir = repo / "state" / "warp" / "run-1"
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(
        json.dumps({"rows": [{"id": "C1", "writes": ["owned.py"]}], "doc_writes": []}), encoding="utf-8")
    _launch(repo, "scratch/warp/run-1.workflow.mjs")
    assert _door_advised(repo, "owned.py") is True
    assert _door_advised(repo, PRODUCT) is False


def test_a_carry_beside_a_real_live_run_defers_to_the_real_runs_declarations(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir = repo / "state" / "warp" / "run-1"
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(
        json.dumps({"rows": [{"id": "C1", "writes": ["owned.py"]}], "doc_writes": []}), encoding="utf-8")
    _launch_carry(repo)
    monkeypatch.setattr(pf, "_native_run_ids", lambda sid, root: ["run-1"])
    assert pf.live_run_ids(SID, str(repo)) == ["run-1"]
    assert pf._live_launches(SID, str(repo)) == (["run-1"], [CARRY])
    assert _door_advised(repo, "owned.py") is True
    assert _door_advised(repo, PRODUCT) is False


def test_a_prior_run_that_ended_before_the_carry_launched_does_not_open_the_window(
    repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    prior = "ask-20261211T000000-aaaaaa"
    _mark(repo, prior, "landed")
    old = (repo / "state" / "warp" / prior)
    os.utime(old, (1.0, 1.0))
    _launch_carry(repo)
    monkeypatch.setattr(etc, "read_state", lambda *a, **k: {"last_engine_run_id": prior})
    assert _door_advised(repo) is True
    assert _shell_flagged(repo, f"echo x > {PRODUCT}") is True
