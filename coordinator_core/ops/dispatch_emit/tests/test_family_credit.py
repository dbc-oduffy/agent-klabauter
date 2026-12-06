"""A family-stage row's declared writes are credited at checkpoint from its all-OK return, only where the
path changed since the row started and the vendor CLI's own invocation record shows it authored the change.

A family stage (agy, codex, grok) writes through its vendor CLI, so the Write/Edit print hook never
prints those writes and `checkpoint_own_blobs` withheld every one.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.git import checkpoint_hunks
from coordinator_core.ops.dispatch_emit import family_credit, row_returns
from coordinator_core.ops.dispatch_emit import family_invoke_record as invocation_record
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.write_baseline import fingerprint

pytestmark = pytest.mark.complete

RUN = "ask-1"
EVIDENCE = "state/run-evidence/ask-1/evidence.md"
OTHER = "pkg/mod.py"
RUNNER = "coordinator:family-stage-runner"


def _ok_return(row: str, verdicts: tuple[str, ...] = ("OK",)) -> str:
    rec = {"stage_role": "write", "attempts": [{"family": "agy", "verdict": v} for v in verdicts], "reported_family": "agy"}
    return f"DONE: {row} via agy {json.dumps(rec)}"


def _run(root: Path, writes: list[str]) -> Path:
    rec = record_dir(root, RUN)
    rec.mkdir(parents=True, exist_ok=True)
    rows = [{"id": "LR1", "agent_type": RUNNER, "writes": writes}, {"id": "X1", "agent_type": "coordinator:executor", "writes": [OTHER]}]
    (rec / "manifest.json").write_text(json.dumps({"rows": rows}), encoding="utf-8")
    return rec


def _write(root: Path, rel: str, text: str) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text, encoding="utf-8")


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _invoke(root: Path, paths: list[str], text: str, *, exit_code: int = 0, stage: str = "write",
            ended: str | None = "2026-11-18T10:00:00Z", write: bool = True, states: bool = True) -> None:
    """Run a fake vendor CLI: fingerprint, write ``text`` into each path, fingerprint, store the
    record. ``ended=None`` stamps a real in-window attempt (the clock brackets the fake write); an
    explicit ``ended`` orders records across stages. ``states=False`` stores a pre-change record
    without the pre_state/post_state observations."""
    pre = {p: fingerprint(root, p) for p in paths}
    pre_state = invocation_record.observe(root, paths) if states else None
    if write:
        for p in paths:
            _write(root, p, text)
    post = {p: fingerprint(root, p) for p in paths}
    post_state = invocation_record.observe(root, paths) if states else None
    if ended is None:
        end_epoch = time.time()
        ended_at = _iso(end_epoch)
    else:
        end_epoch = datetime.strptime(ended, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        ended_at = ended
    record = {"family": "agy", "stage": stage, "exit_code": exit_code, "started_at": _iso(end_epoch - 60),
              "ended_at": ended_at, "pre": pre, "post": post, "error": None}
    if states:
        record[invocation_record.PRE_STATE_KEY] = pre_state
        record[invocation_record.POST_STATE_KEY] = post_state
    rp = invocation_record.record_path(root, RUN, "LR1", stage)
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(json.dumps(record), encoding="utf-8")


def test_an_identical_byte_rewrite_inside_the_cli_window_is_credited(tmp_path: Path) -> None:
    """R1: a worker that rewrites a declared path with exactly its baseline bytes still delivered,
    when the row's active invocation record shows the rewrite inside the CLI's own window."""
    rec = _run(tmp_path, [EVIDENCE])
    _write(tmp_path, EVIDENCE, "ok\n")
    family_credit.capture(tmp_path, RUN, "LR1")
    _invoke(tmp_path, [EVIDENCE], "ok\n", ended=None)
    row_returns.write(rec, {"LR1": _ok_return("LR1")})
    credited, why = family_credit.credit(tmp_path, RUN, [EVIDENCE], "")
    assert credited == {EVIDENCE} and EVIDENCE not in why


def test_an_identical_byte_record_without_state_observations_stays_withheld(tmp_path: Path) -> None:
    rec = _run(tmp_path, [EVIDENCE])
    _write(tmp_path, EVIDENCE, "ok\n")
    family_credit.capture(tmp_path, RUN, "LR1")
    _invoke(tmp_path, [EVIDENCE], "ok\n", ended=None, states=False)
    row_returns.write(rec, {"LR1": _ok_return("LR1")})
    credited, why = family_credit.credit(tmp_path, RUN, [EVIDENCE], "")
    assert credited == frozenset()
    assert "unchanged since the row started" in why[EVIDENCE]


def test_an_untouched_declared_path_with_an_ok_cli_record_stays_withheld(tmp_path: Path) -> None:
    """An unchanged file with NO in-window rewrite evidence still reads as not delivered."""
    rec = _run(tmp_path, [EVIDENCE])
    _write(tmp_path, EVIDENCE, "ok\n")
    family_credit.capture(tmp_path, RUN, "LR1")
    _invoke(tmp_path, [EVIDENCE], "", write=False, ended=None)
    row_returns.write(rec, {"LR1": _ok_return("LR1")})
    credited, why = family_credit.credit(tmp_path, RUN, [EVIDENCE], "")
    assert credited == frozenset()
    assert "unchanged since the row started" in why[EVIDENCE]


def test_a_newer_attempt_supersedes_an_earlier_identical_rewrite(tmp_path: Path) -> None:
    """A newer attempt cannot borrow a superseded attempt's evidence."""
    rec = _run(tmp_path, [EVIDENCE])
    _write(tmp_path, EVIDENCE, "ok\n")
    family_credit.capture(tmp_path, RUN, "LR1")
    _invoke(tmp_path, [EVIDENCE], "ok\n", stage="a", ended="2026-11-18T10:00:00Z")
    _invoke(tmp_path, [EVIDENCE], "", stage="b", write=False, ended=None)
    row_returns.write(rec, {"LR1": _ok_return("LR1")})
    credited, why = family_credit.credit(tmp_path, RUN, [EVIDENCE], "")
    assert credited == frozenset()
    assert "unchanged since the row started" in why[EVIDENCE]


