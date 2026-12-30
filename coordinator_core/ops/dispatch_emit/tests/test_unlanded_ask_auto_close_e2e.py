"""The sweep closes a hand-landed halted run's marker at the landing sha, unless a row of its plan is still open."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_auto_close, halted_run_landed
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SIZING = "state/sizings/2026-12/2026-12-10-thing-aaaaaa.yaml"
PLAN = "docs/plans/2026-12/thing.md"
DELIVERED = "pkg/delivered.py"
UNDELIVERED = "pkg/undelivered.py"
REPO_ROOT = Path(__file__).resolve().parents[4]


def _git(repo: Path, *args: str, data: bytes | None = None) -> str:
    done = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=str(repo), check=True,
        capture_output=True, input=data, **no_console_creationflags(),
    )
    return done.stdout.decode("utf-8").strip()


def _write(repo: Path, rel: str, text: str) -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


def _commit(repo: Path, message: str, *rels: str) -> str:
    _git(repo, "add", "--", *rels)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _plan(second: str = "open") -> str:
    return (
        "---\ntitle: thing\nstatus: executing\n---\n\n# Plan\n\n## Tasks\n\n```yaml plan-tasks\n"
        f"- id: C1\n  title: delivered row\n  writes: [{DELIVERED}]\n  disposition: open\n"
        f"- id: C2\n  title: undelivered row\n  writes: [{UNDELIVERED}]\n  disposition: {second}\n```\n"
    )


@pytest.fixture
def halted_repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _write(root, DELIVERED, "one\n")
    _write(root, UNDELIVERED, "base\n")
    _write(root, SIZING, f'status: routed\nplan: "{PLAN}"\n')
    _write(root, PLAN, _plan())
    base = _commit(root, "base", DELIVERED, UNDELIVERED, SIZING, PLAN)
    now = time.time()
    run_id = f"warp-2026-12-10-aaaaaa-1-thing-{datetime.fromtimestamp(now - 7200, timezone.utc):%Y%m%dT%H%M%S}-bbbbbb"
    blob = _git(root, "hash-object", "-w", "--stdin", data=b"one\ntwo\n")
    record = root / "state" / "warp" / run_id
    record.mkdir(parents=True)
    marker = {
        "status": "halted", "halted": "ledger-check", "reason": "boom", "sizing_rel": SIZING, "run_base_sha": base,
        "run_artifacts": {"withheld": {DELIVERED: "withheld"}},
    }
    from coordinator_core.group_em import box_registry

    marker["writer_box"] = box_registry.ensure_identity(tmp_path / "settings")
    (record / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    (record / "run.json").write_text(json.dumps({"sizing_rel": SIZING}), encoding="utf-8")
    (record / "run-stage.json").write_text(
        json.dumps({"stage": "halted", "last_activity_at": _iso(now - 7200), "started_at": _iso(now - 7300)}), encoding="utf-8",
    )
    (record / "manifest.json").write_text(
        json.dumps({"rows": [{"id": "C1", "writes": [DELIVERED]}, {"id": "C2", "writes": [UNDELIVERED]}]}), encoding="utf-8",
    )
    (record / "withheld-own-delta.json").write_text(json.dumps({"paths": {DELIVERED: {"blob": blob}}}), encoding="utf-8")
    _commit(root, "run records", "state")
    return root, record, run_id


def _second_row_done(root: Path) -> None:
    _write(root, PLAN, _plan("coded"))
    _commit(root, "second row done", PLAN)


def _sweep(root: Path, settings: Path) -> list:
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(settings), "PYTHONPATH": str(REPO_ROOT)}
    done = subprocess.run(
        [sys.executable, "-m", "coordinator_core.ops.dispatch_emit.unlanded_ask_sweep", "--repo", str(root)],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=180, **no_console_creationflags(),
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def _marker(record: Path) -> dict:
    return json.loads((record / "halted.json").read_text(encoding="utf-8"))


def test_sweep_closes_a_hand_landed_halted_run_and_names_the_sha(halted_repo, tmp_path):
    root, record, run_id = halted_repo
    _second_row_done(root)
    _write(root, DELIVERED, "one\ntwo\n")
    landed = _commit(root, "hand land", DELIVERED)

    actions = _sweep(root, tmp_path / "settings")

    assert {"action": "auto-closed", "run_id": run_id, "sha": landed} in actions
    assert _marker(record)["status"] == "landed"
    assert _marker(record)["sha"] == landed


@pytest.mark.parametrize("plan_text", [_plan(), "no task rows\n"])
def test_a_run_whose_plan_has_open_or_unreadable_rows_stays_halted(halted_repo, plan_text):
    root, record, run_id = halted_repo
    _write(root, PLAN, plan_text)
    _write(root, DELIVERED, "one\ntwo\n")
    _commit(root, "hand land", DELIVERED, PLAN)

    assert halt_auto_close.candidate_paths(root, run_id) == [DELIVERED]
    assert halt_auto_close.close_if_landed(root, run_id, PLAN) is None
    assert _marker(record)["status"] == "halted"


def test_sweep_leaves_the_marker_halted_while_head_holds_another_blob(halted_repo, tmp_path):
    root, record, run_id = halted_repo
    _write(root, DELIVERED, "one\nother\n")
    _commit(root, "hand land something else", DELIVERED)

    actions = _sweep(root, tmp_path / "settings")

    assert not [a for a in actions if a.get("action") == "auto-closed"]
    assert _marker(record)["status"] == "halted"


def test_op_refusal_leaves_the_marker_halted_and_the_tick_does_not_raise(halted_repo, tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    root, record, run_id = halted_repo
    _second_row_done(root)
    _write(root, DELIVERED, "one\ntwo\n")
    _commit(root, "hand land", DELIVERED)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(halted_run_landed, "_handler", lambda params, repo_root=None: {"ok": False, "error": "halt reason stands"})
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda root: [])
    unlanded_ask.reset()

    actions = unlanded_ask.tick(root, time.time())

    assert not [a for a in actions if a.get("action") == "auto-closed"]
    assert _marker(record)["status"] == "halted"
    assert halt_auto_close.close_if_landed(root, run_id)["recorded"] is False


def test_a_refused_close_is_not_retried_at_the_same_head_so_it_cannot_starve_later_candidates(halted_repo, tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    root, record, run_id = halted_repo
    _second_row_done(root)
    _write(root, DELIVERED, "one\ntwo\n")
    _commit(root, "hand land", DELIVERED)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    calls = []

    def refuse(params, repo_root=None):
        calls.append(params["run_id"])
        return {"ok": False, "error": "halt reason stands"}

    monkeypatch.setattr(halted_run_landed, "_handler", refuse)
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda root: [])
    unlanded_ask.reset()
    now = time.time()
    unlanded_ask.tick(root, now)
    unlanded_ask.tick(root, now + unlanded_ask.TICK_INTERVAL_S + 1)

    assert calls == [run_id]
    assert _marker(record)["status"] == "halted"


def _sweeps(root: Path, settings: Path, monkeypatch, count: int = 6) -> tuple:
    """`count` sweeps of an engine-served `root`; returns the pending spool entries and the notice causes."""
    from coordinator_core.ask_spool import record as spool
    from coordinator_core.ops.dispatch_emit import pending_oracle, unlanded_ask

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setattr(pending_oracle, "is_engine_served_root", lambda root: True)
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda root: [])
    unlanded_ask.reset()
    now = time.time()
    for n in range(count):
        unlanded_ask.tick(root, now + n * (unlanded_ask.TICK_INTERVAL_S + 1))
    state = json.loads((root / ".coordinator-local/unlanded-ask/state.json").read_text(encoding="utf-8"))
    return spool.list_pending(str(root)), {entry["cause"] for entry in state["notified"].values()}


@pytest.mark.parametrize("plan_text", [_plan(), "no task rows\n"])
def test_a_hand_landed_run_whose_plan_is_not_shown_complete_is_reported_and_not_restarted(
    halted_repo, tmp_path, monkeypatch, plan_text,
):
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    root, record, run_id = halted_repo
    _write(root, PLAN, plan_text)
    _write(root, DELIVERED, "one\ntwo\n")
    _commit(root, "hand land", DELIVERED, PLAN)

    pending, causes = _sweeps(root, tmp_path / "settings", monkeypatch)

    assert pending == []
    assert causes == {unlanded_ask.LANDED_ROWS_UNCLEAR_CAUSE}
    assert _marker(record)["status"] == "halted"


def test_the_plan_the_halt_marker_names_keeps_the_run_halted_without_a_sizing_plan(halted_repo):
    root, record, run_id = halted_repo
    _write(root, DELIVERED, "one\ntwo\n")
    _commit(root, "hand land", DELIVERED)
    (record / "halted.json").write_text(json.dumps({**_marker(record), "plan": PLAN}), encoding="utf-8")

    assert halt_auto_close.close_if_landed(root, run_id) is None
    assert _marker(record)["status"] == "halted"


def test_a_run_whose_open_rows_were_all_landed_in_two_commits_is_not_restarted(halted_repo, tmp_path, monkeypatch):
    root, record, run_id = halted_repo
    _write(root, UNDELIVERED, "done\n")
    _commit(root, "hand land the second row", UNDELIVERED)
    _write(root, DELIVERED, "one\ntwo\n")
    _commit(root, "hand land the first row", DELIVERED)

    pending, causes = _sweeps(root, tmp_path / "settings", monkeypatch)

    assert pending == []
    assert causes == {"landed-not-closed"}
