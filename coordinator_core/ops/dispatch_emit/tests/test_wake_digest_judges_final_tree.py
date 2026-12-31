"""An unmet integration brief_conformance row is judged against the final landing tree, not the review snapshot.

Entry points: `peer_hunk_gate.out_of_ask_holds` (dispatch.terminal_commit's close gate) and the
status of `wake_digest.completion_return_js` (the emitted wake digest), both at default arguments.
Fixture shape: the integration review judged `a.py` and flagged R2 unmet; `a.py` changed afterwards.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest
import yaml

from coordinator_core.ipc import dispatch_message
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import peer_hunk_gate, review_conformance_op, reverify_delivery, wake_digest
from coordinator_core.ops.dispatch_emit import verdict_supersession
from coordinator_core.ops.dispatch_emit.verdict_supersession import RECORD_KIND, VERDICT_DIR
from coordinator_core.ops.pre_review_dir import pre_review_dir
from coordinator_core.win_portability import no_console_creationflags

SELF = "5e1f0000-0000-4000-8000-0000000000c2"
RUN = "ask-20261204T070000-aaaaaa"
PLAN_ID = "pln-final-tree"
PATH = "pkg/a.py"
REVIEWED = b"def a():\n    return 1\n"
EDITED = b"def a():\n    return 1\n\n\ndef capture_out():\n    return 2\n"
STEM = "rev-1"
PREP_STEM = "manifest-prep"
UNMET = "R2"
REVIEW = f".coordinator-local/subagent-share/{SELF}/{RUN}.review-wave-bookkeeping.md"

pytestmark = pytest.mark.spawns_process


def _write_fm(path: Path, fm: dict, body: str = "\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n" + body, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git_setup.run(["git", "init", "-q", str(root)], check=True, **no_console_creationflags())
    share = root / ".coordinator-local" / "subagent-share" / SELF

    prep = share / f"{PREP_STEM}.review-prep.md"
    _write_fm(prep, {"agent_type": "review-prep"})
    snap = pre_review_dir(share, PREP_STEM)
    snap.mkdir(parents=True)
    (snap / "blob0").write_bytes(REVIEWED)
    (snap / "manifest.json").write_text(json.dumps({"files": {PATH: "blob0"}}), encoding="utf-8")

    _write_fm(share / f"{STEM}.md", {
        "agent_type": "reviewer",
        "brief_conformance": [{"requirement_id": UNMET, "status": "unmet", "file_line": f"{PATH}:1"}],
    })
    _write_fm(share / f"{RUN}.review-wave-bookkeeping.md", {
        "integrated_from": [STEM],
        "plan_id": PLAN_ID,
        "recorded_at": "2026-12-04T07:00:00Z",
        "prep_sidecar": (share / f"{PREP_STEM}.review-prep.md").relative_to(root).as_posix(),
    })
    (root / "pkg").mkdir()
    return root


def _set_tree(repo: Path, content: bytes) -> None:
    (repo / PATH).write_bytes(content)


def _verdict(repo: Path, **blocks: dict) -> None:
    payload = {
        "kind": RECORD_KIND,
        "supersedes": REVIEW,
        "plan_id": PLAN_ID,
        "head_sha": "0" * 40,
        "recorded_at": "2026-12-04T08:00:00Z",
        "session_id": SELF,
        "delivery": {"verdict": "PASS", "unbacked": []},
        **blocks,
    }
    if payload["plan_id"] == PLAN_ID:
        verdict_supersession.record_final_tree_criterion(
            repo, verdict_supersession.review_image(repo, REVIEW), payload,
        )


def _criterion(paths: dict[str, bytes]) -> dict:
    return {"status": "met", "register_rows": [{"id": UNMET, "status": "met"}],
            "judged_files": [{"path": path, "sha256": hashlib.sha256(body).hexdigest()}
                             for path, body in paths.items()]}


_REQUIREMENT_MET = {"criterion": _criterion({PATH: EDITED})}
_TESTS_ONLY = {"tests": {"status": "pass"}}


def _holds(repo: Path) -> list:
    return peer_hunk_gate.out_of_ask_holds(repo, SELF, RUN, [PATH])


def test_ac1_post_review_edit_with_a_final_tree_requirement_verdict_clears_the_hold(repo) -> None:
    _set_tree(repo, EDITED)
    _verdict(repo, **_REQUIREMENT_MET)
    assert _holds(repo) == []


def test_bound_criterion_rejudge_clears_the_review_hold(repo) -> None:
    _set_tree(repo, EDITED)
    _verdict(repo, kind="criterion-rejudge", supersedes=None, delivery=None, **_REQUIREMENT_MET)
    assert _holds(repo) == []


def test_foreign_and_stale_criterion_rejudges_keep_the_review_hold(repo) -> None:
    _set_tree(repo, EDITED)
    _verdict(repo, kind="criterion-rejudge", plan_id="other-plan", supersedes=None,
             delivery=None, **_REQUIREMENT_MET)
    assert _holds(repo) == [(PATH, STEM, UNMET)]
    _verdict(repo, kind="criterion-rejudge", recorded_at="2026-12-04T06:00:00Z", supersedes=None,
             delivery=None, **_REQUIREMENT_MET)
    assert _holds(repo) == [(PATH, STEM, UNMET)]


def test_ac1b_post_review_edit_with_only_a_test_reverify_keeps_the_hold(repo) -> None:
    _set_tree(repo, EDITED)
    _verdict(repo, **_TESTS_ONLY)
    assert _holds(repo) == [(PATH, STEM, UNMET)]


def test_post_review_edit_with_no_verdict_at_all_keeps_the_hold(repo) -> None:
    _set_tree(repo, EDITED)
    assert _holds(repo) == [(PATH, STEM, UNMET)]


def test_ac2_unchanged_tree_keeps_the_hold_even_with_a_requirement_verdict(repo) -> None:
    _set_tree(repo, REVIEWED)
    _verdict(repo, **_REQUIREMENT_MET)
    assert _holds(repo) == [(PATH, STEM, UNMET)]


def test_edit_with_no_recoverable_reviewed_bytes_keeps_the_hold(repo) -> None:
    shutil.rmtree(pre_review_dir(repo / ".coordinator-local" / "subagent-share" / SELF, PREP_STEM))
    _set_tree(repo, EDITED)
    _verdict(repo, **_REQUIREMENT_MET)
    assert _holds(repo) == [(PATH, STEM, UNMET)]


_WIDTH = {"rows": 1, "max_concurrent_rows": 1, "critical_path_rows": 1, "runtime_cap_on_emitting_host": 2}
_REVIEW_VARS = {
    "prep": "_p", "wave": "_w", "delivery": "_d", "integration": "_i",
    "bookkeeping_stem": "'stem'", "plan_id_literal": "null",
}


def _engine_proof(repo: Path) -> dict:
    return review_conformance_op._handler({
        "session_id": SELF, "record_stem": f"{RUN}.review-wave-bookkeeping", "rows": [UNMET],
    }, repo)


def _digest_decision(proof: dict | None) -> str | None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    js = wake_digest.completion_return_js(
        chunks=["C1"], width=_WIDTH, plan_path=None, deliverable_id=None, run_base_sha=None,
        test_var=None, test_absent_status="not_run", test_absent_note=None,
        verification_var="_verifications", skipped_rows=[], falsifier_var="_f",
        review_vars={**_REVIEW_VARS, "bookkeeping_stem": json.dumps(f"{RUN}.review-wave-bookkeeping")},
        session_id=SELF, has_commit_request=True,
    )
    integration = {"fixes_applied": 0, "brief_conformance": {"items": [UNMET], "met": [], "unmet": [UNMET]}}
    src = (
        "const _incompleteChunks=[],_notStarted=[],_blockedChunks=[],_unansweredBriefs=[],_stoppedBy=[],"
        "_halted=null,_gateOwed={},_planHeld={},_chunkReason={},_verifications=[],_integrationNotRun=false;"
        f"const _p=null,_w=[],_d=null,_i={json.dumps(integration)},"
        f"_f={json.dumps({'status': 'met', 'register_rows': [{'id': UNMET, 'status': 'met'}]})};"
        f"const engineOp = {json.dumps(proof)} === null ? null : (op, params) => {{ "
        f"if (op !== 'dispatch.review_conformance' || params.record_stem !== {json.dumps(f'{RUN}.review-wave-bookkeeping')}) throw Error(op); "
        f"return {json.dumps(proof)}; }};"
        f"(async () => {{ const out=await (async function(){{ {js} }})(); "
        "console.log(JSON.stringify(out.decision_required)); })();"
    )
    out = subprocess.run([node, "-e", src], capture_output=True, text=True, check=True, timeout=30,
                         **no_console_creationflags())
    return json.loads(out.stdout)


def _unbound_digest_decision(judge: dict | None) -> str | None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    js = wake_digest.completion_return_js(
        chunks=["C1"], width=_WIDTH, plan_path=None, deliverable_id=None, run_base_sha=None,
        test_var=None, test_absent_status="not_run", test_absent_note=None,
        verification_var="_verifications", skipped_rows=[], falsifier_var="_f",
        review_vars=_REVIEW_VARS, has_commit_request=True,
    )
    integration = {"fixes_applied": 0, "brief_conformance": {"items": [UNMET], "met": [], "unmet": [UNMET]}}
    src = (
        "const _incompleteChunks=[],_notStarted=[],_blockedChunks=[],_unansweredBriefs=[],_stoppedBy=[],"
        "_halted=null,_gateOwed={},_planHeld={},_chunkReason={},_verifications=[],_integrationNotRun=false;"
        f"const _p=null,_w=[],_d=null,_i={json.dumps(integration)},_f={json.dumps(judge)};"
        f"const out=(function(){{ {js} }})(); console.log(JSON.stringify(out.decision_required));"
    )
    out = subprocess.run([node, "-e", src], capture_output=True, text=True, check=True, timeout=30,
                         **no_console_creationflags())
    return json.loads(out.stdout)


def test_ac1_unbound_digest_does_not_raise_brief_items_unmet_when_the_final_tree_judge_names_r2_met() -> None:
    assert _unbound_digest_decision({"status": "met", "register_rows": [{"id": UNMET, "status": "met"}]}) is None


def test_ac1b_unbound_digest_keeps_brief_items_unmet_when_the_judge_does_not_name_r2() -> None:
    assert _unbound_digest_decision({"status": "met", "register_rows": []}) == "brief items unmet"


def test_ac2_unbound_digest_keeps_brief_items_unmet_with_no_final_tree_verdict() -> None:
    assert _unbound_digest_decision(None) == "brief items unmet"


@pytest.mark.parametrize("producer", ["delivery", "rejudge"])
def test_post_verdict_regression_reinstates_landing_and_wake_holds(repo, producer) -> None:
    _set_tree(repo, EDITED)
    criterion = _criterion({PATH: EDITED})
    binding = reverify_delivery._rejudge_review(repo, PLAN_ID, REVIEW)
    common = dict(repo_root=repo, plan_id=PLAN_ID, head_sha="0" * 40, criterion=criterion, judged_review=binding)
    if producer == "rejudge":
        ident = reverify_delivery._rejudge_ident(PLAN_ID, "0" * 40, "plan.md", None, binding)
        assert reverify_delivery.main([
            "record", "--repo-root", str(repo), "--judge-json", json.dumps(criterion), "--ident", json.dumps(ident),
        ]) == 0
    else:
        reverify_delivery.record_delivery_verdict(**common, supersedes=REVIEW, verdict="PASS", unbacked=[])
    assert _holds(repo) == [] and _digest_decision(_engine_proof(repo)) is None
    _set_tree(repo, b"def a():\n    return 7\n")
    assert _holds(repo) == [(PATH, STEM, UNMET)]
    assert _digest_decision(_engine_proof(repo)) == "brief items unmet"


def test_changed_second_judged_file_keeps_the_entire_verdict_held(repo) -> None:
    _set_tree(repo, EDITED)
    other = "pkg/other.py"
    (repo / other).write_bytes(b"linked evidence\n")
    _verdict(repo, criterion=_criterion({PATH: EDITED, other: b"linked evidence\n"}))
    assert _holds(repo) == []
    (repo / other).write_bytes(b"different evidence\n")
    assert _holds(repo) == [(PATH, STEM, UNMET)]
    assert _engine_proof(repo) == {"verified": False}


def test_older_unbound_or_wrong_path_manifest_cannot_release(repo) -> None:
    _set_tree(repo, EDITED)
    (repo / "other.py").write_bytes(EDITED)
    _verdict(repo, criterion=_criterion({"other.py": EDITED}))
    assert _holds(repo) == [(PATH, STEM, UNMET)]
    _verdict(repo, criterion={"status": "met", "register_rows": [{"id": UNMET, "status": "met"}]})
    assert _holds(repo) == [(PATH, STEM, UNMET)]
    assert _digest_decision(None) == "brief items unmet"


def test_producer_does_not_bless_edits_that_precede_verdict_recording(repo) -> None:
    _set_tree(repo, b"different before recording\n")
    ref = reverify_delivery.record_criterion_rejudge(
        repo_root=repo, plan_id=PLAN_ID, head_sha="0" * 40, criterion=_criterion({PATH: EDITED}),
        judged_review=verdict_supersession.review_image(repo, REVIEW),
    )
    assert "judged_files" not in (repo / ref).read_text()
    assert _holds(repo) == [(PATH, STEM, UNMET)]


def test_engine_dispatch_reads_the_authored_checkout(repo) -> None:
    _set_tree(repo, EDITED)
    _verdict(repo, **_REQUIREMENT_MET)
    msg = {
        "jsonrpc": "2.0", "id": 1, "method": "dispatch.review_conformance",
        "_origin_worktree": str(repo),
        "params": {"session_id": SELF, "record_stem": f"{RUN}.review-wave-bookkeeping", "rows": [UNMET]},
    }
    assert asyncio.run(dispatch_message(msg)).get("result") == {"verified": True}
    _set_tree(repo, b"drift\n")
    assert asyncio.run(dispatch_message(msg)).get("result") == {"verified": False}


def test_exact_lookup_does_not_enumerate_5000_unrelated_verdicts(repo, monkeypatch) -> None:
    _set_tree(repo, EDITED)
    _verdict(repo, **_REQUIREMENT_MET)
    archive = repo / VERDICT_DIR
    folder = archive / "2026-12"
    folder.mkdir(exist_ok=True)
    for i in range(5000):
        (folder / f"unrelated-{i}.fixture.md").write_text("---\nkind: delivery-verdict\n---\n")
    scan = Path.glob
    read = Path.read_bytes
    reads = []

    def no_archive_glob(path, *args, **kwargs):
        assert path != archive and archive not in path.parents
        return scan(path, *args, **kwargs)

    def observe_bytes(path):
        if archive in path.parents:
            reads.append(path)
        return read(path)

    monkeypatch.setattr(Path, "glob", no_archive_glob)
    monkeypatch.setattr(Path, "read_bytes", observe_bytes)
    timings = []
    for _ in range(5):
        start = time.process_time_ns()
        assert verdict_supersession.criterion_at_current_bytes(repo, REVIEW, PLAN_ID)
        timings.append((time.process_time_ns() - start) / 1_000_000)
    assert reads == [verdict_supersession._final_tree_path(repo, REVIEW)] * 5
    assert sorted(timings)[2] < 20, timings
    print("five exact verdict reads, median process CPU", sorted(timings)[2], "ms")


def test_rewritten_review_cannot_inherit_or_republish_old_verdict(repo) -> None:
    _set_tree(repo, EDITED)
    stale = verdict_supersession.review_image(repo, REVIEW)
    _verdict(repo, **_REQUIREMENT_MET)
    assert _holds(repo) == []
    with (repo / REVIEW).open("a") as stream:
        stream.write("Later review\n")
    assert _holds(repo) == [(PATH, STEM, UNMET)]
    reverify_delivery.record_delivery_verdict(
        repo_root=repo, supersedes=REVIEW, plan_id=PLAN_ID, head_sha="0" * 40,
        verdict="PASS", unbacked=[], criterion=_criterion({PATH: EDITED}), judged_review=stale,
    )
    assert _holds(repo) == [(PATH, STEM, UNMET)]


def test_wake_requires_each_path_for_a_multi_file_finding(repo) -> None:
    _set_tree(repo, EDITED)
    other = "pkg/second.py"
    body = b"new supporting implementation\n"
    (repo / other).write_bytes(body)
    share = repo / ".coordinator-local" / "subagent-share" / SELF
    snap = pre_review_dir(share, PREP_STEM)
    (snap / "manifest.json").write_text(json.dumps({"files": {PATH: "blob0", other: "blob1"}}))
    (snap / "blob1").write_bytes(b"original implementation\n")
    _write_fm(share / f"{STEM}.md", {
        "agent_type": "reviewer",
        "brief_conformance": [{"requirement_id": UNMET, "status": "unmet", "files": [PATH, other]}],
    })
    _verdict(repo, **_REQUIREMENT_MET)
    assert _engine_proof(repo) == {"verified": False}
    _verdict(repo, criterion=_criterion({PATH: EDITED, other: body}))
    assert _engine_proof(repo) == {"verified": True}
    assert peer_hunk_gate.out_of_ask_holds(repo, SELF, RUN, [PATH, other]) == []
