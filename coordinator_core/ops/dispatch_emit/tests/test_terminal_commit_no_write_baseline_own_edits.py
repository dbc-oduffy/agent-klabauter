"""A tracked path with no write_baseline and no recorded write is left dirty, declared or not; a new one still refuses."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.session_hub_path import session_dir_for
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import hunk_provenance as hp
from coordinator_core.ops.dispatch_emit import hand_edit_record, run_token, terminal_commit
from coordinator_core.ops.dispatch_emit import write_baseline as wb
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_MANIFEST_MARKER,
    RUN_DIR_ROOT,
    ManifestRow,
    StageManifest,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.session import core as session_core
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SELF = "5e1f0000-0000-4000-8000-0000000000e1"
DECLARED = "pkg/declared.py"
UNDECLARED = "pkg/undeclared.py"
BASED = "pkg/based.py"
RUN = f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-cccccc"
_REVIEWED = reviewed()


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout.strip()


def _build(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / "pkg").mkdir()
    for rel in (DECLARED, UNDECLARED, BASED):
        (root / rel).write_text("a = 1\nb = 2\n", encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SELF)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    session_core.init(SELF, cwd=str(root))
    rdir = root / "state" / "warp" / RUN
    rdir.mkdir(parents=True)
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{RUN}",
        rows=(ManifestRow(
            id="C1", agent_type="coordinator:executor", model="sonnet", brief_path="b.md",
            writes=(DECLARED,), wave=0,
        ),),
        review_declared_paths=(),
        marker_path=f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt",
        write_baseline=wb.capture(root, [BASED]),
    )
    (rdir / "manifest.json").write_text(json.dumps(manifest.to_json()), encoding="utf-8")
    run_token.mint(root, RUN, "run.mjs", session_id=SELF)
    return root


def _fire(root: Path, *paths: str) -> dict:
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t1", paths=tuple(paths)),))
    marker = root / RUN_DIR_ROOT / RUN / "commit-request.txt"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(render_marker(request) + "\n", encoding="utf-8")
    (root / "run.mjs").write_text(
        f"{ASK_MANIFEST_MARKER}state/warp/{RUN}/manifest.json\n", encoding="utf-8"
    )
    params = {
        "inline_review": _REVIEWED, "script_path": "run.mjs", "incomplete_chunks": [],
        "session_id": SELF, "run_id": RUN,
    }
    return terminal_commit._handler(params, repo_root=root / ".git")


def _assert_only_run_records_since(root: Path, head: str) -> None:
    changed = _git(["diff", "--name-only", head, "HEAD"], root).split()
    assert all(p.startswith("state/") for p in changed), changed


def test_declared_path_without_baseline_is_left_dirty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _build(tmp_path, monkeypatch)
    seed = _git(["rev-parse", "HEAD"], root)
    (root / DECLARED).write_text("a = 1\nb = 3\n", encoding="utf-8")

    out = _fire(root, DECLARED)

    assert out["committed"] is False and out["refused"] == "land-not-landed", out
    assert out["unlanded_paths"] == [DECLARED], out
    _assert_only_run_records_since(root, seed)
    assert (root / DECLARED).read_text(encoding="utf-8").splitlines()[1] == "b = 3"
    assert DECLARED in out["foreign_excluded"], out


@pytest.mark.parametrize("peer_holds", [False, True])
def test_a_row_that_adopts_stranded_work_lands_it_unless_a_peer_holds_the_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, peer_holds) -> None:
    root = _build(tmp_path, monkeypatch)
    seed = _git(["rev-parse", "HEAD"], root)
    manifest = root / "state" / "warp" / RUN / "manifest.json"
    doc = json.loads(manifest.read_text(encoding="utf-8"))
    doc["rows"][0]["adopts_stranded"] = True
    manifest.write_text(json.dumps(doc), encoding="utf-8")
    journaled_write(root, RUN, DECLARED, "a = 1\nb = 3\n")

    if peer_holds:
        assert hp._declared_proven_own(root, RUN, DECLARED, ["another-run"]) is False
        assert _git(["rev-parse", "HEAD"], root) == seed
        return
    # The stage of an adopting row records the bytes it adopts before it writes its manifest.
    manifest.unlink()
    hand_edit_record.record_adopted(root, RUN, [DECLARED])
    manifest.write_text(json.dumps(doc), encoding="utf-8")
    out = _fire(root, DECLARED)

    assert out["committed"] is True and "unlanded_paths" not in out, out
    assert _git(["show", f"HEAD:{DECLARED}"], root).splitlines() == ["a = 1", "b = 3"]


TYPED = "typed = 0  # nobody recorded this line\n"


def _own(root: Path, kind: str, old: str, new: str) -> None:
    """The run's own Edit or whole-file Write of DECLARED, recorded as the hooks record it: journal, print, touch."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal, run_write_prints
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.session import touch_record

    target = root / DECLARED
    text = new if kind == own_edit_journal.KIND_WRITE else target.read_text(encoding="utf-8").replace(old, new, 1)
    target.write_text(text, encoding="utf-8")
    own_edit_journal.append(record_dir(root, RUN), DECLARED, kind, old, new, run_id=RUN)
    blob = _git(["hash-object", "-w", DECLARED], root)
    (record_dir(root, RUN) / run_write_prints.PRINTS_FILE).write_text(json.dumps({DECLARED: blob}), encoding="utf-8")
    touch_record.append_event(
        touch_record.sink_path(session_dir_for(root / ".git", SELF)), session_id=SELF, agent_id=None,
        verb="T", path=DECLARED, content_hash=touch_record.compute_content_hash(target), kind="w",
    )


