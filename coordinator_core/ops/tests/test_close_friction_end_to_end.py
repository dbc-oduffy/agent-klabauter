"""The eight hand steps of closing a plan, each driven through the command or registered op a user calls."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core import ipc
from coordinator_core.testing import git_setup
from coordinator_core.ops import review_stamp
from coordinator_core.ops.dispatch_emit import reverify_delivery
from coordinator_core.ops.plan_tasks_mutate import evidence_sidecar_path
from coordinator_core.ops.review_mint import supersede
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

# Read by the verify_coverage census as this instrument's declared search roots.
SEARCH_ROOTS = (
    "coordinator_core/ops/review_mint/supersede.py",
    "coordinator_core/ops/dispatch_emit/reverify_delivery.py",
    "coordinator_core/ops/review_stamp.py",
    "coordinator_core/ops/criterion_evidence.py",
    "coordinator_core/ops/review_freeze_diff.py",
    "coordinator_core/verify_coverage/coverage.py",
    "coordinator_core/hooks/subagent_review_mark.py",
)

_ENGINE_ROOT = Path(__file__).resolve().parents[3]
_PLAN_ID = "pln-close-friction-000001"
_PLAN_REL = "docs/plans/x.md"
_SESSION = "sess-1"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args],
        cwd=root, check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _doc(fm: dict, body: str = "body\n") -> str:
    return "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n" + body


def _fm(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8").split("---\n")[1])


def _repo(tmp_path: Path, *, declared_scope: bool = False, stamp: "dict | None" = None) -> Path:
    """A repo with one M-sized plan and two commits carrying its Deliverable-Id."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "user.email", "t@t")
    falsifier = {"how": "python3 -m pytest -q tests/inst.py", "expected_when_true": "exit 0"}
    if declared_scope:
        falsifier["requirement_scope"] = {"sites_command": "git ls-files src", "roots": ["src/a.py"]}
    plan = {
        "title": "X",
        "status": "executing",
        "plan_id": _PLAN_ID,
        "deliverable_id": "dlv-close-1",
        "sizing_object": "state/sizings/s.yaml",
        "prime_exit_criterion": {"statement": "holds", "falsifier": falsifier},
    }
    if stamp:
        plan["review_stamp"] = stamp
    _write(root, _PLAN_REL, _doc(plan))
    _write(root, "state/sizings/s.yaml", "estimate:\n  tshirt: M\n")
    _write(root, "tests/inst.py", 'SEARCH_ROOTS = ("src/a.py",)\n')
    for version in ("1", "2"):
        _write(root, "src/a.py", f"x = {version}\n")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", f"c{version}\n\nDeliverable-Id: dlv-close-1")
    return root


def _record(root: Path, *extra: str) -> int:
    return supersede.main([
        "--plan", _PLAN_REL, "--session-id", _SESSION, "--base", "HEAD~1", "--head", "HEAD",
        "--repo-root", str(root), *extra,
    ])


def _printed_record(root: Path, capsys, *extra: str) -> Path:
    assert _record(root, *extra) == 0, capsys.readouterr().err
    return root / capsys.readouterr().out.strip()


def _rejudge_record(root: Path, capsys) -> Path:
    """`reverify-delivery record` over a judge `met` returned for the plan."""
    ident = {
        "rejudge": True, "plan_id": _PLAN_ID, "head_sha": _git(root, "rev-parse", "HEAD"),
        "plan_path": _PLAN_REL,
    }
    assert reverify_delivery.main([
        "record", "--judge-json", json.dumps({"status": "met", "observation": "suite green"}),
        "--ident", json.dumps(ident), "--repo-root", str(root),
    ]) == 0
    return root / capsys.readouterr().out.strip()


def _stop_reviewer(root: Path, tmp_path: Path) -> Path:
    """Run the SubagentStop op for one finished reviewer; returns its sidecar."""
    rel = f".coordinator-local/subagent-share/{_SESSION}/coordinator-code-reviewer.a1.md"
    sidecar = _write(root, rel, _doc({"agent_type": "coordinator:code-reviewer", "target_plan": None}))
    prompt = f"Review it.\nplan_path: {_PLAN_REL}\nsidecar_path: {rel}\n"
    transcript = _write(
        tmp_path, "transcripts/agent-a1.jsonl",
        json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}) + "\n",
    )
    asyncio.run(ipc.get_op_handler("hooks.subagent_review_mark")({
        "session_id": _SESSION, "agent_id": "a1", "agent_type": "coordinator:code-reviewer",
        "agent_transcript_path": str(transcript), "cwd": str(root),
    }, repo_root=str(root)))
    return sidecar


def test_1_symbolic_refs_are_stored_as_full_commit_ids(tmp_path: Path, capsys) -> None:
    root = _repo(tmp_path)

    record = _printed_record(root, capsys)

    assert _fm(record)["commit_range"] == {
        "base": _git(root, "rev-parse", "HEAD~1"), "head": _git(root, "rev-parse", "HEAD"),
    }


