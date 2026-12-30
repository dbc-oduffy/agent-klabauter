"""dispatch.terminal_commit's commit leg declares, per path, the newer of the run session's last
recorded write and the run's newest review to ``ceremony.commit_v2`` (the delivery note: its own
post-write bytes) and refuses a path a peer rewrote after that."""

from __future__ import annotations

import hashlib
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from coordinator_core.session_hub_path import session_dir_for
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import terminal_commit
from coordinator_core.ops.dispatch_emit.commit_request import (
    ChunkCommit,
    CommitRequest,
    render_marker,
)
from coordinator_core.ops.dispatch_emit.tests import test_ask_run_product_commit as ask
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import repo as ask_repo  # noqa: F401 -- fixture
from coordinator_core.session import touch_record
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SID = "c4e53fa2-2bda-51b1-833a-cf629f2b0cb6"
REVIEWED = reviewed()
_TOKENS: dict = {}


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / "README.md").write_text("seed\n", encoding="utf-8", newline="")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    return root


def _script(repo: Path) -> str:
    request = CommitRequest(chunks=(ChunkCommit(id="C4", title="t4", paths=("a.py",)),))
    (repo / "run.mjs").write_text("// s\n" + render_marker(request) + "\n", encoding="utf-8", newline="")
    return "run.mjs"


def _record(repo: Path, rel: str, digest) -> None:
    sink = touch_record.sink_path(session_dir_for(repo / ".git", SID))
    touch_record.append_event(
        sink, session_id=SID, agent_id=None, verb="T", path=rel, content_hash=digest, kind="w",
    )


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


BASE = "a" * 40


def _review(repo: Path, reviewed: dict, at: float) -> None:
    """Store the run's review.prep reply the way review_prep does: a sidecar under the session's
    share dir naming the bytes it read (``reviewed_sha256``) at ``recorded_at``."""
    share = repo / ".coordinator-local" / "subagent-share" / SID
    share.mkdir(parents=True, exist_ok=True)
    fm = {
        "agent_type": "engine:prep-freeze", "plan_id": "p", "share_dir": "x", "run_base_sha": BASE,
        "verdict": "OK", "basis": "worktree", "whole_diff_path": "d", "product_files": len(reviewed),
        "foreign_claims": [], "slices": [{"id": "s", "files": sorted(reviewed)}],
        "whole_diff_sidecars": {}, "excluded": [],
        "sidecar_path": "x", "head": None, "paths": sorted(reviewed), "review_skip": None,
        "recorded_at": datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "reviewed_sha256": reviewed,
    }
    (share / f"manifest-run-1-{BASE[:12]}-prep.review-prep.md").write_text(
        f"---\n{yaml.safe_dump(fm)}---\n\nbody\n", encoding="utf-8"
    )


def _record_at(repo: Path, rel: str, digest, at: float) -> None:
    sink = touch_record.sink_path(session_dir_for(repo / ".git", SID))
    touch_record.append_event(
        sink, session_id=SID, agent_id=None, verb="T", path=rel, content_hash=digest, kind="w",
        timestamp=at,
    )


def _fire(repo: Path, monkeypatch, inline_review: dict = REVIEWED) -> tuple[dict, list]:
    from coordinator_core.ops.dispatch_emit import run_token

    script = _script(repo)
    token = _TOKENS.get(repo) or _TOKENS.setdefault(repo, run_token.mint(repo, "run-1", script))
    seen: list = []
    real = terminal_commit.reentrant_dispatch

    def spy(op, params, **kw):
        if op == "ceremony.commit_v2":
            seen.append(dict(params))
        return real(op, params, **kw)

    monkeypatch.setattr(terminal_commit, "reentrant_dispatch", spy)
    out = terminal_commit._handler(
        {"script_path": script, "incomplete_chunks": [], "inline_review": inline_review,
         "session_id": SID, "run_id": "run-1", "run_token": token},
        repo_root=repo / ".git",
    )
    return out, seen


