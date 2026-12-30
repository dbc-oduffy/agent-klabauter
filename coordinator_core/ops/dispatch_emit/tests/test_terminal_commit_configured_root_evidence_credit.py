"""dispatch.terminal_commit credits a stranded DONE chunk whose product lives under a configured
out-of-tree root once its tracked evidence file is changed; no landed output still refuses."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import credit_gate, runtime_writes, terminal_commit
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_MANIFEST_MARKER,
    RUN_DIR_ROOT,
    StageManifest,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "run1"
REPORT = "reports/C1.md"
PLAN = "docs/plans/p.md"
EVIDENCE = "docs/evidence/C1-evidence.yaml"
_SID = "11111111-2222-3333-4444-555555555555"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _plan(product: Path) -> str:
    return (
        "---\ntitle: p\n---\n\n## Tasks\n\n```yaml plan-tasks\n"
        "- id: C1\n  title: t\n  writes:\n    - " + EVIDENCE + "\n"
        "  runtime_writes:\n    - " + product.as_posix() + "\n```\n"
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    _write(root, ".gitignore", "scratch/\n.coordinator-local/\n")
    _write(root, "README.md", "seed\n")
    _write(root, EVIDENCE, "result: pending\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{RUN}", rows=(), review_declared_paths=(),
        marker_path=f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt",
    )
    _write(root, f"{RUN_DIR_ROOT}/{RUN}/manifest.json", json.dumps(manifest.to_json()))
    _write(root, "run.mjs", f"// emitted\n{ASK_MANIFEST_MARKER}{RUN_DIR_ROOT}/{RUN}/manifest.json\n")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", _SID)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(
        "coordinator_core.session.claims.list_claims_by_session_checked", lambda sid, cwd=None, classes=None: ([], [])
    )
    return root


def _stage(repo: Path, tmp_path: Path, monkeypatch, *, configured: bool, evidence_changes: bool = True) -> None:
    scratch = tmp_path / "scratch-root"
    scratch.mkdir(exist_ok=True)
    roots = {runtime_writes.SCRATCH_ROOT_KEY: scratch} if configured else {}
    monkeypatch.setattr(runtime_writes, "configured_roots", lambda **_k: roots)
    _write(repo, PLAN, _plan(scratch / "product" / "out.txt"))
    _git(repo, "add", PLAN)
    _git(repo, "commit", "-q", "-m", "plan")
    _write(repo, REPORT, "status: DONE\n\nproduct under scratch root.\n")
    _write(repo, "docs/note.md", "note\n")
    if evidence_changes:
        _write(repo, EVIDENCE, "result: verified\n")
    request = CommitRequest(
        chunks=(
            ChunkCommit(id="C1", title="t", paths=(EVIDENCE,), report=REPORT),
            ChunkCommit(id="docs", title="run docs", paths=("docs/note.md",)),
        ),
        plan_path=PLAN,
    )
    _write(repo, f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt", render_marker(request) + "\n")


def _call(repo: Path) -> dict:
    params = {
        "script_path": "run.mjs", "incomplete_chunks": ["C1"], "inline_review": dict(reviewed()),
        "session_id": _SID,
    }
    return terminal_commit._handler(params, repo_root=repo / ".git")


def test_evidence_only_chunk_with_configured_root_product_lands(repo, tmp_path, monkeypatch):
    _stage(repo, tmp_path, monkeypatch, configured=True)
    out = _call(repo)
    assert out.get("refused") is None, out
    assert out["committed"] is True, out
    assert EVIDENCE in _git(repo, "log", "--name-only", "--format=")
    assert "C1" not in out.get("stranded", {})


def test_evidence_already_landed_with_configured_root_product_lands(repo, tmp_path, monkeypatch):
    _stage(repo, tmp_path, monkeypatch, configured=True, evidence_changes=False)
    out = _call(repo)
    assert out.get("refused") is None, out
    assert out["committed"] is True, out
    assert out["regraded"]["C1"].startswith("credited: configured-root product")


def test_unset_root_credits_nothing_and_still_refuses(repo, tmp_path, monkeypatch):
    _stage(repo, tmp_path, monkeypatch, configured=False, evidence_changes=False)
    out = _call(repo)
    assert out["committed"] is False, out
    assert out["refused"] == credit_gate.REFUSED_NO_CREDITED_LANDING == "no-credited-chunk-landed"


def test_evidence_file_never_written_credits_nothing_and_still_refuses(repo, tmp_path, monkeypatch):
    _stage(repo, tmp_path, monkeypatch, configured=True, evidence_changes=False)
    (repo / EVIDENCE).unlink()
    _git(repo, "rm", "-q", "--cached", EVIDENCE)
    _git(repo, "commit", "-q", "-m", "drop evidence")
    out = _call(repo)
    assert out["committed"] is False, out
    assert out["refused"] == "no-credited-chunk-landed"


def test_product_ids_read_the_plan_row_against_configured_roots(repo, tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import terminal_commit_ledger as ledger

    _stage(repo, tmp_path, monkeypatch, configured=True, evidence_changes=False)
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t", paths=(EVIDENCE,), report=REPORT),), plan_path=PLAN)
    assert ledger._configured_root_product_ids(repo, request, {"C1"}) == {"C1"}
    monkeypatch.setattr(runtime_writes, "configured_roots", lambda **_k: {})
    assert ledger._configured_root_product_ids(repo, request, {"C1"}) == set()


def test_predicate_pins_both_sides():
    declared = {"C1": [EVIDENCE], "C2": ["src/a.py"]}
    assert credit_gate.configured_root_evidence_ids(declared, {"C1", "C2"}, {EVIDENCE, "src/a.py"}) == ["C1"]
    assert credit_gate.configured_root_evidence_ids(declared, {"C1"}, set(), tracked={EVIDENCE}) == ["C1"]
    assert credit_gate.configured_root_evidence_ids(declared, {"C1"}, set()) == []
    assert credit_gate.configured_root_evidence_ids(declared, {"C1"}, {"x"}) == []
    assert credit_gate.configured_root_evidence_ids(declared, {"C1"}, None) == []
    assert credit_gate.configured_root_evidence_ids(declared, set(), {EVIDENCE}) == []
    assert credit_gate.configured_root_evidence_ids(declared, {"C1"}, {EVIDENCE}, landing=set()) == []
