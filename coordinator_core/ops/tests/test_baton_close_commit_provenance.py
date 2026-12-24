"""baton.close_commit refuses DERIVED_ARTIFACT when a commit the baton's ledger records changed a
derived artifact whose inputs sit under ephemeral storage or whose receipt is not current."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.commit_ledger import store as ledger_store
from coordinator_core.testing import git_setup
from coordinator_core.ops.baton_close_commit_contract import RefusalReason as R
from coordinator_core.ops.tests.test_baton_close_commit_check import _baton, _reasons, _select
from coordinator_core.provenance.contract import parse_manifest
from coordinator_core.provenance.resolve import inputs_digest, rebuild_argv_digest
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

ARTIFACT = b"art"
SRC = b"print(1)\n"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout.strip()


def _world(root: Path, *, config: bool = True, input_path: str = "src/x.py", receipt: str = "good",
           ledger: bool = True) -> str:
    """Repo whose second commit lands data/a.npz with manifest and receipt; the baton `a.md`'s ledger names it."""
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    (root / "README.txt").write_text("init\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    (root / "src").mkdir()
    (root / "src" / "x.py").write_bytes(SRC)
    (root / "data").mkdir()
    (root / "data" / "a.npz").write_bytes(ARTIFACT)
    manifest = {
        "inputs": [{"kind": "repo", "path": input_path, "digest": hashlib.sha256(SRC).hexdigest(), "pin": "main"}],
        "rebuild": {"argv": ["python", "build.py"]},
        "consumes": [],
        "output_digest": hashlib.sha256(ARTIFACT).hexdigest(),
    }
    (root / "data" / "a.npz.provenance.json").write_text(json.dumps(manifest), encoding="utf-8")
    if receipt != "none":
        parsed = parse_manifest(manifest)
        out = manifest["output_digest"] if receipt == "good" else "0" * 64
        (root / "data" / "a.npz.provenance.receipt.json").write_text(
            json.dumps({
                "output_digest": out, "inputs_digest": inputs_digest(parsed),
                "rebuild_argv_digest": rebuild_argv_digest(parsed.rebuild_argv), "verified_at": "t",
            }),
            encoding="utf-8",
        )
    if config:
        (root / ".coordinator").mkdir()
        (root / ".coordinator" / "derived-artifacts.json").write_text(
            json.dumps({"artifact_globs": ["data/*.npz"]}), encoding="utf-8"
        )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "artifact")
    sha = _git(root, "rev-parse", "HEAD")
    if ledger:
        assert ledger_store.append_entry("a", sha, "code", cwd=str(root))
    return sha


def test_scratch_input_refuses_the_close_with_derived_artifact(tmp_path):
    _world(tmp_path, input_path="scratch/x.py")
    a = _baton(tmp_path, "a.md")
    flips, refused, _ = _select(tmp_path, [a])
    assert flips == []
    assert _reasons(refused) == {a: R.DERIVED_ARTIFACT.value}
    assert "input-not-durable" in refused[0]["detail"] and "data/a.npz" in refused[0]["detail"]


def test_not_reproduced_receipt_refuses(tmp_path):
    _world(tmp_path, receipt="bad")
    a = _baton(tmp_path, "a.md")
    _, refused, _ = _select(tmp_path, [a])
    assert _reasons(refused) == {a: R.DERIVED_ARTIFACT.value}
    assert "not-reproduced" in refused[0]["detail"]


def test_durable_inputs_with_a_matching_receipt_flip(tmp_path):
    _world(tmp_path)
    a = _baton(tmp_path, "a.md")
    flips, refused, _ = _select(tmp_path, [a])
    assert [f["path"] for f in flips] == [a] and refused == []


def test_repo_without_config_flips_at_default_args(tmp_path):
    _world(tmp_path, config=False, input_path="scratch/x.py", receipt="none")
    a = _baton(tmp_path, "a.md")
    flips, refused, _ = _select(tmp_path, [a])
    assert [f["path"] for f in flips] == [a] and refused == []


def test_baton_with_no_ledger_entries_is_not_refused(tmp_path):
    _world(tmp_path, input_path="scratch/x.py", ledger=False)
    a = _baton(tmp_path, "a.md")
    flips, refused, _ = _select(tmp_path, [a])
    assert [f["path"] for f in flips] == [a] and refused == []


def test_unreadable_ledger_sha_allows_loudly(tmp_path, caplog):
    _world(tmp_path, ledger=False)
    assert ledger_store.append_entry("a", "f" * 40, "code", cwd=str(tmp_path))
    a = _baton(tmp_path, "a.md")
    with caplog.at_level("WARNING"):
        flips, refused, _ = _select(tmp_path, [a])
    assert [f["path"] for f in flips] == [a] and refused == []
    assert "could-not-run" in caplog.text