def test_drift_since_the_runs_last_recorded_write_refuses(repo, monkeypatch):
    (repo / "a.py").write_text("B\n", encoding="utf-8", newline="")
    _record(repo, "a.py", _sha("A\n"))
    head = _git(["rev-parse", "HEAD"], repo)

    out, seen = _fire(repo, monkeypatch)

    assert out["committed"] is False
    assert out["refused"] == "blob-drift"
    assert out["blob_drift"][0]["path"] == "a.py"
    assert _git(["rev-parse", "HEAD"], repo) == head
    assert not out.get("receipts")
    assert seen[0]["expected_content_sha256"] == {"a.py": _sha("A\n")}


def test_a_refused_run_leaves_no_receipts_and_can_refire(repo, monkeypatch):
    (repo / "a.py").write_text("B\n", encoding="utf-8", newline="")
    _record(repo, "a.py", _sha("A\n"))
    out, _ = _fire(repo, monkeypatch)
    assert out["committed"] is False

    (repo / "a.py").write_text("A\n", encoding="utf-8", newline="")
    out, _ = _fire(repo, monkeypatch)
    assert out["committed"] is True, out


def test_matching_bytes_commit(repo, monkeypatch):
    (repo / "a.py").write_text("A\n", encoding="utf-8", newline="")
    _record(repo, "a.py", _sha("A\n"))
    out, seen = _fire(repo, monkeypatch)
    assert out["committed"] is True, out
    assert seen[0]["expected_content_sha256"] == {"a.py": _sha("A\n")}


def test_a_hashless_newest_event_carries_no_expectation(repo, monkeypatch):
    (repo / "a.py").write_text("B\n", encoding="utf-8", newline="")
    _record(repo, "a.py", _sha("A\n"))
    _record(repo, "a.py", None)
    out, seen = _fire(repo, monkeypatch)
    assert out["committed"] is True, out
    assert "expected_content_sha256" not in seen[0]


def test_only_committed_declared_paths_enter_the_expectation_map(repo, monkeypatch):
    (repo / "a.py").write_text("A\n", encoding="utf-8", newline="")
    _record(repo, "a.py", _sha("A\n"))
    _record(repo, "README.md", _sha("not-the-readme\n"))
    out, seen = _fire(repo, monkeypatch)
    assert out["committed"] is True, out
    declared = set(seen[0]["expected_content_sha256"])
    assert declared == {"a.py"}
    assert declared.isdisjoint(out["receipts"])


_WITH_BASE = {**REVIEWED, "prep": {"run_base_sha": BASE}}


def test_a_review_of_the_current_bytes_supersedes_an_older_session_write(repo, monkeypatch):
    (repo / "a.py").write_text("B\n", encoding="utf-8", newline="")
    _record_at(repo, "a.py", _sha("A\n"), 1000.0)
    _review(repo, {"a.py": _sha("B\n")}, 2000.0)
    out, seen = _fire(repo, monkeypatch, _WITH_BASE)
    assert out["committed"] is True, out
    assert seen[0]["expected_content_sha256"] == {"a.py": _sha("B\n")}


def test_a_rewrite_after_the_review_still_refuses_with_the_reviewed_hash(repo, monkeypatch):
    (repo / "a.py").write_text("C\n", encoding="utf-8", newline="")
    _record_at(repo, "a.py", _sha("A\n"), 1000.0)
    _review(repo, {"a.py": _sha("B\n")}, 2000.0)
    out, seen = _fire(repo, monkeypatch, _WITH_BASE)
    assert out["committed"] is False
    assert out["refused"] == "blob-drift"
    assert seen[0]["expected_content_sha256"] == {"a.py": _sha("B\n")}
    assert out["blob_drift"][0]["path"] == "a.py"


