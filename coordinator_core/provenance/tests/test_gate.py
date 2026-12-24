"""provenance.gate: the spawn-free commit check behind the review, sizing.ship and close gates."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.provenance import gate
from coordinator_core.testing import git_setup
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


def _repo(tmp_path: Path, *, config: bool = True, input_path: str = "src/x.py", receipt: bool = True) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "README.txt").write_text("init\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    (repo / "src").mkdir()
    (repo / "src" / "x.py").write_bytes(SRC)
    (repo / "data").mkdir()
    (repo / "data" / "a.npz").write_bytes(ARTIFACT)
    manifest = {
        "inputs": [{"kind": "repo", "path": input_path, "digest": hashlib.sha256(SRC).hexdigest(), "pin": "main"}],
        "rebuild": {"argv": ["python", "build.py"]},
        "consumes": [],
        "output_digest": hashlib.sha256(ARTIFACT).hexdigest(),
    }
    (repo / "data" / "a.npz.provenance.json").write_text(json.dumps(manifest), encoding="utf-8")
    if receipt:
        parsed = parse_manifest(manifest)
        (repo / "data" / "a.npz.provenance.receipt.json").write_text(
            json.dumps({
                "output_digest": manifest["output_digest"], "inputs_digest": inputs_digest(parsed),
                "rebuild_argv_digest": rebuild_argv_digest(parsed.rebuild_argv), "verified_at": "t",
            }),
            encoding="utf-8",
        )
    if config:
        (repo / ".coordinator").mkdir()
        (repo / ".coordinator" / "derived-artifacts.json").write_text(
            json.dumps({"artifact_globs": ["data/*.npz"]}), encoding="utf-8"
        )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "artifact")
    return repo, _git(repo, "rev-parse", "HEAD")


def test_paths_changed_by_lists_nested_additions(tmp_path):
    repo, sha = _repo(tmp_path)
    changed = gate.paths_changed_by(repo, sha)
    assert {"data/a.npz", "data/a.npz.provenance.json", "src/x.py"} <= changed
    assert "README.txt" not in changed


def test_paths_changed_by_refuses_a_non_sha(tmp_path):
    repo, _ = _repo(tmp_path)
    with pytest.raises(OSError):
        gate.paths_changed_by(repo, "HEAD")


def test_reproducing_artifact_is_admitted(tmp_path):
    repo, sha = _repo(tmp_path)
    outcome = gate.refusal_for_shas(repo, [sha])
    assert outcome.refusal is None and not outcome.inert


def test_scratch_input_is_refused(tmp_path):
    repo, sha = _repo(tmp_path, input_path="scratch/x.py")
    outcome = gate.refusal_for_shas(repo, [sha])
    assert outcome.refusal and "input-not-durable" in outcome.refusal and "data/a.npz" in outcome.refusal


def test_missing_receipt_is_refused(tmp_path):
    repo, sha = _repo(tmp_path, receipt=False)
    outcome = gate.refusal_for_shas(repo, [sha])
    assert outcome.refusal and "no-receipt" in outcome.refusal


def test_repo_without_config_is_inert_and_allows(tmp_path):
    repo, sha = _repo(tmp_path, config=False, input_path="scratch/x.py", receipt=False)
    outcome = gate.refusal_for_shas(repo, [sha])
    assert outcome.refusal is None and outcome.inert


def test_unreadable_sha_is_named_and_does_not_refuse(tmp_path):
    repo, _ = _repo(tmp_path)
    outcome = gate.refusal_for_shas(repo, ["f" * 40])
    assert outcome.refusal is None and "could-not-run" in outcome.note and "f" * 12 in outcome.note


def test_unreadable_sha_does_not_mask_a_readable_refusal(tmp_path):
    repo, sha = _repo(tmp_path, input_path="scratch/x.py")
    outcome = gate.refusal_for_shas(repo, ["f" * 40, sha])
    assert outcome.refusal and "input-not-durable" in outcome.refusal and "could-not-run" in outcome.note


def test_a_changed_manifest_path_checks_its_artifact(tmp_path):
    repo, _ = _repo(tmp_path, input_path="scratch/x.py")
    outcome = gate.refusal_for_paths(repo, ["data/a.npz.provenance.json"])
    assert outcome.refusal and "data/a.npz" in outcome.refusal


def test_a_non_artifact_path_is_not_checked(tmp_path):
    repo, _ = _repo(tmp_path, input_path="scratch/x.py")
    outcome = gate.refusal_for_paths(repo, ["src/x.py"])
    assert outcome.refusal is None and outcome.note == ""