def _type(root: Path) -> None:
    target = root / DECLARED
    target.write_text(TYPED + target.read_text(encoding="utf-8"), encoding="utf-8")


@pytest.mark.parametrize("case", ["typed_then_edit", "edit_then_typed", "edits_only", "whole_write", "unread_journal"])
def test_only_lines_the_runs_journal_explains_land_without_a_baseline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case) -> None:
    from coordinator_core.ops.dispatch_emit import measured_rev, own_edit_journal
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    root = _build(tmp_path, monkeypatch)
    if case == "typed_then_edit":
        _type(root)
    if case == "whole_write":
        _own(root, "write", "", "a = 1\nb = 3\nd = 5\n")
    else:
        _own(root, "edit", "b = 2", "b = 3")
    if case == "edit_then_typed":
        _type(root)
    if case == "unread_journal":
        own_edit_journal.journal_path(record_dir(root, RUN)).write_text("{torn\n", encoding="utf-8")
        _type(root)
    measured_rev.measured_rev(RUN, [DECLARED], root)
    on_disk = (root / DECLARED).read_text(encoding="utf-8")

    out = _fire(root, DECLARED)

    landed = _git(["show", f"HEAD:{DECLARED}"], root) + "\n"
    assert TYPED not in landed, out
    assert (root / DECLARED).read_text(encoding="utf-8") == on_disk
    if case in ("edits_only", "whole_write"):
        assert out["committed"] is True and landed == on_disk, out
        assert DECLARED not in out.get("foreign_excluded", ()), out
    elif case == "typed_then_edit":
        assert "b = 3" in landed and DECLARED not in out.get("foreign_excluded", ()), out
    if landed != on_disk:
        assert DECLARED in json.dumps([out.get("provenance"), out.get("foreign_excluded")]), out


def test_undeclared_path_without_baseline_is_excluded_as_residue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _build(tmp_path, monkeypatch)
    seed = _git(["rev-parse", "HEAD"], root)
    _own(root, "edit", "b = 2", "b = 3")
    (root / UNDECLARED).write_text("a = 1\nb = 9\n", encoding="utf-8")

    out = _fire(root, DECLARED, UNDECLARED)

    assert out["committed"] is True, out
    assert out.get("refused") is None, out
    assert _git(["rev-parse", "HEAD"], root) != seed
    assert _git(["show", f"HEAD:{DECLARED}"], root).splitlines()[1] == "b = 3"
    assert out["unlanded_paths"] == [UNDECLARED], out
    assert UNDECLARED not in str(out.get("error")), out  # no advice to commit unproven lines
    assert _git(["show", f"HEAD:{UNDECLARED}"], root).splitlines()[1] == "b = 2"
    assert (root / UNDECLARED).read_text(encoding="utf-8").splitlines()[1] == "b = 9"
    assert UNDECLARED in out["foreign_excluded"] and UNDECLARED in out["unlanded_paths"], out
    assert [p for p in out["provenance"] if p["path"] == UNDECLARED][0]["reason"] == "foreign-path-no-baseline"


