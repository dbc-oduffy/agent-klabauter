"""Closing the second of two workstreams in one session lists only its own commits and runs.

The CLI legs run `workstream-complete-assemble brief` as a subprocess against a real repo and session
holding workstream A, workstream B and one commit carrying no `Deliverable-Id`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import coordinator_core.workstream_complete as wsc
from coordinator_core.testing import git_setup
from coordinator_core.ops.ceremony import wsc_disposition
from coordinator_core.ops.dispatch_emit import run_close as rc
from coordinator_core.ops.dispatch_emit.run_close import LegResult
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.subagent_sandbox import provision_report

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NO_WINDOW = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
SID = "77777777-7777-4777-8777-777777777777"
DLV_A = "dlv-aaaaaaaa"
DLV_B = "dlv-bbbbbbbb"
PLAN_A = "docs/plans/plan-a.md"
PLAN_B = "docs/plans/plan-b.md"
BIN = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "workstream-complete-assemble.py"


def _git(root: Path, *args: str, env: dict | None = None) -> str:
    return git_setup.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True,
        env={**os.environ, **(env or {})}, **_NO_WINDOW,
    ).stdout.strip()


def _commit(root: Path, rel: str, when: str, *trailers: str) -> str:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{rel}\n", encoding="utf-8")
    _git(root, "add", rel)
    body = "\n".join(trailers)
    _git(
        root, "commit", "-q", "-m", f"add {rel}\n\n{body}\n",
        env={"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when},
    )
    return _git(root, "rev-parse", "HEAD")


def _plan(root: Path, rel: str, deliverable_id: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nstatus: executing\ndeliverable_id: {deliverable_id}\n---\n\n# {rel}\n", encoding="utf-8"
    )


def _close(root: Path, run_id: str, plan_rel: str | None) -> None:
    legs = {leg: LegResult("ran", "") for leg in ("review", "baton-drain", "post-close")}
    rc.write_close_job(
        root, run_id, [], datetime.now(timezone.utc) + timedelta(minutes=5), session_id=SID,
        plan_rel=plan_rel, claimed_batons=(), completion_entry=None, settled=legs,
    )


class Session:
    def __init__(self, root: Path, a: str, b: str, u: str) -> None:
        self.root, self.a, self.b, self.u = root, a, b, u


@pytest.fixture
def session(tmp_path: Path) -> Session:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / ".git" / "info" / "exclude").write_text(".coordinator-local/\nstate/\n", encoding="utf-8")
    seed = _commit(root, "seed.txt", "2026-12-01T09:00:00+00:00")
    claim = hub_for_common(root / ".git") / SID
    claim.mkdir(parents=True)
    (claim / "head_at_start").write_text(seed, encoding="utf-8")
    sid_trailer = f"Session-Id: {SID}"
    a = _commit(root, "lib/a.py", "2026-12-01T10:00:00+00:00", sid_trailer, f"Deliverable-Id: {DLV_A}")
    b = _commit(root, "lib/b.py", "2026-12-01T12:00:00+00:00", sid_trailer, f"Deliverable-Id: {DLV_B}")
    u = _commit(root, "lib/u.py", "2026-12-01T13:00:00+00:00", sid_trailer)
    _plan(root, PLAN_A, DLV_A)
    _plan(root, PLAN_B, DLV_B)
    _close(root, "run-a", PLAN_A)
    _close(root, "run-b", PLAN_B)
    _close(root, "run-none", None)
    return Session(root, a, b, u)


def _cli(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k not in {"CODEX_THREAD_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"}}
    env["COORDINATOR_SESSION_ID"] = SID
    # The served-entrypoint mark keeps the trampoline in this process tree: unset, it routes through a
    # live warm server that runs a different engine copy.
    env["COORDINATOR_SERVED_ENTRYPOINT"] = "workstream-complete-assemble"
    return subprocess.run(
        [sys.executable, str(BIN), "brief", *args], cwd=root, capture_output=True, text=True, env=env,
        timeout=300, **_NO_WINDOW,
    )


def _scope(proc: subprocess.CompletedProcess[str]) -> dict:
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads(proc.stdout)["gates"]["workstream_scope"]


def test_plan_flag_lists_only_the_workstreams_own_commits_and_runs(session: Session) -> None:
    scope = _scope(_cli(session.root, "--plan", PLAN_B))
    assert scope["verdict"] == "scoped"
    assert scope["deliverable_id"] == DLV_B
    assert scope["own_commits"] == [session.b]
    assert scope["out_of_workstream_commits"] == [session.a]
    assert scope["unattributed_commits"] == [session.u]
    assert scope["own_runs"] == ["run-b"]
    assert scope["out_of_workstream_runs"] == ["run-a"]
    assert scope["unattributed_runs"] == ["run-none"]


def test_commits_flag_scopes_a_planless_close(session: Session) -> None:
    scope = _scope(_cli(session.root, "--commits", session.b[:12]))
    assert scope["verdict"] == "scoped"
    assert scope["own_commits"] == [session.b]
    assert scope["out_of_workstream_commits"] == [session.a]
    assert scope["unattributed_commits"] == [session.u]


def test_no_flag_with_two_deliverables_is_ambiguous_and_lists_nothing_as_own(session: Session) -> None:
    scope = _scope(_cli(session.root))
    assert scope["verdict"] == "ambiguous"
    assert scope["own_commits"] == [] and scope["out_of_workstream_commits"] == []


def test_a_commits_sha_outside_the_session_is_refused_by_name(session: Session) -> None:
    proc = _cli(session.root, "--commits", "deadbeefcafe")
    assert proc.returncode == wsc.EXIT_USAGE
    assert "deadbeefcafe" in proc.stderr


def test_a_review_stamped_after_the_workstreams_commits_passes_the_receipt_gate(session: Session) -> None:
    sidecar_dir = session.root / "state" / "subagent-share" / SID
    sidecar_dir.mkdir(parents=True)
    doc = (
        f"---\nstatus: complete\nagent_type: coordinator:code-reviewer\nlead_session_id: {SID}\n"
        "commits: []\n---\n\n## Findings\n\nReal review content here.\n"
    )
    doc = provision_report._splice_review_receipt(
        doc, SID, "deadbeef01", "coordinator:code-reviewer", "2026-12-01T12:30:00+00:00"
    )
    (sidecar_dir / "code-reviewer.deadbeef01.md").write_text(doc, encoding="utf-8")

    scoped = json.loads(_cli(session.root, "--plan", PLAN_B).stdout)["gates"]["review_receipt"]
    assert scoped["blocks"] is False, scoped
    whole = json.loads(_cli(session.root, "--commits", f"{session.a[:12]},{session.b[:12]},{session.u[:12]}").stdout)
    assert whole["gates"]["review_receipt"]["blocks"] is True


@pytest.fixture
def in_process(session: Session, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setattr(
        wsc,
        "compute_session_shape_gate",
        lambda _root, history=None: wsc.SessionShapeGate(
            sid=SID, disposition=wsc_disposition.SINGLE_SESSION, consumed_handoff="", diagnostics=[],
            consumed_handoff_paths=(), detection={},
        ),
    )
    return session


def _scale(session: Session, **extra) -> dict:
    decisions = {
        "executor_dispatched": True, "shared_schema_touched": False, "stage_paths": [],
        "governing_plan_path": PLAN_B, **extra,
    }
    return wsc.brief(decisions=decisions, repo_root=session.root)["gates"]["review_scale"]


def test_an_unattributed_reviewable_commit_withholds_the_permissive_scale(in_process: Session) -> None:
    scale = _scale(in_process)
    assert scale["resolved"] is False
    assert in_process.u[:10] in scale["reason"]


def test_commits_flag_states_ownership_and_stops_the_withholding(in_process: Session) -> None:
    scale = _scale(in_process, workstream_commits=[in_process.b])
    assert scale["resolved"] is True


def test_a_record_only_unattributed_commit_withholds_nothing(in_process: Session) -> None:
    _git(in_process.root, "reset", "-q", "--hard", in_process.b)
    _commit(in_process.root, "docs/notes/record.md", "2026-12-01T13:00:00+00:00", f"Session-Id: {SID}")
    scale = _scale(in_process)
    assert scale["resolved"] is True, scale
