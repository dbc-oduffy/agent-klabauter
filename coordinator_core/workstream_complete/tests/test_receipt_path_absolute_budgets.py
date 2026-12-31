"""
coordinator_core.workstream_complete.tests.test_receipt_path_absolute_budgets
-- AC12 / AC12b / AC12c (docs/plans/2026-08-27-the-review-gate-measures-the-
whole-session.md, C7): absolute ceilings on both legs the review-receipt
design touches, asserted in tests, never in prose.

Two legs, two instruments:

  - CLOSE leg (`workstream_complete.brief()`): whole PROCESS TREE, job-
    accounted via `coordinator_core.benchmarks.process_time.
    batched_process_time_ms`, run as a real subprocess so the job object
    actually sees a process tree to account -- < 400ms process time, and a
    Python-issued spawn census of exactly 0. `test_gate_path_spawn_budget.py`
    already bounds GIT spawns specifically; this file bounds the WHOLE
    process tree the job object can see, which is strictly wider and never
    substitutes for that file.

  - DISPATCH leg (`provision_report._provision`'s review-receipt splice):
    structural assertions first (no new imports over the non-reviewer path,
    no `commit_ledger.resolve_owner`/`baton_assemble` on it, zero subprocess
    spawns), plus a < 1ms marginal-cost NUMERIC BACKSTOP measured against the
    identical sidecar write with the receipt splice omitted. The structural
    legs are the actual gate; the number only catches an implementation that
    evades all three (chunk brief).

AC12c, satisfied by construction: every ceiling below is an ABSOLUTE literal
(400ms, 0 spawns, 1ms) baked into the assertion -- none of these tests reads
a prior measurement, a git ref, or a "before" sample and compares against
it. There is no relative/no-regression branch anywhere in this file to
audit away; the criterion is discharged by the absence of that shape, not
by a test that specifically exercises its absence.

Baselines this file re-measures (never quotes) against the plan's own
§ Performance plan figures (measured there at `b40cdfde1`): close leg
~296.9-365.6ms / 0 spawns; dispatch-leg marginal ~0.0005ms over a 0.1932ms
compose+write.

Spec backlink: state/dispatch-briefs/2026-08-27-the-review-gate-measures-
the-whole-session/C7.md

Negative-spec -- do NOT "fix" while reading this module:
    - Does not assert on `directives[]` content, judgment shapes, or
      anything `test_workstream_complete.py`/`test_review_receipt_gates_
      delivered_close.py` already own -- this file owns exactly the two
      absolute performance ceilings named above.
    - Does not compare against a stashed/checked-out prior revision, a git
      log figure, or any other "no worse than before" shape (AC12c).
    - Does not reintroduce `commit_ledger.resolve_owner`/`baton_assemble`
      "just to check the number" -- their absence is asserted structurally,
      never exercised.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Optional

import pytest

from coordinator_core.benchmarks.process_time import (
    batched_process_time_ms,
    in_process_time_ms,
)
from coordinator_core.testing import git_setup
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.subagent_sandbox.engine import load_policy, resolve_git_root
from coordinator_core.subagent_sandbox.provision_report import (
    _build_doc_text,
    _is_close_receipt_reviewer,
    _provision,
    _splice_review_receipt,
)

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


_REPO_ROOT = str(Path(__file__).resolve().parents[3])

CLOSE_LEG_PROCESS_TIME_CEILING_MS: float = 400.0

CLOSE_LEG_SPAWN_CENSUS_CEILING: int = 0

K_INVOCATIONS = 10

_CLOSE_LEG_DRIVER = (
    "import sys\n"
    "from pathlib import Path\n"
    "import coordinator_core.workstream_complete as wsc\n"
    "d = Path(sys.argv[1])\n"
    "sid = 'c7-absolute-budget-sid'\n"
    "gate = wsc.SessionShapeGate(\n"
    "    sid=sid,\n"
    "    disposition='single-session',\n"
    "    consumed_handoff='',\n"
    "    diagnostics=[],\n"
    "    consumed_handoff_paths=(),\n"
    "    detection={},\n"
    ")\n"
    "wsc.compute_session_shape_gate = lambda root, history=None: gate\n"
    "wsc.brief(decisions={}, repo_root=d)\n"
)


def _build_close_leg_fixture(repo: Path) -> None:
    ncw = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    git_setup.run(["git", "init", "-q"], cwd=repo, check=True, creationflags=ncw)
    git_setup.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo,
        check=True,
        creationflags=ncw,
    )
    git_setup.run(
        ["git", "config", "user.name", "Test"], cwd=repo, check=True, creationflags=ncw
    )
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    git_setup.run(["git", "add", "seed.txt"], cwd=repo, check=True, creationflags=ncw)
    git_setup.run(["git", "commit", "-qm", "seed"], cwd=repo, check=True, creationflags=ncw)
    claim_dir = hub_for_common(repo / ".git") / "c7-absolute-budget-sid"
    claim_dir.mkdir(parents=True)


def test_close_leg_process_tree_stays_under_400ms_with_zero_spawns(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _build_close_leg_fixture(repo)

    result = batched_process_time_ms(
        [sys.executable, "-c", _CLOSE_LEG_DRIVER, str(repo)], k=K_INVOCATIONS, cwd=_REPO_ROOT
    )
    assert result["rc"] == 0, (
        f"close-leg driver exited rc={result['rc']} -- a failing invocation "
        "cannot stand in for a valid process-time/spawn-count sample"
    )
    assert result["process_time_ms"] <= CLOSE_LEG_PROCESS_TIME_CEILING_MS, (
        f"brief()'s whole process tree regressed: {result['process_time_ms']}ms "
        f"exceeds the absolute {CLOSE_LEG_PROCESS_TIME_CEILING_MS}ms ceiling "
        f"(k={result['k']}, wall_ms={result['wall_ms']} for context only)."
    )

    # The job object also counts what the OS attaches to a bare interpreter (a console host on
    # Windows), so the census floor is a no-op interpreter's count on this box, never a literal 1.
    floor = round(
        batched_process_time_ms([sys.executable, "-c", "pass"], k=3, cwd=_REPO_ROOT)["procs_per_call"]
    )
    spawn_count = max(0, round(result["procs_per_call"]) - floor)
    assert spawn_count <= CLOSE_LEG_SPAWN_CENSUS_CEILING, (
        f"brief() issued {spawn_count} Python-issued spawn(s) beyond a bare "
        f"interpreter's {floor} (procs_per_call={result['procs_per_call']!r}), exceeding "
        f"the absolute {CLOSE_LEG_SPAWN_CENSUS_CEILING} ceiling. This census "
        "is job-object process count, not an argv[0]=='git' filter, so it "
        "catches a non-git spawn `test_gate_path_spawn_budget.py` never sees."
    )


REVIEWER_TYPE = "coordinator:code-reviewer"
NON_REVIEWER_ELIGIBLE_TYPE = "coordinator:executor"

_MODULES_BASELINE_ARGV = [
    sys.executable,
    "-c",
    (
        "import json, sys\n"
        "before = set(sys.modules)\n"
        "from coordinator_core.subagent_sandbox.provision_report import (\n"
        "    _build_doc_text, _is_close_receipt_reviewer,\n"
        ")\n"
        "after_import = set(sys.modules)\n"
        "doc = _build_doc_text('coordinator:executor', '2026-01-01T00:00:00Z', None, lead_session_id='sid')\n"
        "_is_close_receipt_reviewer('coordinator:executor', '')\n"
        "print(json.dumps(sorted(set(sys.modules) - before)))\n"
    ),
]

_MODULES_RECEIPT_ARGV = [
    sys.executable,
    "-c",
    (
        "import json, sys\n"
        "before = set(sys.modules)\n"
        "from coordinator_core.subagent_sandbox.provision_report import (\n"
        "    _build_doc_text, _is_close_receipt_reviewer, _splice_review_receipt,\n"
        ")\n"
        "doc = _build_doc_text('coordinator:code-reviewer', '2026-01-01T00:00:00Z', None, lead_session_id='sid')\n"
        "if _is_close_receipt_reviewer('coordinator:code-reviewer', ''):\n"
        "    doc = _splice_review_receipt(doc, 'sid', 'agent-1', 'coordinator:code-reviewer', '2026-01-01T00:00:00Z')\n"
        "print(json.dumps(sorted(set(sys.modules) - before)))\n"
    ),
]


def _run_modules_probe(argv) -> "set[str]":
    result = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=30,
        cwd=_REPO_ROOT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, (
        f"modules probe failed: rc={result.returncode}, stderr={result.stderr!r}"
    )
    import json as _json

    return set(_json.loads(result.stdout.strip().splitlines()[-1]))


def test_dispatch_leg_receipt_splice_imports_nothing_new():
    baseline_modules = _run_modules_probe(_MODULES_BASELINE_ARGV)
    receipt_modules = _run_modules_probe(_MODULES_RECEIPT_ARGV)

    new_modules = receipt_modules - baseline_modules
    assert not new_modules, (
        "the review-receipt splice imported module(s) beyond what a "
        f"non-reviewer eligible dispatch already loads: {sorted(new_modules)}"
    )


def test_dispatch_leg_receipt_splice_never_reaches_resolve_owner_or_baton_assemble():
    """AC12b(ii): explicit, independent of the set-difference check above --
    a future change adding one of these two under a DIFFERENT already-loaded
    umbrella module would slip past a pure set-difference against a moving
    baseline that also grew. Named directly, both ways: the module dotted
    path must be absent from `sys.modules` outright."""
    receipt_modules = _run_modules_probe(_MODULES_RECEIPT_ARGV)
    banned = {
        m
        for m in receipt_modules
        if "commit_ledger.resolve_owner" in m or "baton_assemble" in m
    }
    assert not banned, (
        f"the review-receipt splice reached a banned module: {sorted(banned)} "
        "-- AC12b(ii) forbids commit_ledger.resolve_owner and baton_assemble "
        "on the dispatch path (§ Performance plan: 101.4ms cold, 4 orders of "
        "magnitude over the ceiling)."
    )


def test_dispatch_leg_receipt_splice_issues_zero_subprocess_spawns():
    calls: "list[list[str]]" = []
    real_init = subprocess.Popen.__init__

    def _fake_init(self, args, *a, **kw):
        argv = args if isinstance(args, (list, tuple)) else [args]
        calls.append([str(x) for x in argv])
        return real_init(self, args, *a, **kw)

    import unittest.mock as mock

    with mock.patch.object(subprocess.Popen, "__init__", _fake_init):
        doc = _build_doc_text(
            REVIEWER_TYPE, "2026-01-01T00:00:00Z", None, lead_session_id="sid"
        )
        assert _is_close_receipt_reviewer(REVIEWER_TYPE, "")
        _splice_review_receipt(doc, "sid", "agent-1", REVIEWER_TYPE, "2026-01-01T00:00:00Z")

    assert calls == [], (
        f"the review-receipt splice issued {len(calls)} subprocess spawn(s), "
        f"expected 0: {calls}"
    )


DISPATCH_LEG_MARGINAL_COST_CEILING_MS: float = 1.0

_MARGINAL_MEASURE_REPS = 200


def _provision_once(
    *, git_root: Path, policy_path: Path, agent_type: str
) -> None:
    payload = {"agent_type": agent_type, "session_id": "sid-marginal-cost"}
    _provision(payload, str(policy_path), str(git_root))


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    git_setup.run(
        ["git", "init", "-q"],
        cwd=tmp_path,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    git_setup.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=tmp_path,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    git_setup.run(
        ["git", "config", "user.name", "Test"],
        cwd=tmp_path,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return tmp_path


@pytest.fixture
def policy_path(tmp_path: Path) -> Path:
    import yaml

    policy = {
        "confined": [],
        "exempt": [],
        "sanctioned_dirs": [],
        "report_sidecar": [REVIEWER_TYPE, NON_REVIEWER_ELIGIBLE_TYPE],
    }
    path = tmp_path / "subagent-sandbox-policy.yaml"
    path.write_text(yaml.safe_dump(policy), encoding="utf-8")
    return path


def test_dispatch_leg_receipt_marginal_cost_is_under_one_millisecond(
    git_repo: Path, policy_path: Path
):
    """AC12b(iv) backstop: median `time.process_time()` cost of a real
    `_provision()` call for a delegate-reviewer dispatch (receipt spliced
    in) minus the identical call for a non-reviewer eligible dispatch
    (receipt omitted, otherwise byte-identical compose+write shape) --
    both against the SAME git_repo/policy fixtures, no caller-supplied
    `provision_key` on either leg so each call takes the nonce-per-call
    branch (matches `_provision`'s own real dispatch-time code path,
    never the idempotent provision_key branch).

    C6 census finding (`_provision_once`'s named open case): `_provision`
    calls `resolve_git_root(cwd)`, which genuinely spawns a real `git
    rev-parse` subprocess -- `in_process_time_ms` below measures only the
    CALLING process's own CPU (its own module docstring, "the children
    trap") and cannot see that spawn's cost, exactly like the
    `time.process_time()` loop it replaces here, which excludes children on
    every platform for the same reason. That spawn is honest to omit for
    THIS assertion specifically because it is a DIFFERENTIAL: the git spawn
    happens identically on both the with-receipt and without-receipt legs,
    so its cost cancels in the subtraction below regardless of which
    in-process instrument reads it. Batch-amortised via `in_process_time_ms`
    (C6) rather than this test's own former fixed-N median loop, closing
    the same sub-tick trap a fixed-N per-call sample is exposed to."""

    def _median_process_time_ms(agent_type: str) -> float:
        return in_process_time_ms(
            lambda: _provision_once(
                git_root=git_repo, policy_path=policy_path, agent_type=agent_type
            ),
            k=_MARGINAL_MEASURE_REPS,
        )["process_time_ms"]

    without_receipt_ms = _median_process_time_ms(NON_REVIEWER_ELIGIBLE_TYPE)
    with_receipt_ms = _median_process_time_ms(REVIEWER_TYPE)

    marginal_ms = with_receipt_ms - without_receipt_ms
    assert marginal_ms <= DISPATCH_LEG_MARGINAL_COST_CEILING_MS, (
        f"review-receipt marginal cost regressed: {marginal_ms}ms "
        f"(with-receipt median {with_receipt_ms}ms, without-receipt median "
        f"{without_receipt_ms}ms) exceeds the absolute "
        f"{DISPATCH_LEG_MARGINAL_COST_CEILING_MS}ms ceiling (§ Performance "
        "plan: measured 0.0005ms over a 0.1932ms write at this plan's own "
        "baseline -- this is a backstop, not the primary gate; the "
        "structural tests above are)."
    )
