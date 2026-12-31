"""dispatch.land_run on a warp ask run: a product commit carrying the run's delivery note, the close
job stamping a stageable plan in its own close commit, and the requirements ledger's verdict gating the
commit."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from coordinator_core.benchmarks.terminal_commit_full_path import INLINE_REVIEW, PLAN_ID
from coordinator_core.testing import git_setup
from coordinator_core.completion_receipts import store
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit import completion_receipt as cr
from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_MANIFEST_MARKER,
    RECORD_DIR_ROOT,
    record_dir,
    RUN_DIR_ROOT,
    StageManifest,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.own_edit_journal import JOURNAL_FILE
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests.test_engine_falsifier_at_close_e2e import (
    declare_product,
    declare_spine_write,
    finished_falsifier_jobs,
)
from coordinator_core.ops.dispatch_emit.tests.test_met_judge_reaches_close_legs_e2e import _run_close_job
from coordinator_core.testing.git_write import write_seen_by_git
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.fixture(autouse=True)
def _falsifier_already_finished(monkeypatch: pytest.MonkeyPatch) -> None:
    finished_falsifier_jobs(monkeypatch)


DLV = "dlv-alpha-aaaaaa"
RUN = "run1"
SIZING = "state/sizings/20260101-a.yaml"
PLAN = "docs/plans/p.md"
NODE = "tests/test_a.py::test_x"
# Resolves against the repo root to a file the `repo` fixture writes beside the repo (never dirty in it).
WAVE_SIDECAR = "../wave-review.md"
WAVE_REVIEW = {"agent_type": "coordinator:reviewer", "verdict": "PASS", "sidecar_path": WAVE_SIDECAR}
_REVIEWED = {
    "integration_stem": "rev-stem", "slices": 1, "fixes": 0,
    "wave_reviews": [WAVE_REVIEW],
}
_SID = "11111111-2222-3333-4444-555555555555"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _put(repo: Path, rel: str, text: str) -> None:
    """`_write` for a rewrite of a tracked file that `git status` must report dirty."""
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    write_seen_by_git(path, text, newline="\n")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    (tmp_path / "wave-review.md").write_text("# review\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    _write(root, ".gitignore", "scratch/\n.coordinator-local/\n")
    _write(root, "README.md", "seed\n")
    _write(
        root, SIZING,
        "schema: sizing-object\nintent: Test intent, verbatim.\nestimate:\n  tshirt: S\n  provisional: true\n"
        "route: spec-dispatch\ndetents: []\nfork: null\nxl_exit: null\nstatus: routed\n"
        "premise:\n  provenance: read\n  evidence: fixture\npm_verbatims:\n- turn: 1\n  text: ship a.py\n",
    )
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    # The in-run plan is authored mid-run: on disk, never committed.
    _write(
        root, PLAN,
        f"---\ntitle: p\ndeliverable_id: {DLV}\nsizing_object: {SIZING}\nprime_exit_criterion:\n"
        f"  statement: done\n  falsifier:\n    how: pytest {NODE} -q\n    expected_when_true: passes\n---\n\n"
        "## Tasks\n\n```yaml plan-tasks\n- id: C1\n  title: t\n  disposition: open\n  body: |\n    b\n```\n",
    )
    _request(root)
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{RUN}", rows=(), review_declared_paths=(),
        marker_path=f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt",
    )
    _write(root, f"{RUN_DIR_ROOT}/{RUN}/manifest.json", json.dumps(manifest.to_json()))
    _write(root, "run.mjs", f"// emitted\n{ASK_MANIFEST_MARKER}{RUN_DIR_ROOT}/{RUN}/manifest.json\n")
    rl.start(root, RUN, all_of_pm_ask=False)
    journaled_write(root, RUN, "a.py", "a\n")
    rl.bind(root, RUN, SIZING)
    monkeypatch.setattr(cr, "_actual_loe", lambda r, s: "S")
    monkeypatch.setattr(land_run, "_launch_close_job", lambda *a, **k: True)
    monkeypatch.setattr(
        "coordinator_core.session.claims.list_claims_by_session_checked", lambda sid, cwd=None, classes=None: ([], [])
    )
    return root


def _request(repo: Path, docs: tuple = ()) -> None:
    chunks = (ChunkCommit(id="C1", title="t", paths=("a.py",)),)
    if docs:
        chunks += (ChunkCommit(id="docs", title="run docs", paths=docs),)
    request = CommitRequest(chunks=chunks, deliverable_id=DLV, plan_path=PLAN)
    _write(repo, f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt", render_marker(request) + "\n")


def _call(repo: Path, **extra) -> dict:
    params = {
        "script_path": "run.mjs", "incomplete_chunks": [], "inline_review": _REVIEWED, "session_id": _SID,
        "ledger_verdict": {"items": [{"id": "R1", "status": "met", "met_by": "a.py", "wired": True}]}, **extra,
    }
    return land_run._handler(params, repo_root=repo / ".git")


# The budget driver's minting review, without its lesson: this fixture points no lessons outbox.
_MINTING_REVIEW = {
    **INLINE_REVIEW, "criterion": {**INLINE_REVIEW["criterion"], "lesson_candidates": []},
    "wave_reviews": [WAVE_REVIEW],
}


def _closable_plan(repo: Path, plan_rel: str) -> None:
    """Rewrite the in-run plan so the review stamp mints and the implemented flip is legal."""
    _write(
        repo, plan_rel,
        f"---\ntitle: p\nstatus: executing\nplan_id: {PLAN_ID}\ndeliverable_id: {DLV}\n"
        f"sizing_object: {SIZING}\nprime_exit_criterion:\n  statement: done\n  falsifier:\n"
        f"    how: pytest {NODE} -q\n    expected_when_true: passes\n---\n\n"
        "## Tasks\n\n```yaml plan-tasks\n- id: C1\n  title: t\n  change_kind: code-edit\n"
        "  surface: a.py\n  disposition: open\n  deferred: false\n```\n",
    )


def _names(repo: Path, rev: str) -> set:
    return set(_git(repo, "show", "--name-only", "--format=", rev).split())


def _product(repo: Path, rev: str) -> set:
    """The landing's names beyond the run's own artifacts: its plan, sizing and usage stamp."""
    return _names(repo, rev) - {PLAN, SIZING, f"{RECORD_DIR_ROOT}/{RUN}/usage.json"}


def test_ask_run_lands_its_note_with_the_product_and_the_close_job_stamps_the_plan_in_one_close_commit(repo) -> None:
    _closable_plan(repo, PLAN)
    journaled_write(repo, RUN, "docs/delivery/run1.md", "# delivered\n")
    _write(repo, "docs/reference/x.md", "# ref\n")
    # Beside the run's journal: a second record folder would hide it.
    (record_dir(repo, RUN) / "falsifier.json").write_text(json.dumps({
        "run_id": RUN, "kind": "criterion", "authored_by": "t", "expected_when_true": "exit 0",
        "how": f"`{Path(sys.executable).as_posix()} -c pass`", "observed": {"exit_code": 1},
    }), encoding="utf-8")
    _request(repo, docs=("docs/delivery/run1.md",))
    manifest_rel = f"{RUN_DIR_ROOT}/{RUN}/manifest.json"
    # The landing opens the run's state folder, which has no manifest: both sources name the product.
    declare_product(repo, manifest_rel)
    declare_spine_write(repo / PLAN)
    # The close job finds the run's manifest by its script's name, as the emit writes it.
    script = f"{RUN}.workflow.mjs"
    _write(repo, script, f"// emitted\n{ASK_MANIFEST_MARKER}{manifest_rel}\n")
    out = _call(repo, inline_review=_MINTING_REVIEW, script_path=script)
    assert out["committed"] is True, out
    assert out["review_stamp"] == "deferred" and out["plan_status"] == "deferred", out
    assert "coded_stamp_error" not in out, out
    assert _product(repo, out["sha"]) == {"a.py", "docs/delivery/run1.md"}
    message = _git(repo, "log", "-1", "--format=%B", out["sha"])
    assert f"Falsifier: {NODE}" in message
    receipt = out["receipts"][0]
    assert f"Completion-Receipt: {Path(receipt).stem}" in message
    assert store.introducing_commits(repo, [receipt]) == {receipt: out["sha"]}

    legs = _run_close_job(repo, out)
    assert {leg: legs[leg][0] for leg in ("review-stamp", "coded-stamp", "plan-reconciliation", "close-commit")} == {
        "review-stamp": "ran", "coded-stamp": "ran", "plan-reconciliation": "ran", "close-commit": "ran",
    }, legs
    stamp = _names(repo, "HEAD")
    entries = [f for f in stamp if f.startswith("archive/completed/")]
    assert PLAN in stamp and len(entries) == 1
    assert "implemented" in _git(repo, "show", f"HEAD:{PLAN}")
    assert {PLAN, SIZING, "docs/delivery/run1.md", *entries} <= set(_git(repo, "ls-files").split())
    assert _git(repo, "status", "--porcelain", "--", PLAN, "docs/delivery/run1.md", SIZING, *entries) == ""
    assert f"disposition_ref: {out['sha']}" in (repo / PLAN).read_text(encoding="utf-8")


def test_ask_run_lands_the_baton_its_sizing_names_with_the_run_and_the_close_commit_carries_the_sizing(repo) -> None:
    baton = "state/handoffs/2026-01-01-p.md"
    _closable_plan(repo, PLAN)
    _write(repo, SIZING, (repo / SIZING).read_text(encoding="utf-8") + f"baton: {baton}\n")
    _write(repo, baton, "---\ntitle: p\nstatus: open\nkind: session-handoff\n---\n\n# handoff\n")
    out = _call(repo, inline_review=_MINTING_REVIEW)
    assert out["committed"] is True and "coded_stamp_error" not in out, out.get("coded_stamp_error")
    assert baton in _names(repo, out["sha"]) and baton in out["run_artifacts"]["landed"]
    _run_close_job(repo, out)
    assert PLAN in _names(repo, "HEAD")
    assert {PLAN, SIZING, baton} <= set(_git(repo, "ls-files").split())
    assert _git(repo, "status", "--porcelain", "--", PLAN, SIZING, baton) == ""


@pytest.mark.parametrize("cited", ["docs/reference/x.md", "state/handoffs/../../docs/reference/x.md"])
def test_a_baton_outside_the_handoffs_home_is_not_committed(repo, cited) -> None:
    _closable_plan(repo, PLAN)
    _write(repo, SIZING, (repo / SIZING).read_text(encoding="utf-8") + f"baton: {cited}\n")
    _write(repo, "docs/reference/x.md", "# not a handoff\n")
    out = _call(repo, inline_review=_MINTING_REVIEW)
    assert out["committed"] is True, out
    assert "docs/reference/x.md" not in _git(repo, "ls-files").split()


def test_ask_run_with_a_gitignored_plan_stamps_it_on_disk_and_the_close_commit_never_lands_it(repo) -> None:
    ignored_plan = "scratch/plans/p.md"
    _closable_plan(repo, ignored_plan)
    request = CommitRequest(
        chunks=(ChunkCommit(id="C1", title="t", paths=("a.py",)),), deliverable_id=DLV, plan_path=ignored_plan
    )
    _write(repo, f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt", render_marker(request) + "\n")
    out = _call(repo, inline_review=_MINTING_REVIEW)
    assert out["committed"] is True, out
    assert ignored_plan not in _names(repo, out["sha"])
    _run_close_job(repo, out)
    assert ignored_plan not in _names(repo, "HEAD") and ignored_plan not in _git(repo, "ls-files").split()
    assert f"disposition_ref: {out['sha']}" in (repo / ignored_plan).read_text(encoding="utf-8")


def test_a_ledgered_run_without_a_verdict_is_refused(repo) -> None:
    out = _call(repo, ledger_verdict=None)
    assert out["committed"] is False and out["refused"] == "ledger-unjudged"
    assert _git(repo, "log", "--format=%s").splitlines() == ["seed"]


def test_a_revision_recorded_before_the_reopen_closed_refuses_judgeable(repo) -> None:
    rl.revise(repo, RUN, verbatim="and b.py too")
    out = _call(repo)
    assert out["refused"] == "ledger-row-judgeable"
    assert out["judgeable_ids"] == ["R2"]
    assert out["ledger_failures"] == [{"id": "R2", "reason": rl.JUDGEABLE_REASON, "judgeable": True}]


def test_a_revision_recorded_after_the_reopen_closed_refuses_unjudged(repo) -> None:
    rl.revise(repo, RUN, verbatim="and b.py too")
    marker = rl.run_dir(repo, RUN) / rl.VERIFY_REOPEN_CLOSED_MARKER
    marker.write_text("2000-01-01T00:00:00Z\n", encoding="ascii")
    out = _call(repo)
    assert out["refused"] == "ledger-unmet"
    assert out["ledger_failures"] == [{"id": "R2", "reason": "unjudged (arrived after the check, or skipped)"}]


_INESSENTIAL_VERDICT = {
    "items": [{"id": "R1", "status": "met", "evidence": "verified"}, {"id": "R2", "status": "not_met", "essential": False}]
}


def test_an_inessential_unmet_item_passes_without_all_of_pm_ask(repo) -> None:
    # A PM-verbatim row forces all_of_pm_ask; re-anchor the seeded row to the raw ask so none is held.
    text = (repo / SIZING).read_text(encoding="utf-8")
    reanchored, n = re.subn(r"(anchor:\s*['\"]?)pm_verbatims", r"\1ask", text)
    assert n == 1, text
    _write(repo, SIZING, reanchored)
    # bind persisted all_of_pm_ask=true for the held PM row; an explicit false is the later stamp.
    rl.revise(repo, RUN, all_of_pm_ask=False)
    rl.revise(repo, RUN, verbatim="nice to have: a changelog line")
    out = _call(repo, ledger_verdict=_INESSENTIAL_VERDICT)
    assert out["committed"] is True, out


def test_an_inessential_unmet_item_is_refused_while_a_pm_verbatim_row_is_held(repo) -> None:
    rl.revise(repo, RUN, verbatim="nice to have: a changelog line")
    out = _call(repo, ledger_verdict=_INESSENTIAL_VERDICT)
    assert out["refused"] == "ledger-unmet" and out["all_of_pm_ask"] is True, out


def test_all_of_pm_ask_set_mid_run_makes_every_item_mandatory(repo) -> None:
    rl.revise(repo, RUN, verbatim="nice to have: a changelog line", all_of_pm_ask=True)
    verdict = {"items": [{"id": "R1", "status": "met", "met_by": "a.py"}, {"id": "R2", "status": "not_met", "essential": False}]}
    out = _call(repo, ledger_verdict=verdict)
    assert out["refused"] == "ledger-unmet" and out["all_of_pm_ask"] is True


def test_a_post_commit_ledger_item_commits(repo) -> None:
    rl.revise(repo, RUN, verbatim="send a memo naming the landed sha")
    verdict = {"items": [
        {"id": "R1", "status": "post_commit", "wired": True, "post_commit_acts": ["commit", "sha_reply"]},
        {"id": "R2", "status": "post_commit", "wired": True, "post_commit_acts": ["sha_memo"]},
    ]}
    assert _call(repo, ledger_verdict=verdict)["committed"] is True


def test_a_not_met_item_remaining_only_the_commit_commits(repo) -> None:
    verdict = {"items": [
        {"id": "R1", "status": "not_met", "essential": True, "wired": True, "remaining": ["commit"]},
    ]}
    assert _call(repo, ledger_verdict=verdict)["committed"] is True


def test_a_post_commit_item_naming_no_act_is_refused_unmet(repo) -> None:
    verdict = {"items": [{"id": "R1", "status": "post_commit", "post_commit_acts": []}]}
    out = _call(repo, ledger_verdict=verdict)
    assert out["committed"] is False and out["refused"] == "ledger-unmet"


def test_a_run_emitted_before_the_ledger_is_not_gated(repo) -> None:
    (repo / RUN_DIR_ROOT / RUN / rl.RUN_FILE).unlink()
    journaled_write(repo, RUN, "a.py", "a\n")
    assert _call(repo, ledger_verdict=None)["committed"] is True


def test_review_trailer_pins_the_uncommitted_review_record(tmp_path: Path) -> None:
    record = tmp_path / "rec.md"
    record.write_text("---\nplan_id: p\n---\n", encoding="utf-8")
    trailers = land_run._ask_trailers(tmp_path, None, record, [])
    assert trailers == [f"Review: {hashlib.sha256(record.read_bytes()).hexdigest()}"]


def test_the_sizings_doc_consumers_and_ask_conflicts_ride_the_product_commit(repo) -> None:
    text = (repo / SIZING).read_text(encoding="utf-8")
    _write(
        repo, SIZING,
        text + 'doc_consumers: ["docs/reference/x.md:3", "state/sizings/other.yaml"]\n'
        'ask_conflicts: [{"path": "docs/decisions/DR-1.md#rule", "conflict": "says the opposite"}]\n',
    )
    every = ["docs/reference/x.md", "docs/decisions/DR-1.md", "docs/reference/y.md", "state/sizings/other.yaml"]
    for rel in every[:2]:
        journaled_write(repo, RUN, rel, "# doc\n")
    for rel in every[2:]:
        _write(repo, rel, "# doc\n")
    _request(repo, docs=tuple(every[:2]))
    out = _call(repo)
    assert out["committed"] is True, out
    assert _product(repo, out["sha"]) == {"a.py", "docs/reference/x.md", "docs/decisions/DR-1.md"}


_L_REVIEW = {
    **_REVIEWED,
    "prep": {"run_base_sha": "a" * 40, "product_files": 1, "foreign_claims": [], "slice_files": ["a.py"]},
    "delivery": {"verdict": "PASS", "product_files": 1, "claims_unbacked": 0},
    "tests": {"status": "pass", "run": 1, "failed": 0, "sidecar": "t.md"},
    "criterion": {"status": "met", "observation": "a.py exists", "sidecar": None},
}


def _size_l(repo) -> None:
    _write(repo, SIZING, (repo / SIZING).read_text(encoding="utf-8").replace("tshirt: S", "tshirt: L"))


def test_an_xs_run_with_an_empty_review_wave_commits_without_a_review_verdict(repo) -> None:
    journaled_write(repo, RUN, "docs/reference/x.md", "x\n")
    docs_only = CommitRequest(
        chunks=(ChunkCommit(id="C1", title="t", paths=("docs/reference/x.md",)),), deliverable_id=DLV, plan_path=PLAN
    )
    _write(repo, f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt", render_marker(docs_only) + "\n")
    xs_review = {
        "integration_stem": "wave-bookkeeping-run1", "slices": 0, "fixes": 0, "prep_sidecar": None,
        "plan_id": None, "wave_sidecar_paths": [], "prep": None, "delivery": None,
    }
    out = _call(repo, inline_review=xs_review)
    assert out["committed"] is True, out
    assert out.get("plan_status") != "implemented", out


def test_an_l_run_with_a_passing_ledger_but_null_delivery_does_not_close(repo) -> None:
    _size_l(repo)
    out = _call(repo, inline_review={**_REVIEWED, "delivery": None, "criterion": None})
    assert out["committed"] is True and out.get("plan_status") != "implemented", out
    legs = _run_close_job(repo, out)
    assert legs["plan-reconciliation"][0] != "ran", legs
    assert legs["completion-entry"][0] == "ran", legs


def test_an_l_run_with_a_failing_ledger_is_refused_though_delivery_passes(repo) -> None:
    _size_l(repo)
    out = _call(repo, inline_review=_L_REVIEW, ledger_verdict={"items": [{"id": "R1", "status": "not_met"}]})
    assert out["committed"] is False and out["refused"] == "ledger-unmet"


def test_an_l_run_with_ledger_delivery_and_criterion_passing_commits(repo) -> None:
    _size_l(repo)
    out = _call(repo, inline_review=_L_REVIEW)
    assert out["committed"] is True, out
    assert "a.py" in _git(repo, "show", "--name-only", "--format=", out["sha"])
    assert _run_close_job(repo, out)["completion-entry"][1] != "criterion absent"


def test_a_peer_dirty_wiki_page_outside_the_declared_docs_is_not_committed(repo) -> None:
    journaled_write(repo, RUN, "docs/delivery/run1.md", "# delivered\n")
    _write(repo, "docs/" "wiki/peer.md", "# peer wip\n")
    _request(repo, docs=("docs/delivery/run1.md",))
    out = _call(repo)
    assert out["committed"] is True, out
    assert _product(repo, out["sha"]) == {"a.py", "docs/delivery/run1.md"}


def test_the_runs_own_delivery_note_lands_without_a_docs_chunk_and_other_docs_stay_out(repo) -> None:
    journaled_write(repo, RUN, "docs/delivery/run1.md", "# delivered\n")
    _write(repo, "docs/reference/x.md", "# ref\n")
    out = _call(repo)
    assert out["committed"] is True, out
    assert _product(repo, out["sha"]) == {"a.py", "docs/delivery/run1.md"}


def _spawns(monkeypatch) -> list:
    seen: list = []
    real_init = subprocess.Popen.__init__

    def counting(self, *args, **kwargs) -> None:
        seen.append(args[0] if args else kwargs.get("args"))
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", counting)
    return seen


def _into_record_dir(repo: Path) -> str:
    """Re-home the fixture run's manifest and ledger under state/warp; the marker stays in scratch."""
    rel = f"{RECORD_DIR_ROOT}/{RUN}"
    manifest = StageManifest(
        run_dir=rel, rows=(), review_declared_paths=(),
        marker_path=f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt",
    )
    _write(repo, f"{rel}/manifest.json", json.dumps(manifest.to_json()))
    _write(repo, f"{rel}/pm-intent.md", "intent\n")
    for name in (rl.RUN_FILE, "requirements.md", JOURNAL_FILE):
        src = repo / RUN_DIR_ROOT / RUN / name
        if src.is_file():
            _write(repo, f"{rel}/{name}", src.read_text(encoding="utf-8"))
            src.unlink()
    _write(repo, "run.mjs", f"// emitted\n{ASK_MANIFEST_MARKER}{rel}/manifest.json\n")
    return rel


