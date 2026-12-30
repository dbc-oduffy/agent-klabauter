"""A superseding record credits an applied finding only when the plan's own commits in the range changed its file."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.review_mint import supersede
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PLAN = "pln-x-123456"
DID = "dlv-own-1"
_JUDGE = {"status": "met", "observation": "green at head", "sidecar_path": ""}


def _git(root, *args):
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=root, capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout.strip()


def _commit(root, name, msg):
    (root / name).write_text(msg, encoding="utf-8")
    _git(root, "add", name)
    _git(root, "commit", "-q", "-m", msg)
    return _git(root, "rev-parse", "HEAD")


def _repo(root: Path, ledger: list) -> tuple:
    """Base, an own commit on ``own.py``, a peer commit on ``peer.py``, and a share holding ``ledger``."""
    _git(root, "init", "-q")
    base = _commit(root, "base.txt", "base")
    _commit(root, "own.py", f"own\n\nDeliverable-Id: {DID}")
    head = _commit(root, "peer.py", "peer\n\nDeliverable-Id: dlv-peer")
    share = root / ".coordinator-local" / "subagent-share" / "sess-1"
    share.mkdir(parents=True)
    findings = "".join(f"### Finding {i}: t{i}\nBody.\n\n" for i in range(1, len(ledger) + 1))
    (share / "coordinator-code-reviewer.a1.md").write_text(
        f"---\nagent_type: coordinator:code-reviewer\ntarget_plan: {PLAN}\n---\n# Review\n\n"
        f"## Findings\n\n{findings}## Findings Ledger\n\n```json\n{json.dumps(ledger)}\n```\n",
        encoding="utf-8",
    )
    for name, fm in {
        "coordinator-test-runner.t1.md": {
            "agent_type": "coordinator:test-runner", "target_plan": PLAN, "status": "pass", "run": 4, "failed": 0,
        },
        "coordinator-delivery-verifier.d1.md": {
            "agent_type": "coordinator:delivery-verifier", "plan": PLAN, "verdict": "PASS",
        },
    }.items():
        (share / name).write_text("---\n" + yaml.safe_dump(fm) + "---\nobserved\n", encoding="utf-8")
    plan_file = root / "docs" / "plans" / "x.md"
    plan_file.parent.mkdir(parents=True)
    plan_file.write_text(f"---\nplan_id: {PLAN}\n---\nbody\n", encoding="utf-8")
    return base, head


def _applied(fid, file):
    return {"id": fid, "file": file, "before": "a", "after": "b"}


_LEDGER = [
    _applied("f1", "own.py"),
    _applied("f2", "peer.py"),
    {"id": "f3", "status": "em-rejected", "reason": "out of slice"},
]


def _record(root, base, head, *, from_share, deliverable_id=DID):
    return supersede.record_superseding_review(
        repo_root=root, plan=PLAN, commit_range={"base": base, "head": head},
        wave_sidecar_paths=[] if from_share else [
            root / ".coordinator-local" / "subagent-share" / "sess-1" / "coordinator-code-reviewer.a1.md"
        ],
        prep_sidecar=None, stage_returns=None, session_id="sess-1", from_share=from_share,
        judge_result=_JUDGE if from_share else None, deliverable_id=deliverable_id,
    )["record"]


def _listed(record):
    return {e["finding"]: e["reason"] for e in record["unapplied_findings"]}


@pytest.mark.parametrize("from_share", [False, True])
def test_only_findings_the_owned_commits_changed_are_credited(tmp_path, from_share) -> None:
    base, head = _repo(tmp_path, _LEDGER)
    record = _record(tmp_path, base, head, from_share=from_share)

    listed = _listed(record)
    assert set(listed) == {"f2", "f3"}
    assert listed["f2"] == "not in run diff"
    assert listed["f3"] == "out of slice"
    assert record["review_firings"][0]["applied"] == 1
    assert record["applied_checked_against_run_diff"] is True


@pytest.mark.parametrize("deliverable_id", [None, "dlv-nobody"])
def test_without_tellable_own_commits_nothing_is_credited_and_the_record_is_accepted(tmp_path, deliverable_id) -> None:
    base, head = _repo(tmp_path, _LEDGER)
    record = _record(tmp_path, base, head, from_share=False, deliverable_id=deliverable_id)

    assert set(_listed(record)) == {"f1", "f2", "f3"}
    assert record["review_firings"][0]["applied"] == 0
    assert record["applied_checked_against_run_diff"] is False


@pytest.mark.parametrize("from_share", [False, True])
@pytest.mark.parametrize("findings", [1, 6])
def test_spawn_count_is_fixed_per_record(tmp_path, monkeypatch, from_share, findings) -> None:
    base, head = _repo(tmp_path, [_applied(f"f{i}", "own.py") for i in range(findings)])
    calls = []
    real = supersede.run_git

    def counting(argv, **kw):
        calls.append(next(a for a in argv if a in ("merge-base", "log")))
        return real(argv, **kw)

    monkeypatch.setattr(supersede, "run_git", counting)
    _record(tmp_path, base, head, from_share=from_share)

    assert calls == ["merge-base", "merge-base", "log"]


def test_cli_from_share_records_the_fix_as_applied(tmp_path, capsys) -> None:
    base, head = _repo(tmp_path, [_applied("f1", "own.py")])
    plan = tmp_path / "plan.md"
    plan.write_text(f"---\nplan_id: {PLAN}\ndeliverable_id: {DID}\n---\nbody\n", encoding="utf-8")

    code = supersede.main([
        "--plan", "plan.md", "--session-id", "sess-1", "--base", base, "--head", head, "--from-share",
        "--judge-result", json.dumps(_JUDGE), "--repo-root", str(tmp_path),
    ])

    out = capsys.readouterr()
    assert code == 0, out.err
    record = yaml.safe_load((tmp_path / out.out.strip()).read_text(encoding="utf-8").split("---\n")[1])
    assert record["unapplied_findings"] == []
    assert record["review_firings"][0]["applied"] == 1
    assert record["applied_checked_against_run_diff"] is True
