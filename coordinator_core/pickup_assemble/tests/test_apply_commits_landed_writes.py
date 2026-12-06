"""`pickup_assemble.apply.apply` commits every file a landed directive wrote.

Drives the production `apply` entry at default arguments against a real git
repo whose handoff points at a plan needing a d-stamp restamp, so the
directive that writes a file other than the artifact is the real one.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import coordinator_core.pickup_assemble.apply as pa_apply
from coordinator_core.pickup_assemble.tests._git_harness import git, init_repo

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_SID = "sid-landed-writes"
_BAD_SHA = "deadbeef" * 5


@pytest.fixture(autouse=True)
def _isolated_session(monkeypatch):
    for key in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(pa_apply._liveness, "session_live", lambda sid, cwd=None: False)


def _seed_unstampable_handoff(repo: Path, name: str = "h1.md") -> tuple[Path, Path]:
    """A handoff whose `## Plan to Execute` plan carries a stamp that never
    reproduces, so `brief()` emits a `d-stamp` directive aimed at the plan."""
    plan = repo / "docs" / "plans" / name
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(
        '---\ntitle: "Plan"\ncreated: 2026-01-01\n'
        'execution_authorized_by: "PM (Test)"\nexecution_authorized_at: 2026-01-01\n'
        f"execution_authorized_sha: {_BAD_SHA}\n---\n\n# Plan\n\nBody.\n",
        encoding="utf-8",
    )
    git(repo, "add", plan.relative_to(repo).as_posix())
    git(repo, "commit", "-m", "plan")

    handoff = repo / "state" / "handoffs" / name
    handoff.parent.mkdir(parents=True, exist_ok=True)
    handoff.write_text(
        '---\ntitle: "Handoff"\ncreated: 2026-01-01\nbranch: work/test/2026-01-01\n'
        'status: open\npredecessor: "none"\ndeployment_state: active\n'
        'execution_authorized_by: "PM (Test)"\nexecution_authorized_at: 2026-01-01\n'
        f"execution_authorized_sha: {_BAD_SHA}\n---\n\n"
        f"## Plan to Execute\n\n**Plan:** `{plan.relative_to(repo).as_posix()}`\n",
        encoding="utf-8",
    )
    git(repo, "add", handoff.relative_to(repo).as_posix())
    git(repo, "commit", "-m", "handoff")
    return handoff, plan


def _dirty(repo: Path, *paths: str) -> list[str]:
    out = git(repo, "status", "--porcelain", "--", *paths).stdout
    return [line[3:] for line in out.splitlines()]


def _commit_files(repo: Path, sha: str) -> set[str]:
    return set(git(repo, "show", "--name-only", "--format=", sha).stdout.split())


@pytest.fixture()
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    init_repo(root)
    return root


def test_default_apply_commits_the_handoff_and_the_dstamp_plan(repo):
    handoff, plan = _seed_unstampable_handoff(repo)
    h_rel, p_rel = handoff.relative_to(repo).as_posix(), plan.relative_to(repo).as_posix()

    exit_code, report = pa_apply.apply(h_rel, session_id=_SID, repo_root=repo)

    assert exit_code == pa_apply.APPLY_EXIT_OK, report
    assert "d-stamp" in report["landed"]
    assert _BAD_SHA not in plan.read_text(encoding="utf-8")
    assert _dirty(repo, h_rel, p_rel) == []
    assert _commit_files(repo, report["commit_sha"]) == {h_rel, p_rel}
    assert git(repo, "rev-parse", "HEAD").stdout.strip() == report["commit_sha"]


def test_halted_run_that_landed_dstamp_commits_the_plan(repo, monkeypatch):
    handoff, plan = _seed_unstampable_handoff(repo)
    h_rel, p_rel = handoff.relative_to(repo).as_posix(), plan.relative_to(repo).as_posix()
    real = pa_apply._execute_directives

    def _gate_claim_behind_a_judgment_point(directives, judgment_points, root, **kw):
        gated = [
            {**d, "depends_on": "jx"} if d["id"] == "d2" else d for d in directives
        ]
        jx = {"id": "jx", "dispositions": [{"value": "go", "resolves": ["d2"]}]}
        return real(gated, [*judgment_points, jx], root, **kw)

    monkeypatch.setattr(pa_apply, "_execute_directives", _gate_claim_behind_a_judgment_point)
    exit_code, report = pa_apply.apply(h_rel, session_id=_SID, repo_root=repo)

    assert exit_code == pa_apply.APPLY_EXIT_HALTED_AT_JUDGMENT, report
    assert "d-stamp" in report["landed"] and "d2" not in report["landed"]
    assert _dirty(repo, p_rel) == []
    assert p_rel in _commit_files(repo, report["commit_sha"])


def test_a_directive_failing_after_dstamp_landed_still_commits_the_plan(repo, monkeypatch):
    handoff, plan = _seed_unstampable_handoff(repo)
    h_rel, p_rel = handoff.relative_to(repo).as_posix(), plan.relative_to(repo).as_posix()
    real = pa_apply._execute_directives

    def _fail_d2_after_dstamp(directives, judgment_points, root, **kw):
        ordered = [d for d in directives if d["id"] != "d2"] + [
            {**d, "depends_on": "d-stamp"} for d in directives if d["id"] == "d2"
        ]
        return real(ordered, judgment_points, root, **kw)

    monkeypatch.setattr(pa_apply, "_execute_directives", _fail_d2_after_dstamp)
    monkeypatch.setattr(
        pa_apply,
        "cs_claim_handoff",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("claim-handoff exploded")),
    )

    exit_code, report = pa_apply.apply(h_rel, session_id=_SID, repo_root=repo)

    assert exit_code == pa_apply.APPLY_EXIT_PARTIAL_MUTATION, report
    assert report["failed_directive"] == "d2"
    assert "d-stamp" in report["landed"]
    assert _dirty(repo, p_rel) == []
    assert _commit_files(repo, report["commit_sha"]) == {p_rel}


def test_a_refused_commit_does_not_leave_the_directive_listed_as_landed(repo, monkeypatch):
    handoff, plan = _seed_unstampable_handoff(repo)
    h_rel, p_rel = handoff.relative_to(repo).as_posix(), plan.relative_to(repo).as_posix()
    before = git(repo, "rev-parse", "HEAD").stdout.strip()
    monkeypatch.setattr(
        "coordinator_core.ops.ceremony.commit_gates.carry_gate",
        lambda *_a, **_k: SimpleNamespace(passed=False, diagnostics=["bad carry"]),
    )

    exit_code, report = pa_apply.apply(h_rel, session_id=_SID, repo_root=repo)

    assert exit_code == pa_apply.APPLY_EXIT_PARTIAL_MUTATION, report
    assert "bad carry" in report["error"]
    assert report["commit_sha"] is None
    assert "d-stamp" not in report["landed"]
    assert report["uncommitted_landed"]["d-stamp"] == [p_rel]
    assert _dirty(repo, p_rel) == [p_rel]
    assert git(repo, "rev-parse", "HEAD").stdout.strip() == before


def test_a_peers_staged_and_dirty_files_are_neither_committed_nor_unstaged(repo):
    handoff, plan = _seed_unstampable_handoff(repo)
    h_rel = handoff.relative_to(repo).as_posix()
    staged_peer = repo / "peer-staged.md"
    staged_peer.write_text("peer\n", encoding="utf-8")
    git(repo, "add", "peer-staged.md")
    dirty_peer = repo / "README.md"
    dirty_peer.write_text("peer edit\n", encoding="utf-8")

    exit_code, report = pa_apply.apply(h_rel, session_id=_SID, repo_root=repo)

    assert exit_code == pa_apply.APPLY_EXIT_OK, report
    assert _commit_files(repo, report["commit_sha"]).isdisjoint({"peer-staged.md", "README.md"})
    status = git(repo, "status", "--porcelain").stdout.splitlines()
    assert "A  peer-staged.md" in status
    assert " M README.md" in status


def test_a_run_that_wrote_only_the_artifact_commits_only_the_artifact(repo, monkeypatch):
    handoff, _plan = _seed_unstampable_handoff(repo)
    h_rel = handoff.relative_to(repo).as_posix()
    real = pa_apply._execute_directives

    def _without_dstamp(directives, judgment_points, root, **kw):
        return real([d for d in directives if d["id"] != "d-stamp"], judgment_points, root, **kw)

    monkeypatch.setattr(pa_apply, "_execute_directives", _without_dstamp)
    exit_code, report = pa_apply.apply(h_rel, session_id=_SID, repo_root=repo)

    assert exit_code == pa_apply.APPLY_EXIT_OK, report
    assert "d-stamp" not in report["landed"]
    assert _commit_files(repo, report["commit_sha"]) == {h_rel}


def test_an_ignored_written_path_is_left_out_of_the_commit_set(repo):
    (repo / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-m", "ignore")
    (repo / "ignored").mkdir()
    (repo / "ignored" / "m.yaml").write_text("x\n", encoding="utf-8")
    (repo / "state").mkdir()
    (repo / "state" / "m.yaml").write_text("x\n", encoding="utf-8")

    assert pa_apply._dirty_unignored(repo, ["ignored/m.yaml", "state/m.yaml", "README.md"]) == [
        "state/m.yaml"
    ]