def test_a_session_write_after_the_review_wins(repo, monkeypatch):
    (repo / "a.py").write_text("C\n", encoding="utf-8", newline="")
    os.utime(repo / "a.py", (2500.0, 2500.0))
    _record_at(repo, "a.py", _sha("A\n"), 3000.0)
    _review(repo, {"a.py": _sha("B\n")}, 2000.0)
    (repo / "state" / "warp" / "run-1").mkdir(parents=True)
    (repo / "state" / "warp" / "run-1" / "run.json").write_text("{}", encoding="utf-8")
    out, seen = _fire(repo, monkeypatch, _WITH_BASE)
    assert out["refused"] == "blob-drift"
    assert seen[0]["expected_content_sha256"] == {"a.py": _sha("A\n")}
    assert "workflow.revise" in out["error"] and "run_id=run-1" in out["error"]
    assert "Re-review the current bytes" not in out["error"]


def test_the_remedy_names_a_registered_op():
    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    assert "workflow.revise" in OP_MODULE_MAP


def test_post_review_session_write_commits_when_the_bytes_are_the_reviewed_bytes(repo, monkeypatch):
    (repo / "a.py").write_text("B\n", encoding="utf-8", newline="")
    _record_at(repo, "a.py", _sha("A\n"), 3000.0)
    _review(repo, {"a.py": _sha("B\n")}, 2000.0)
    out, seen = _fire(repo, monkeypatch, _WITH_BASE)
    assert out["committed"] is True, out
    assert seen[-1]["expected_content_sha256"] == {"a.py": _sha("B\n")}


def test_on_an_equal_timestamp_the_session_write_wins(repo, monkeypatch):
    (repo / "a.py").write_text("C\n", encoding="utf-8", newline="")
    _record_at(repo, "a.py", _sha("A\n"), 2000.0)
    _review(repo, {"a.py": _sha("B\n")}, 2000.0)
    out, seen = _fire(repo, monkeypatch, _WITH_BASE)
    assert out["refused"] == "blob-drift"
    assert seen[0]["expected_content_sha256"] == {"a.py": _sha("A\n")}


def test_an_unparseable_review_stamp_is_no_review_basis(repo, monkeypatch):
    (repo / "a.py").write_text("C\n", encoding="utf-8", newline="")
    _record_at(repo, "a.py", _sha("A\n"), 1000.0)
    _review(repo, {"a.py": _sha("B\n")}, 2000.0)
    sidecar = next((repo / ".coordinator-local").rglob("*-prep.review-prep.md"))
    text = sidecar.read_text(encoding="utf-8")
    assert "Z'" in text
    sidecar.write_text(text.replace("Z'", "Z-garbage'"), encoding="utf-8", newline="")
    out, seen = _fire(repo, monkeypatch, _WITH_BASE)
    assert out["refused"] == "blob-drift"
    assert seen[0]["expected_content_sha256"] == {"a.py": _sha("A\n")}


def _integration(repo: Path, at: float) -> None:
    """The review wave's integration sidecar, stamped at ``at`` (its mtime is the moment the
    wave's applied fixes integrated)."""
    import os

    share = repo / ".coordinator-local" / "subagent-share" / SID
    share.mkdir(parents=True, exist_ok=True)
    f = share / "rev-stem.md"
    f.write_text("integration\n", encoding="utf-8", newline="")
    os.utime(f, (at, at))


def _stamp(repo: Path, rel: str, at: float) -> None:
    import os

    os.utime(repo / rel, (at, at))


_FIXED = {**_WITH_BASE, "fixes": 2}


def test_reviewer_fixes_applied_in_the_wave_commit_without_drift(repo, monkeypatch):
    (repo / "a.py").write_text("FIXED\n", encoding="utf-8", newline="")
    _record_at(repo, "a.py", _sha("A\n"), 1000.0)
    _review(repo, {"a.py": _sha("B\n")}, 2000.0)
    _stamp(repo, "a.py", 2500.0)
    _integration(repo, 3000.0)
    out, seen = _fire(repo, monkeypatch, _FIXED)
    assert out["committed"] is True, out
    assert seen[0]["expected_content_sha256"] == {"a.py": _sha("FIXED\n")}


