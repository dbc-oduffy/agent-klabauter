"""The halt-record commit never stages a review literal another halted run withholds, and fails closed
when the hold cannot be computed."""

from __future__ import annotations

import pytest

from coordinator_core.ops import warp_run_deliverable
from coordinator_core.ops.dispatch_emit import halted_run, land_run, review_edits, run_artifacts, sibling_claims
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    RUN,
    _call,
    _git,
    _landed,
    _write_record,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

LITERAL = "pkg/twin.py"


def _reviewed(repo, monkeypatch) -> None:
    _write_record(repo, RUN)
    (repo / "pkg").mkdir()
    (repo / LITERAL).write_text("# reviewed\n", encoding="utf-8")
    monkeypatch.setattr(review_edits, "review_writes", lambda *a, **k: {LITERAL: "agent-1"})


def _spend(repo, sha: str) -> str:
    from coordinator_core.ops.dispatch_emit import run_token

    token = run_token.mint(repo, RUN, "run.mjs")
    assert run_token.redeem(repo, RUN, token, "run.mjs")
    run_token.consume(repo, RUN, landed={"sha": sha, "paths": ["product.py"]})
    return token


def test_a_spent_token_whose_landing_is_on_head_answers_already_landed(repo):
    from coordinator_core.ops.dispatch_emit import run_token

    _write_record(repo, RUN)
    head = _git(["rev-parse", "HEAD"], repo).strip()
    token = _spend(repo, head)
    assert not run_token.halt_admits(repo, RUN, token, "run.mjs")

    out = _call(repo, run_token=token)

    assert not out.get("error") and not out.get("refused")
    assert out["committed"] is True and out["sha"] == head
    assert out["already_landed"] is True and out["paths"] == ["product.py"]
    assert _git(["rev-parse", "HEAD"], repo).strip() == head


def test_an_off_head_landing_admits_the_runs_own_spent_token_and_no_other(repo):
    from coordinator_core.ops.dispatch_emit.grind_commit_contract import ALREADY_LANDED_KEY

    _write_record(repo, RUN)
    token = _spend(repo, "f" * 40)

    assert _call(repo, run_token="0" * 32)["refused"] == "run-token"
    out = _call(repo, run_token=token)
    assert "refused" not in out and ALREADY_LANDED_KEY not in out, out
    assert out["sha"] != "f" * 40, out


def test_a_foreign_held_review_literal_is_not_staged(repo, monkeypatch):
    _reviewed(repo, monkeypatch)
    monkeypatch.setattr(
        land_run, "foreign_halted_withheld",
        lambda _root, _run, _plan, paths: {p: "other-halted" for p in paths if p == LITERAL},
    )

    out = _call(repo)

    assert out["sha"] is None or LITERAL not in _landed(repo, out, "--name-only")
    assert out["review_edits_unlanded"] == {LITERAL: "halted-run"}
    assert out["withheld"][LITERAL] == "foreign-halted-withheld"


def test_an_oserror_reading_the_halt_record_excludes_the_review_literal(repo, monkeypatch):
    _reviewed(repo, monkeypatch)

    def unreadable(*_a, **_k):
        raise OSError("halt record unreadable")

    # held_paths falls back to the raw record reader when the normalizer fails, so the unreadable
    # record is simulated at that reader too.
    monkeypatch.setattr(warp_run_deliverable, "halted_withheld_paths", unreadable)
    monkeypatch.setattr(halted_run, "halted_withheld_strict", unreadable)
    monkeypatch.setattr(sibling_claims, "_unlanded_run_ids", lambda *_a, **_k: ["ask-x"])
    monkeypatch.setattr(warp_run_deliverable, "_halted", lambda *_a, **_k: True)

    out = _call(repo)

    assert out["sha"] is None or LITERAL not in _landed(repo, out, "--name-only")
    assert out["withheld"][LITERAL] == "foreign-halted-withheld"


