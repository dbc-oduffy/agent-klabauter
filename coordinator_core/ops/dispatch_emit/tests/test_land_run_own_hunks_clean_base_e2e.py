"""dispatch.land_run on a run that edits a file clean at its base in three separated regions, with no
other writer, lands every hunk beside its test file in one commit."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import land_run, run_token
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import write_baseline as wb
from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER, RUN_DIR_ROOT, StageManifest
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_land_run_unclaimed_peer_dirt_own_hunks import (  # noqa: F401
    DLV,
    PLAN,
    REPORT,
    RUN,
    SELF,
    SIZING,
    TARGET,
    _git,
    _write,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

TEST_FILE = "tests/test_shared.py"
SEED = "".join(f"line{i}\n" for i in range(1, 361))
EDITED = SEED.replace("line28\n", "own28\n").replace("line186\n", "own186\n").replace("line319\n", "own319\n")
TEST_TEXT = "def test_shared():\n    assert True\n"
VERDICT = {"items": [{"id": "R1", "status": "met", "wired": True, "evidence": "the run's edit of pkg/shared.py"}]}


def _declare(root, baseline):
    request = CommitRequest(
        chunks=(ChunkCommit(id="X1", title="t", paths=(TARGET, TEST_FILE), report=REPORT),),
        deliverable_id=DLV, plan_path=PLAN,
    )
    _write(root, f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt", render_marker(request) + "\n")
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{RUN}", rows=(), review_declared_paths=(),
        marker_path=f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt", write_baseline=baseline,
    )
    _write(root, f"{RUN_DIR_ROOT}/{RUN}/manifest.json", json.dumps(manifest.to_json()))
    _write(root, f"{RUN}.mjs", f"// emitted\n{ASK_MANIFEST_MARKER}{RUN_DIR_ROOT}/{RUN}/manifest.json\n")
    rl.start(root, RUN, all_of_pm_ask=False)
    rl.bind(root, RUN, SIZING)
    return run_token.mint(root, RUN, f"{RUN}.mjs", session_id=SELF)


def _land(root, token):
    slice_files = [TARGET, TEST_FILE]
    review = {
        **reviewed(),
        "prep": {"run_base_sha": None, "product_files": slice_files, "foreign_claims": [], "slice_files": slice_files},
        "delivery": {"verdict": "PASS"},
        "integration": {"unresolved": [], "confinement_violations": []},
    }
    return land_run._handler(
        {
            "script_path": f"{RUN}.mjs", "incomplete_chunks": ["X1"], "inline_review": review,
            "session_id": SELF, "run_id": RUN, "run_token": token, "ledger_verdict": VERDICT,
        },
        repo_root=root / ".git",
    )


def test_a_run_editing_a_clean_base_file_commits_every_hunk_beside_its_test(repo):  # noqa: F811
    _write(repo, TARGET, SEED)
    _git(repo, "add", TARGET)
    _git(repo, "commit", "-q", "-m", "long seed")
    baseline = wb.capture(repo, [TARGET, TEST_FILE])
    _write(repo, REPORT, "PARTIAL: X1\nNot done: nothing edited, files written by the run\n")
    journaled_write(repo, RUN, TARGET, EDITED)
    journaled_write(repo, RUN, TEST_FILE, TEST_TEXT)
    token = _declare(repo, baseline)

    out = _land(repo, token)

    assert out.get("committed") is True, out
    assert _git(repo, "show", f"HEAD:{TARGET}") == EDITED
    assert _git(repo, "show", f"HEAD:{TEST_FILE}") == TEST_TEXT
    assert _git(repo, "status", "--porcelain", "--", TARGET, TEST_FILE) == ""
    for path in (TARGET, TEST_FILE):
        assert path not in (out.get("withheld_reasons") or {}), out
        assert path not in (out.get("partial_hunks") or {}), out
    assert out.get("land_outcome") != "partial", out
