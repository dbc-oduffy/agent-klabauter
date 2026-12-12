"""The review mirror carries a declared path's hunk an earlier attempt of the run left in the worktree, though no edit event of this leg names it; a peer's hunk stays out."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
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
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _put(root, rel, data):
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def _world(tmp_path, monkeypatch, *, record_base):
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
    base = _git(root, "rev-parse", "HEAD")

    rdir = root / RECORD_DIR_ROOT / RUN
    halted = {"status": "halted", **({"run_base_sha": base} if record_base else {})}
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
    monkeypatch.setattr(halt_pauses, "paused_runs", lambda r: {})
    monkeypatch.setattr(cov, "_own_written", lambda *_a, **_k: [])
    monkeypatch.setattr(cov, "_snapshot_scope", lambda *_a, **_k: [])
    monkeypatch.setattr(cov, "_own_write_set", lambda *_a, **_k: frozenset({SHARED}))
    return root


def _mirror_bytes(root, capfd) -> bytes:
    probe = (
        "import os,sys;"
        f"sys.stdout.buffer.write(open(os.path.join(*{tuple(SHARED.split('/'))!r}), 'rb').read())"
    )
    code = cov.main(["--export-run", "--run-id", RUN, "--repo-root", str(root), "--", sys.executable, "-c", probe])
    out = capfd.readouterr()
    assert code == 0, out.err
    return out.out.encode("utf-8"), out.err


def test_the_hunk_an_earlier_attempt_left_reaches_the_mirror_without_the_peer_hunk(tmp_path, monkeypatch, capfd):
    root = _world(tmp_path, monkeypatch, record_base=True)

    mirror, err = _mirror_bytes(root, capfd)

    assert mirror.replace(b"\r\n", b"\n") == _text({8: "OWN"})
    assert f"{SHARED} own delta from run base (base-diff)" in err


def test_without_a_recorded_run_base_the_peer_shared_path_stays_at_head(tmp_path, monkeypatch, capfd):
    root = _world(tmp_path, monkeypatch, record_base=False)

    mirror, err = _mirror_bytes(root, capfd)

    assert mirror.replace(b"\r\n", b"\n") == _text()
    assert "(base-diff)" not in err