def test_ask_run_spawn_count_is_bounded(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _spawns(monkeypatch)
    out = _call(repo)
    assert out["committed"] is True, out
    assert len(seen) <= 1, seen


def test_a_record_dir_run_commits_only_its_cross_box_record_files_with_the_run(
    repo, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rel = _into_record_dir(repo)
    _write(repo, f"{RUN_DIR_ROOT}/{RUN}/brief.md", "working file\n")
    _write(repo, f"{rel}/kept.json", "{}\n")
    seen = _spawns(monkeypatch)
    out = _call(repo)
    assert out["committed"] is True, out
    assert len(seen) <= 2
    records = ("kept.json", "manifest.json", "pm-intent.md", "requirements.md", rl.RUN_FILE)
    assert _names(repo, out["sha"]) == {"a.py", PLAN, SIZING, *(f"{rel}/{n}" for n in records)}


def test_a_scratch_run_dir_adds_nothing(repo) -> None:
    _write(repo, f"{RUN_DIR_ROOT}/{RUN}/pm-intent.md", "intent\n")
    out = _call(repo)
    assert out["committed"] is True, out
    assert _product(repo, out["sha"]) == {"a.py"}


def _composed_digest(ledger_js: str) -> dict:
    """The composed ask script's terminal digest, run under node with the stage bindings stubbed."""
    import shutil

    from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _compose

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    with patch.object(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9):
        script = _compose()
    start = script.index("function _terminalCommitCli")
    ret = script.rindex("return { arm:")
    stop = script.index("get terminal_commit_cli", ret)
    stop = script.index("};", stop) + 2
    stubs = (
        "const _manifest={plan_id:'p'}, _incompleteChunks=[], _notStarted=[], _planHeld={}, _verifications=[], "
        "_reviewIntegration={fixes_applied:0,sidecar_path:'x'}, _reviewReverify=null, _reviewPrep={slices:[1]}, _reviewWave=[], "
        "_deliveryVerdict=null, _deliveryNotRun=null, _waveNotRun=[], _ragDegraded=[], _checkpointFixIds=[], _haltCommit=null, _commitHaltRecord=async () => null, _testResult=null, _halted=null, _splitExit=null, _viaRoadmap=false, _RUN_TOKEN=null, "
        "_sizingRel='s', _planRel=null, _resumeLedger=false, REPO_ROOT='/r', _gate={arm:'xs'}, _runId='r', _heldBy=[], _unansweredBriefs=[], "
        f"_stoppedBy=[], _rows={{}}, _haltedByHold=false, _consumedReturns={{}}, _alreadyDelivered=null, _blockedChunks=[], _recoveryWithheld=[], _recoveryRecordDoc={{}}, _docs=null, _commit=null, _refireNextAction=() => {{}}, _haltNextActionText=() => '', _owedHandback=() => '', _refireCmd=() => '', _terminalCommitParamsLine=(p) => JSON.stringify(p), _workerRepliesResult=() => ({{}}), _workerEvidence=() => [], _falsifierResult=null, _falsifierSpec=null, _memoCloseOnly=false, _preHaltCredit=false, _emptyStageResume=false, _fhDeferred=null, _runRagUse=null, _ueUncited=null, log=() => {{}}, _emFollowups=[], _cancelCheck=async () => {{}}, _cancelled=null, _lateUnplanned=[]; let _nextAction=null; const _ledger={ledger_js};\n"
    )
    body = script[start:ret] + script[ret:stop].replace("return { arm:", "const _out = { arm:", 1)
    prog = f"(async () => {{\n{stubs}{body}\nconsole.log(JSON.stringify(_out));\n}})();"
    run = subprocess.run([node, "-"], input=prog, capture_output=True, text=True, **no_console_creationflags())
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def _printed_params(digest: dict) -> dict:
    assert digest["terminal_commit_cli"].startswith("coordinator-invoke dispatch.terminal_commit --from-task-output ")
    return digest["next_action"]["params"]


def test_the_printed_terminal_commit_params_carry_the_ledger_verdict_top_level(repo) -> None:
    digest = _composed_digest("{items:[{id:'R1',status:'met'}],verdict:'pass'}")
    params = _printed_params(digest)
    assert params["ledger_verdict"] == {
        "items": [{"id": "R1", "status": "met", "essential": True, "wired": False}],
        "conflicts": [],
        "em_followups": [],
    }
    assert "ledger_verdict" not in params["inline_review"]
    verdict = {**params["ledger_verdict"], "items": [{**i, "met_by": "a.py"} for i in params["ledger_verdict"]["items"]]}
    out = _call(repo, ledger_verdict=verdict)
    assert out["committed"] is True, out


def test_a_digest_whose_ledger_check_never_returned_prints_no_verdict_and_the_gate_refuses(repo) -> None:
    params = _printed_params(_composed_digest("null"))
    assert "ledger_verdict" not in params
    out = _call(repo, ledger_verdict=None)
    assert out["refused"] == "ledger-unjudged"