def _ignore_run_state(repo) -> None:
    exclude = repo / ".git" / "info" / "exclude"
    exclude.write_text(exclude.read_text(encoding="utf-8") + "state/warp/\n", encoding="utf-8")


def test_an_ignored_run_record_is_named_in_the_reply_and_the_halt_marker_and_never_committed(repo):
    import json

    _ignore_run_state(repo)
    rec = _write_record(repo, RUN)
    prompt = f"state/warp/{RUN}/prompts/review-1.md"
    (rec / "prompts").mkdir()
    (rec / "prompts" / "review-1.md").write_text("p\n", encoding="utf-8")
    head = _git(["rev-parse", "HEAD"], repo).strip()

    out = _call(repo)

    assert not out.get("error") and not out.get("refused"), out
    assert out["committed"] is True
    assert _landed(repo, out, "--name-only") == [run_artifacts.outcome_rel(RUN)]
    named = out["run_artifacts"]["ignored_excluded"]
    assert prompt in named
    assert f"state/warp/{RUN}/run.json" not in _landed(repo, out, "--name-only")
    marker = json.loads((rec / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    assert prompt in marker[halted_run.HALT_RUN_ARTIFACTS_FIELD]["ignored_excluded"]
    assert _git(["rev-parse", "HEAD"], repo).strip() != head
    assert not [p for p in _git(["ls-files"], repo).splitlines() if p.startswith("state/warp")]


def test_a_record_dir_with_prompts_lands_only_its_outcome_and_names_the_prompts(repo):
    rec = _write_record(repo, RUN)
    (rec / "prompts").mkdir()
    (rec / "prompts" / "review-1.md").write_text("p\n", encoding="utf-8")
    prompt = f"state/warp/{RUN}/prompts/review-1.md"

    out = _call(repo)

    assert not out.get("error") and not out.get("refused"), out
    assert out["committed"] is True
    landed = _landed(repo, out, "--name-only")
    assert landed == [run_artifacts.outcome_rel(RUN)]
    assert prompt in out["run_artifacts"]["ignored_excluded"]


def test_a_tracked_legacy_run_record_edit_is_named_not_committed(repo):
    _ignore_run_state(repo)
    legacy = f"state/warp/{RUN}/ask.md"
    _write_record(repo, RUN, ("ask.md",))
    _git(["add", "-f", legacy], repo)
    _git(["commit", "-q", "-m", "legacy tracked record"], repo)
    _write_record(repo, RUN)
    (repo / legacy).write_text("edited after the tracked commit, longer\n", encoding="utf-8")

    out = _call(repo)

    assert not out.get("error") and not out.get("refused"), out
    assert out["committed"] is True
    assert _landed(repo, out, "--name-only") == [run_artifacts.outcome_rel(RUN)]
    assert legacy in out["run_artifacts"]["ignored_excluded"]


def test_a_record_file_written_during_the_op_is_never_relanded(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc

    _ignore_run_state(repo)
    _write_record(repo, RUN)
    rec = repo / "state" / "warp" / RUN
    real = hrc._baton_cascade

    def late_write(*a, **k):
        (rec / "withheld-prints.json").write_text("{}\n", encoding="utf-8")
        return real(*a, **k)

    monkeypatch.setattr(hrc, "_baton_cascade", late_write)
    head = _git(["rev-parse", "HEAD"], repo).strip()

    out = _call(repo)

    assert out["committed"] is True
    assert _landed(repo, out, "--name-only") == [run_artifacts.outcome_rel(RUN)]
    assert out["relanded"] == []
    assert _git(["rev-parse", "HEAD"], repo).strip() != head
    assert "run_artifact_residue" not in out


def _checkpointed_then_peer_edited(repo) -> None:
    """product.py: own checkpoint landed it, a peer edited it after; done.py: the run's uncommitted product."""
    import json

    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import _marker_script

    plan = "docs/plans/p.md"
    (repo / "docs" / "plans").mkdir()
    (repo / plan).write_text("plan\n", encoding="utf-8")
    _write_record(repo, RUN)
    (repo / "done.py").write_text("d = 1\n", encoding="utf-8")
    _marker_script(repo, [("C1", ["done.py", "product.py"])], {"C1": "DONE: C1\n"})
    (repo / RECORD_DIR_ROOT / RUN / "manifest.json").write_text(
        json.dumps({"write_baseline": {"done.py": None, "product.py": None}}), encoding="utf-8")
    (repo / "product.py").write_text("x = 2\n", encoding="utf-8")
    _git(["add", plan, "product.py"], repo)
    message = repo.parent / "checkpoint-message.txt"
    message.write_text(f"checkpoint(wave 1): 1 row — C1\n\nCheckpoint-Plan: {plan}\n", encoding="utf-8")
    _git(["commit", "-q", "-F", str(message)], repo)
    (repo / "product.py").write_text("x = 3  # a concurrent run\n", encoding="utf-8")


def test_a_checkpoint_landed_path_holding_only_a_peers_hunk_is_neither_landed_nor_withheld(repo):
    _checkpointed_then_peer_edited(repo)

    out = _call(repo, {"halted": "refusal", "reason": "x", "plan": "docs/plans/p.md"})

    halt = out["halt_commit"]
    assert out["committed"] is False and halt["committed"] is True, out
    assert out["withheld"] == {"done.py": "halt-record-only"}
    assert "product.py" not in _landed(repo, {"sha": halt["sha"]}, "--name-only")


def test_a_checkpoint_landed_path_is_withheld_when_the_halt_names_no_plan(repo):
    _checkpointed_then_peer_edited(repo)

    out = _call(repo)

    assert out["withheld"] == {"done.py": "halt-record-only", "product.py": "halt-record-only"}


def _halt_marker(repo, halted: dict) -> dict:
    import json

    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    _write_record(repo, RUN)
    out = _call(repo, halted)
    assert out["committed"] is True, out
    return json.loads((repo / RECORD_DIR_ROOT / RUN / halted_run.HALTED_FILE).read_text(encoding="utf-8"))


def test_a_halt_carrying_a_prep_reply_records_its_summary_in_halted_json(repo):
    from coordinator_core.ops.dispatch_emit.halted_record_commit import HALT_PREP_REPLY_FIELD

    prep = {"verdict": None, "error": "boom", "basis": "b", "product_files": 3, "slices": [], "excluded": ["x.yaml"]}
    marker = _halt_marker(repo, {"halted": "refusal", "reason": "r", "prep": prep})

    summary = marker[HALT_PREP_REPLY_FIELD]
    assert summary["error"] == "boom" and summary["product_files"] == 3
    assert summary["slices"] == 0 and summary["excluded"] == ["x.yaml"]


def test_a_null_prep_reply_is_recorded_as_null_and_an_absent_key_records_nothing(repo):
    from coordinator_core.ops.dispatch_emit.halted_record_commit import HALT_PREP_REPLY_FIELD

    assert _halt_marker(repo, {"halted": "refusal", "reason": "r", "prep": None})[HALT_PREP_REPLY_FIELD] is None


def test_a_halt_without_a_prep_key_records_no_prep_reply(repo):
    from coordinator_core.ops.dispatch_emit.halted_record_commit import HALT_PREP_REPLY_FIELD

    assert HALT_PREP_REPLY_FIELD not in _halt_marker(repo, {"halted": "refusal", "reason": "r"})


def _owned_branch_ahead(monkeypatch, branch: str, remote: str = "origin") -> list:
    from types import SimpleNamespace

    from coordinator_core.ops import push_outstanding as po
    from coordinator_core.ops.dispatch_emit import run_push
    from coordinator_core.warm import push_cadence

    marked: list = []
    monkeypatch.setattr(run_push, "head_branch", lambda r: branch)
    monkeypatch.setattr(run_push, "_owned_remote", lambda r, b: (remote, None))
    monkeypatch.setattr(po, "push_outstanding", lambda w, decide_only=False: SimpleNamespace(skipped=["push:decide-only"]))
    monkeypatch.setattr(push_cadence, "note_commit", lambda r: marked.append(r))
    return marked


def test_a_landed_halt_commit_on_an_owned_branch_ahead_of_its_remote_replies_not_pushed_with_the_command(
    repo, monkeypatch
):
    marked = _owned_branch_ahead(monkeypatch, "work/machine-a/2026-10-16to17")
    _write_record(repo, RUN)

    out = _call(repo)

    assert out["committed"] is True, out
    assert out["push"]["status"] == "not_pushed"
    assert out["push"]["command"] == "git push origin HEAD:work/machine-a/2026-10-16to17"
    assert repo in marked


def test_a_halt_commit_on_a_non_work_branch_replies_not_pushed_without_a_command(repo, monkeypatch):
    _owned_branch_ahead(monkeypatch, "main")
    _write_record(repo, RUN)

    out = _call(repo)

    assert out["committed"] is True, out
    assert out["push"]["status"] == "not_pushed" and "command" not in out["push"]


def test_peer_hunk_pass_still_refuses_a_non_coarse_refused_candidate(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halted_record_commit

    monkeypatch.setattr(
        halted_record_commit, "_candidate_for", lambda *a, **k: {"refused": "unknown", "foreign": [{"lines": [1]}]}
    )

    refused, named = halted_record_commit._peer_hunks_excluded(repo, RUN, ["pkg/x.py"], {})

    assert refused == ["pkg/x.py"]
    assert named == {"foreign_hunks": {"pkg/x.py": [{"lines": [1]}]}}


def test_peer_hunk_pass_skips_a_coarse_refused_candidate(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halted_record_commit

    monkeypatch.setattr(
        halted_record_commit, "_candidate_for", lambda *a, **k: {"refused": "coarse", "foreign": [{"lines": [1]}]}
    )

    refused, _named = halted_record_commit._peer_hunks_excluded(repo, RUN, ["pkg/x.py"], {})

    assert refused == []


@pytest.mark.parametrize("bad", ["{not json", "[1, 2]", 7])
def test_malformed_halted_by_is_a_typed_refusal_not_a_raise(tmp_path, bad):
    from coordinator_core.ops.dispatch_emit.halted_record_commit import commit_halted_record

    reply = commit_halted_record(tmp_path, tmp_path, {"halted_by": bad, "run_id": "warp-x"})
    assert reply["refused"] == "halted-by-malformed-json"


def _flaky_commit(monkeypatch, failures: list) -> list:
    """`ceremony.commit_v2` fails with each of `failures` in turn (a dict reply or an exception), then runs for real."""
    from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc
    from coordinator_core.warm import entry_seam

    real = entry_seam.reentrant_dispatch
    calls: list = []
    monkeypatch.setattr(hrc, "_pause", lambda seconds: None)

    def dispatch(op, params, **kw):
        if op == "ceremony.commit_v2":
            calls.append(op)
            if len(calls) <= len(failures):
                failure = failures[len(calls) - 1]
                if isinstance(failure, BaseException):
                    raise failure
                return failure
        return real(op, params, **kw)

    monkeypatch.setattr(entry_seam, "reentrant_dispatch", dispatch)
    return calls


def test_a_halt_commit_refused_32004_retries_and_lands_the_finished_row(repo, monkeypatch):
    _write_record(repo, RUN)
    head = _git(["rev-parse", "HEAD"], repo).strip()
    calls = _flaky_commit(monkeypatch, [
        {"error": "warm dispatch indeterminate", "code": -32004},
        TimeoutError("commit timed out"),
    ])

    out = _call(repo)

    assert not out.get("error") and not out.get("refused"), out
    assert out["committed"] is True and out["commit_retries"] == 2 and len(calls) == 3
    assert _git(["rev-parse", "HEAD"], repo).strip() != head
    assert _git(["status", "--porcelain", "--", f"state/warp/{RUN}/halted.json"], repo).strip() == ""


def test_a_named_refusal_and_an_exhausted_retry_are_not_retried_past_their_bound(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc

    always = [{"error": "-32004 indeterminate"}] * (len(hrc.TRANSIENT_COMMIT_BACKOFF_SECS) + 1)
    calls = _flaky_commit(monkeypatch, always)
    _write_record(repo, RUN)

    out = _call(repo)

    assert out.get("error") and len(calls) == len(hrc.TRANSIENT_COMMIT_BACKOFF_SECS) + 1
    assert out[hrc.COMMIT_RETRIES_KEY] == len(hrc.TRANSIENT_COMMIT_BACKOFF_SECS)
    assert hrc._transient_commit_failure({"error": "-32004", "refused": "blob-drift"}) is False
    assert hrc._transient_commit_failure({"error": "-32004", "committed": True}) is False
    assert hrc._transient_commit_failure({"error": "pathspec did not match"}) is False


def _prior_unstaged_marker(record_dir) -> None:
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    halted_run.write_halt_marker(
        record_dir, halted=failed_fire_halt.HALT_DRIVER_EXITED_UNSTAGED, sizing_rel=None, fire_id="fire-1",
        extra={"stage_reached": "none", "owner_session": "sess-1", "unrelated": "dropped"},
    )


def test_unstaged_carry_keeps_an_unstaged_markers_own_fields(tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halted_record_commit

    _prior_unstaged_marker(tmp_path)

    carried = halted_record_commit._unstaged_carry(tmp_path, failed_fire_halt.HALT_DRIVER_EXITED_UNSTAGED)

    assert carried == {"extra": {"stage_reached": "none", "owner_session": "sess-1"}, "fire_id": "fire-1"}


def test_unstaged_carry_is_empty_for_another_kind_or_another_prior_marker(tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halted_record_commit

    assert halted_record_commit._unstaged_carry(tmp_path, failed_fire_halt.HALT_DRIVER_EXITED_UNSTAGED) == {}
    _prior_unstaged_marker(tmp_path)
    assert halted_record_commit._unstaged_carry(tmp_path, "refusal") == {}
    halted_run.write_halt_marker(tmp_path, halted="refusal", sizing_rel=None)
    assert halted_record_commit._unstaged_carry(
        tmp_path, failed_fire_halt.HALT_DRIVER_EXITED_UNSTAGED
    ) == {}


def test_unstaged_carry_keeps_a_staged_not_landed_markers_own_fields(tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halted_record_commit

    kind = failed_fire_halt.HALT_DRIVER_EXITED_STAGED_NOT_LANDED
    halted_run.write_halt_marker(
        tmp_path, halted=kind, sizing_rel=None, fire_id="fire-1",
        extra={"stage_reached": "staged", "staged_at": "t", "bound_fire_id": "fire-1",
               "exit_receipt": {"exit_code": None}, "owner_session": "dropped"},
    )

    carried = halted_record_commit._unstaged_carry(tmp_path, kind)

    assert carried["fire_id"] == "fire-1"
    assert carried["extra"] == {"stage_reached": "staged", "staged_at": "t", "bound_fire_id": "fire-1",
                                "exit_receipt": {"exit_code": None}}
    assert halted_record_commit._unstaged_carry(tmp_path, "run_failed") == {}
    halted_run.write_halt_marker(tmp_path, halted="refusal", sizing_rel=None)
    assert halted_record_commit._unstaged_carry(tmp_path, kind) == {}


def test_a_halt_commit_names_its_prefix_legs_in_the_deadline_ledger(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import land_deadline

    legs: list = []
    monkeypatch.setattr(land_deadline, "mark", legs.append)
    _write_record(repo, RUN)

    out = _call(repo)

    assert out["committed"] is True, out
    prefix = [
        "halted_record_commit.plan_naming", "halted_record_commit.sibling_release", "halted_record_commit.token",
        "halted_record_commit.reap_twins", "halted_record_commit.engine_record", "halted_record_commit.intent",
        "halted_record_commit.land",
    ]
    assert [leg for leg in legs if leg in prefix] == prefix
