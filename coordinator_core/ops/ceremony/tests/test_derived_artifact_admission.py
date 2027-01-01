"""Commit admission's derived-artifact leg: a staged artifact whose inputs sit on ephemeral storage,
whose receipt is missing, or whose roster change breaks a consumes edge is refused; a repo without
the config, and a well-formed artifact, are admitted. Both commit paths carry the leg."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.testing import git_setup
from coordinator_core.git.git_objects import write_object
from coordinator_core.ops.ceremony import commit_admission, commit_v2, git_native
from coordinator_core.provenance.resolve import inputs_digest, rebuild_argv_digest
from coordinator_core.provenance.contract import parse_manifest
from coordinator_core.win_portability import no_console_creationflags

from .fixtures.real_git import real_git_repo

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

ART = "tables/uv.npz"
CONFIG = {"artifact_globs": ["tables/*.npz"], "ephemeral_roots": [], "rosters": ["models/roster.json"]}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(root: Path, rel: str, data: bytes | str) -> None:
    f = root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)


def _commit_all(root: Path) -> None:
    git_setup.run(["git", "add", "-A"], cwd=root, check=True, **no_console_creationflags())
    git_setup.run(["git", "commit", "-q", "-m", "seed"], cwd=root, check=True, **no_console_creationflags())


def _manifest(inputs: list[dict], consumes: list[dict] | None = None) -> dict:
    return {
        "inputs": inputs, "rebuild": {"argv": ["python", "build.py"]},
        "consumes": consumes or [], "output_digest": _sha(b"table-bytes"),
    }


def _stamp(root: Path, manifest: dict) -> None:
    """Write the artifact, its manifest and a receipt that agrees with it."""
    parsed = parse_manifest(manifest)
    _write(root, ART, b"table-bytes")
    _write(root, ART + ".provenance.json", json.dumps(manifest))
    _write(root, ART + ".provenance.receipt.json", json.dumps({
        "output_digest": manifest["output_digest"], "inputs_digest": inputs_digest(parsed),
        "rebuild_argv_digest": rebuild_argv_digest(parsed.rebuild_argv), "verified_at": "2026-12-11T00:00:00Z",
    }))


def _repo(tmp_path: Path, *, config: bool = True) -> Path:
    root = real_git_repo(tmp_path)
    _write(root, "src/anchors.bin", b"anchors")
    _write(root, "models/roster.json", json.dumps({"models": ["mica", "pixel3dmm"]}))
    if config:
        _write(root, ".coordinator/derived-artifacts.json", json.dumps(CONFIG))
    _commit_all(root)
    return root


def _assembled(root: Path, *rels: str) -> dict:
    common = resolve_git_common_dir(root)
    return {r: (0o100644, write_object(common, b"blob", (root / r).read_bytes())) for r in rels}


def _repo_input() -> dict:
    return {"kind": "repo", "path": "src/anchors.bin", "digest": _sha(b"anchors"), "pin": "HEAD"}


def _staged(root: Path) -> list[str]:
    return [ART, ART + ".provenance.json", ART + ".provenance.receipt.json"]


def test_scratch_input_is_refused_naming_the_input(tmp_path):
    root = _repo(tmp_path)
    _stamp(root, _manifest([{"kind": "repo", "path": "scratch/anchors.bin", "digest": _sha(b"x"), "pin": "x"}]))
    refusal = commit_admission.derived_artifact_admission_refusal(root, _assembled(root, *_staged(root)))
    assert refusal is not None
    assert "derived-artifact" in refusal
    assert "input-not-durable" in refusal
    assert "scratch/anchors.bin" in refusal


def test_input_kind_outside_the_closed_list_is_refused(tmp_path):
    root = _repo(tmp_path)
    _write(root, ART, b"table-bytes")
    _write(root, ART + ".provenance.json", json.dumps(_manifest([{"kind": "scratch-store", "path": "x", "digest": "", "pin": ""}])))
    refusal = commit_admission.derived_artifact_admission_refusal(root, _assembled(root, ART, ART + ".provenance.json"))
    assert refusal is not None and "input-source-not-allowed" in refusal


def test_durable_artifact_with_a_current_receipt_is_admitted(tmp_path):
    root = _repo(tmp_path)
    _stamp(root, _manifest([_repo_input()]))
    assert commit_admission.derived_artifact_admission_refusal(root, _assembled(root, *_staged(root))) is None


def test_missing_receipt_is_refused(tmp_path):
    root = _repo(tmp_path)
    _stamp(root, _manifest([_repo_input()]))
    refusal = commit_admission.derived_artifact_admission_refusal(root, _assembled(root, ART, ART + ".provenance.json"))
    assert refusal is not None and "no-receipt" in refusal


def test_repo_without_config_is_admitted_even_with_a_scratch_input(tmp_path):
    root = _repo(tmp_path, config=False)
    _stamp(root, _manifest([{"kind": "repo", "path": "scratch/a", "digest": "", "pin": ""}]))
    assert commit_admission.derived_artifact_admission_refusal(root, _assembled(root, *_staged(root))) is None
    assert commit_admission.worktree_assembled(root, _staged(root)) == {}


def test_roster_change_dropping_a_consumed_producer_is_refused(tmp_path):
    root = _repo(tmp_path)
    edge = {"producer": "mica", "roster": "models/roster.json", "output": ""}
    _stamp(root, _manifest([_repo_input()], [edge]))
    _commit_all(root)
    _write(root, "models/roster.json", json.dumps({"models": ["pixel3dmm"]}))
    refusal = commit_admission.derived_artifact_admission_refusal(root, _assembled(root, "models/roster.json"))
    assert refusal is not None
    assert "edge-broken" in refusal and "mica" in refusal


def test_unrelated_commit_is_admitted_with_the_edge_in_place(tmp_path):
    root = _repo(tmp_path)
    edge = {"producer": "mica", "roster": "models/roster.json", "output": ""}
    _stamp(root, _manifest([_repo_input()], [edge]))
    _commit_all(root)
    _write(root, "README.md", "x")
    assert commit_admission.derived_artifact_admission_refusal(root, _assembled(root, "README.md")) is None


def test_worktree_assembled_lets_the_commit_v2_shape_be_judged(tmp_path):
    root = _repo(tmp_path)
    _stamp(root, _manifest([{"kind": "repo", "path": "scratch/anchors.bin", "digest": _sha(b"x"), "pin": "x"}]))
    assembled = commit_admission.worktree_assembled(root, _staged(root))
    assert set(assembled) == set(_staged(root))
    refusal = commit_admission.derived_artifact_admission_refusal(root, assembled)
    assert refusal is not None and "input-not-durable" in refusal


def test_both_commit_paths_run_the_leg_after_the_allowlist_drift_leg():
    native = Path(git_native.__file__).read_text(encoding="utf-8")
    v2 = Path(commit_v2.__file__).read_text(encoding="utf-8")
    assert native.index("publish_allowlist_drift_refusal(root, assembled)") < native.index(
        "derived_artifact_admission_refusal(root, assembled)"
    )
    assert v2.index('ledger.phase("publish_allowlist_drift")') < v2.index('ledger.phase("derived_artifact")')
    assert "{caller}: refused -- {derived_artifact}" in native
