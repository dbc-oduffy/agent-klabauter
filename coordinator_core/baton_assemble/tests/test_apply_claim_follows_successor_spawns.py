"""Handoff apply: the session's handoff claim follows the baton the run mints.

Entrypoint test: drives `apply` (brief -> directives) and executes only the
claim directives through the real `session-claim-cli` `main`, in-process.
"""

from __future__ import annotations

import importlib.util

from coordinator_core.session_hub_path import hub_for_common
from pathlib import Path

import pytest

import coordinator_core.baton_assemble as ba
import coordinator_core.baton_assemble.apply as ba_apply
import coordinator_core.session.claims as claims
from coordinator_core.test_baton_assemble import _FAKE_OPERATOR_CONFIG, _REPO_AGENT_KLABAUTER_BIN, _ReplayHarness, _write_artifact

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SESSION = "sess-current-0001"
OTHER = "sess-other-0002"
_CLI = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "session-claim-cli.py"


def _claim_cli():
    spec = importlib.util.spec_from_file_location("session_claim_cli_under_test", _CLI)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    return repo


def _seed_claim(repo: Path, sid: str, basename: str) -> None:
    d = hub_for_common(repo / ".git") / "handoff-claims" / basename
    d.mkdir(parents=True)
    (d / "session_id").write_text(sid + "\n", encoding="utf-8")
    (d / "stage").write_text("apply\n", encoding="utf-8")


def _held(repo: Path, sid: str) -> list[str]:
    return sorted(
        b for c, b in claims.list_claims_by_session(sid, cwd=str(repo)) if c == "handoff-claims"
    )


def _baton(repo: Path, name: str, *extra: str) -> Path:
    return _write_artifact(repo / "state" / "handoffs" / name, ["kind: session-handoff", *extra])


def _continued(into: str) -> list[str]:
    return [
        "claimed_at: 2026-10-28T10:00:00Z",
        "claimed_by: test-session",
        "deployment_state: continued",
        f"continued_into: {into}",
    ]


@pytest.fixture
def run_claim_directives(monkeypatch):
    """Replaces directive execution with: run each `session-claim-cli`
    directive through the CLI's real `main`; everything else is skipped."""
    monkeypatch.setattr(ba, "resolve_operator_config", lambda: dict(_FAKE_OPERATOR_CONFIG))
    monkeypatch.syspath_prepend(str(_CLI.parent))
    cli = _claim_cli()
    # The dispatch ladder refuses a source checkout (agent-klabauter is never an engine),
    # so the CLI imports claims from this checkout directly.
    monkeypatch.setattr(cli, "_dispatch_import", importlib.import_module)
    ran: list[list[str]] = []

    def _execute(directives, judgment_points, repo_root, *, decisions=None, composition_budget=None):
        for d in directives:
            if d.get("cli") == "session-claim-cli" and d["args"][0] == "follow-handoff-claim":
                ran.append(list(d["args"]))
                assert cli.main(list(d["args"])) == 0
        return ba_apply.APPLY_EXIT_OK, {"landed": [d["id"] for d in directives]}

    monkeypatch.setattr(ba_apply, "_execute_directives", _execute)
    monkeypatch.setattr(ba_apply, "_scoped_commit", lambda *a, **k: None)
    return ran


def test_apply_moves_the_session_claim_onto_the_minted_successor(tmp_path, monkeypatch, run_claim_directives):
    repo = _repo(tmp_path)
    monkeypatch.chdir(repo)
    _baton(repo, "pred.md", "claimed_at: 2026-10-28T10:00:00Z", "claimed_by: test-session")
    _seed_claim(repo, SESSION, "pred.md")

    code, report = ba_apply.apply(
        "handoff", "", session_id=SESSION, repo_root=repo, title="Follow the claim"
    )

    assert code == ba_apply.APPLY_EXIT_OK, report
    minted = [a[3] for a in run_claim_directives]
    assert len(minted) == 1 and minted[0].endswith(".md") and minted[0] != "pred.md"
    assert run_claim_directives[0][2] == "pred.md"
    assert _held(repo, SESSION) == minted


