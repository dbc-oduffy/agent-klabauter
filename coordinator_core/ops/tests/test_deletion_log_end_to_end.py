"""The deletion log, entered through each starter and each automatic deleter. Temporary repos only."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

import coordinator_core.hooks.project_orientation as orientation
import coordinator_core.ops.fleet.scratch_hygiene  # noqa: F401 -- registers the op
from coordinator_core.codex_runner import roster
from coordinator_core.group_em import session_registry
from coordinator_core.hooks import sessionstart_async_dispatch, sweep_boot
from coordinator_core.housekeeping import cycle
from coordinator_core.install import pruner_runner
from coordinator_core.ipc import _REGISTRY
from coordinator_core.ops import (
    claude_home_census,
    cruft_sweep,
    deletion_log,
    distill_apply_disposal,
    distill_bookkeeping,
    prune_claude_temp,
    repo_byproduct_policy,
    repo_byproduct_prune,
    repo_scratch_sweep,
    retention_run,
    state_run_prune,
    warp_consumed_cleanup,
)
from coordinator_core.ops import test_cruft_sweep_export_trees as export_trees
from coordinator_core.ops import test_state_run_prune as state_runs
from coordinator_core.ops.ceremony import detached_spawn
from coordinator_core.ops.deletion_journal import DeletionJournal
from coordinator_core.ops.fleet import prune_emitted
from coordinator_core.ops.fleet.tests._scratch_hygiene_fixture import age
from coordinator_core.ops.session import reap
from coordinator_core.ops.tests import test_repo_byproduct_prune as byproducts
from coordinator_core.ops.tests import test_warp_consumed_cleanup as warp_runs
from coordinator_core.percolate import test_transform_parity
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.workday_complete import run_spec as workday_spec
from coordinator_core.workday_complete.tests.test_run_spec import _row as ledger_row
from coordinator_core.workweek_start import run_spec as workweek_spec

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_ENGINE_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch) -> None:
    """Every root a deleter could resolve lands under ``tmp_path``."""
    for name in ("home", "systemp", "registry"):
        (tmp_path / name).mkdir()
    for var, value in (
        ("HOME", "home"),
        ("USERPROFILE", "home"),
        ("XDG_CACHE_HOME", "home/cache"),
        ("CLAUDE_HOME", "claude-home"),
        ("CLAUDE_CONFIG_DIR", "claude-home"),
        ("COORDINATOR_SETTINGS_HOME", "settings"),
    ):
        monkeypatch.setenv(var, str(tmp_path / value))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    monkeypatch.setattr(roster, "live_records", lambda: [])
    monkeypatch.setattr(session_registry, "registry_dir", lambda: tmp_path / "registry")
    monkeypatch.setattr(retention_run, "_REPO_ROOT", tmp_path / "no-repo")
    monkeypatch.setattr(claude_home_census, "warm_stderr_dirs", lambda: [])
    monkeypatch.setattr(cruft_sweep, "box_live_session_ids", lambda: frozenset())
    monkeypatch.setattr(reap, "resolve_live_session_ids", lambda: frozenset())
    monkeypatch.setattr(prune_claude_temp, "default_roots", lambda repo_root="": [
        (prune_claude_temp.claude_temp_root(), 2, 7)
    ])
    monkeypatch.setattr(prune_claude_temp, "_pytest_leg_roots", lambda: [])
    monkeypatch.setattr(test_transform_parity, "reap_orphan_work_dirs", lambda *a, **k: 0)
    monkeypatch.setattr(orientation, "_launch_scratch_hygiene", lambda root, params: False)


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", "-c", "commit.gpgsign=false", *args],
        cwd=str(root), check=True, capture_output=True, **no_console_creationflags(),
    )


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "e2e-repo"
    (root / "tools").mkdir(parents=True)
    (root / "tools" / "run.py").write_text('open("scratch/likeness/m.task")\n', encoding="utf-8")
    (root / "README.md").write_text("seed\n", encoding="utf-8")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "tools/run.py", "README.md")
    _git(root, "commit", "-q", "-m", "seed")
    return root


def _entry(repo: Path, name: str = "likeness") -> Path:
    entry = repo / "scratch" / name
    entry.mkdir(parents=True)
    (entry / "m.task").write_bytes(b"x\n")
    age(entry)
    return entry


def _rows(repo_root: Path) -> "list[dict]":
    rows = []
    for path in (deletion_log.log_path(repo_root), deletion_log.log_path(None)):
        if path.exists():
            rows += [json.loads(line) for line in path.read_bytes().splitlines() if line]
    return rows


def _hygiene(params: "str | dict") -> dict:
    params = json.loads(params) if isinstance(params, str) else params
    return asyncio.run(_REGISTRY["fleet.scratch_hygiene"](params))


def _orientation(repo: Path, source: str) -> str:
    res = _REGISTRY["hooks.project_orientation"]({"payload": {"cwd": str(repo), "env": {}, "source": source}})
    return res["hookSpecificOutput"]["additionalContext"]


def _script(rel: str, monkeypatch):
    path = _ENGINE_ROOT / rel
    monkeypatch.syspath_prepend(str(path.parent))
    name = "e2e_" + path.stem.replace("-", "_")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def _spawned(monkeypatch, module, start) -> "list[str]":
    """The argv the detached child would have been given by ``start``."""
    seen: list = []
    with monkeypatch.context() as patch:
        patch.setattr(module, "spawn_detached", lambda root, script, args: seen.append(list(args)) or True)
        start()
    (args,) = seen
    return args


def _transcript(tmp_path: Path) -> Path:
    path = tmp_path / "claude-home" / "projects" / "r" / f"{uuid.uuid4()}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("x", encoding="utf-8")
    stamp = time.time() - 49 * 3600
    os.utime(path, (stamp, stamp))
    return path


def _claude_temp_session(tmp_path: Path) -> Path:
    session = tmp_path / "systemp" / "claude" / "proj" / "s1"
    session.mkdir(parents=True)
    (session / "a.txt").write_text("x", encoding="utf-8")
    age(session, 30 * 86400)
    return session


def _export_entry(repo: Path) -> Path:
    return export_trees._make_tree(repo / "scratch", "verify-old")


def _byproduct_unit(repo: Path, monkeypatch) -> Path:
    byproducts._small_policy(monkeypatch, keep=0)
    lines = sorted({c.gitignore_line for c in repo_byproduct_policy.CATEGORIES})
    (repo / ".gitignore").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return byproducts._unit(repo, "scratch/old", 100)


def _emitted(repo: Path) -> "list[Path]":
    plans = repo / "docs" / "plans"
    plans.mkdir(parents=True)
    (plans / "live.md").write_text("---\nstatus: executing\n---\n", encoding="utf-8")
    _git(repo, "add", "docs/plans/live.md")
    _git(repo, "commit", "-q", "-m", "plan")
    script = plans / "gone.workflow.mjs"
    receipt = plans / "gone.workflow.mjs.emitted.json"
    script.write_text("x", encoding="utf-8")
    receipt.write_text(json.dumps({"plan": "gone.md"}), encoding="utf-8")
    for path in (script, receipt):
        stamp = time.time() - 2 * 3600
        os.utime(path, (stamp, stamp))
    return [script, receipt]


def _reapable(repo: Path) -> Path:
    entry = Path(reap._sessions_dir(repo / ".git")) / ".archive" / "_agents-gone-20260101"
    entry.mkdir(parents=True)
    (entry / "touched.txt").write_text("x", encoding="utf-8")
    age(entry, reap._AGENT_ARCHIVE_RETENTION_SECONDS + 3600)
    return entry


def _start_session_hook(repo, tmp_path, monkeypatch):
    entry, seen = _entry(repo), []
    monkeypatch.setattr(orientation, "SCRATCH_WARN_BYTES", 0)
    monkeypatch.setattr(orientation, "_launch_scratch_hygiene", lambda root, params: seen.append(params) or True)
    _orientation(repo, "resume")
    _hygiene(seen[0])
    return [entry]


def _start_banner_command(repo, tmp_path, monkeypatch):
    entry = _entry(repo)
    monkeypatch.setattr(orientation, "SCRATCH_WARN_BYTES", 0)
    command = re.search(r"fleet\.scratch_hygiene ('.*?')\s+\(rerun", _orientation(repo, "startup")).group(1)
    _hygiene(shlex.split(command)[0])
    return [entry]


def _start_timer(repo, tmp_path, monkeypatch):
    made = [_entry(repo), *_emitted(repo)]
    pruner_runner.prune_repo(repo)
    return made


def _start_bookkeeping(repo, tmp_path, monkeypatch):
    entry = _entry(repo)
    distill_bookkeeping._scratch_step(repo, 30)
    return [entry]


def _start_workday(repo, tmp_path, monkeypatch):
    entry = _entry(repo)
    summary = [{"summary": True, "capabilities": ["hold_pending_marker"]}]
    ledger = ledger_row("fleet_scratch_hygiene", stdout=json.dumps(summary))
    (step,) = workday_spec.finish_steps([], [ledger], run={"repo_root": str(repo)})
    _hygiene(step.args[0])
    return [entry]


def _start_workweek(repo, tmp_path, monkeypatch):
    entry = _entry(repo)
    params = json.loads(workweek_spec._hygiene_op(True).args[0])
    _hygiene({**params, "repo_root": str(repo)})
    return [entry]


def _start_temp_pruner_child(repo, tmp_path, monkeypatch):
    session = _claude_temp_session(tmp_path)
    args = _spawned(monkeypatch, sessionstart_async_dispatch, lambda: (
        sessionstart_async_dispatch._prune_claude_temp_leg({"payload": {"cwd": str(repo), "session_id": "me"}})
    ))
    prune_claude_temp.main(["prune_claude_temp.py", *args])
    return [session]


def _start_byproduct_child(repo, tmp_path, monkeypatch):
    unit, seen = _byproduct_unit(repo, monkeypatch), []
    repo_byproduct_prune.spawn_if_due(str(repo), spawn=lambda root, script, args: seen.append(args) or True)
    monkeypatch.chdir(repo)
    repo_byproduct_prune.main(["repo_byproduct_prune.py", *seen[0]])
    return [unit]


def _retention_child(tmp_path, monkeypatch, start):
    transcript = _transcript(tmp_path)
    args = _spawned(monkeypatch, detached_spawn, start)
    retention_run.main(["retention_run.py", *args])
    return [transcript]


def _start_retention_child(repo, tmp_path, monkeypatch):
    return _retention_child(tmp_path, monkeypatch, lambda: sessionstart_async_dispatch._retention_run_leg({}))


def _start_governor(repo, tmp_path, monkeypatch):
    governor = _script("coordinator/bin/group-em-memory-governor.py", monkeypatch)
    return _retention_child(tmp_path, monkeypatch, governor.spawn_retention_if_due)


def _start_retention_by_hand(repo, tmp_path, monkeypatch):
    transcript = _transcript(tmp_path)
    retention_run.main(["retention_run.py", "--force"])
    return [transcript]


def _start_session_reap(repo, tmp_path, monkeypatch):
    entry = _reapable(repo)
    monkeypatch.delenv(sweep_boot._SESSION_REAP_OFF, raising=False)
    monkeypatch.setattr(sweep_boot, "_quiet_window_holds_reap", lambda: False)
    monkeypatch.setattr(sweep_boot, "_session_reap_due", lambda root: True)
    asyncio.run(sweep_boot._reap_sessions(str(repo), "compact"))
    return [entry]


def _start_reconcile(repo, tmp_path, monkeypatch):
    entry = _export_entry(repo)
    reconcile = _script("coordinator/bin/workday-complete-reconcile.py", monkeypatch)
    monkeypatch.setattr(reconcile, "_no_console_passthrough_kw", lambda: {})
    seen: list = []
    with monkeypatch.context() as patch:
        patch.setattr(reconcile.subprocess, "run", lambda argv, **k: seen.append(argv) or SimpleNamespace(returncode=0))
        reconcile.run_cruft_sweep()
    cli = _script("coordinator/bin/cruft-sweep.py", monkeypatch)
    for name in ("_bootstrap_engine", "_resolve_and_guard_content_root", "_acquire_lock", "_release_lock",
                 "_apply_machine_local_days_override"):
        monkeypatch.setattr(cli, name, lambda *a: None)
    # trap: the child's `--class all` sweeps real machine roots; never run it here unstubbed.
    monkeypatch.setattr(cli, "_sweep_harness", lambda cfg, totals: export_trees._sweep(repo, apply=True))
    args = seen[0][2:]
    args[args.index("all")] = "harness"
    assert cli.main(args) == 0
    return [entry]


def _start_cycle(repo, tmp_path, monkeypatch):
    entry = _entry(repo)
    age(entry, 365 * 86400)
    cycle.run(repo, 5)
    return [entry]


def _start_apply_disposal(repo, tmp_path, monkeypatch):
    harvested = tmp_path / "warp-repo"
    harvested.mkdir()
    sha = warp_runs._build(harvested, warp_runs._ROWS)
    asyncio.run(distill_apply_disposal._cleanup_consumed_warp_runs(harvested, sha))
    monkeypatch.setitem(_LOG_REPO, "root", harvested)
    return [harvested / "state" / "warp" / "ask-untracked"]


def _start_unlabelled(repo, tmp_path, monkeypatch):
    entry = _entry(repo)
    _hygiene({"repo_root": str(repo), "cadence": "distill", "apply": True})
    return [entry]


_LOG_REPO: dict = {}

_STARTERS = {
    "session-start:resume": _start_session_hook,
    "manual:scratch-banner": _start_banner_command,
    "pruner-timer": _start_timer,
    "distill.bookkeeping": _start_bookkeeping,
    "workday-complete": _start_workday,
    "workweek-start": _start_workweek,
    "session-start:startup/temp-pruner": _start_temp_pruner_child,
    "session-start:startup/byproduct-pruner": _start_byproduct_child,
    "session-start:startup/retention-run": _start_retention_child,
    "session-start:compact": _start_session_reap,
    "workday-complete/reconcile": _start_reconcile,
    "housekeeping-cycle": _start_cycle,
    "retention-run": _start_retention_by_hand,
    "memory-governor": _start_governor,
    "distill.apply_disposal": _start_apply_disposal,
    "unlabelled:cadence=distill": _start_unlabelled,
}


@pytest.mark.parametrize("case", list(_STARTERS))
def test_each_starter_leaves_rows_under_its_own_trigger(case, repo, tmp_path, monkeypatch) -> None:
    removed = _STARTERS[case](repo, tmp_path, monkeypatch)
    assert not any(p.exists() for p in removed)
    rows = _rows(_LOG_REPO.get("root", repo))
    assert rows
    assert {r["trigger"] for r in rows} == {case.split("/")[0]}


def _delete_scratch_hygiene(repo, tmp_path, monkeypatch):
    return _start_unlabelled(repo, tmp_path, monkeypatch)


def _delete_repo_scratch(repo, tmp_path, monkeypatch):
    entry = _entry(repo)
    repo_scratch_sweep.sweep_repo_scratch(repo)
    return [entry]


def _delete_byproduct(repo, tmp_path, monkeypatch):
    unit = _byproduct_unit(repo, monkeypatch)
    repo_byproduct_prune.run_prune(repo, force=True)
    return [unit]


def _delete_state_runs(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(state_run_prune, "_live_starts", lambda root: {})
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    state_runs._ended(repo, state_runs.RUN)
    target = state_runs._put(repo, state_runs.RUN, "prompts/p.md", state_runs.OLD)
    state_run_prune.prune(repo, now=state_runs.NOW)
    return [target]


def _delete_claude_temp(repo, tmp_path, monkeypatch):
    session = _claude_temp_session(tmp_path)
    prune_claude_temp.prune("me")
    return [session]


def _delete_emitted(repo, tmp_path, monkeypatch):
    made = _emitted(repo)
    prune_emitted.prune_emitted_output(repo, repo / ".git", dry_run=False)
    return made


def _delete_cruft(repo, tmp_path, monkeypatch):
    entry = _export_entry(repo)
    export_trees._sweep(repo, apply=True)
    return [entry]


def _delete_reap(repo, tmp_path, monkeypatch):
    entry = _reapable(repo)
    asyncio.run(reap._handler({"force": True}, repo_root=repo / ".git"))
    return [entry]


def _delete_warp(repo, tmp_path, monkeypatch):
    harvested = tmp_path / "warp-repo"
    harvested.mkdir()
    sha = warp_runs._build(harvested, warp_runs._ROWS)
    asyncio.run(warp_consumed_cleanup.cleanup_consumed_runs(harvested, dry_run=False, harvest_committed_sha=sha))
    monkeypatch.setitem(_LOG_REPO, "root", harvested)
    return [harvested / "state" / "warp" / "ask-untracked"]


# invariant: retention_run removes only its lock itself, so its rows carry the deleting helper's name.
_DELETERS = {
    "repo_scratch_sweep": (_delete_repo_scratch, "repo_scratch_sweep"),
    "repo_byproduct_prune": (_delete_byproduct, "repo_byproduct_prune"),
    "state_run_prune": (_delete_state_runs, "state_run_prune"),
    "retention_run": (_start_retention_by_hand, "cruft_sweep"),
    "prune_claude_temp": (_delete_claude_temp, "prune_claude_temp"),
    "scratch_hygiene": (_delete_scratch_hygiene, "scratch_hygiene"),
    "prune_emitted": (_delete_emitted, "prune_emitted"),
    "cruft_sweep": (_delete_cruft, "cruft_sweep"),
    "session.reap": (_delete_reap, "session.reap"),
    "warp_consumed_cleanup": (_delete_warp, "warp_consumed_cleanup"),
}


@pytest.mark.parametrize("case", list(_DELETERS))
def test_each_deleter_leaves_a_row_under_its_own_name(case, repo, tmp_path, monkeypatch) -> None:
    run, name = _DELETERS[case]
    removed = run(repo, tmp_path, monkeypatch)
    assert not any(p.exists() for p in removed)
    assert name in {r["deleter"] for r in _rows(_LOG_REPO.get("root", repo))}


@pytest.fixture(autouse=True)
def _log_repo() -> None:
    _LOG_REPO.clear()


_KILLED_RUN = """
import os, sys, tempfile
tempfile.tempdir = sys.argv[2]
from coordinator_core.codex_runner import roster
from coordinator_core.group_em import session_registry
from coordinator_core.ops.fleet import scratch_hygiene, scratch_hygiene_apply
roster.live_records = lambda: []
session_registry.registry_dir = lambda: __import__("pathlib").Path(sys.argv[3])
real, calls = scratch_hygiene_apply.remove_tree_no_follow, []
def remove(path):
    calls.append(path)
    if len(calls) == 2:
        os._exit(9)
    return real(path)