def test_a_change_after_the_waves_fixes_integrated_still_refuses(repo, monkeypatch):
    (repo / "a.py").write_text("LATE\n", encoding="utf-8", newline="")
    _record_at(repo, "a.py", _sha("A\n"), 1000.0)
    _review(repo, {"a.py": _sha("B\n")}, 2000.0)
    _stamp(repo, "a.py", 3500.0)
    _integration(repo, 3000.0)
    out, seen = _fire(repo, monkeypatch, _FIXED)
    assert out["refused"] == "blob-drift"
    assert seen[0]["expected_content_sha256"] == {"a.py": _sha("B\n")}


def test_without_applied_fixes_the_post_review_bytes_still_refuse(repo, monkeypatch):
    (repo / "a.py").write_text("FIXED\n", encoding="utf-8", newline="")
    _record_at(repo, "a.py", _sha("A\n"), 1000.0)
    _review(repo, {"a.py": _sha("B\n")}, 2000.0)
    _stamp(repo, "a.py", 2500.0)
    _integration(repo, 3000.0)
    out, _ = _fire(repo, monkeypatch, {**_WITH_BASE, "fixes": 0})
    assert out["refused"] == "blob-drift"


def test_an_unresolved_integration_sidecar_keeps_the_review_expectation(repo, monkeypatch):
    (repo / "a.py").write_text("FIXED\n", encoding="utf-8", newline="")
    _record_at(repo, "a.py", _sha("A\n"), 1000.0)
    _review(repo, {"a.py": _sha("B\n")}, 2000.0)
    _stamp(repo, "a.py", 2500.0)
    out, _ = _fire(repo, monkeypatch, _FIXED)
    assert out["refused"] == "blob-drift"


def test_a_separator_bearing_integration_stem_does_not_resolve(repo, monkeypatch):
    (repo / "a.py").write_text("FIXED\n", encoding="utf-8", newline="")
    _record_at(repo, "a.py", _sha("A\n"), 1000.0)
    _review(repo, {"a.py": _sha("B\n")}, 2000.0)
    _stamp(repo, "a.py", 2500.0)
    _integration(repo, 3000.0)
    out, _ = _fire(repo, monkeypatch, {**_FIXED, "integration_stem": "../rev-stem"})
    assert out["refused"] == "blob-drift"


NOTE = "docs/delivery/run1.md"


def _call(repo: Path, **extra) -> dict:
    """The ask-run call over `ask`'s fixture, driven through the retained `dispatch.terminal_commit`."""
    params = {
        "script_path": "run.mjs", "incomplete_chunks": [], "inline_review": ask._REVIEWED, "session_id": ask._SID,
        "ledger_verdict": {"items": [{"id": "R1", "status": "met", "wired": True, "evidence": "verified"}]}, **extra,
    }
    return terminal_commit._handler(params, repo_root=repo / ".git")


def _count_commit_v2(monkeypatch) -> list:
    seen: list = []
    real = terminal_commit.reentrant_dispatch

    def counting(op, params, **kw):
        if op == "ceremony.commit_v2":
            seen.append(params)
        return real(op, params, **kw)

    monkeypatch.setattr(terminal_commit, "reentrant_dispatch", counting)
    return seen


def test_the_delivery_note_is_declared_at_the_bytes_its_verdicts_append_left(ask_repo, monkeypatch):
    ask._write(ask_repo, NOTE, "# delivered\n")
    ask._request(ask_repo, docs=(NOTE,))
    touch_record.append_event(
        touch_record.sink_path(session_dir_for(ask_repo / ".git", ask._SID)),
        session_id=ask._SID, agent_id=None, verb="T", path=NOTE,
        content_hash=_sha("# delivered\n"), kind="w", timestamp=1000.0,
    )
    calls = _count_commit_v2(monkeypatch)
    out = _call(ask_repo)
    assert out["committed"] is True, out
    final = (ask_repo / NOTE).read_bytes()
    assert b"## Verdicts" in final
    assert calls[0]["expected_content_sha256"][NOTE] == hashlib.sha256(final).hexdigest()


