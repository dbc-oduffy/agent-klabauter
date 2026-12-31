"""Replay of a staged run whose bound headless fire settled `not_landed`, through the live refresh seam.

Seven printed lines, each `<case> ok` or `<case> FAIL: <why>`: `bound_not_landed_halts_and_commits` (a headless fire record
exited not_landed over a run-stage `staged` bound to that fire gets a `driver_exited_staged_not_landed` halted.json with a
typed next action and the stage evidence, and a `dispatch.terminal_commit` halt commit naming the run),
`unknown_exit_code_halts` (an absent exit code is admitted, never read as 0), `exit_code_zero_refused`, `live_fire_refused`,
`landed_run_refused` and `other_fire_refused` (each leaves no halted.json and no `unlanded_halt` stamp, with the reason
asserted on `failed_fire_halt.staged_not_landed_refusal`) and `idempotent_second_refresh` (a second refresh writes
nothing and commits nothing). Each case drives `notify._halt_unlanded` and `failed_fire_halt.join_commits` over a temp git
repo. Exit 0 only when every case prints `ok`.

Run: `python -m coordinator_core.benchmarks.staged_not_landed_halt_replay`. Scratch lives in a temp dir this script removes.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

import pytest

CASES = ("bound_not_landed_halts_and_commits", "unknown_exit_code_halts", "exit_code_zero_refused", "live_fire_refused",
         "landed_run_refused", "other_fire_refused", "idempotent_second_refresh")
RUN_ID = "ask-20261213T181500-52e7aa"
FIRE_ID = "7f3c1d0be2a94c58a1d6e4b0c9f25a31"
OTHER_FIRE_ID = "0b9e8d7c6a5f4e3d2c1b0a9f8e7d6c5b"
KIND = "driver_exited_staged_not_landed"
_STAGE_FIELDS = ("stage_reached", "bound_fire_id")


def _git(repo: Path, *args: str) -> str:
    from coordinator_core.git.run import run_git

    done = run_git(list(args), cwd=str(repo))
    if not done.ok:
        raise subprocess.CalledProcessError(done.returncode, ["git", *args], done.stdout, done.stderr)
    return done.stdout


def _repo(root: Path) -> Path:
    """A seeded git repo with the run's record files and a `staged` run-stage bound to `FIRE_ID`."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "README.md").write_text("seed\n", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(root, "commit", "-q", "-m", "seed")
    rd = record_dir(root, RUN_ID)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run.json").write_text("{}", encoding="utf-8")
    (rd / "manifest.json").write_text(json.dumps({"head_sha": _git(root, "rev-parse", "HEAD").strip()}), encoding="utf-8")
    return root.resolve()


def _stage(root: Path, stage: str = "staged", fire_id: str = FIRE_ID) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    body = {"stage": stage, "fire_id": fire_id, "staged_at": "2026-12-13T18:15:00Z", "last_activity_at": "2020-01-01T00:00:00Z",
            "registration_generation": "gen-1"}
    (record_dir(root, RUN_ID) / "run-stage.json").write_text(json.dumps(body), encoding="utf-8")


def _fire_record(root: Path, base: Path, **extra) -> tuple:
    from coordinator_core.ops.workflow_fire import fire

    path = base / "fires" / f"{FIRE_ID}.json"
    record = {"fire_id": FIRE_ID, "state": "exited", "executor": "headless", "outcome": "not_landed", "exit_code": None,
              "outcome_basis": "driver exited without landing", "driver_session_id": "drv-1", "repo_root": str(root),
              "run_id": RUN_ID, "reserved_at": 1.0, "started_at": 1.0, "sha256": "x", "script_path": str(root / "s.mjs"), **extra}
    fire._write_record(path, record)
    return path, record


def _quiet(mp: "pytest.MonkeyPatch", base: Path) -> None:
    """Keep the halt writer to its marker and commit: no resume-build spawn, no split-tree scan, a fire registry under `base`."""
    from coordinator_core.ops.dispatch_emit import halted_run, process_artifact_policy, terminal_commit
    from coordinator_core.ops.workflow_fire import fire

    mp.setattr(terminal_commit, "_spawn_index_refresh", lambda _root: True)
    mp.setattr(process_artifact_policy, "hosts_coordinator_state", lambda root: True)
    mp.setattr(halted_run, "_schedule_resume_build", lambda *_a, **_k: None)
    mp.setattr(halted_run, "find_split_trees", lambda *_a, **_k: [])
    mp.setattr(fire, "_registry_dir", lambda cwd=None: base / "fires")


def _refresh(path: Path, record: dict) -> dict:
    """The live refresh seam: the exited record seen as a transition from running, then the commit thread joined."""
    from coordinator_core.ops.dispatch_emit import failed_fire_halt
    from coordinator_core.ops.workflow_fire import notify

    out = notify._halt_unlanded(path, {**record, "state": "running"}, record)
    failed_fire_halt.join_commits()
    return out


def _marker(root: Path) -> Optional[dict]:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    return halted_run._read(record_dir(root, RUN_ID))


