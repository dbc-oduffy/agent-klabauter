"""A halt keeps a run's own uncommitted hunk that only the own-edit journal knows: the halted record names it
with the run's blob (case 1), and a resume restores it through `dispatch.restore_evicted` before the overlay
verify reads the tree (case 2)."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import (
    clean_overlay_verify,
    halt_tree_evict,
    halted_record_commit,
    own_edit_journal,
    restore_evicted_op,
)
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-eeeeee"
REC = f"{RECORD_DIR_ROOT}/{RUN}"
JOURNAL_ONLY = "pkg/journal_only.py"
JOURNAL_BYTES = b"VALUE = 'the run edit'\n"
LEDGER = {"halted": "ledger-check", "reason": "row C2 open"}


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), check=True, capture_output=True, text=True, **no_console_creationflags()
    ).stdout


def _write(root: Path, rel: str, data: bytes) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t.example")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _write(tmp_path, "README.md", b"seed\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "seed")
    return tmp_path


def _halt(root: Path) -> dict:
    """Commit-phase halt of a run whose only trace of `JOURNAL_ONLY` is one `own-edits.jsonl` row: no chunk
    names it, `kept.json` and the write manifest do not carry it, and no touch record exists."""
    _write(root, "reports/C2.md", b"PARTIAL: C2\n")
    chunks = (ChunkCommit(id="C2", title="C2", paths=("pkg/open_chunk.py",), report="reports/C2.md"),)
    marker = render_marker(CommitRequest(chunks=chunks, session_id=None, repo_root=None, plan_path=None))
    _write(root, "run.mjs", (marker + "\n").encode("utf-8"))
    _write(root, f"{REC}/ask.md", b"ask\n")
    _write(root, f"{REC}/run.json", json.dumps({}).encode("utf-8"))
    _write(root, f"{REC}/manifest.json", json.dumps({"rows": [], "write_baseline": {"pkg/open_chunk.py": None}}).encode("utf-8"))
    _write(root, f"{REC}/measured-rev.json", json.dumps({"paths": ["pkg/open_chunk.py"]}).encode("utf-8"))
    _write(root, "pkg/open_chunk.py", b"OPEN = 1\n")
    own_edit_journal.append(root / REC, JOURNAL_ONLY, own_edit_journal.KIND_WRITE, "", JOURNAL_BYTES.decode("utf-8"), run_id=RUN)
    _write(root, JOURNAL_ONLY, JOURNAL_BYTES)
    params = {"script_path": "run.mjs", "run_id": RUN, HALTED_RECORD_PARAM: LEDGER, "incomplete_chunks": ["C2"]}
    out = halted_record_commit.commit_halted_record(root, root, params)
    assert out["committed"] is True, out
    return out


def _record_names_the_run_blob(root: Path) -> bool:
    """True when `evicted.json` or `withheld-own-delta.json` names `JOURNAL_ONLY` with the run's blob."""
    want = blob_sha(JOURNAL_BYTES)
    try:
        evicted = json.loads((root / REC / halt_tree_evict.EVICTED_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        evicted = {}
    try:
        delta = json.loads((root / REC / "withheld-own-delta.json").read_text(encoding="utf-8")).get("paths", {})
    except (OSError, ValueError):
        delta = {}
    in_evicted = isinstance(evicted.get(JOURNAL_ONLY), dict) and evicted[JOURNAL_ONLY].get("blob") == want
    in_delta = isinstance(delta.get(JOURNAL_ONLY), dict) and blob_sha_of_blob(root, delta[JOURNAL_ONLY].get("blob")) == want
    return in_evicted or in_delta


def blob_sha_of_blob(root: Path, oid) -> str | None:
    """The sha1 of the bytes git object `oid` holds, None when unreadable."""
    if not isinstance(oid, str):
        return None
    try:
        data = subprocess.run(
            ["git", "cat-file", "blob", oid], cwd=str(root), check=True, capture_output=True, **no_console_creationflags()
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    return blob_sha(data)


def test_halt_records_a_journal_only_own_path_with_the_run_blob(repo):
    _halt(repo)

    assert (repo / JOURNAL_ONLY).read_bytes() == JOURNAL_BYTES
    # Whatever later removes the file (the remover is not a halt writer), the record alone must hold it, and
    # `restore_own_delta` reads only the `evicted.json` index: a path named only by withheld-own-delta.json
    # (which this halt does write) is never put back.
    assert _record_names_the_run_blob(repo)
    evicted = json.loads((repo / REC / halt_tree_evict.EVICTED_FILE).read_text(encoding="utf-8")) if (
        repo / REC / halt_tree_evict.EVICTED_FILE
    ).is_file() else {}
    assert JOURNAL_ONLY in evicted, (
        f"{JOURNAL_ONLY} is journaled in own-edits.jsonl and named in withheld-own-delta.json, "
        f"but evicted.json (the only index a resume restores from) does not carry it: {sorted(evicted)}"
    )
    assert evicted[JOURNAL_ONLY]["blob"] == blob_sha(JOURNAL_BYTES)


def test_resume_restores_a_journal_only_own_path_before_the_overlay_verify_reads_the_tree(repo, monkeypatch):
    _halt(repo)
    (repo / JOURNAL_ONLY).unlink()  # the untraced remover: the tree no longer holds the run's hunk

    seen: list = []

    def spy_verify(root, run_id, candidate_sha, seeds, *args, **kwargs):
        target = Path(root) / JOURNAL_ONLY
        seen.append(target.read_bytes() if target.exists() else None)
        raise AssertionError("spy: verify's first read recorded")

    monkeypatch.setattr(clean_overlay_verify, "verify", spy_verify)

    reply = restore_evicted_op._handler({"run_id": RUN}, repo_root=repo)

    with pytest.raises(AssertionError, match="spy"):
        clean_overlay_verify.verify(repo, RUN, "HEAD", ())
    assert seen == [JOURNAL_BYTES], f"the overlay verify read {seen!r} instead of the run's bytes; restore reply {reply!r}"


def test_reverify_on_mismatch_restores_the_own_hunk_before_it_reads_the_tree(repo, monkeypatch):
    _halt(repo)
    (repo / JOURNAL_ONLY).unlink()

    seen: list = []

    def spy_check(root, run_id, measured, git_root=None):
        target = Path(root) / JOURNAL_ONLY
        seen.append(target.read_bytes() if target.exists() else None)
        return clean_overlay_verify.OverlayVerdict(verdict="green")

    monkeypatch.setattr(clean_overlay_verify, "check_verdict", spy_check)
    stale = clean_overlay_verify.OverlayVerdict(verdict="mismatch", seeds=(JOURNAL_ONLY,))

    out = clean_overlay_verify.reverify_on_mismatch(repo, RUN, {"sha": "0" * 40}, stale)

    assert out.verdict == "green"
    assert seen == [JOURNAL_BYTES], f"the re-verify read {seen!r} instead of the run's bytes"