def test_a_later_identical_rewrite_after_the_cli_exit_is_withheld(tmp_path: Path) -> None:
    rec = _run(tmp_path, [EVIDENCE])
    _write(tmp_path, EVIDENCE, "ok\n")
    family_credit.capture(tmp_path, RUN, "LR1")
    _invoke(tmp_path, [EVIDENCE], "ok\n", ended=None)
    _write(tmp_path, EVIDENCE, "ok\n")  # a peer rewrites the same bytes after the CLI exited
    row_returns.write(rec, {"LR1": _ok_return("LR1")})
    credited, why = family_credit.credit(tmp_path, RUN, [EVIDENCE], "")
    assert credited == frozenset()
    assert "unchanged since the row started" in why[EVIDENCE]


def test_a_path_the_stage_wrote_is_credited(tmp_path: Path) -> None:
    rec = _run(tmp_path, [EVIDENCE, OTHER])
    _write(tmp_path, OTHER, "v1\n")
    family_credit.capture(tmp_path, RUN, "LR1")
    _invoke(tmp_path, [EVIDENCE], "agy wrote this\n")
    row_returns.write(rec, {"LR1": _ok_return("LR1")})
    credited, _ = family_credit.credit(tmp_path, RUN, [EVIDENCE], "")
    assert credited == {EVIDENCE}