def test_apply_moves_the_grandparent_claim_when_the_predecessor_resolved_to_the_leaf(
    tmp_path, monkeypatch, run_claim_directives
):
    repo = _repo(tmp_path)
    monkeypatch.chdir(repo)
    _baton(repo, "grand.md", *_continued("leaf.md"))
    _baton(repo, "leaf.md", "claimed_at: 2026-10-28T10:00:00Z", "claimed_by: test-session")
    _seed_claim(repo, SESSION, "grand.md")

    code, report = ba_apply.apply(
        "handoff", "", session_id=SESSION, repo_root=repo, title="Follow the claim"
    )

    assert code == ba_apply.APPLY_EXIT_OK, report
    assert run_claim_directives[0][2] == "grand.md"
    assert "grand.md" not in _held(repo, SESSION)
    assert _held(repo, SESSION) == [run_claim_directives[0][3]]


def test_apply_leaves_another_sessions_claim_alone(tmp_path, monkeypatch, run_claim_directives):
    repo = _repo(tmp_path)
    monkeypatch.chdir(repo)
    _baton(repo, "pred.md", "claimed_at: 2026-10-28T10:00:00Z", "claimed_by: test-session")
    _baton(repo, "peer.md", "claimed_at: 2026-10-28T10:00:00Z", "claimed_by: peer")
    _seed_claim(repo, SESSION, "pred.md")
    _seed_claim(repo, OTHER, "peer.md")

    code, report = ba_apply.apply(
        "handoff", "", session_id=SESSION, repo_root=repo, title="Follow the claim"
    )

    assert code == ba_apply.APPLY_EXIT_OK, report
    assert _held(repo, OTHER) == ["peer.md"]


def test_fill_then_rerun_without_a_path_resumes_on_the_first_successor(tmp_path, monkeypatch):
    """The re-run finds its predecessor through the session's claim, so the claim must wait for the fill."""
    harness = _ReplayHarness(tmp_path, monkeypatch)
    harness.fill_scaffold = False
    repo = harness.repo
    monkeypatch.chdir(repo)
    monkeypatch.setattr(ba_apply, "_resolve_agent_klabauter_bin", lambda: _REPO_AGENT_KLABAUTER_BIN)
    monkeypatch.syspath_prepend(str(_CLI.parent))
    cli = _claim_cli()
    monkeypatch.setattr(cli, "_dispatch_import", importlib.import_module)

    def _run(args, _repo_root):
        if args[0] == "follow-handoff-claim":
            assert cli.main(list(args)) == 0
        return {"cli": "session-claim-cli", "args": args}

    monkeypatch.setitem(ba_apply._CLI_DISPATCH, "session-claim-cli", ba_apply._dispatch_session_claim_cli)
    monkeypatch.setattr(ba_apply, "_run_session_claim_cli", _run)
    _seed_claim(repo, SESSION, "predecessor.md")

    def _apply():
        return ba_apply.apply("handoff", "", session_id=SESSION, repo_root=repo, title="Follow the claim")

    code, first = _apply()
    assert code == ba_apply.APPLY_EXIT_OK, first
    (successor,) = [n for n in harness.live_handoffs() if n != "predecessor.md"]
    assert _held(repo, SESSION) == ["predecessor.md"]
    assert "re-run baton-assemble apply" in first["commit_withheld"]["next"]

    harness.fill_successor(successor)
    code, second = _apply()

    assert code == ba_apply.APPLY_EXIT_OK, second
    assert harness.live_handoffs() == [successor], "the re-run minted a second successor"
    assert [e["directive_id"] for e in second["replayed"]] == ["d1"]
    assert second["degraded"] == [] and second["commit_sha"]
    assert Path(harness.continued_into()).name == successor
    assert _held(repo, SESSION) == [successor]