def test_a_foreign_edit_of_the_note_after_the_expectation_still_refuses(ask_repo, monkeypatch):
    ask._write(ask_repo, NOTE, "# delivered\n")
    ask._request(ask_repo, docs=(NOTE,))
    real = terminal_commit.reentrant_dispatch

    def foreign_edit_then_commit(op, params, **kw):
        if op == "ceremony.commit_v2":
            (ask_repo / NOTE).write_text("# foreign\n", encoding="utf-8", newline="")
        return real(op, params, **kw)

    monkeypatch.setattr(terminal_commit, "reentrant_dispatch", foreign_edit_then_commit)
    out = _call(ask_repo)
    assert out["committed"] is False
    assert out["refused"] == "blob-drift"
    assert out["blob_drift"][0]["path"] == NOTE


def _bookkeeping(repo: Path, slice_files: list, at: float) -> None:
    """The wave's engine-written integration record naming the paths it reviewed, stamped at ``at``."""
    import os

    share = repo / ".coordinator-local" / "subagent-share" / SID
    share.mkdir(parents=True, exist_ok=True)
    f = share / "rev-stem.md"
    f.write_text(f"---\n{yaml.safe_dump({'prep': {'slice_files': slice_files}})}---\n", encoding="utf-8", newline="")
    os.utime(f, (at, at))


def test_a_wave_fixed_path_with_no_stored_review_hash_commits(repo, monkeypatch):
    """A run whose prep was a test-runner sidecar stores no reviewed_sha256: the wave's own record
    of its slice files is then what admits the post-fix bytes."""
    (repo / "a.py").write_text("FIXED\n", encoding="utf-8", newline="")
    _record_at(repo, "a.py", _sha("A\n"), 1000.0)
    _stamp(repo, "a.py", 2500.0)
    _bookkeeping(repo, ["a.py"], 3000.0)
    out, seen = _fire(repo, monkeypatch, _FIXED)
    assert out["committed"] is True, out
    assert seen[0]["expected_content_sha256"] == {"a.py": _sha("FIXED\n")}


def test_a_path_outside_the_waves_slice_files_still_refuses(repo, monkeypatch):
    (repo / "a.py").write_text("FIXED\n", encoding="utf-8", newline="")
    _record_at(repo, "a.py", _sha("A\n"), 1000.0)
    _stamp(repo, "a.py", 2500.0)
    _bookkeeping(repo, ["b.py"], 3000.0)
    out, _ = _fire(repo, monkeypatch, _FIXED)
    assert out["refused"] == "blob-drift"


def test_a_change_after_a_slice_file_wave_integrated_still_refuses(repo, monkeypatch):
    (repo / "a.py").write_text("LATE\n", encoding="utf-8", newline="")
    _record_at(repo, "a.py", _sha("A\n"), 1000.0)
    _stamp(repo, "a.py", 3500.0)
    _bookkeeping(repo, ["a.py"], 3000.0)
    out, _ = _fire(repo, monkeypatch, _FIXED)
    assert out["refused"] == "blob-drift"


_WAVE_REL = ".coordinator-local/subagent-share/" + SID + "/reviewer.md"


