"""Falsifier: two halted-at-commit runs hold disjoint hunks in one shared file, each with its own
`withheld-own-delta.json` written by `halted_record_commit._record_withheld_own_delta`; `dispatch.land_run`
at default arguments lands both, in either order, each commit carrying only its own hunk, with the overlay fed
to the test leg holding HEAD plus that run's own delta only and no landing waiting on the other."""

from __future__ import annotations

import json
import os
import time

import pytest

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import halted_record_commit, land_run, own_edit_journal, run_token
from coordinator_core.ops.dispatch_emit import measured_rev as mr
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import write_baseline as wb
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_MANIFEST_MARKER,
    RECORD_DIR_ROOT,
    RUN_DIR_ROOT,
    StageManifest,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.ops.dispatch_emit.tests.test_land_run_unclaimed_peer_dirt_own_hunks import (  # noqa: F401
    DLV,
    PLAN,
    SELF,
    SIZING,
    VERDICT,
    _author,
    _git,
    _write,
    repo,
)
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    """The overlay verify's persistent mirror lives under the system Temp's coordinator root; each test gets its own."""
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


@pytest.fixture(autouse=True)
def _repo_hosts_coordinator_state(monkeypatch):
    """The production halt commit records process artifacts only in an onboarded repo; the fixture repo is one."""
    from coordinator_core.ops.dispatch_emit import process_artifact_policy

    monkeypatch.setattr(process_artifact_policy, "hosts_coordinator_state", lambda root: True)


SHARED = "pkg/shared.py"
FILLER = "".join(f"FILL_{i} = {i}\n" for i in range(12))
HEAD_TEXT = f"A_VAL = 'a-old'\n{FILLER}B_VAL = 'b-old'\n"
A_ONLY = HEAD_TEXT.replace("a-old", "a-new")
B_ONLY = HEAD_TEXT.replace("b-old", "b-new")
BOTH = A_ONLY.replace("b-old", "b-new")


def _stamp(age: int) -> str:
    return time.strftime('%Y%m%dT%H%M%S', time.gmtime(time.time() - age))


RUNS = {
    "A": {
        "id": f"ask-{_stamp(600)}-aaaaaa", "test": "pkg/test_a.py", "report": "reports/A.md",
        "old": "A_VAL = 'a-old'\n", "new": "A_VAL = 'a-new'\n",
        "test_text": "import shared\n\n\ndef test_a_hunk_is_present():\n    assert shared.A_VAL == 'a-new'\n",
    },
    "B": {
        "id": f"ask-{_stamp(500)}-bbbbbb", "test": "pkg/test_b.py", "report": "reports/B.md",
        "old": "B_VAL = 'b-old'\n", "new": "B_VAL = 'b-new'\n",
        "test_text": "import shared\n\n\ndef test_b_hunk_is_present():\n    assert shared.B_VAL == 'b-new'\n",
    },
}


def _rec(run: str) -> str:
    return f"{RECORD_DIR_ROOT}/{RUNS[run]['id']}"


def _scratch(run: str) -> str:
    return f"{RUN_DIR_ROOT}/{RUNS[run]['id']}"


def _landing(run: str) -> list:
    return [SHARED, RUNS[run]["test"]]


def _build(root, pre_halted: bool = True) -> None:
    """HEAD holds `HEAD_TEXT`. A staged first (baseline = HEAD) and wrote its hunk; B staged after (baseline =
    HEAD plus A's hunk) and wrote its own. The tree ends HEAD plus both. Each run is halted at commit
    withholding SHARED with its journaled edit, and records its own delta through the production writer."""
    _write(root, SHARED, HEAD_TEXT)
    _git(root, "add", SHARED)
    _git(root, "commit", "-q", "-m", "shared")
    baselines = {"A": {}}
    _write(root, SHARED, A_ONLY)
    baselines["B"] = wb.capture(root, [SHARED])
    for run, spec in RUNS.items():
        _write(root, spec["report"], "DONE: X1\n")
        _author(root, spec["test"], spec["test_text"])
    _author(root, SHARED, BOTH)
    later = time.time_ns() + 5_000_000_000  # same-size rewrite inside one stat tick reads as unchanged
    os.utime(root / SHARED, ns=(later, later))
    own = {"A": (SIZING, PLAN, DLV), "B": ("state/sizings/20260101-b.yaml", "docs/plans/pb.md", "dlv-beta-bbbbbb")}
    _write(root, own["B"][0], (root / SIZING).read_text(encoding="utf-8"))
    _write(
        root, own["B"][1],
        (root / PLAN).read_text(encoding="utf-8").replace(DLV, own["B"][2]).replace(SIZING, own["B"][0]),
    )
    for run, spec in RUNS.items():
        rec, scratch = _rec(run), _scratch(run)
        sizing, plan, dlv = own[run]
        request = CommitRequest(
            chunks=(ChunkCommit(id="X1", title="t", paths=tuple(_landing(run)), report=spec["report"]),),
            deliverable_id=dlv, plan_path=plan,
        )
        _write(root, f"{scratch}/commit-request.txt", render_marker(request) + "\n")
        manifest = StageManifest(
            run_dir=scratch, rows=(), review_declared_paths=(), marker_path=f"{scratch}/commit-request.txt",
            write_baseline=baselines[run],
        )
        _write(root, f"{scratch}/manifest.json", json.dumps(manifest.to_json()))
        _write(root, f"{spec['id']}.mjs", f"// emitted\n{ASK_MANIFEST_MARKER}{scratch}/manifest.json\n")
        own_edit_journal.append(root / rec, SHARED, "edit", spec["old"], spec["new"])
        _write(root, f"{rec}/run.json", json.dumps({"run_id": spec["id"], "sizing_rel": sizing}))
        rl.start(root, spec["id"], all_of_pm_ask=False)
        rl.bind(root, spec["id"], sizing)
        if not pre_halted:
            continue
        paths: list = []
        halted_record_commit._record_withheld_own_delta(
            root, rec, {SHARED: "halt-record-only"}, paths, spec["id"]
        )
        assert paths == [f"{rec}/{WITHHELD_OWN_DELTA_FILE}"], paths
        _write(root, f"{rec}/halted.json", json.dumps({
            "status": "halted", "halted": "commit", "sizing_rel": sizing, "plan": plan,
            "run_artifacts": {"withheld": {SHARED: "halt-record-only"}},
        }))


