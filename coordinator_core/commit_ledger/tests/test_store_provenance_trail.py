from __future__ import annotations

import hashlib
import json
from pathlib import Path

from coordinator_core.commit_ledger import store
from coordinator_core.contract import apply_base


def _repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir(parents=True, exist_ok=True)
    return tmp_path


TRAIL = [{
    "artifact": "data/a.npz",
    "manifest_digest": "m1",
    "receipt_digest": "r1",
    "inputs": [{"kind": "repo", "ref": "src/x.py", "digest": "d", "pin": "p"}],
    "consumes": [{"producer": "mica", "roster": "roster.md", "output": "o"}],
}]


def test_provenance_round_trips(tmp_path):
    cwd = str(_repo(tmp_path))
    assert store.append_entry("hnd-a", "sha1", "code", cwd=cwd, provenance=TRAIL)
    entries = store.read_entries("hnd-a", cwd=cwd)
    assert entries[0]["provenance"] == TRAIL


def test_entry_without_provenance_reads_as_before(tmp_path):
    cwd = str(_repo(tmp_path))
    assert store.append_entry("hnd-a", "sha1", "code", cwd=cwd)
    assert store.append_entry("hnd-a", "sha2", "code", cwd=cwd, provenance=[])
    for entry in store.read_entries("hnd-a", cwd=cwd):
        assert "provenance" not in entry


def test_provenance_trail_built_from_manifests(tmp_path):
    root = _repo(tmp_path)
    (root / ".coordinator").mkdir()
    (root / ".coordinator" / "derived-artifacts.json").write_text(
        json.dumps({"artifact_globs": ["data/*.npz"]}), encoding="utf-8"
    )
    (root / "data").mkdir()
    (root / "data" / "a.npz").write_bytes(b"art")
    manifest = {
        "inputs": [{"kind": "repo", "path": "src/x.py", "digest": "ab" * 32, "pin": "main"}],
        "rebuild_argv": ["python", "build.py"],
        "consumes": [],
        "output_digest": hashlib.sha256(b"art").hexdigest(),
    }
    mbytes = json.dumps(manifest).encode("utf-8")
    from coordinator_core.provenance.contract import manifest_path_for, receipt_path_for

    (root / manifest_path_for("data/a.npz")).write_bytes(mbytes)
    (root / receipt_path_for("data/a.npz")).write_bytes(b"{}")
    trail = apply_base._provenance_trail(root, ["data/a.npz", "data/other.txt"])
    assert len(trail) == 1
    assert trail[0]["artifact"] == "data/a.npz"
    assert trail[0]["manifest_digest"] == hashlib.sha256(mbytes).hexdigest()
    assert trail[0]["receipt_digest"] == hashlib.sha256(b"{}").hexdigest()
    assert trail[0]["inputs"][0]["ref"] == "src/x.py"


def test_provenance_trail_empty_without_config(tmp_path):
    assert apply_base._provenance_trail(_repo(tmp_path), ["data/a.npz"]) == []