def test_2_a_later_record_replaces_a_wrong_one_by_name(tmp_path: Path, capsys) -> None:
    root = _repo(tmp_path)
    first = _printed_record(root, capsys)
    before = first.read_bytes()
    rel = first.relative_to(root).as_posix()

    assert _record(root) == 1
    assert f"--supersedes {rel}" in capsys.readouterr().err
    second = _printed_record(root, capsys, "--supersedes", rel)

    assert _fm(second)["supersedes"] == rel and first.read_bytes() == before
    rc = review_stamp.main([
        "mint", "--plan", str(root / _PLAN_REL), "--superseding-record", rel, "--repo-root", str(root),
    ])
    assert rc == 1
    assert second.relative_to(root).as_posix() in capsys.readouterr().err


def test_3_the_stopped_reviewers_sidecar_names_its_plan(tmp_path: Path) -> None:
    root = _repo(tmp_path)

    sidecar = _stop_reviewer(root, tmp_path)

    assert _fm(sidecar)["target_plan"] == _PLAN_REL


def test_4_the_coverage_refusal_prints_a_count_a_sample_and_the_list_location(tmp_path: Path, capsys) -> None:
    root = _repo(tmp_path)
    spec = importlib.util.spec_from_file_location(
        "freeze_review_diff_cli", _ENGINE_ROOT / "coordinator" / "bin" / "freeze-review-diff.py"
    )
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    missing = [f"missing-{i:02d}.txt" for i in range(82)]

    rc = cli.main(["--range", "HEAD~1..HEAD", "--slice-id", "many", "--repo-root", str(root), "--paths", *missing])

    err = capsys.readouterr().err
    listing = ".coordinator-local/review-freeze/many.uncovered.txt"
    assert rc == 4
    assert "82" in err and listing in err
    assert all(p in err for p in missing[:5]) and missing[5] not in err
    assert (root / listing).read_text(encoding="utf-8").splitlines() == missing


def test_5_both_verdict_routes_apply_the_same_rule(tmp_path: Path, capsys) -> None:
    root = _repo(tmp_path)
    judged = {"criterion": {"status": "met", "observation": "suite green"}}

    superseding = _fm(_printed_record(root, capsys, "--stage-returns-json", json.dumps(judged)))["criterion"]
    reverified = _fm(_rejudge_record(root, capsys))["criterion"]

    assert superseding["status"] == reverified["status"] == "not_met"
    assert superseding["judge_status"] == reverified["judge_status"] == "met"


def test_6_the_judge_status_is_kept_and_rejudge_names_the_newest_record(tmp_path: Path, capsys) -> None:
    root = _repo(tmp_path, stamp={
        "terminal_commit_sha": "abc", "terminal_tree_sha": "def",
        "criterion": {"status": "not_met", "observation": "o", "sidecar": None},
        "stamped_at": "2026-01-01T00:00:00Z",
    })
    _rejudge_record(root, capsys)
    newest = _rejudge_record(root, capsys)

    review_stamp.main(["rejudge", "--plan", str(root / _PLAN_REL), "--repo-root", str(root)])

    printed = capsys.readouterr().out
    assert _fm(newest)["criterion"]["judge_status"] == "met"
    assert newest.relative_to(root).as_posix() in printed
    assert "judge said met, recorded as not_met" in printed


def test_7_the_undeclared_scope_message_says_what_to_add(tmp_path: Path, capsys) -> None:
    root = _repo(tmp_path)
    judged = {"criterion": {"status": "met", "observation": "suite green"}}

    assert _record(root, "--stage-returns-json", json.dumps(judged)) == 0
    superseding_said = capsys.readouterr().err
    reverify_said = _fm(_rejudge_record(root, capsys))["criterion"]["observation"]

    for said in (superseding_said, reverify_said):
        assert "falsifier.requirement_scope" in said and "UNCHECKABLE" in said


def test_8_an_in_repo_output_path_is_stored_repo_relative(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    out = _write(root, "logs/run.txt", "4 passed\n")

    result = ipc.get_op_handler("criterion_evidence.record")({
        "plan_path": str(root / _PLAN_REL), "clause": "holds", "command": "run it",
        "output_path": str(out), "exit_code": 0,
    }, repo_root=root / ".git")

    assert result["recorded"] is True, result
    stored = yaml.safe_load(evidence_sidecar_path(root / _PLAN_REL).read_text(encoding="utf-8"))
    assert stored["criterion_evidence"][0]["output_path"] == "logs/run.txt"


def test_the_close_chains_with_no_hand_edit(tmp_path: Path, capsys) -> None:
    root = _repo(tmp_path, declared_scope=True)
    _stop_reviewer(root, tmp_path)
    share = f".coordinator-local/subagent-share/{_SESSION}"
    _write(root, f"{share}/coordinator-test-runner.t1.md", _doc({
        "agent_type": "coordinator:test-runner", "target_plan": _PLAN_ID,
        "status": "pass", "run": 1, "failed": 0,
    }))
    _write(root, f"{share}/coordinator-delivery-verifier.d1.md", _doc({
        "agent_type": "coordinator:delivery-verifier", "plan": _PLAN_ID, "verdict": "PASS",
    }))
    judge = {"status": "met", "observation": "suite green", "sidecar_path": ""}

    record = _printed_record(root, capsys, "--from-share", "--judge-result", json.dumps(judge))
    rc = review_stamp.main([
        "mint", "--plan", str(root / _PLAN_REL), "--repo-root", str(root),
        "--superseding-record", record.relative_to(root).as_posix(),
    ])

    assert rc == 0, capsys.readouterr().err
    assert _fm(root / _PLAN_REL)["review_stamp"]["criterion"]["status"] == "met"