def _blob_text(root, sha: str) -> str:
    return _git(root, "cat-file", "-p", sha)


def _measure(root, run: str) -> dict:
    """The workflow's measure then verify stages for `run`: `measured_rev`, then the overlay verdict writer."""
    spec = RUNS[run]
    record = mr.measured_rev(spec["id"], _landing(run) + [spec["report"]], repo_root=root)
    assert cov.main(["--run-id", spec["id"], "--repo-root", str(root)]) == 0
    return record


def _land(root, run: str) -> dict:
    spec = RUNS[run]
    token = run_token.mint(root, spec["id"], f"{spec['id']}.mjs", session_id=SELF)
    files = _landing(run)
    review = {
        **reviewed(),
        "prep": {"run_base_sha": None, "product_files": files, "foreign_claims": [], "slice_files": files},
        "delivery": {"verdict": "PASS"},
        "integration": {"unresolved": [], "confinement_violations": []},
    }
    return land_run._handler(
        {
            "script_path": f"{spec['id']}.mjs", "incomplete_chunks": [], "inline_review": review,
            "session_id": SELF, "run_id": spec["id"], "run_token": token, "ledger_verdict": VERDICT,
        },
        repo_root=root / ".git",
    )


def _make_live(root, run: str) -> None:
    """`run` is live to its sibling: its token is minted and its footprint names SHARED in the live-run index."""
    from coordinator_core.ops.dispatch_emit import live_run_writes

    spec = RUNS[run]
    path = root / _scratch(run) / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["review_declared_paths"] = [SHARED]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    (root / _rec(run) / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    run_token.mint(root, spec["id"], f"{spec['id']}.mjs", session_id=SELF)
    live_run_writes.index_stage(root, spec["id"], manifest)


def _halt(root, run: str) -> dict:
    from coordinator_core.ops.dispatch_emit import terminal_commit
    from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM

    _make_live(root, "B" if run == "A" else "A")
    spec = RUNS[run]
    out = terminal_commit._handler(
        {
            "script_path": f"{spec['id']}.mjs", "run_id": spec["id"], "session_id": SELF,
            HALTED_RECORD_PARAM: {
                "halted": "commit", "reason": "shared file held by a peer run",
                "plan": PLAN if run == "A" else "docs/plans/pb.md",
            },
            "targeted_tests": {"status": "pass", "tests_failed": 0, "baseline": None},
        },
        repo_root=root / ".git",
    )
    record_commit = out.get("halt_commit") or out
    assert record_commit.get("committed") is True and not out.get("refused"), out
    assert out.get("committed_product") is not True, out
    assert SHARED in (out.get("withheld") or {}), out
    assert (root / _rec(run) / WITHHELD_OWN_DELTA_FILE).is_file(), out
    assert (root / _rec(run) / "halted.json").is_file(), out
    return out


def _land_in_order(root, order: str, pre_halted: bool = True) -> None:
    _build(root, pre_halted)
    if not pre_halted:
        for run in order:
            _halt(root, run)
    heads = [_git(root, "rev-parse", "HEAD").strip()]
    expect_overlay = {
        order[0]: A_ONLY if order[0] == "A" else B_ONLY,
        order[1]: BOTH,
    }
    for run in order:
        record = _measure(root, run)
        if pre_halted:
            if run == order[0]:
                assert record["overlay_sha"] and record["peer_hunks"][SHARED]["split"] is True, record
            candidate = cov.overlay_candidate(record)
            assert _blob_text(root, f"{candidate}:{SHARED}") == expect_overlay[run]
            verdict = json.loads(cov.verdict_path(root, RUNS[run]["id"]).read_text(encoding="utf-8"))
            assert verdict["verdict"] == "green" and not verdict["timed_out"], verdict

        out = _land(root, run)

        assert out.get("committed") is True and not out.get("refused"), out
        assert "wait" not in json.dumps(out).lower(), out
        sha = out["sha"]
        assert _git(root, "show", f"{sha}:{SHARED}") == expect_overlay[run]
        diff = _git(root, "diff", heads[-1], sha, "--", SHARED)
        assert RUNS[run]["new"].strip() in diff
        assert RUNS["B" if run == "A" else "A"]["new"].strip() not in diff, diff
        heads.append(sha)
    assert _git(root, "show", f"HEAD:{SHARED}") == BOTH
    assert (root / SHARED).read_text(encoding="utf-8") == BOTH


def test_two_halted_runs_in_one_file_both_land_a_then_b(repo) -> None:  # noqa: F811
    _land_in_order(repo, "AB")


def test_two_halted_runs_in_one_file_both_land_b_then_a(repo) -> None:  # noqa: F811
    _land_in_order(repo, "BA")


def test_unhalted_runs_halted_by_production_then_both_land_a_then_b(repo) -> None:  # noqa: F811
    _land_in_order(repo, "AB", pre_halted=False)


def test_unhalted_runs_halted_by_production_then_both_land_b_then_a(repo) -> None:  # noqa: F811
    _land_in_order(repo, "BA", pre_halted=False)
