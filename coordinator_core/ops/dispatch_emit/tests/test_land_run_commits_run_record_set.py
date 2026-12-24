"""dispatch.land_run commits the run's whole record set (untracked run-dir files, untracked declared
record writes, dirty declared record edits) in the landing commit, adds no process spawn for it, and
leaves a peer-held record write out."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.benchmarks.spawn_counter import _count_spawns_attributed
from coordinator_core.ops.dispatch_emit import completion_receipt as cr
from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit import own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER, RECORD_DIR_ROOT, RUN_DIR_ROOT, StageManifest
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_run_dir_committed_at_terminal import (
    DLV,
    NEW_RECORD,
    PLAN,
    RUN,
    SID,
    SIZING,
    TRACKED_RECORD,
    UNLANDED_BY_RUN,
    _git,
    _verdict,
    _write,
    repo,
)

pytestmark = [
    pytest.mark.spawns_process, pytest.mark.cadence,
    pytest.mark.usefixtures("no_ambient_session"),
]

RUN_DIR = f"{RECORD_DIR_ROOT}/{RUN}"
SCRATCH_DIR = f"{RUN_DIR_ROOT}/{RUN}"
PROMPT = f"{RUN_DIR}/prompts/row-prompt.md"
PEER_RECORD = "state/run-evidence/peer.md"


def _repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "repo") -> Path:
    root = tmp_path / name
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    _write(root, ".gitignore", "scratch/\n.coordinator-local/\n")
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
    _write(root, f"{SCRATCH_DIR}/commit-request.txt", render_marker(request) + "\n")
    manifest = StageManifest(
        run_dir=SCRATCH_DIR, rows=(), review_declared_paths=(TRACKED_RECORD, NEW_RECORD, PEER_RECORD),
        marker_path=f"{SCRATCH_DIR}/commit-request.txt",
    )
    _write(root, f"{SCRATCH_DIR}/manifest.json", json.dumps(manifest.to_json()))
    _write(root, f"{RUN_DIR}/manifest.json", json.dumps(manifest.to_json()))
    _write(root, "run.mjs", f"// emitted\n{ASK_MANIFEST_MARKER}{SCRATCH_DIR}/manifest.json\n")
    _write(root, UNLANDED_BY_RUN, "a\n")
    rl.start(root, RUN, all_of_pm_ask=False)
    own_edit_journal.append(record_dir(root, RUN), UNLANDED_BY_RUN, "write", "", "a\n")
    rl.bind(root, RUN, SIZING)
    rl.revise(root, RUN, verbatim="and the second piece")
    monkeypatch.setattr(cr, "_actual_loe", lambda r, s: "S")
    monkeypatch.setattr(land_run, "_launch_close_job", lambda *a, **k: True)
    monkeypatch.setattr(
        "coordinator_core.session.claims.list_claims_by_session_checked", lambda sid, cwd=None, classes=None: ([], [])
    )
    return root


def _the_run_writes(root: Path) -> None:
    manifest = json.loads((root / RUN_DIR / "manifest.json").read_text(encoding="utf-8"))
    manifest["head_sha"] = _git(root, "rev-parse", "HEAD").strip()
    manifest["write_baseline"] = {TRACKED_RECORD: _git(root, "rev-parse", f"HEAD:{TRACKED_RECORD}").strip()}
    _write(root, f"{RUN_DIR}/manifest.json", json.dumps(manifest))
    _write(root, PROMPT, "prompt\n")
    _write(root, NEW_RECORD, "evidence\n")
    _write(root, TRACKED_RECORD, "edited by the run\n")
    own_edit_journal.append(root / RUN_DIR, TRACKED_RECORD, "edit", "seed\n", "edited by the run\n", run_id=RUN)
    prints = {NEW_RECORD: blob_sha(b"evidence\n"), TRACKED_RECORD: blob_sha(b"edited by the run\n")}
    _write(root, f"{RUN_DIR}/write_prints.json", json.dumps(prints))


def _land(root: Path) -> dict:
    token = run_token.mint(root, RUN, "run.mjs", session_id=SID)
    return land_run._handler(
        {
            "script_path": "run.mjs", "incomplete_chunks": [], "inline_review": reviewed(), "session_id": SID,
            "run_id": RUN, "run_token": token, "ledger_verdict": _verdict("met"),
        },
        repo_root=root / ".git",
    )


def _landed(root: Path) -> set:
    return set(_git(root, "show", "--name-only", "--format=", "HEAD").split())


def test_the_landing_commit_carries_the_whole_run_record_set(tmp_path, monkeypatch) -> None:
    root = _repo(tmp_path, monkeypatch)
    _the_run_writes(root)

    out = _land(root)

    assert out.get("committed") is True, {k: out.get(k) for k in ("refused", "error", "withheld")}
    assert {NEW_RECORD, TRACKED_RECORD} <= _landed(root)
    assert PROMPT not in _landed(root)  # a nested run-dir file is box-local
    assert _git(root, "ls-files", "--others", "--exclude-standard", "--", NEW_RECORD).split() == []
    assert _git(root, "diff", "--name-only", "--", TRACKED_RECORD).split() == []


def test_an_untracked_record_write_the_run_never_printed_is_not_landed(tmp_path, monkeypatch) -> None:
    root = _repo(tmp_path, monkeypatch)
    _the_run_writes(root)
    _write(root, PEER_RECORD, "someone else's\n")

    out = _land(root)

    assert out.get("committed") is True, out
    assert PEER_RECORD not in _landed(root)
    assert PEER_RECORD in _git(root, "ls-files", "--others", "--exclude-standard").split()


def test_a_peer_held_record_write_stays_out_of_the_commit(tmp_path, monkeypatch) -> None:
    root = _repo(tmp_path, monkeypatch)
    _the_run_writes(root)
    monkeypatch.setattr(
        land_run, "_peer_held",
        lambda root_, paths, *a, **k: {p: ["peer-session"] for p in paths if p == NEW_RECORD},
    )

    out = _land(root)

    assert out.get("committed") is True, out
    landed = _landed(root)
    assert NEW_RECORD not in landed
    assert {TRACKED_RECORD} <= landed


def _landed_at(root: Path, sha: str) -> set:
    return set(_git(root, "show", "--name-only", "--format=", sha).split())


def test_the_stamps_written_after_the_landing_commit_are_named_under_record_commit(repo) -> None:
    _the_run_writes(repo)

    out = _land(repo)

    assert out.get("committed") is True, {k: out.get(k) for k in ("refused", "error")}
    landing = _landed_at(repo, out["sha"])
    assert {NEW_RECORD, TRACKED_RECORD} <= landing
    record = out.get("record_commit")
    assert record and record.get("sha") and "error" not in record, record
    assert f"{RUN_DIR}/run-outcome.json" in record["paths"]
    assert f"{RUN_DIR}/run-stage.json" not in record["paths"]  # no cross-box reader
    assert not set(record["paths"]) & landing
    assert f"{RUN_DIR}/run-outcome.json" not in _git(repo, "ls-files", "--others", "--exclude-standard").split()


def test_no_record_commit_when_the_landing_left_no_record_file_owed(tmp_path, monkeypatch) -> None:
    root = _repo(tmp_path, monkeypatch)
    _the_run_writes(root)

    out = _land(root)

    assert out.get("committed") is True, out
    assert "record_commit" not in out


def _refused_land(root: Path, token: str | None = None) -> dict:
    token = token or run_token.mint(root, RUN, "run.mjs", session_id=SID)
    return land_run._handler(
        {
            "script_path": "run.mjs", "incomplete_chunks": [], "inline_review": reviewed(), "session_id": SID,
            "run_id": RUN, "run_token": token, "ledger_verdict": _verdict("not_met"),
        },
        repo_root=root / ".git",
    )


def test_a_refused_landing_commits_the_run_record_and_never_the_product(repo) -> None:
    _the_run_writes(repo)

    out = _refused_land(repo)

    assert out.get("committed") is not True and out.get("refused"), {k: out.get(k) for k in ("committed", "refused", "error")}
    record = out.get("record_commit")
    assert record and record.get("sha") and "error" not in record, record
    assert {NEW_RECORD} <= set(record["paths"])
    assert UNLANDED_BY_RUN not in record["paths"]
    assert PROMPT not in record["paths"]
    assert _git(repo, "ls-files", "--others", "--exclude-standard", "--", NEW_RECORD).split() == []


def test_a_refusal_under_a_wrong_token_commits_no_record(repo) -> None:
    _the_run_writes(repo)
    head = _git(repo, "rev-parse", "HEAD").strip()

    out = _refused_land(repo, token="not-the-run-token")

    assert out.get("committed") is not True and out.get("refused"), out
    assert "record_commit" not in out
    assert _git(repo, "rev-parse", "HEAD").strip() == head
    assert NEW_RECORD in _git(repo, "ls-files", "--others", "--exclude-standard").split()


def test_landing_the_record_set_adds_no_process_spawn(tmp_path, monkeypatch) -> None:
    base_root = _repo(tmp_path, monkeypatch, "base")
    _the_run_writes(base_root)
    monkeypatch.setattr(land_run, "_run_record_paths", lambda *a, **k: [])
    monkeypatch.setattr(land_run, "_commit_owed_record", lambda *a, **k: None)
    with _count_spawns_attributed(monkeypatch) as base:
        _land(base_root)
    base_count = len(base)
    monkeypatch.undo()

    root = _repo(tmp_path, monkeypatch, "with-set")
    _the_run_writes(root)
    monkeypatch.setattr(land_run, "_commit_owed_record", lambda *a, **k: None)
    with _count_spawns_attributed(monkeypatch) as spawns:
        out = _land(root)

    assert out.get("committed") is True, out
    assert not [s for s in spawns if "check-ignore" in s.argv]
    assert len(spawns) == base_count, [s.argv for s in spawns]
