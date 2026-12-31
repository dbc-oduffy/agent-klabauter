"""Every terminal of a run (landed, halted, refused) commits the run's dir and its declared record writes: none is left untracked or dirty."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.install.runtime_ignore_apply import STATE_WARP_BLOCK_RULES
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import completion_receipt as cr
from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit import own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_record_check, run_token, terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_MANIFEST_MARKER,
    HALTED_RECORD_PARAM,
    RECORD_DIR_ROOT,
    RUN_DIR_ROOT,
    StageManifest,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.ops.dispatch_emit.run_record_set import run_record_set
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

DLV = "dlv-alpha-aaaaaa"
RUN = "run1"
SIZING = "state/sizings/20260101-a.yaml"
PLAN = "docs/plans/p.md"
SID = "11111111-2222-3333-4444-555555555555"
RUN_DIR = f"{RECORD_DIR_ROOT}/{RUN}"
TRACKED_RECORD = "docs/wiki/note.md"
NEW_RECORD = "state/run-evidence/e1.md"
UNLANDED_BY_RUN = "a.py"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    _write(root, ".gitignore", "\n".join(["scratch/", ".coordinator-local/", *STATE_WARP_BLOCK_RULES]) + "\n")
    _write(root, "README.md", "seed\n")
    _write(root, TRACKED_RECORD, "seed\n")
    _write(
        root, SIZING,
        "schema: sizing-object\nintent: Test intent, verbatim.\nestimate:\n  tshirt: S\n  provisional: true\n"
        "route: spec-dispatch\ndetents: []\nfork: null\nxl_exit: null\nstatus: routed\n"
        "premise:\n  provenance: read\n  evidence: fixture\npm_verbatims:\n- turn: 1\n  text: ship a.py\n",
    )
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    _write(
        root, PLAN,
        f"---\ntitle: p\ndeliverable_id: {DLV}\nsizing_object: {SIZING}\nprime_exit_criterion:\n"
        "  statement: done\n  falsifier:\n    how: pytest t.py::test_x -q\n    expected_when_true: passes\n---\n\n"
        "## Tasks\n\n```yaml plan-tasks\n- id: C1\n  title: t\n  disposition: open\n  body: |\n    b\n```\n",
    )
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t", paths=(UNLANDED_BY_RUN,)),), deliverable_id=DLV, plan_path=PLAN)
    _write(root, f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt", render_marker(request) + "\n")
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{RUN}", rows=(), review_declared_paths=(TRACKED_RECORD, NEW_RECORD),
        marker_path=f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt",
    )
    _write(root, UNLANDED_BY_RUN, "a\n")
    rl.start(root, RUN, all_of_pm_ask=False)
    rl.bind(root, RUN, SIZING)
    own_edit_journal.append(record_dir(root, RUN), UNLANDED_BY_RUN, "write", "", "a\n")
    rl.revise(root, RUN, verbatim="and the second piece")
    # trap: record_dir resolves to scratch/warp only while state/warp/<run> is absent; a manifest left in scratch hides the declared writes.
    _write(root, f"{RUN_DIR}/manifest.json", json.dumps(manifest.to_json()))
    _write(root, "run.mjs", f"// emitted\n{ASK_MANIFEST_MARKER}{RUN_DIR}/manifest.json\n")
    for name in (rl.RUN_FILE, "requirements.md"):
        src = root / RUN_DIR_ROOT / RUN / name
        if src.is_file():
            _write(root, f"{RUN_DIR}/{name}", src.read_text(encoding="utf-8"))
            src.unlink()
    monkeypatch.setattr(cr, "_actual_loe", lambda r, s: "S")
    monkeypatch.setattr(land_run, "_launch_close_job", lambda *a, **k: True)
    monkeypatch.setattr(
        "coordinator_core.session.claims.list_claims_by_session_checked", lambda sid, cwd=None, classes=None: ([], [])
    )
    return root


def _the_run_writes(root: Path) -> list:
    """An untracked run-dir file, an untracked declared record write and a dirty tracked declared edit, with the run's write prints."""
    _write(root, f"{RUN_DIR}/returns.json", "{}\n")
    _write(root, NEW_RECORD, "evidence\n")
    _write(root, TRACKED_RECORD, "edited by the run\n")
    prints = {NEW_RECORD: blob_sha(b"evidence\n"), TRACKED_RECORD: blob_sha(b"edited by the run\n")}
    _write(root, f"{RUN_DIR}/write_prints.json", json.dumps(prints))
    return [RUN_DIR, NEW_RECORD, TRACKED_RECORD]


