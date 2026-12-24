"""review_brightline_gate provenance leg: refuse over a range carrying a derived artifact whose
inputs are not durable or whose receipt is missing or says not-reproduced; allow otherwise."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_brightline_gate as gate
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


def _repo(tmp_path: Path, *, config: bool = True, input_path: str = "src/x.py",
          receipt: str = "good") -> tuple[Path, str]:
    """A repo whose second commit lands data/a.npz with its manifest (and receipt); returns (repo, base)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "README.txt").write_text("init\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    base = _git(repo, "rev-parse", "HEAD")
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
    return repo, base


def _run(repo: Path, base: str, monkeypatch, capsys) -> tuple[int, str, str]:
    monkeypatch.chdir(repo)
    rc = gate.main([f"{base}..HEAD"])
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


def test_reproducing_artifact_with_durable_inputs_keeps_the_measured_verdict(tmp_path, monkeypatch, capsys):
    repo, base = _repo(tmp_path)
    rc, out, err = _run(repo, base, monkeypatch, capsys)
    assert rc == 0
    assert "VERDICT=single-reviewer-ok" in out
    assert "VERDICT=refuse" not in out


def test_input_under_scratch_refuses(tmp_path, monkeypatch, capsys):
    repo, base = _repo(tmp_path, input_path="scratch/x.py")
    rc, out, err = _run(repo, base, monkeypatch, capsys)
    assert rc == 1
    assert "VERDICT=refuse" in out
    assert "input-not-durable" in err and "data/a.npz" in err


def test_not_reproduced_receipt_refuses_naming_the_code(tmp_path, monkeypatch, capsys):
    repo, base = _repo(tmp_path, receipt="bad")
    rc, out, err = _run(repo, base, monkeypatch, capsys)
    assert rc == 1
    assert "VERDICT=refuse" in out
    assert "not-reproduced" in err


def test_missing_receipt_refuses(tmp_path, monkeypatch, capsys):
    repo, base = _repo(tmp_path, receipt="none")
    rc, out, err = _run(repo, base, monkeypatch, capsys)
    assert rc == 1
    assert "no-receipt" in err


def test_repo_without_config_allows_and_does_not_refuse(tmp_path, monkeypatch, capsys):
    repo, base = _repo(tmp_path, config=False, input_path="scratch/x.py", receipt="none")
    rc, out, err = _run(repo, base, monkeypatch, capsys)
    assert rc == 0
    assert "VERDICT=refuse" not in out


def test_gate_never_rebuilds(tmp_path, monkeypatch, capsys):
    repo, base = _repo(tmp_path, receipt="bad")
    import coordinator_core.provenance.reproduce as reproduce

    def boom(*a, **k):
        raise AssertionError("a gate must not rebuild")

    monkeypatch.setattr(reproduce, "reproduce_artifact", boom)
    rc, _, _ = _run(repo, base, monkeypatch, capsys)
    assert rc == 1