scratch_hygiene_apply.remove_tree_no_follow = remove
scratch_hygiene.run_hygiene(
    {"repo_root": sys.argv[1], "cadence": "distill", "apply": True, "budget_secs": 30}
)
"""


def test_a_run_killed_halfway_has_logged_both_entries(repo, tmp_path) -> None:
    entries = [_entry(repo, "one"), _entry(repo, "two")]
    child = subprocess.run(
        [sys.executable, "-c", _KILLED_RUN, str(repo), str(tmp_path / "systemp"), str(tmp_path / "registry")],
        env={**os.environ, "PYTHONPATH": str(_ENGINE_ROOT)},
        cwd=str(tmp_path), capture_output=True, text=True, timeout=120, **no_console_creationflags(),
    )
    assert child.returncode == 9, child.stderr
    logged = [r["path"] for r in _rows(repo)]
    assert sorted(logged) == ["scratch/one", "scratch/two"]
    assert not (repo / logged[0]).exists()
    assert sorted(p.exists() for p in entries) == [False, True]


def test_a_named_entry_is_deleted_and_the_next_session_start_names_the_file(repo) -> None:
    entry = _entry(repo)
    _hygiene({"repo_root": str(repo), "cadence": "distill", "apply": True, "trigger": "live-path"})
    assert not entry.exists()
    (row,) = _rows(repo)
    assert (row["path"], row["bytes"], row["trigger"]) == ("scratch/likeness", 2, "live-path")
    assert (row["named_by"], row["tracked"]) == (["tools/run.py:1"], [])
    assert "scratch/likeness (tools/run.py:1)" in _orientation(repo, "startup")


def test_tracked_files_are_deleted_listed_apart_and_restorable(repo, tmp_path) -> None:
    entry = repo / "scratch" / "held"
    entry.mkdir(parents=True)
    for name in ("kept.txt", "edited.txt"):
        (entry / name).write_text("committed\n", encoding="utf-8")
    _git(repo, "add", "-f", "scratch/held")
    _git(repo, "commit", "-q", "-m", "tracked scratch")
    (entry / "edited.txt").write_text("edited since the commit\n", encoding="utf-8")
    age(entry)

    result = _hygiene({"repo_root": str(repo), "cadence": "distill", "apply": True})

    assert not entry.exists()
    (report,) = result["tracked_deleted"]
    assert sorted(report["tracked"]) == ["scratch/held/edited.txt", "scratch/held/kept.txt"]
    assert report["tracked_changed"] == ["scratch/held/edited.txt"]
    text = _orientation(repo, "startup")
    command = text.split("Restore: ")[1].split(" (then move")[0]
    assert "scratch/held" in command
    edits = text.split("Edits that git cannot restore:")[1].split("──")[0]
    assert "edited.txt" in edits and "kept.txt" not in edits
    _run_shell(command, tmp_path)
    assert (entry / "kept.txt").read_text(encoding="utf-8") == "committed\n"


def _run_shell(command: str, cwd: Path) -> None:
    subprocess.run(command, shell=True, cwd=str(cwd), check=True, capture_output=True, **no_console_creationflags())


@pytest.mark.parametrize("count", [1, 40])
def test_the_restore_command_leaves_files_on_disk_alone(repo, tmp_path, count) -> None:
    held = repo / "scratch" / "my held"
    held.mkdir(parents=True)
    doomed = [held / f"a[{i}].txt" for i in range(count)]
    neighbour = held / "a0.txt"
    for path in (*doomed, neighbour):
        path.write_text("committed\n", encoding="utf-8")
    _git(repo, "add", "-f", "scratch")
    _git(repo, "commit", "-q", "-m", "tracked scratch")
    neighbour.write_text("edited\n", encoding="utf-8")
    for path in doomed:
        path.unlink()

    names = [p.relative_to(repo).as_posix() for p in doomed]
    command = orientation._restore_command(str(repo), names)
    assert len(command) < 1000
    _run_shell(command, tmp_path)
    assert all(p.read_text(encoding="utf-8") == "committed\n" for p in doomed)
    assert neighbour.read_text(encoding="utf-8") == "edited\n"


def test_an_entry_whose_deletion_failed_is_not_announced_as_deleted(repo) -> None:
    entry = _entry(repo)
    journal = DeletionJournal(repo, "d")
    journal.before([(entry, 2)])
    journal.after(entry, PermissionError(13, "in use"))
    assert "scratch/likeness" not in _orientation(repo, "startup")


@pytest.mark.parametrize("row_path", ["scratch/likeness", "scratch/likeness/m.task"])
def test_no_cleaner_deletes_what_the_keep_list_holds(repo, monkeypatch, row_path) -> None:
    entry, other = _entry(repo), _entry(repo, "other")
    (repo / "state").mkdir(exist_ok=True)
    (repo / "state" / "scratch-keep.yaml").write_text(
        f"keep:\n  - path: {row_path}\n    keep_until: 2999-01-01\n    reason: test\n", encoding="utf-8"
    )
    assert cruft_sweep._codex_held(repo, [entry, other]) == {str(entry)}
    assert prune_claude_temp._manifest_keep(repo / "scratch", str(repo)) == {"likeness"}
    repo_scratch_sweep.sweep_repo_scratch(repo)
    assert entry.exists() and not other.exists()
    _hygiene({"repo_root": str(repo), "cadence": "distill", "apply": True})
    assert entry.exists()


def test_the_log_lies_outside_every_cleaned_folder(repo, tmp_path) -> None:
    cleaned = [repo / "scratch", repo / "state" / "scratch", repo / "state" / "warp", repo / "docs" / "plans"]
    cleaned += [repo.joinpath(*space.split("/")) for space in prune_claude_temp.REPO_SPACES]
    cleaned += [repo / c.gitignore_line.strip("/") for c in repo_byproduct_policy.CATEGORIES]
    cleaned += [tmp_path / "systemp", tmp_path / "claude-home" / "projects"]
    for log in (deletion_log.log_path(repo), deletion_log.log_path(None)):
        assert [str(folder) for folder in cleaned if log.is_relative_to(folder)] == []
