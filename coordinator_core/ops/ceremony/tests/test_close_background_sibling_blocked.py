"""The plan-reconciliation leg names the sibling run a still-open spine row waits on, and the refire call."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops import requirement_register, review_stamp
from coordinator_core.ops.ceremony import close_background as cb
from coordinator_core.ops.ceremony.tests.test_close_background_land_run_legs import (
    BATON,
    LAND_LEGS,
    PLAN,
    RUN,
    SIZING,
    _at_head,
    _build,
    _commit,
    _fake_mint,
    _flip_ctx,
    _git,
    _job,
    _record,
    _write,
)
from coordinator_core.ops.dispatch_emit import run_close
from coordinator_core.win_portability import no_console_creationflags

# Tiering follows the imported land_run_legs helpers, which drive real git.
pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

ENTRY = {
    "row": "C2",
    "run_id": "sib-0772b0",
    "label": "module-axis",
    "status": "running",
    "plan": "docs/plans/other.md",
    "via": "depends_on_plan",
    "refire": 'Workflow({name: "w", args: {sizing: "s.yaml"}})',
}


def _detail(tmp_path, **record) -> str:
    root = tmp_path / "repo"
    sha = _build(root, spine=True)
    _fake_mint(root / PLAN, root)
    result = cb._plan_flip(_flip_ctx(root, sha, **record))
    assert result.status == "failed" and "spine row(s) still open" in result.detail
    return result.detail


def test_open_row_with_a_sibling_entry_names_the_run_status_and_refire(tmp_path: Path) -> None:
    detail = _detail(tmp_path, inputs={"sibling_blocked": [ENTRY]})
    assert f"C2 (waits on sibling run sib-0772b0, running; after it lands: {ENTRY['refire']})" in detail


def test_text_is_bare_without_the_key(tmp_path: Path) -> None:
    detail = _detail(tmp_path)
    assert "waits on sibling" not in detail
    assert detail.endswith("C2") or ", C2" in detail or "open: C2" in detail


def test_entry_for_a_row_that_is_not_open_adds_nothing(tmp_path: Path) -> None:
    other = dict(ENTRY, row="C9")
    assert "waits on sibling" not in _detail(tmp_path, inputs={"sibling_blocked": [other]})


def test_wait_notes_skip_malformed_entries_and_keep_the_first_per_row() -> None:
    notes = cb._sibling_wait_notes(["x", {"row": "C1"}, ENTRY, dict(ENTRY, run_id="later")])
    assert list(notes) == ["C2"] and "sib-0772b0" in notes["C2"]
    assert cb._sibling_wait_notes(None) == {}


@pytest.fixture
def withheld_run(tmp_path):
    root = tmp_path / "repo"
    sha = _build(root, spine=True)
    (root / "state" / "workstreams").mkdir()
    plan = _at_head(root, PLAN).replace("id: C2", "id: C12")
    plan = plan.replace(
        "  writes: [src/b.py]\n",
        "  writes: [src/b.py]\n  register_rows: [R2]\n"
        "  external_gate:\n"
        "    - owner_repo: coordinator-content-repo\n"
        "      requires: landed-work\n"
        "      closure_key: {kind: memo-thread, id: callers}\n",
    )
    _write(root, PLAN, plan)
    register = {
        "sources": [{"doc": "brief.md", "ref": "relayed"}],
        "rows": [
            {"id": rid, "source_text": rid, "anchor": "relayed", "surface": "internal",
             "status": "open", "claimed_by": [PLAN], "wired": False}
            for rid in ("R1", "R2")
        ],
    }
    _write(root, SIZING, _at_head(root, SIZING) + "\n" + yaml.safe_dump({"requirement_register": register}))
    _commit(root, "record C12 dependency", PLAN, SIZING)
    return root, sha


def _background(root: Path) -> dict:
    cli = os.environ.get("COORDINATOR_TEST_CLOSE_CLI")
    if cli:
        engine = str(Path(cb.__file__).resolve().parents[3])
        proc = subprocess.run(
            [cli, "close.background", json.dumps({"run_id": RUN}), "--allow-unstamped-dispatch"],
            cwd=root, capture_output=True, text=True, timeout=20, **no_console_creationflags(),
            env={**os.environ, "COORDINATOR_WARM": "0",
                 "COORDINATOR_DOOR_ENGINE_ROOT": engine, "COORDINATOR_ENGINE_ROOT": engine},
        )
        envelope = json.loads(proc.stdout)
        assert proc.returncode == 0 or "error" in envelope.get("result", {}), (envelope, proc.stderr)
        return envelope["result"]
    return cb._handler({"run_id": RUN}, repo_root=root / ".git")


def _queue_withheld(root, sha, owners=("C12",)):
    clause = {"clause": "callers switched", "rows": list(owners), "register_rows": ["R2"]}
    record = ".coordinator-local/test-review.md"
    base = _git(root, "rev-parse", f"{sha}^")
    _write(root, record, (
        f"---\nprep: {{run_base_sha: {base}, product_files: 1, foreign_claims: []}}\n"
        "delivery: {verdict: PASS, claims_unbacked: 0}\n"
        "tests: {status: pass, run: 1, failed: 0}\n"
        "criterion: {status: met, observation: confirmed on the terminal tree}\n"
        "---\n"
    ))
    _job(
        root, sha, LAND_LEGS, claimed_batons=[BATON],
        criterion={
            "status": "met", "observation": "o", "withheld_clauses": [clause],
            "falsifier": {"engine_run": {"status": "pass"}},
            "register_rows": [{"id": "R2", "claim": "this-plan", "status": "open", "wired": False}],
        },
        inputs={
            "credited_rows": ["C1"], "ledger_met": "ledger-met: R1", "ledger_judged": ["R1"],
            "review_record": record,
        },
    )


def test_landed_work_keeps_the_plan_open_with_the_withheld_clause(withheld_run):
    root, sha = withheld_run
    _queue_withheld(root, sha)

    outcome = _background(root)

    assert outcome["outcome"] == "partial", outcome
    assert outcome["legs"]["coded-stamp"]["status"] == "ran"
    assert outcome["legs"]["close-commit"]["status"] == "ran"
    for leg in ("review-stamp", "plan-reconciliation", "deliverable-cascade", "completion-entry", "baton-ship"):
        assert "callers switched" in outcome["legs"][leg]["detail"]
        assert "C12" in outcome["legs"][leg]["detail"]
        assert "coordinator-content-repo" in outcome["legs"][leg]["detail"]
    assert _record(root)["completion-entry"]["detail"] == outcome["legs"]["completion-entry"]["detail"]
    record = run_close._load(root, RUN)
    assert record["terminal_sha"] == sha
    assert record["criterion"]["withheld_clauses"] == [
        {"clause": "callers switched", "rows": ["C12"], "register_rows": ["R2"]}
    ]
    assert "status: executing" in _at_head(root, PLAN)
    assert "disposition: coded" in _at_head(root, PLAN)
    assert "review_stamp:" not in _at_head(root, PLAN)
    assert "deployment_state: ready_to_fire" in _at_head(root, BATON)
    assert not list((root / "archive" / "completed").rglob("*.md"))
    register = requirement_register.read_register(_at_head(root, SIZING))
    assert {r["id"]: r["status"] for r in register.rows} == {"R1": "met", "R2": "open"}


def test_plan_with_no_withheld_clause_still_closes(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    sha = _build(root)
    monkeypatch.setattr(review_stamp, "mint", _fake_mint)
    _job(root, sha, LAND_LEGS, claimed_batons=[BATON])

    outcome = _background(root)

    assert outcome["legs"]["completion-entry"]["status"] == "ran", outcome
    assert "status: implemented" in _at_head(root, PLAN)


@pytest.mark.parametrize("reclose", [False, True])
def test_retry_closes_once_after_the_withheld_row_lands(withheld_run, monkeypatch, reclose):
    root, sha = withheld_run
    _queue_withheld(root, sha)
    assert _background(root)["outcome"] == "partial"
    run_close.amend_close_job(root, RUN, deadline=datetime.now().astimezone() - timedelta(seconds=1))
    assert _background(root)["outcome"] == "partial"

    _write(root, PLAN, _at_head(root, PLAN).replace(
        "      requires: landed-work", "      requires: landed-work\n      cleared: true",
    ))
    _commit(root, "clear external dependency", PLAN)
    assert _background(root)["outcome"] == "partial"

    _write(root, "src/b.py", "callers switched\n")
    delivered = _commit(root, "land C12\n\nLands-Chunks: C12", "src/b.py")
    assert cb._coded_stamp(_flip_ctx(root, delivered)).status == "ran"
    _write(root, SIZING, requirement_register.apply_verdicts(
        _at_head(root, SIZING),
        [{"id": "R2", "status": "met", "wired": True, "command": "check callers", "observed": "switched"}],
        PLAN, delivered, datetime.now().astimezone(),
    ))
    _commit(root, "reconcile delivered C12", PLAN, SIZING)

    if reclose:
        from coordinator_core.ops.dispatch_emit import land_run

        launched = []
        monkeypatch.setattr(land_run, "_launch_close_job", lambda *args: launched.append(args))
        land_run._requeue_close(root, {}, key=RUN)
        assert len(launched) == 1
    outcome = _background(root)

    assert outcome["legs"]["completion-entry"]["status"] == "ran", outcome
    assert outcome["legs"]["plan-reconciliation"]["status"] == "ran", outcome
    assert "status: implemented" in _at_head(root, PLAN)
    assert "deployment_state: shipped" in _at_head(root, BATON)
    assert run_close._load(root, RUN)["terminal_sha"] == sha
    completion = outcome["legs"]["completion-entry"]["detail"].removeprefix("entry ")
    assert (root / completion).is_file()
    assert not cb._waiter_path(root, PLAN).exists()
    assert "completion-entry" not in _background(root).get("legs", {})
    assert list((root / completion).parent.glob(f"*{RUN.rsplit('-', 1)[-1]}.md")) == [root / completion]


@pytest.mark.parametrize("owners", [(), ("C99",)])
def test_a_missing_owner_cannot_discharge_the_clause(withheld_run, owners):
    root, sha = withheld_run
    _queue_withheld(root, sha, owners)
    outcome = _background(root)
    assert outcome["outcome"] == "partial", outcome
    assert "owner" in outcome["legs"]["plan-reconciliation"]["detail"]


_SECOND = "ask-20261224T113201-bbb222"
_LATER = "ask-20261224T113212-ccc333"


def _later_delivery(root, monkeypatch, *, commit=True, row="C12", pays=False):
    from coordinator_core.ops.ceremony import detached_spawn

    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-8888-4444-9999-012345abc123")

    _write(root, PLAN, _at_head(root, PLAN).replace(
        "      requires: landed-work", "      requires: landed-work\n      cleared: true",
    ))
    _commit(root, "clear external dependency", PLAN)
    _write(root, "src/b.py", "callers switched\n")
    sha = _commit(root, "switch callers\n\nLands-Chunks: " + row, "src/b.py")
    _write(root, SIZING, requirement_register.apply_verdicts(
        _at_head(root, SIZING),
        [{"id": "R2", "status": "met", "wired": True, "command": "check callers", "observed": "switched"}],
        PLAN, sha, datetime.now().astimezone(),
    ))
    _commit(root, "reconcile C12", SIZING)
    data = {"credited_rows": [row], "engine_run": {"status": "pass"}}
    if pays:
        review = ".coordinator-local/later-review.md"
        earlier = root / run_close._load(root, RUN)["inputs"]["review_record"]
        _write(root, review, earlier.read_text(encoding="utf-8"))
        data["review_record"] = review
    run_close.write_close_job(
        root, _LATER, LAND_LEGS if pays else ["coded-stamp", "close-commit"],
        datetime.now().astimezone() + timedelta(minutes=10),
        plan_rel=PLAN, terminal_sha=sha, inputs=data, claimed_batons=[BATON] if pays else [],
        criterion={
            "status": "met", "observation": "callers in use", "falsifier": {"engine_run": {"status": "pass"}},
        } if pays else None,
    )
    detached = []

    def capture(engine, script, args):
        assert Path(script).name == "close_background.py"
        assert run_close._load(root, _LATER)["legs"]["close-commit"]["status"] == "ran"
        assert "disposition: coded" in _at_head(root, PLAN).split("id: C12", 1)[1]
        detached.append(args)
        return True

    monkeypatch.setattr(detached_spawn, "spawn_detached", capture)
    table = dict(cb.DEFAULT_RUNNERS)
    if not commit:
        table["close-commit"] = lambda _: run_close.LegResult("failed", "refused")
    results = cb.run_and_continue(cb._context(root, root / ".git", {"run_id": _LATER}), runners=table)
    assert results["coded-stamp"].status == "ran"
    assert results["close-commit"].status == ("ran" if commit else "failed")
    return detached


@pytest.mark.parametrize("defer", [False, True])
def test_one_landing_wakes_two_closes_in_order_and_pays_the_plan_once(withheld_run, monkeypatch, defer):
    root, sha = withheld_run
    _queue_withheld(root, sha)
    assert _background(root)["outcome"] == "partial"
    record = run_close._load(root, RUN)
    run_close.write_close_job(
        root, _SECOND, LAND_LEGS, datetime.now().astimezone() + timedelta(minutes=10),
        plan_rel=PLAN, terminal_sha=sha, criterion=record["criterion"], inputs=record["inputs"],
        claimed_batons=[BATON],
    )
    assert cb._handler({"run_id": _SECOND}, repo_root=root / ".git")["outcome"] == "partial"
    run_close.amend_close_job(root, RUN, deadline=datetime.now().astimezone() - timedelta(seconds=1))

    follow = _later_delivery(root, monkeypatch)
    assert len(follow) == 1
    assert _record(root)["completion-entry"]["status"] == "queued"
    if defer:
        original = cb.run_background

        def defer_after_review(job, **kw):
            ticks = iter([0, 0])
            return original(job, **{**kw, "cpu_ms": lambda: next(ticks, cb.JOB_BUDGET_MS + 1)})

        with monkeypatch.context() as m:
            m.setattr(cb, "run_background", defer_after_review)
            assert cb.main(follow[0]) == 0
        assert len(follow) == 2
        assert _record(root)["completion-entry"]["status"] == "queued"
        assert run_close._load(root, _SECOND)["legs"]["review-stamp"]["status"] == "queued"
        assert cb._waiter_path(root, PLAN).is_file()
    assert cb.main(follow[-1]) == 0
    assert "status: implemented" in _at_head(root, PLAN)
    assert "deployment_state: shipped" in _at_head(root, BATON)
    assert _record(root)["completion-entry"]["status"] == "ran"
    second = run_close._load(root, _SECOND)["legs"]
    assert _record(root)["baton-ship"]["status"] == "ran", _record(root)
    assert second["baton-ship"]["status"] == "discharged", second
    assert _at_head(root, BATON).count(" shipped in ") == 1
    assert second["completion-entry"]["status"] == "discharged"
    assert RUN in second["completion-entry"]["detail"]
    assert not cb._waiter_path(root, PLAN).exists()
    assert cb.main(follow[0]) == 0
    assert len(list((root / "archive" / "completed").rglob("*.md"))) == 1
    assert len(follow) == 1 + int(defer)


@pytest.mark.parametrize("change", [
    "row", "verdict", "receipt", "owner", "new-terminal", "broken", "stamp", "newer-verdict",
    "falsifier-failed", "newer-falsifier", "absent-engine",
])
def test_wake_rechecks_the_row_and_judgment_after_launch(withheld_run, monkeypatch, change):
    root, sha = withheld_run
    _queue_withheld(root, sha)
    assert _background(root)["outcome"] == "partial"
    earlier = _at_head(root, PLAN)
    (args,) = _later_delivery(root, monkeypatch)
    if change == "row":
        _write(root, PLAN, earlier)
    elif change == "verdict":
        criterion = {**run_close._load(root, RUN)["criterion"], "status": "indeterminate"}
        run_close.amend_close_job(root, RUN, criterion=criterion)
    elif change == "newer-verdict":
        run_close.amend_close_job(root, _LATER, criterion={"status": "not_met", "reason": "still open"})
    elif change in {"falsifier-failed", "newer-falsifier", "absent-engine"}:
        rid = _LATER if change == "newer-falsifier" else RUN
        criterion = run_close._load(root, rid)["criterion"] or {"status": "met"}
        criterion["falsifier"] = {} if change == "absent-engine" else {"engine_run": {"status": "fail"}}
        run_close.amend_close_job(root, rid, criterion=criterion)
    elif change == "receipt":
        record = root / run_close._load(root, RUN)["inputs"]["review_record"]
        record.write_text(record.read_text().replace("status: met", "status: not_met"), encoding="utf-8")
    elif change == "stamp":
        path = root / PLAN
        _write(root, PLAN, path.read_text(encoding="utf-8").replace(
            "---\n", "---\nreview_stamp:\n  criterion: {status: indeterminate}\n", 1,
        ))
    elif change == "owner":
        criterion = run_close._load(root, RUN)["criterion"]
        criterion["withheld_clauses"][0]["rows"] = ["C1"]
        run_close.amend_close_job(root, RUN, criterion=criterion)
    elif change == "broken":
        run_close.amend_close_job(root, RUN, falsifier_broken=["probe unavailable"])
    else:
        record = run_close._load(root, RUN)
        run_close._write_atomic(root / run_close.close_job_path(RUN), {**record, "terminal_sha": "f" * 40})
    assert cb.main(args) == 0
    assert _record(root)["completion-entry"]["status"] == "queued"
    assert cb._waiter_path(root, PLAN).exists()
    assert "deployment_state: ready_to_fire" in _at_head(root, BATON)
    assert not list((root / "archive" / "completed").rglob("*.md"))


@pytest.mark.parametrize("case", ["missing", "unreadable", "failed-commit", "other-owner"])
def test_landing_needs_no_lookup_and_never_wakes_an_unrelated_waiter(withheld_run, monkeypatch, case):
    root, sha = withheld_run
    _queue_withheld(root, sha, owners=("C77",) if case == "other-owner" else ("C12",))
    assert _background(root)["outcome"] == "partial"
    lookup = cb._waiter_path(root, PLAN)
    if case == "missing":
        lookup.unlink()
    elif case == "unreadable":
        lookup.write_text("{", encoding="utf-8")
    assert _later_delivery(root, monkeypatch, commit=case != "failed-commit") == []
    assert _record(root)["completion-entry"]["status"] == "queued"



def test_failed_wake_keeps_the_ordinary_reclose_available(withheld_run, monkeypatch, caplog):
    root, sha = withheld_run
    _queue_withheld(root, sha)
    assert _background(root)["outcome"] == "partial"
    monkeypatch.setattr(cb, "_launch_continuation", lambda ctx, **params: False)
    assert not _later_delivery(root, monkeypatch)
    assert "need re-close" in caplog.text
    assert cb._waiter_path(root, PLAN).is_file()
    assert _record(root)["completion-entry"]["status"] == "queued"
    assert _background(root)["legs"]["completion-entry"]["status"] == "ran"
    assert not cb._waiter_path(root, PLAN).exists()



def test_landing_that_already_paid_the_plan_is_the_first_payer(withheld_run, monkeypatch):
    root, sha = withheld_run
    _queue_withheld(root, sha)
    assert _background(root)["outcome"] == "partial"
    (args,) = _later_delivery(root, monkeypatch, pays=True)
    paid = run_close._load(root, _LATER)["legs"]
    assert paid["plan-reconciliation"]["status"] == "ran", paid
    assert paid["completion-entry"]["status"] == "ran", paid
    assert paid["baton-ship"]["status"] == "ran", paid
    original = _at_head(root, PLAN)
    assert cb.main(args) == 0
    previous = _record(root)
    for key in ("completion-entry", "plan-reconciliation", "review-stamp", "baton-ship"):
        assert previous[key]["status"] == "discharged", previous
        assert _LATER in previous[key]["detail"]
    assert _at_head(root, PLAN) == original
    assert len(list((root / "archive" / "completed").rglob("*.md"))) == 1
    assert not cb._waiter_path(root, PLAN).exists()



def test_pre_engine_result_waiter_uses_its_judged_verdict(withheld_run, monkeypatch):
    root, sha = withheld_run
    _queue_withheld(root, sha)
    record = run_close._load(root, RUN)
    del record[run_close.ENGINE_RUN_EXPECTED_KEY]
    del record["criterion"]["falsifier"]
    run_close._write_atomic(root / run_close.close_job_path(RUN), record)
    assert _background(root)["outcome"] == "partial"
    (args,) = _later_delivery(root, monkeypatch)
    assert cb.main(args) == 0
    assert _record(root)["completion-entry"]["status"] == "ran"
    assert "status: implemented" in _at_head(root, PLAN)
    assert not cb._waiter_path(root, PLAN).exists()


def test_second_landing_while_first_holds_the_wake_lock(withheld_run, monkeypatch):
    root, sha = withheld_run
    text = _at_head(root, PLAN)
    row = text[text.index("- id: C12"):].split(chr(96) * 3, 1)[0]
    _write(root, PLAN, text.replace(row, row + row.replace("C12", "C13").replace("src/b.py", "src/c.py")))
    _commit(root, "another dependency", PLAN)
    _queue_withheld(root, sha, owners=("C12", "C13"))
    assert _background(root)["outcome"] == "partial"
    first = _later_delivery(root, monkeypatch)
    assert len(first) == 1
    raw = cb._wake_ready
    seen = []

    def overlap(ctx, wake):
        ready = raw(ctx, wake)
        seen.append(ready)
        if len(seen) == 1:
            assert not ready
            _write(root, "src/c.py", "second landing\n")
            terminal = _commit(root, "second landing\n\nLands-Chunks: C13", "src/c.py")
            run_close.write_close_job(
                root, _SECOND, ["coded-stamp", "close-commit"], datetime.now().astimezone() + timedelta(minutes=10),
                plan_rel=PLAN, terminal_sha=terminal, inputs={"credited_rows": ["C13"], "engine_run": {"status": "pass"}},
            )
            result = cb.run_and_continue(cb._context(root, root / ".git", {"run_id": _SECOND}))
            assert result["close-commit"].status == "ran"
            assert len(first) == 2
            assert cb.main(first[1]) == 0
            assert _record(root)["completion-entry"]["status"] == "queued"
        return ready

    monkeypatch.setattr(cb, "_wake_ready", overlap)
    assert cb.main(first[0]) == 0
    assert seen == [False, True], seen
    assert _record(root)["completion-entry"]["status"] == "ran"
    assert len(list((root / "archive" / "completed").rglob("*.md"))) == 1
    assert not cb._waiter_path(root, PLAN).exists()



@pytest.mark.parametrize("committed", [True, False])
def test_landing_between_wait_decision_and_registration(withheld_run, monkeypatch, committed):
    from coordinator_core.git.git_state import head_sha

    root, sha = withheld_run
    _queue_withheld(root, sha)
    index = cb._index_wait
    follow = None

    def register(ctx, plan, waiting):
        nonlocal follow
        if ctx.run_id == RUN and waiting and follow is None:
            head_sha(root)
            follow = _later_delivery(root, monkeypatch, commit=committed)
            assert not follow
        return index(ctx, plan, waiting)

    monkeypatch.setattr(cb, "_index_wait", register)
    assert _background(root)["outcome"] == "partial"
    assert follow is not None
    if not committed:
        assert not follow
        assert cb._waiter_path(root, PLAN).exists()
        assert _record(root)["completion-entry"]["status"] == "queued"
        return

    assert len(follow) == 1
    assert cb.main(follow[0]) == 0
    assert _record(root)["completion-entry"]["status"] == "ran"
    assert not cb._waiter_path(root, PLAN).exists()
    assert "status: implemented" in _at_head(root, PLAN)
    assert len(list((root / "archive" / "completed").rglob("*.md"))) == 1


@pytest.mark.parametrize("self_first", [False, True])
def test_landing_and_registration_wake_share_one_payment(withheld_run, monkeypatch, self_first):
    root, sha = withheld_run
    _queue_withheld(root, sha)
    index = cb._index_wait
    follow = None

    def register(ctx, plan, waiting):
        nonlocal follow
        registered = index(ctx, plan, waiting)
        if ctx.run_id == RUN and waiting and follow is None:
            follow = _later_delivery(root, monkeypatch)
        return registered

    monkeypatch.setattr(cb, "_index_wait", register)
    assert _background(root)["outcome"] == "partial"
    assert len(follow) == 2
    first, second = reversed(follow) if self_first else follow
    ready = cb._wake_ready
    started = []

    def overlap(ctx, wake):
        started.append(ctx.run_id)
        assert len(started) == 1
        assert cb.main(second) == 0
        assert _record(root)["completion-entry"]["status"] == "queued"
        return ready(ctx, wake)

    monkeypatch.setattr(cb, "_wake_ready", overlap)
    assert cb.main(first) == 0
    assert started == [RUN]
    assert _record(root)["completion-entry"]["status"] == "ran"
    assert len(list((root / "archive" / "completed").rglob("*.md"))) == 1
    assert not cb._waiter_path(root, PLAN).exists()