def test_a_runner_direct_edit_with_an_all_ok_reply_and_no_invocation_record_is_withheld(tmp_path: Path) -> None:
    rec = _run(tmp_path, [EVIDENCE])
    family_credit.capture(tmp_path, RUN, "LR1")
    _write(tmp_path, EVIDENCE, "the runner edited this itself\n")
    row_returns.write(rec, {"LR1": _ok_return("LR1")})
    credited, why = family_credit.credit(tmp_path, RUN, [EVIDENCE], "")
    assert credited == frozenset()
    assert why[EVIDENCE].startswith("family_authored:false") and "no CLI invocation record" in why[EVIDENCE]


def test_a_non_zero_cli_exit_is_withheld_and_names_the_exit(tmp_path: Path) -> None:
    rec = _run(tmp_path, [EVIDENCE])
    family_credit.capture(tmp_path, RUN, "LR1")
    _invoke(tmp_path, [EVIDENCE], "partial\n", exit_code=3)
    row_returns.write(rec, {"LR1": _ok_return("LR1")})
    credited, why = family_credit.credit(tmp_path, RUN, [EVIDENCE], "")
    assert credited == frozenset()
    assert why[EVIDENCE].startswith("family_authored:false") and "CLI exit 3" in why[EVIDENCE]


def test_a_path_unchanged_across_the_cli_process_is_withheld(tmp_path: Path) -> None:
    rec = _run(tmp_path, [EVIDENCE])
    family_credit.capture(tmp_path, RUN, "LR1")
    _write(tmp_path, EVIDENCE, "the runner edited this before the CLI ran\n")
    _invoke(tmp_path, [EVIDENCE], "", write=False)
    row_returns.write(rec, {"LR1": _ok_return("LR1")})
    credited, why = family_credit.credit(tmp_path, RUN, [EVIDENCE], "")
    assert credited == frozenset()
    assert why[EVIDENCE].startswith("family_authored:false") and "unchanged across the CLI process" in why[EVIDENCE]


def test_a_path_changed_after_the_cli_exited_is_withheld(tmp_path: Path) -> None:
    rec = _run(tmp_path, [EVIDENCE])
    family_credit.capture(tmp_path, RUN, "LR1")
    _invoke(tmp_path, [EVIDENCE], "agy wrote this\n")
    _write(tmp_path, EVIDENCE, "the runner then rewrote it\n")
    row_returns.write(rec, {"LR1": _ok_return("LR1")})
    credited, why = family_credit.credit(tmp_path, RUN, [EVIDENCE], "")
    assert credited == frozenset()
    assert why[EVIDENCE].startswith("family_authored:false") and "changed after the CLI exited" in why[EVIDENCE]


def test_the_latest_authoring_record_governs_across_stages(tmp_path: Path) -> None:
    rec = _run(tmp_path, [EVIDENCE])
    family_credit.capture(tmp_path, RUN, "LR1")
    _invoke(tmp_path, [EVIDENCE], "first stage\n", stage="a", ended="2026-11-18T10:00:00Z")
    _invoke(tmp_path, [EVIDENCE], "second stage\n", stage="b", ended="2026-11-18T10:05:00Z")
    row_returns.write(rec, {"LR1": _ok_return("LR1")})
    credited, _ = family_credit.credit(tmp_path, RUN, [EVIDENCE], "")
    assert credited == {EVIDENCE}


def test_a_foreign_edit_to_a_declared_path_the_stage_did_not_touch_is_withheld_and_named(tmp_path: Path) -> None:
    rec = _run(tmp_path, [EVIDENCE, OTHER])
    _write(tmp_path, OTHER, "a peer's edit, before the row started\n")
    family_credit.capture(tmp_path, RUN, "LR1")
    _invoke(tmp_path, [EVIDENCE], "agy wrote this\n")
    row_returns.write(rec, {"LR1": _ok_return("LR1")})
    credited, why = family_credit.credit(tmp_path, RUN, [EVIDENCE, OTHER], "")
    assert credited == {EVIDENCE}
    assert "LR1" in why[OTHER] and "unchanged since the row started" in why[OTHER]


