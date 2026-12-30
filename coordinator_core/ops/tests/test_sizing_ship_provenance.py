"""sizing.ship provenance leg: refuse to ship when a commit the register records as delivering a row
changed a derived artifact whose inputs are not durable or whose receipt is not current."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

import coordinator_core.ops.sizing_ship as ship_mod
from coordinator_core.testing import git_setup
from coordinator_core.frontmatter.primitives import read_fm_field_unquoted
from coordinator_core.ops.requirement_register import Register
from coordinator_core.provenance.contract import parse_manifest
from coordinator_core.provenance.resolve import inputs_digest, rebuild_argv_digest
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

ARTIFACT = b"art"
SRC = b"print(1)\n"
SIZING = "state/sizings/20260101-a.yaml"
_BODY = "\n".join([
    "schema: sizing-object", "intent: Test intent, verbatim.", "estimate:", "  tshirt: M", "  provisional: true",
    "route: spec-dispatch", "detents: []", "fork: null", "xl_exit: null", "status: routed",
    "premise:", "  provenance: read", "  evidence: test fixture, no real premise verified",
]) + "\n"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout.strip()


def _repo(tmp_path: Path, *, config: bool = True, input_path: str = "src/x.py", receipt: str = "good") -> tuple[Path, str]:
    """A repo whose second commit lands data/a.npz with manifest and receipt; returns (repo, that sha)."""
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
    if receipt != "none":
        parsed = parse_manifest(manifest)
        out = manifest["output_digest"] if receipt == "good" else "0" * 64
        (repo / "data" / "a.npz.provenance.receipt.json").write_text(
            json.dumps({
                "output_digest": out, "inputs_digest": inputs_digest(parsed),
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
    path = repo / SIZING
    path.parent.mkdir(parents=True)
    path.write_text(_BODY, encoding="utf-8")
    return repo, _git(repo, "rev-parse", "HEAD")


def _ship(repo: Path, sha: str, monkeypatch) -> dict:
    register = Register(rows=[{"id": "R1", "surface": "s", "status": "met", "wired": True, "met_by": [f"plan.md@{sha}"]}])
    monkeypatch.setattr(ship_mod.requirement_register, "read_register", lambda text: register)
    return ship_mod._handler({"sizing_path": SIZING}, repo_root=repo / ".git")


def test_ships_when_the_delivered_artifact_reproduces_from_durable_inputs(tmp_path, monkeypatch):
    repo, sha = _repo(tmp_path)
    result = _ship(repo, sha, monkeypatch)
    assert result["exit_code"] == 0 and result["applied"] is True
    assert read_fm_field_unquoted((repo / SIZING).read_text(encoding="utf-8"), "status") == "shipped"


def test_scratch_input_refuses_and_leaves_the_sizing_unshipped(tmp_path, monkeypatch):
    repo, sha = _repo(tmp_path, input_path="scratch/x.py")
    before = (repo / SIZING).read_text(encoding="utf-8")
    result = _ship(repo, sha, monkeypatch)
    assert result["exit_code"] == 1
    assert "input-not-durable" in result["error"] and "data/a.npz" in result["error"]
    assert (repo / SIZING).read_text(encoding="utf-8") == before


def test_not_reproduced_receipt_names_not_reproduced(tmp_path, monkeypatch):
    repo, sha = _repo(tmp_path, receipt="bad")
    result = _ship(repo, sha, monkeypatch)
    assert result["exit_code"] == 1
    assert "not-reproduced" in result["error"]


def test_missing_receipt_refuses(tmp_path, monkeypatch):
    repo, sha = _repo(tmp_path, receipt="none")
    result = _ship(repo, sha, monkeypatch)
    assert result["exit_code"] == 1 and "no-receipt" in result["error"]


def test_repo_without_config_ships(tmp_path, monkeypatch):
    repo, sha = _repo(tmp_path, config=False, input_path="scratch/x.py", receipt="none")
    result = _ship(repo, sha, monkeypatch)
    assert result["exit_code"] == 0 and result["applied"] is True


def test_unreadable_delivery_sha_allows_and_says_so(tmp_path, monkeypatch):
    repo, _ = _repo(tmp_path)
    result = _ship(repo, "f" * 40, monkeypatch)
    assert result["exit_code"] == 0 and result["applied"] is True
    assert "provenance check allowed" in result["message"] and "could-not-run" in result["message"]
