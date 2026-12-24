"""A declared path a peer also touched, that no claim splits, is overridden to HEAD: a peer's hunk stays out of the own-delta overlay."""
from __future__ import annotations

import json
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import own_delta_index as odi
from coordinator_core.ops.dispatch_emit import co_tenant_owner, halt_pauses, own_edit_journal, review_edits
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "ask-20261211T000000-abcdef"
PEER = "ask-20261211T000001-bbbbbb"
SHARED = "src/shared.py"
SEED = "tests/test_seed.py"


def _text(edits: dict | None = None) -> bytes:
    edits = edits or {}
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, 11)).encode("utf-8")


def _git(root, *args):
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _put(root, rel, data):
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def _world(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    (root / ".git" / "info" / "exclude").write_text("state/warp/\n.coordinator-local/\n", encoding="utf-8")
    _put(root, SHARED, _text())
    _put(root, SEED, b"def test_seed(): pass\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")

    rdir = root / RECORD_DIR_ROOT / RUN
    halted = {"status": "halted"}
    _put(root, f"{RECORD_DIR_ROOT}/{RUN}/halted.json", json.dumps(halted).encode())
    _put(root, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", json.dumps({
        "rows": [], "write_baseline": {}, "review_declared_paths": [SHARED],
    }).encode())
    assert record_dir(root, RUN) == rdir
    record = cov.measured_rev_record_path(root, RUN)
    record.write_text(json.dumps({"paths": [SEED]}), encoding="utf-8")

    (root / RECORD_DIR_ROOT / PEER).mkdir(parents=True)
    own_edit_journal.append(record_dir(root, PEER), SHARED, "edit", "line2", "PEER")
    _put(root, SHARED, _text({2: "PEER", 8: "OWN"}))

    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {SHARED: PEER})
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda *_a, **_k: (PEER,))
    monkeypatch.setattr(odi, "live_named", lambda _r, _id, paths: {p: [PEER] for p in paths if p == SHARED})
    monkeypatch.setattr(odi, "peers", lambda _r, _id, paths: {p: [PEER] for p in paths if p == SHARED})
    monkeypatch.setattr(odi, "live_holders", lambda *_a, **_k: {})
    monkeypatch.setattr(halt_pauses, "paused_runs", lambda r: {})
    monkeypatch.setattr(cov, "_own_written", lambda *_a, **_k: [])
    monkeypatch.setattr(cov, "_snapshot_scope", lambda *_a, **_k: [])
    monkeypatch.setattr(cov, "_own_write_set", lambda *_a, **_k: frozenset({SHARED}))
    return root


def _overlay_bytes(root, capfd) -> tuple:
    _paths, overrides = cov.own_delta(root, RUN, [SHARED])
    return overrides.get(SHARED, (root / SHARED).read_bytes()), capfd.readouterr().err


def test_a_peer_shared_declared_path_no_claim_splits_stays_at_head(tmp_path, monkeypatch, capfd):
    root = _world(tmp_path, monkeypatch)

    image, _err = _overlay_bytes(root, capfd)

    assert image.replace(b"\r\n", b"\n") == _text()
