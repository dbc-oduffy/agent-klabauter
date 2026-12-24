"""Run B's review candidate and reverify selection carry none of halted run A's withheld test or module hunks (a halted run is seen as a peer only with a fresh stamped id, an index entry and no minted token); H4 cases inject A's paths through an `undeclared_split` stub."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops import reverify_scope
from coordinator_core.ops import review_reverify as rr
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import halted_withheld_index, land_run, review_edits, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.pre_review_dir import pre_review_dir
from coordinator_core.ops.review_slice_id import run_prep_slice_prefix
from coordinator_core.session.machinery_paths import share_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOW = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
RUN_A = f"ask-{_NOW}-aaaaaa"
RUN_B = f"ask-{_NOW}-bbbbbb"
SESSION = "sess-b"
MOD_A = "pkg/mod_a.py"
TEST_A = "tests/test_a.py"
B1 = "pkg/b1.py"
B2 = "pkg/b2.py"
TEST_B = "tests/test_b.py"
MOD_A_HEAD = b"A_BASE = 1\n"
MOD_A_DIRTY = b"A_BASE = 1\nA_NEW = 2\n"
TEST_A_HEAD = b"from pkg import b1, mod_a\n\n\ndef test_a_base():\n    assert mod_a.A_BASE == 1 and b1.B1 in (1, 2)\n"
TEST_A_DIRTY = TEST_A_HEAD + b"\n\ndef test_a_new():\n    assert mod_a.A_NEW == 2\n"
PROBE = (
    "import hashlib, sys\n"
    "import os\n"
    "def held(a):\n"
    "    path, want = a.lstrip('?').split('=')\n"
    "    if a.startswith('?') and not os.path.exists(path):\n"
    "        return want\n"
    "    return hashlib.sha1(open(path, 'rb').read()).hexdigest()\n"
    "bad = [a for a in sys.argv[1:] if held(a) != a.split('=')[1]]\n"
    "print('NOT-AT-EXPECTED-BYTES', bad, file=sys.stderr)\n"
    "sys.exit(3 if bad else 0)\n"
)


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _git(root, *args):
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _put(root, rel, data):
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))


def _declare(root, run_id, paths):
    manifest = cov.measured_rev_record_path(root, run_id).with_name("manifest.json")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"review_declared_paths": list(paths)}), encoding="utf-8")


@pytest.fixture
def world(tmp_path):
    """HEAD holds A's module and test plus B's two modules and test; the worktree carries A's withheld hunks in the
    module and the test, and B's own edits to its two modules and test."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _put(root, "pytest.ini", "[pytest]\n")
    _put(root, "coordinator.local.md", f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n')
    _put(root, "pkg/__init__.py", "")
    _put(root, MOD_A, MOD_A_HEAD)
    _put(root, B1, "B1 = 1\n")
    _put(root, B2, "B2 = 1\n")
    _put(root, TEST_A, TEST_A_HEAD)
    _put(root, TEST_B, "from pkg import b1, b2\n\n\ndef test_b():\n    assert (b1.B1, b2.B2) == (1, 1)\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")

    _put(root, MOD_A, MOD_A_DIRTY)
    _put(root, TEST_A, TEST_A_DIRTY)
    _put(root, B1, "B1 = 2\n")
    _put(root, B2, "B2 = 2\n")
    _put(root, TEST_B, "from pkg import b1, b2\n\n\ndef test_b():\n    assert (b1.B1, b2.B2) == (2, 2)\n")

    run_dir = record_dir(root, RUN_A)
    run_dir.mkdir(parents=True, exist_ok=True)
    withheld = {MOD_A: "kept", TEST_A: "kept"}
    (run_dir / "halted.json").write_text(
        json.dumps({"status": "halted", "run_artifacts": {"withheld": withheld}}), encoding="utf-8",
    )
    _declare(root, RUN_A, [MOD_A, TEST_A])
    halted_withheld_index.add_run(root, RUN_A, [MOD_A, TEST_A], declared=[MOD_A, TEST_A])
    _declare(root, RUN_B, [B1, B2, TEST_B])
    return root


def _head_args(*pairs, optional=False):
    return [f"{'?' if optional else ''}{rel}={_sha1(data)}" for rel, data in pairs]


def _export(root, *cmd):
    return cov.main(["--export-run", "--run-id", RUN_B, "--repo-root", str(root), "--", *cmd])


def _snapshot(root, monkeypatch, files):
    """B's review-prep snapshot manifest naming `files`, reached through B's firing session."""
    base = _git(root, "rev-parse", "HEAD")
    snap = pre_review_dir(Path(share_dir(str(root), SESSION)), run_prep_slice_prefix(RUN_B, base))
    snap.mkdir(parents=True)
    (snap / "manifest.json").write_text(
        json.dumps({"base": base, "files": {p: "x" for p in files}, "recorded_at": "2000-01-01T00:00:00Z"}), encoding="utf-8",
    )
    monkeypatch.setattr(review_edits, "review_writes", lambda *_a, **_k: {})
    monkeypatch.setattr(rr, "_run_agents", lambda *_a, **_k: set())
    monkeypatch.setattr(land_run, "_firing_sessions", lambda *_a, **_k: {SESSION})


def _h0_plain(root, monkeypatch):
    return None


def _h1_directory(root, monkeypatch):
    _declare(root, RUN_B, ["pkg", "tests"])


def _h3_snapshot(root, monkeypatch):
    _snapshot(root, monkeypatch, [B1, B2, TEST_B, TEST_A, MOD_A])


def _h2_unreadable_source(root, monkeypatch):
    _snapshot(root, monkeypatch, [B1, B2, TEST_B, TEST_A, MOD_A])

    def broken(*_a, **_k):
        raise OSError("own-written source unreadable")

    monkeypatch.setattr(cov, "_own_written", broken)


HYPOTHESES = [
    pytest.param(_h0_plain, id="H0-declared-only"),
    pytest.param(_h1_directory, id="H1-directory-entry-expands-over-A"),
    pytest.param(_h2_unreadable_source, id="H2-unreadable-own-source-keeps-worktree-bytes"),
    pytest.param(_h3_snapshot, id="H3-A-in-B-review-snapshot-files"),
]


@pytest.mark.parametrize("arrange", HYPOTHESES)
def test_a_halted_peers_withheld_test_and_module_are_the_live_worktree_bytes_in_the_export(world, monkeypatch, arrange):
    arrange(world, monkeypatch)

    code = _export(world, sys.executable, "-c", PROBE, *_head_args((MOD_A, MOD_A_DIRTY), (TEST_A, TEST_A_DIRTY)))

    assert code == 0


@pytest.mark.parametrize("arrange", HYPOTHESES)
def test_the_export_runs_the_peers_test_at_head_bytes_so_its_head_tests_pass(world, monkeypatch, arrange):
    arrange(world, monkeypatch)

    code = _export(world, sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", TEST_A)

    assert code == 0


@pytest.mark.parametrize("arrange", HYPOTHESES)
def test_the_run_s_own_test_passes_in_the_export_beside_the_halted_peers_hunks(world, monkeypatch, arrange):
    arrange(world, monkeypatch)

    code = _export(world, sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", TEST_B)

    assert code == 0


def test_the_run_s_own_edits_reach_the_export_mirror_at_worktree_bytes(world):
    own = ((B1, b"B1 = 2\n"), (B2, b"B2 = 2\n"))

    assert _export(world, sys.executable, "-c", PROBE, *_head_args(*own)) == 0


def test_a_live_run_holding_hunks_keeps_its_worktree_bytes_in_the_export_mirror(world, tmp_path):
    live = f"ask-{_NOW}-cccccc"
    halted = record_dir(world, RUN_A) / "halted.json"
    halted.unlink()
    halted_withheld_index.remove_run(world, RUN_A)
    run_token.mint(world, live, "l.mjs", marker=True, session_id="live-sess")
    staged = cov.measured_rev_record_path(world, live).with_name("manifest.json")
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_text(json.dumps({"rows": [{"writes": [MOD_A, TEST_A]}]}), encoding="utf-8")
    _declare(world, RUN_B, [B1, B2, TEST_B, MOD_A])

    code = _export(world, sys.executable, "-c", PROBE, *_head_args((MOD_A, MOD_A_DIRTY)))

    assert code == 0


def test_verify_does_not_select_the_halted_peers_test_seed(world, monkeypatch):
    seen: dict = {}

    def capture(root, run_id, candidate_sha, seeds, *_a, **_k):
        seen["seeds"] = tuple(seeds)
        return cov.OverlayVerdict("green", "captured", tuple(seeds))

    monkeypatch.setattr(cov, "_verify_seeds", capture)

    cov.verify(world, RUN_B, "HEAD", [TEST_B, TEST_A], touched=[B1, B2, TEST_B])

    assert seen["seeds"] == (TEST_B,)


def test_the_importer_shard_does_not_run_the_halted_peers_test(world):
    head = _git(world, "rev-parse", "HEAD")

    verdict = cov.verify(world, RUN_B, head, [TEST_B], base_sha=head, touched=[B1, B2, TEST_B])

    assert verdict.verdict == "green", verdict
    assert not any("test_a.py" in argv for argv in verdict.argv), verdict.argv


def _prep(root, monkeypatch, **extra):
    monkeypatch.setattr(rp, "undeclared_split", lambda *_a, **_k: ([TEST_A, MOD_A], []))
    monkeypatch.setattr(rp, "negative_space_for_run", lambda *_a, **_k: [])
    params = {
        "run_id": RUN_B, "base": _git(root, "rev-parse", "HEAD"), "plan_path": "docs/plans/p.md",
        "session_id": SESSION, **extra,
    }
    return rp._handle(params, root)


def _snapshot_files(root, reply):
    named = reply.get("pre_review_manifest")
    manifest = json.loads((Path(root) / named).read_text(encoding="utf-8")) if named else {}
    return set(manifest.get("files", {}))


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({"worktree": True}, id="H4-worktree-default"),
        pytest.param({"worktree": True, "live_runs": {f"ask-{_NOW}-dddddd": {"plan": "docs/plans/q.md"}}}, id="H4-live-runs-given"),
        pytest.param({"head": "HEAD"}, id="H4-head-given"),
    ],
)
def test_the_review_prep_snapshot_carries_no_halted_peer_test_or_module(world, monkeypatch, extra):
    reply = _prep(world, monkeypatch, **extra)

    assert not reply.get("error"), reply
    files = _snapshot_files(world, reply)
    assert TEST_A not in files and MOD_A not in files, files


def test_the_reverify_selection_over_the_snapshot_does_not_touch_the_halted_peers_test(world, monkeypatch):
    reply = _prep(world, monkeypatch, worktree=True)
    files = sorted(_snapshot_files(world, reply))
    tests = [(p, (world / p).read_bytes()) for p in (TEST_A, TEST_B)]

    picked = reverify_scope.select_for_paths(world, files, tests)

    assert TEST_A not in picked["owned"] and TEST_A not in picked["tripwires"], picked
    assert TEST_B in picked["owned"]