def test_a_fresh_fire_credits_from_the_checkpoint_family_ok_trailer(tmp_path: Path) -> None:
    _run(tmp_path, [EVIDENCE])
    family_credit.capture(tmp_path, RUN, "LR1")
    _invoke(tmp_path, [EVIDENCE], "agy wrote this\n")
    message = f"checkpoint(wave 1): 1 rows — LR1\n\nCheckpoint-Plan: p.md\n{family_credit.FAMILY_OK_TRAILER}: LR1"
    credited, _ = family_credit.credit(tmp_path, RUN, [EVIDENCE], message)
    assert credited == {EVIDENCE}


@pytest.mark.parametrize("text", [
    _ok_return("LR1", ("FAILED", "OK")),
    _ok_return("LR1", ()),
    "BLOCKED: LR1 via agy FAILED",
    "DONE: LR1 via claude fallback after agy FAILED {}",
])
def test_no_all_ok_return_credits_nothing(tmp_path: Path, text: str) -> None:
    rec = _run(tmp_path, [EVIDENCE])
    family_credit.capture(tmp_path, RUN, "LR1")
    _write(tmp_path, EVIDENCE, "written\n")
    row_returns.write(rec, {"LR1": text})
    credited, _ = family_credit.credit(tmp_path, RUN, [EVIDENCE], "")
    assert credited == frozenset()


def test_no_row_start_snapshot_credits_nothing_and_says_so(tmp_path: Path) -> None:
    rec = _run(tmp_path, [EVIDENCE])
    _write(tmp_path, EVIDENCE, "written\n")
    row_returns.write(rec, {"LR1": _ok_return("LR1")})
    credited, why = family_credit.credit(tmp_path, RUN, [EVIDENCE], "")
    assert credited == frozenset()
    assert "no start snapshot" in why[EVIDENCE]


def test_a_non_family_row_is_never_credited(tmp_path: Path) -> None:
    rec = _run(tmp_path, [EVIDENCE])
    family_credit.capture(tmp_path, RUN, "X1")
    _write(tmp_path, OTHER, "written\n")
    row_returns.write(rec, {"X1": _ok_return("X1")})
    credited, _ = family_credit.credit(tmp_path, RUN, [OTHER], "")
    assert credited == frozenset()


def test_checkpoint_own_blobs_names_the_unchanged_declared_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The checkpoint carries the family credit's reason, not the generic no-print one."""
    from coordinator_core.ops.dispatch_emit import own_hunk_stage, run_credit, run_write_prints

    class _Diff:
        hunks = ["h"]
        head_bytes = b""

    monkeypatch.setattr(own_hunk_stage, "read_diff_each", lambda root, paths: ({p: _Diff() for p in paths}, {}))
    monkeypatch.setattr(run_write_prints, "read", lambda root, run_id: {})
    monkeypatch.setattr(run_credit, "credited_writes", lambda root, run_id: frozenset())
    monkeypatch.setattr(family_credit, "credit", lambda root, run_id, paths, message: (frozenset(), {OTHER: "named by family credit"}))
    why: dict = {}
    _, withheld = checkpoint_hunks.checkpoint_own_blobs(tmp_path, RUN, [OTHER], "", why)
    assert withheld == [OTHER] and why[OTHER] == "family-stage failure: named by family credit"

    reason = family_credit.AUTHORED_FALSE + ": unchanged across the CLI process"
    monkeypatch.setattr(family_credit, "credit", lambda root, run_id, paths, message: (frozenset(), {OTHER: reason}))
    why = {}
    checkpoint_hunks.checkpoint_own_blobs(tmp_path, RUN, [OTHER], "", why)
    assert why[OTHER] == reason
    monkeypatch.setattr(family_credit, "credit", lambda root, run_id, paths, message: (frozenset(), {}))
    why = {}
    checkpoint_hunks.checkpoint_own_blobs(tmp_path, RUN, [OTHER], "", why)
    assert why[OTHER] == checkpoint_hunks.NO_PRINT_REASON