def _left_over(root: Path, owned: list) -> dict:
    return {
        "untracked": _git(root, "ls-files", "--others", "--exclude-standard", "--", *owned).split(),
        "dirty": _git(root, "diff", "--name-only", "--", *owned).split(),
    }


def _verdict(second: str) -> dict:
    met = {"met_by": UNLANDED_BY_RUN, "wired": True} if second == "met" else {}
    return {"items": [
        {"id": "R1", "status": "met", "met_by": UNLANDED_BY_RUN, "wired": True},
        {"id": "R2", "status": second, **met},
    ]}


def _land(root: Path) -> dict:
    token = run_token.mint(root, RUN, "run.mjs", session_id=SID)
    return land_run._handler(
        {
            "script_path": "run.mjs", "incomplete_chunks": [], "inline_review": reviewed(), "session_id": SID,
            "run_id": RUN, "run_token": token,
            "ledger_verdict": _verdict("met"),
        },
        repo_root=root / ".git",
    )


def _halt(root: Path) -> dict:
    return terminal_commit._handler(
        {
            "script_path": "run.mjs", "run_id": RUN,
            HALTED_RECORD_PARAM: {"halted": "refusal", "reason": "sizing refused: estimate L needs a PM touchpoint"},
        },
        repo_root=root / ".git",
    )


def _refuse(root: Path) -> dict:
    token = run_token.mint(root, RUN, "run.mjs", session_id=SID)
    return terminal_commit._handler(
        {
            "script_path": "run.mjs", "incomplete_chunks": [], "inline_review": reviewed(), "session_id": SID,
            "run_id": RUN, "run_token": token,
            "ledger_verdict": _verdict("not_met"),
        },
        repo_root=root / ".git",
    )


_TERMINALS = {"landed": (_land, True, None), "halted": (_halt, True, None), "refused": (_refuse, False, "ledger-unmet")}


@pytest.mark.parametrize("terminal", sorted(_TERMINALS))
def test_a_terminal_leaves_nothing_under_the_run_dir_or_its_record_writes_unnamed(repo, terminal) -> None:
    call, committed, refused = _TERMINALS[terminal]
    owned = _the_run_writes(repo)
    owed = run_record_set(repo, RUN)
    assert {NEW_RECORD, f"{RUN_DIR}/returns.json"} <= set(owed.untracked) and TRACKED_RECORD in owed.dirty_tracked, owed

    out = call(repo)

    shown = {k: out.get(k) for k in ("committed", "refused", "error", "sha")}
    assert out.get("committed", False) is committed and out.get("refused") == refused, shown
    left = _left_over(repo, owned)
    named = {*(out.get("withheld") or ()), *((out.get("record_commit") or {}).get("withheld") or ())}
    assert not {p for p in (*left["untracked"], *left["dirty"]) if p not in named}, (left, out.get("record_commit"))
    assert not [p for p in (*left["untracked"], *left["dirty"]) if p.startswith(RUN_DIR + "/")], left


def _halt_via_land(root: Path) -> dict:
    return land_run._handler(
        {HALTED_RECORD_PARAM: {"halted": "refusal", "run_id": RUN, "reason": "refused"}, "run_id": RUN, "script_path": "run.mjs"},
        repo_root=root / ".git",
    )


@pytest.mark.parametrize("call", [_land, _halt, _halt_via_land], ids=["landed", "halted", "halted-via-land"])
def test_the_record_check_passes_after_a_real_terminal(repo, call) -> None:
    _write(repo, f"{RUN_DIR}/returns.json", "{}\n")
    _write(repo, f"{RUN_DIR}/ask.md", "ask\n")

    out = call(repo)

    assert out.get("committed") is True, out
    assert run_record_check.main(["--repo", str(repo), "--run", RUN]) == 0, out
