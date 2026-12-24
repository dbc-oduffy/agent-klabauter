"""End to end: an adopted draft, a no-print green verify and a staged recovery through the live entry points."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from coordinator_core.git import checkpoint_hunks
from coordinator_core.testing import git_setup
from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.hooks._envelope import rewrite_input
from coordinator_core.ipc import dispatch_message
from coordinator_core.ops.dispatch_emit import adopted_draft
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import hand_edit_record, run_token, stage_wait, terminal_commit
from coordinator_core.ops.dispatch_emit import write_baseline as wb
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_MANIFEST_MARKER,
    RECORD_DIR_ROOT,
    RUN_DIR_ROOT,
    SAME_REASON_REHALT,
    StageManifest,
    record_dir,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "run-abc123"
PLAN = "docs/plans/2026-12-04-x.md"
SIZING = "state/sizings/2026-12-04-x.yaml"
SCRIPT = "run.mjs"
DRAFT, DECLARED, COTENANT = "src/draft.py", "src/declared.py", "src/cotenant.py"
PATHS = (DRAFT, DECLARED, COTENANT)
ASK = f"preserve and complete the existing draft in {DRAFT}"
DRAFT_LINE, DECLARED_LINE, COTENANT_LINE = "DRAFT = 1", "DECLARED = 1", "COTENANT = 1"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    for rel in PATHS:
        _write(root, rel, "BASE = 0\n")
    _write(root, SIZING, "status: draft\n")
    _write(root, PLAN, f"---\nsizing_object: {SIZING}\n---\nbody\n")
    _write(root, "coordinator.local.md", f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n')
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    _write(root, DRAFT, f"BASE = 0\n{DRAFT_LINE}\n")
    _write(root, COTENANT, f"BASE = 0\n{COTENANT_LINE}\n")
    _write(root, f"{RECORD_DIR_ROOT}/{RUN}/run.json", json.dumps({"sizing_rel": SIZING}) + "\n")
    return root


@pytest.fixture
def submitted(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The ask submitted through the `engine_ask.submit` op; its gates answer with an allow naming a script."""
    from coordinator_core.ops import engine_ask_submit as op
    from coordinator_core.ops.workflow_fire import authority
    from coordinator_core.ops.workflow_fire.headless_em_grant import HEADLESS_EM_TOKEN_ENV

    for name in ("COORDINATOR_SESSION_ID", "CODEX_THREAD_ID"):
        monkeypatch.setenv(name, "sess-1")
    monkeypatch.delenv(HEADLESS_EM_TOKEN_ENV, raising=False)
    monkeypatch.setattr(op, "_registered_host", lambda sid: {"session_id": sid, "provider": "codex", "role": "em"})
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal("sess-1", "em", {}))
    script = repo / SCRIPT
    script.write_bytes(b"export const meta = {}\n")
    envelope = rewrite_input("PreToolUse", {"scriptPath": str(script)}, f"Submitted to the engine as run {RUN}.")
    envelope["hookSpecificOutput"]["permissionDecision"] = "allow"
    monkeypatch.setattr(hook, "evaluate", lambda payload: envelope)
    params = {"ask": ASK, "ask_source": "pm", "session_id": "sess-1", "caller": "codex-em",
              "cwd": str(repo), "fire": False}
    msg = {"jsonrpc": "2.0", "id": 1, "method": "engine_ask.submit", "params": params,
           "_origin_worktree": str(Path(__file__).resolve().parents[4])}
    reply = asyncio.run(dispatch_message(msg))
    assert reply.get("result", {}).get("run_id") == RUN, reply
    return repo


def _run_edit(root: Path) -> None:
    journaled_write(root, RUN, DECLARED, f"BASE = 0\n{DECLARED_LINE}\n")


def _declare(root: Path, declared: list) -> None:
    base = record_dir(root, RUN)
    (base / "manifest.json").parent.mkdir(parents=True, exist_ok=True)
    (base / "manifest.json").write_text(json.dumps({"review_declared_paths": declared}), encoding="utf-8")


def _export(root: Path, check: str) -> int:
    return cov.main(["--export-run", "--run-id", RUN, "--repo-root", str(root), "--", sys.executable, "-c", check])


def test_submit_records_only_the_named_draft(submitted: Path) -> None:
    recorded = json.loads((record_dir(submitted, RUN) / "run.json").read_text(encoding="utf-8"))["adopted_draft"]
    assert set(recorded) == {DRAFT}
    assert adopted_draft.adopted_paths(submitted, RUN) == adopted_draft.unchanged_paths(submitted, RUN) == {DRAFT}
    _write(submitted, DRAFT, f"BASE = 0\n{DRAFT_LINE}\nLATER = 1\n")
    assert adopted_draft.unchanged_paths(submitted, RUN) == frozenset()


def _export_delta(root: Path, check: str, monkeypatch: pytest.MonkeyPatch) -> tuple:
    """`(exit code, paths the export leg treats as the run's own)`; the leg runs on the live worktree."""
    seen: list = []
    real = cov.run_in_export

    def spy(root_, run_id, paths, argv, overrides=None, **kw):
        seen.extend(paths)
        return real(root_, run_id, paths, argv, overrides, **kw)

    monkeypatch.setattr(cov, "run_in_export", spy)
    return _export(root, check), set(seen)