def _wave_sidecar(repo: Path, done_at: float, rows=(), *, touched_at: float = None, prose_files=(), targets=()) -> None:
    """A review-wave reviewer's own sidecar: ``findings_ledger.verified_at`` is when it finished
    applying (``done_at``); its ledger block holds ``rows``; ``prose_files`` are named in a
    findings-section json block and ``targets`` in ``reviewed_targets``, neither of which is a
    fix. The file's mtime is ``touched_at`` (default ``done_at``): a later touch moves only it."""
    import json

    share = repo / ".coordinator-local" / "subagent-share" / SID
    share.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(done_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    fm = "\n".join(
        ["---", "reviewed_targets:", *([f"  - {t}" for t in targets] or ["  []"]),
         f"findings_ledger: {{rows: {len(rows)}, applied: {len(rows)}, verified_at: {stamp}}}", "---"]
    )
    prose = json.dumps([{"id": "p", "file": f, "before": "x", "after": "y", "verified": True} for f in prose_files])
    ledger = json.dumps(list(rows))
    f = share / "reviewer.md"
    f.write_text(
        f"{fm}\n\n## Findings\n\n```json\n{prose}\n```\n\n## Findings Ledger\n\n```json\n{ledger}\n```\n",
        encoding="utf-8", newline="",
    )
    at = touched_at if touched_at is not None else done_at
    os.utime(f, (at, at))


def _row(file: str, **over) -> dict:
    return {"id": "f1", "file": file, "before": "old", "after": "new", "verified": True, **over}


_WAVE_FIXED = {**_FIXED, "integration_stem": "bookkeeping-stem-no-file", "wave_sidecar_paths": [_WAVE_REL]}


def _drifted_a(repo: Path, text: bytes = b"FIXED\n", mtime: float = 2500.0) -> None:
    (repo / "a.py").write_bytes(text)  # bytes: write_text would CRLF the hash on Windows
    _record_at(repo, "a.py", _sha("A\n"), 1000.0)
    _stamp(repo, "a.py", mtime)


def test_a_verified_ledger_row_commits_when_no_integration_record_resolves(repo, monkeypatch):
    """The bookkeeping stem names no file on disk: the reviewer's own sidecar supplies the fixed
    paths (its verified ledger rows) and the moment it finished (its recorded verified_at)."""
    _drifted_a(repo)
    _wave_sidecar(repo, 3000.0, [_row("a.py")])
    out, seen = _fire(repo, monkeypatch, _WAVE_FIXED)
    assert out["committed"] is True, out
    assert seen[0]["expected_content_sha256"] == {"a.py": touch_record.compute_content_hash(repo / "a.py")}


@pytest.mark.parametrize(
    "rows",
    [
        [_row("a.py", verified=False)],
        [_row("a.py", status="suspended")],
        [_row("a.py", before="", after="")],
        [_row("b.py")],
    ],
    ids=["unverified", "suspended", "no-change", "other-file"],
)
def test_a_ledger_row_that_is_not_an_applied_fix_of_the_path_still_refuses(rows, repo, monkeypatch):
    _drifted_a(repo)
    _wave_sidecar(repo, 3000.0, rows)
    out, _ = _fire(repo, monkeypatch, _WAVE_FIXED)
    assert out["refused"] == "blob-drift"


def test_a_path_only_named_by_the_reviewer_still_refuses(repo, monkeypatch):
    """Named in a findings-prose json block, a reviewed_targets file and a reviewed_targets dir
    is reviewed, not fixed."""
    _drifted_a(repo)
    _wave_sidecar(repo, 3000.0, [], prose_files=["a.py"], targets=["working-tree:a.py", "working-tree:./"])
    out, _ = _fire(repo, monkeypatch, _WAVE_FIXED)
    assert out["refused"] == "blob-drift"


def test_a_change_after_the_reviewer_finished_still_refuses(repo, monkeypatch):
    _drifted_a(repo, b"LATE\n", mtime=3500.0)
    _wave_sidecar(repo, 3000.0, [_row("a.py")])
    out, _ = _fire(repo, monkeypatch, _WAVE_FIXED)
    assert out["refused"] == "blob-drift"


def test_a_later_touch_of_the_reviewer_sidecar_does_not_widen_the_window(repo, monkeypatch):
    """A foreign edit between the reviewer's recorded finish and a later bookkeeping touch of its
    sidecar is drift: the anchor is verified_at, not the file's mtime."""
    _drifted_a(repo, b"FOREIGN\n", mtime=3500.0)
    _wave_sidecar(repo, 3000.0, [_row("a.py")], touched_at=4000.0)
    out, _ = _fire(repo, monkeypatch, _WAVE_FIXED)
    assert out["refused"] == "blob-drift"


def test_a_reviewer_sidecar_with_no_recorded_finish_adopts_nothing(repo, monkeypatch):
    _drifted_a(repo)
    _wave_sidecar(repo, 3000.0, [_row("a.py")])
    f = repo / ".coordinator-local" / "subagent-share" / SID / "reviewer.md"
    f.write_text(f.read_text(encoding="utf-8").replace("verified_at", "seen_at"), encoding="utf-8", newline="")
    out, _ = _fire(repo, monkeypatch, _WAVE_FIXED)
    assert out["refused"] == "blob-drift"