def test_new_undeclared_path_without_baseline_still_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _build(tmp_path, monkeypatch)
    seed = _git(["rev-parse", "HEAD"], root)
    (root / "pkg" / "fresh.py").write_text("a = 1\n", encoding="utf-8")

    out = _fire(root, "pkg/fresh.py")

    assert out.get("committed") is False, out
    assert out["refused"] == "foreign-hunk-unproduced", out
    _assert_only_run_records_since(root, seed)


def _measure_own_write(root: Path) -> str:
    """The run writes DECLARED, records the write and measures it; returns the measured blob sha."""
    from coordinator_core.ops.dispatch_emit import measured_rev
    from coordinator_core.session import touch_record

    journaled_write(root, RUN, DECLARED, "a = 1\nb = 3\n")
    touch_record.append_event(
        touch_record.sink_path(session_dir_for(root / ".git", SELF)), session_id=SELF, agent_id=None,
        verb="T", path=DECLARED, content_hash=touch_record.compute_content_hash(root / DECLARED), kind="w",
    )
    return measured_rev.measured_rev(RUN, [DECLARED], root)["blobs"][DECLARED]


def test_peer_edit_after_measure_lands_the_measured_blob_and_keeps_the_peer_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _build(tmp_path, monkeypatch)
    seed = _git(["rev-parse", "HEAD"], root)
    measured = _measure_own_write(root)
    (root / DECLARED).write_text("a = 1\nb = 3\nc = 4  # peer\n", encoding="utf-8")

    out = _fire(root, DECLARED)

    assert out["committed"] is True, out
    assert _git(["rev-parse", "HEAD"], root) != seed
    assert _git(["rev-parse", f"HEAD:{DECLARED}"], root) == measured
    assert out["measured_blob_landed"] == [DECLARED], out
    assert (root / DECLARED).read_text(encoding="utf-8").splitlines()[2] == "c = 4  # peer"
    assert DECLARED in _git(["status", "--porcelain"], root)


def test_peer_edit_after_measure_with_head_moved_on_the_path_does_not_land_the_measured_blob(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _build(tmp_path, monkeypatch)
    measured = _measure_own_write(root)
    (root / DECLARED).write_text("a = 1\nb = 7\n", encoding="utf-8")
    _git(["commit", "-q", "-am", "peer lands the path"], root)
    (root / DECLARED).write_text("a = 1\nb = 7\nc = 4  # peer\n", encoding="utf-8")

    out = _fire(root, DECLARED)

    assert "measured_blob_landed" not in out, out
    assert _git(["rev-parse", f"HEAD:{DECLARED}"], root) != measured
    assert "b = 3" not in _git(["show", f"HEAD:{DECLARED}"], root)


def test_peer_edit_after_measure_with_unreadable_record_does_not_land_a_measured_blob(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _build(tmp_path, monkeypatch)
    _measure_own_write(root)
    from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

    measured_rev_record_path(root, RUN).write_text("{", encoding="utf-8")
    (root / DECLARED).write_text("a = 1\nb = 3\nc = 4  # peer\n", encoding="utf-8")

    out = _fire(root, DECLARED)

    assert "measured_blob_landed" not in out, out


def test_unreadable_provenance_on_declared_path_is_advisory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _build(tmp_path, monkeypatch)
    monkeypatch.setattr(hp, "_unproduced", lambda r, run, p: (_ for _ in ()).throw(ValueError("x")))
    advisories: list = []
    found = hp.unproduced_hunks(root, RUN, [DECLARED, UNDECLARED], own_plan=None, advisories=advisories)
    assert [f.path for f in found] == [UNDECLARED]
    assert [a["path"] for a in advisories] == [DECLARED]