def test_overlay_carries_the_adopted_hunks_and_not_the_cotenant_path(
    submitted: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _declare(submitted, [DECLARED])
    _run_edit(submitted)
    check = (
        "import sys;r=lambda p:open(p,encoding='utf-8').read();"
        f"sys.exit(0 if '{DRAFT_LINE}' in r('{DRAFT}') and '{DECLARED_LINE}' in r('{DECLARED}') else 1)"
    )
    code, own = _export_delta(submitted, check, monkeypatch)
    assert code == 0
    assert {DRAFT, DECLARED} <= own and COTENANT not in own


def test_overlay_without_the_adoption_drops_the_draft(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _declare(repo, [DECLARED])
    _run_edit(repo)
    code, own = _export_delta(repo, "pass", monkeypatch)
    assert code == 0
    assert DECLARED in own and DRAFT not in own


def _stage_green_verify(root: Path) -> str:
    """A passed verify record and a commit request over the declared and adopted paths; no write print exists."""
    (record_dir(root, RUN) / "test-leg.json").write_text(
        json.dumps({"status": "pass", "tests_run": 3, "failing": []}), encoding="utf-8")
    marker = f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt"
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t1", paths=(DRAFT, DECLARED)),), plan_path=PLAN)
    _write(root, marker, render_marker(request) + "\n")
    baseline = wb.capture(root, list(PATHS))
    _run_edit(root)
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{RUN}", rows=(), review_declared_paths=(DECLARED,), marker_path=marker,
        write_baseline=baseline,
    )
    _write(root, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", json.dumps(manifest.to_json()))
    _write(root, SCRIPT, f"{ASK_MANIFEST_MARKER}{RECORD_DIR_ROOT}/{RUN}/manifest.json\n")
    return run_token.mint(root / ".git", RUN, SCRIPT)


def test_checkpoint_and_terminal_commit_land_declared_and_adopted_and_withhold_the_cotenant(
    submitted: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = submitted
    seed = _git(root, "rev-parse", "HEAD").strip()
    token = _stage_green_verify(root)
    why: dict = {}
    _blobs, withheld = checkpoint_hunks.checkpoint_own_blobs(root, RUN, list(PATHS), "", why)
    assert withheld == [COTENANT] and why[COTENANT] == checkpoint_hunks.NO_PRINT_REASON, why

    # What the stage does for a draft the ask names (`ask_stage`).
    hand_edit_record.record_adopted(root, RUN, sorted(adopted_draft.unchanged_paths(root, RUN)))
    monkeypatch.setattr(terminal_commit, "_ship_cited_sizing", lambda *a, **k: {})
    monkeypatch.setattr(terminal_commit, "_ledger_gate", lambda *a, **k: (None, None, []))
    out = terminal_commit._handler(
        {"script_path": SCRIPT, "incomplete_chunks": [], "inline_review": reviewed(), "run_id": RUN, "run_token": token},
        repo_root=root / ".git",
    )
    assert out.get("committed") is True, out
    landed = _git(root, "log", "--name-only", "--format=", f"{seed}..HEAD").split()
    assert DRAFT in landed and DECLARED in landed and COTENANT not in landed, out.get("sibling_withheld")
    assert COTENANT_LINE in (root / COTENANT).read_text(encoding="utf-8")


def test_red_verify_with_no_print_does_not_credit_the_adopted_or_cotenant_path(submitted: Path) -> None:
    _stage_green_verify(submitted)
    (record_dir(submitted, RUN) / "test-leg.json").write_text(
        json.dumps({"status": "fail", "tests_run": 3, "failing": ["t"]}), encoding="utf-8")
    _blobs, withheld = checkpoint_hunks.checkpoint_own_blobs(submitted, RUN, list(PATHS), "", {})
    assert {DRAFT, COTENANT} <= set(withheld)


def _halt_marker(root: Path, run_id: str, status: str, halted: str) -> None:
    marker = record_dir(root, run_id) / "halted.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    body = {"status": status, "halted": halted, "sizing_rel": SIZING}
    if status == "landed":
        body["sha"] = "a" * 40
    marker.write_text(json.dumps(body), encoding="utf-8")


def _started_marker(root: Path) -> Path:
    return stage_wait._path(root, "waiter").with_suffix(stage_wait._STARTED_SUFFIX)


def test_staged_recovery_runs_no_wave_before_its_release_and_one_after(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ask_spool import record as spool

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    _write(root, SIZING, "deliverable_id: dlv-waiter\n")
    _halt_marker(root, "waiter", "halted", SAME_REASON_REHALT)
    stage_wait.park(root, "waiter", ["b1"], [], session_id="s1", sizing_rel=SIZING)
    assert stage_wait.wake_on_end(root, "b1") == []
    assert stage_wait.read(root, "waiter")["started"] is False and not _started_marker(root).exists()
    assert spool.list_pending(str(root)) == []

    _halt_marker(root, "waiter", "halted", "parked")
    _halt_marker(root, "b1", "landed", "parked")
    run_token._wake_stage_waiters(root, "b1")
    assert stage_wait.read(root, "waiter")["started"] is True
    assert len(spool.list_pending(str(root))) == 1