def _halts(base: Path, root: Path, mp: "pytest.MonkeyPatch", **fire_extra) -> Optional[str]:
    """Run the refresh for an exited not_landed fire over the staged run; the halt's failure reason, else None."""
    from coordinator_core.ops.workflow_fire import fire

    _quiet(mp, base)
    _stage(root)
    path, record = _fire_record(root, base, **fire_extra)
    out = _refresh(path, record)
    marker = _marker(root) or {}
    if marker.get("halted") != KIND or not isinstance(marker.get("next_action"), dict):
        return f"marker={marker!r}"
    missing = [f for f in _STAGE_FIELDS if marker.get(f) is None]
    if missing or marker["stage_reached"] != "staged" or marker["bound_fire_id"] != FIRE_ID:
        return f"stage evidence missing {missing}: {marker!r}"
    if (marker.get("exit_receipt") or {}).get("exit_code") != record["exit_code"]:
        return f"exit_receipt={marker.get('exit_receipt')!r}"
    if (out.get("unlanded_halt") or {}).get("runs") != [RUN_ID]:
        return f"unlanded_halt={out.get('unlanded_halt')!r}"
    if not (fire._read_record(path) or {}).get("halt_commit", {}).get("committed"):
        return f"halt_commit={(fire._read_record(path) or {}).get('halt_commit')!r}"
    return None


def bound_not_landed_halts_and_commits(base: Path, mp: "pytest.MonkeyPatch") -> Optional[str]:
    root = _repo(base / "repo")
    why = _halts(base, root, mp, exit_code=3)
    if why:
        return why
    body = _git(root, "log", "-1", "--format=%B")
    if f"Halted-By: {KIND}" not in body or RUN_ID not in _git(root, "show", "--name-only", "--format=", "HEAD"):
        return f"no halt commit naming the run: {body!r}"
    shown = json.loads(_git(root, "show", f"HEAD:state/warp/{RUN_ID}/halted.json"))
    return None if shown.get("halted") == KIND else f"committed halted={shown.get('halted')!r}"


def unknown_exit_code_halts(base: Path, mp: "pytest.MonkeyPatch") -> Optional[str]:
    return _halts(base, _repo(base / "repo"), mp, exit_code=None)


def _refused(base: Path, mp: "pytest.MonkeyPatch", expect: str, *, stage: str = "staged", stage_fire: str = FIRE_ID,
             **fire_extra) -> Optional[str]:
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    root = _repo(base / "repo")
    _quiet(mp, base)
    _stage(root, stage, stage_fire)
    path, record = _fire_record(root, base, **fire_extra)
    reason = failed_fire_halt.staged_not_landed_refusal(root, RUN_ID, record)
    if reason is None or expect not in reason:
        return f"refusal={reason!r}, expected to contain {expect!r}"
    before = _git(root, "rev-parse", "HEAD")
    out = _refresh(path, record)
    if "unlanded_halt" in out:
        return f"unlanded_halt stamped: {out['unlanded_halt']!r}"
    if _marker(root) is not None:
        return f"halted.json written: {_marker(root)!r}"
    return None if _git(root, "rev-parse", "HEAD") == before else "a commit landed"


def exit_code_zero_refused(base: Path, mp: "pytest.MonkeyPatch") -> Optional[str]:
    return _refused(base, mp, "exit code 0", exit_code=0)


def live_fire_refused(base: Path, mp: "pytest.MonkeyPatch") -> Optional[str]:
    return _refused(base, mp, "fire not exited", state="running")


def landed_run_refused(base: Path, mp: "pytest.MonkeyPatch") -> Optional[str]:
    return _refused(base, mp, "not staged", stage="landed")


def other_fire_refused(base: Path, mp: "pytest.MonkeyPatch") -> Optional[str]:
    return _refused(base, mp, "not this fire", stage_fire=OTHER_FIRE_ID)


def idempotent_second_refresh(base: Path, mp: "pytest.MonkeyPatch") -> Optional[str]:
    from coordinator_core.ops.workflow_fire import fire

    root = _repo(base / "repo")
    why = _halts(base, root, mp, exit_code=None)
    if why:
        return why
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    path = base / "fires" / f"{FIRE_ID}.json"
    marker_bytes = (record_dir(root, RUN_ID) / "halted.json").read_bytes()
    head = _git(root, "rev-parse", "HEAD")
    current = fire._read_record(path) or {}
    _refresh(path, current)
    if (record_dir(root, RUN_ID) / "halted.json").read_bytes() != marker_bytes:
        return "second refresh rewrote halted.json"
    return None if _git(root, "rev-parse", "HEAD") == head else "second refresh committed again"


_RUNNERS: dict = {name: globals()[name] for name in CASES}


def replay(base: Path) -> list:
    """Run the cases under `base` and return their printed lines."""
    lines = []
    for name in CASES:
        runner: Callable = _RUNNERS[name]
        try:
            with pytest.MonkeyPatch.context() as mp:
                why = runner(base / name, mp)
        except Exception as exc:  # noqa: BLE001 -- a crashed case prints FAIL, the others still run
            why = f"{type(exc).__name__}: {exc}"
        lines.append(f"{name} ok" if why is None else f"{name} FAIL: {why}")
    return lines


def main() -> int:
    from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone, rmtree_or_raise

    declare_benchmark_origin()
    base = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="staged-not-landed-")
    try:
        with fixture_settings_home(base):
            lines = replay(base)
    finally:
        rmtree_or_raise(base, label="staged-not-landed replay scratch")
    for line in lines:
        print(line)
    return 0 if lines == [f"{name} ok" for name in CASES] else 1


if __name__ == "__main__":
    sys.exit(main())
