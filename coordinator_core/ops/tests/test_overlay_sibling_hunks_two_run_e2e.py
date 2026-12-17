"""Run A (live) edits `f` and run B edits `g` in one file; B's test needs A's `f`; run C leaves unrelated dirt.
B's verdict test tree must carry A's on-disk hunks, and a red that passes on the live tree is `overlay_only`.

Red tree: the test-leg mirror (the declared overlay -> `cov.own_delta` -> `cov.run_in_export`) holds
the path at HEAD plus B's own hunks (`cov.own_hunk_overrides` over the write-print attribution); review.reverify's
`_foreign_only_red` and the land retest take the same `own_delta` overrides."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops import review_reverify as rr
from coordinator_core.ops.dispatch_emit import (
    clean_overlay_verify as cov,
    stranded_sibling,
    co_tenant_owner,
    own_delta_index as odi,
    peer_hunk_gate,
    review_edits,
    run_write_prints,
)
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.halted_record_request import _manifest_doc
from coordinator_core.session.machinery_paths import share_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN_A = "runA"
RUN_B = "runB"
SHARED = "shared.py"
DIRT = "other.py"
TEST_B = "test_b_probe.py"
SESSION = "sess-b"
PREFIX = "prep-run-b"
NODE_B = f"{TEST_B}::test_b_needs_a_new_f"
FILLER = [f"# filler {i:02d}\n" for i in range(1, 13)]
HEAD_SRC = ["def f():\n", "    return 'f-old'\n", "\n", *FILLER, "\n", "def g():\n", "    return 'g-old'\n"]
B_SRC = [*HEAD_SRC[:-1], "    return 'g-new'\n"]
BOTH_SRC = [*B_SRC[:1], "    return 'f-new'\n", *B_SRC[2:]]
TEST_SRC = (
    "import shared\n\n\n"
    "def test_b_needs_a_new_f():\n"
    "    assert (shared.f(), shared.g()) in {('f-old', 'g-old'), ('f-new', 'g-new')}\n"
)


def _git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, **no_console_creationflags(),
    ).stdout.decode("utf-8")


def _write(root, rel, text):
    (root / rel).write_text(text, encoding="utf-8", newline="")


def _pytest_live(root):
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", NODE_B],
        cwd=root, capture_output=True, text=True, **no_console_creationflags(),
    )


@pytest.fixture
def world(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    root = tmp_path / "repo"
    (root / f"state/warp/{RUN_B}").mkdir(parents=True)
    (root / f"state/warp/{RUN_A}").mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _write(root, SHARED, "".join(HEAD_SRC))
    _write(root, DIRT, "VALUE = 1\n")
    _write(root, TEST_B, TEST_SRC)
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    head_blob = _git(root, "rev-parse", f"HEAD:{SHARED}").strip()
    (root / f"state/warp/{RUN_B}/manifest.json").write_text(
        json.dumps({"write_baseline": {SHARED: head_blob}, "review_declared_paths": [SHARED]}), encoding="utf-8",
    )
    _write(root, SHARED, "".join(B_SRC))
    run_write_prints.record(root, RUN_B, [SHARED])
    _write(root, SHARED, "".join(BOTH_SRC))
    _write(root, DIRT, "VALUE = 'run C dirt'\n")
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [])
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {SHARED: RUN_A})
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda *_a, **_k: (RUN_A,))
    monkeypatch.setattr(co_tenant_owner, "owner_of", lambda *_a, **_k: {"run_id": RUN_A, "state": "live"})
    monkeypatch.setattr(odi, "live_named", lambda _r, _id, paths: {p: [RUN_A] for p in paths if p == SHARED})
    monkeypatch.setattr(odi, "peers", lambda _r, _id, paths: {p: [RUN_A] for p in paths if p == SHARED})
    monkeypatch.setattr(odi, "live_holders", lambda _r, _id, paths: {p: RUN_A for p in paths if p == SHARED})
    monkeypatch.setattr(cov, "_own_written", lambda *_a, **_k: [])
    return root


def _probe_b_test(root):
    declared = sorted(stranded_sibling._declared_paths(_manifest_doc(record_dir(root, RUN_B))))
    paths, overrides = cov.own_delta(root, RUN_B, declared)
    paths = list(dict.fromkeys(paths))
    argv = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", NODE_B]
    return paths, overrides, cov.run_in_export(root, RUN_B, [*paths, TEST_B], argv, overrides)


def test_the_live_worktree_is_green_for_b_s_test(world):
    ran = _pytest_live(world)

    assert ran.returncode == 0, ran.stdout + ran.stderr


def test_verdict_tree_carries_live_sibling_hunks(world):
    paths, overrides, ran = _probe_b_test(world)

    carried = overrides.get(SHARED, (world / SHARED).read_bytes()).decode("utf-8")
    assert SHARED in paths
    assert "f-new" in carried, f"SIBLING-HUNK-DROP in the verdict tree: live run A's hunk is absent ({overrides=})"
    assert "g-new" in carried
    assert DIRT not in overrides or b"run C dirt" not in overrides[DIRT]
    assert ran.returncode == 0, ran.stdout + ran.stderr


def test_live_green_red_is_reported_overlay_only(world, monkeypatch):
    assert _pytest_live(world).returncode == 0, "the node must be green on the live tree"
    head = _git(world, "rev-parse", "HEAD").strip()
    snap = Path(share_dir(str(world), SESSION)) / f"{PREFIX}.pre-review"
    snap.mkdir(parents=True)
    pre = "".join(B_SRC).encode("utf-8")
    sha = hashlib.sha256(pre).hexdigest()
    (snap / sha).write_bytes(pre)
    (snap / "manifest.json").write_text(
        json.dumps({"base": head, "recorded_at": "2026-12-08T00:00:00Z", "paths": [SHARED], "files": {SHARED: sha}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(review_edits, "review_writes", lambda *_a, **_k: {})
    monkeypatch.setattr(rr, "declare_write", lambda _p: None)

    out = rr.review_reverify(
        world, base=head, slice_prefix=PREFIX, session_id=SESSION, failing=[NODE_B], run_id=RUN_B,
    )

    assert out.get("error") is None, out
    shown = json.dumps(out, default=str, sort_keys=True)
    assert out.get("overlay_only") == [NODE_B], shown
    for bucket in ("owned_red", "not_base_red", "unattributed", "reverted", "pre_existing"):
        assert NODE_B not in out.get(bucket, []), (bucket, shown)
