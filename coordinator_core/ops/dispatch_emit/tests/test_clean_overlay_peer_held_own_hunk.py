"""A peer-held path the halt evicted reaches the clean mirror at HEAD plus the run's own hunk from the
withheld-own-delta record, never at HEAD alone and never with the peer's hunk."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import peer_hunk_gate, review_edits, run_write_prints
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "runA"
SHARED = "src/shared.py"
HEAD_LINES = [f"line {i:02d}\n" for i in range(1, 21)]
OWN_LINES = [*HEAD_LINES[:1], "line 02 run edit\n", *HEAD_LINES[2:]]
BOTH_LINES = [*OWN_LINES[:17], "line 18 peer edit\n", *OWN_LINES[18:]]
HEAD_BYTES, OWN_BYTES, BOTH_BYTES = ("".join(x).encode("utf-8") for x in (HEAD_LINES, OWN_LINES, BOTH_LINES))


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


def _git(root, *args, stdin=None):
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, input=None if stdin is None else stdin,
        **no_console_creationflags(),
    ).stdout.decode("utf-8")


def _put(root, data):
    (root / SHARED).write_bytes(data)


@pytest.fixture
def evicted_repo(tmp_path, monkeypatch):
    """HEAD holds H; the run's hunk O was printed, then evicted: the worktree path is back at H and the bytes of
    H+O live only in the run's withheld-own-delta record. A peer holds hunk Q of the same file."""
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _put(root, HEAD_BYTES)
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    record = root / RECORD_DIR_ROOT / RUN
    record.mkdir(parents=True)
    head_blob = _git(root, "rev-parse", f"HEAD:{SHARED}").strip()
    (record / "manifest.json").write_text(
        json.dumps({"write_baseline": {SHARED: head_blob}, "review_declared_paths": [SHARED]}), encoding="utf-8",
    )
    _put(root, OWN_BYTES)
    run_write_prints.record(root, RUN, [SHARED])
    _put(root, HEAD_BYTES)
    own_blob = _git(root, "hash-object", "-w", "--stdin", stdin=OWN_BYTES).strip()
    (record / "withheld-own-delta.json").write_text(json.dumps({"paths": {SHARED: {"blob": own_blob}}}), encoding="utf-8")
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [])
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {SHARED: "peer-run"})
    monkeypatch.setattr(cov, "_own_written", lambda *_a, **_k: [])
    return root, record


def test_an_evicted_peer_held_path_reaches_the_mirror_at_head_plus_the_own_hunk_from_the_own_delta_record(evicted_repo):
    root, _record = evicted_repo
    head = _git(root, "rev-parse", "HEAD").strip()

    paths, overrides = cov.own_dirty_tracked_writes(root, RUN, head)

    assert paths == [SHARED] and overrides == {SHARED: OWN_BYTES}


def test_the_own_delta_record_outranks_an_evicted_blob_that_carries_the_peer_hunk(evicted_repo):
    root, record = evicted_repo
    both_blob = _git(root, "hash-object", "-w", "--stdin", stdin=BOTH_BYTES).strip()
    (record / "evicted.json").write_text(json.dumps({SHARED: {"blob": both_blob, "head": both_blob}}), encoding="utf-8")
    head = _git(root, "rev-parse", "HEAD").strip()

    _paths, overrides = cov.own_dirty_tracked_writes(root, RUN, head)

    assert overrides.get(SHARED) == OWN_BYTES


def test_the_mirror_holds_the_evicted_peer_held_path_at_head_plus_the_own_hunk_only(evicted_repo):
    root, _record = evicted_repo
    head = _git(root, "rev-parse", "HEAD").strip()
    paths, overrides = cov.own_dirty_tracked_writes(root, RUN, head)
    probe = (
        "import sys; t = open('src/shared.py', 'rb').read().decode();"
        "sys.exit(0 if 'line 02 run edit' in t and 'line 18 peer edit' not in t else 3)"
    )

    ran = cov.run_in_export(root, RUN, paths, [sys.executable, "-c", probe], overrides)

    assert ran.returncode == 0, ran.stderr
