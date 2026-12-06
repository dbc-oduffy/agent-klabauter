from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from coordinator_core.ops.dispatch_emit import family_invoke_record as fir
from coordinator_core.ops.dispatch_emit import stage_family as sf
from coordinator_core.ops.dispatch_emit import write_baseline
from coordinator_core.ops.dispatch_emit.write_baseline import blob_sha


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _receipt(root: Path, rel: str, *, rewrite: bool = True, started: float | None = None,
             ended: float | None = None, action: dict | None = None) -> dict:
    """A family-shaped receipt around one real attempt: observe, optionally rewrite `rel` with its
    own bytes, observe again. Timestamps bracket the attempt; the CLI process is the action."""
    pre = fir.observe(root, [rel])
    started = time.time() if started is None else started
    if rewrite:
        (root / rel).write_text((root / rel).read_text(encoding="utf-8"), encoding="utf-8")
    ended = time.time() if ended is None else ended
    post = fir.observe(root, [rel])
    return {
        "attempt": "write", "path": rel, "action": action if action is not None else {"exit_code": 0},
        "started_at": _iso(started), "ended_at": _iso(ended), "pre": pre[rel], "post": post[rel],
    }


def test_witness_credits_an_in_window_identical_byte_rewrite(tmp_path: Path):
    (tmp_path / "a.txt").write_text("ok", encoding="utf-8")
    wit, why = fir.witness(tmp_path, "r1", "C1", _receipt(tmp_path, "a.txt"))
    assert wit is not None and why == ""
    assert wit["run_id"] == "r1" and wit["row"] == "C1" and wit["attempt"] == "write"
    assert wit["path"] == "a.txt" and wit["fingerprint"] == blob_sha(b"ok")
    assert wit["identity"]["mtime_ns"] == fir.identity(tmp_path, "a.txt")["mtime_ns"]
    assert wit["action"] == {"exit_code": 0}


def test_witness_credits_a_created_path_and_treats_birth_as_optional(tmp_path: Path):
    started = time.time()
    (tmp_path / "new.txt").write_text("fresh", encoding="utf-8")
    pre = {"new.txt": {"fingerprint": None, "identity": None}}
    post = fir.observe(tmp_path, ["new.txt"])
    post["new.txt"]["identity"]["birth"] = None  # a platform without birth time
    rec = {"attempt": "write", "path": "new.txt", "action": {"exit_code": 0},
           "started_at": _iso(started), "ended_at": _iso(time.time()),
           "pre": pre["new.txt"], "post": post["new.txt"]}
    wit, why = fir.witness(tmp_path, "r1", "C1", rec)
    assert wit is not None and why == ""


def test_witness_refuses_an_untouched_control_as_out_of_window(tmp_path: Path):
    (tmp_path / "a.txt").write_text("old", encoding="utf-8")
    pre = fir.observe(tmp_path, ["a.txt"])
    wit, why = fir.witness(tmp_path, "r1", "C1", {
        "attempt": "write", "path": "a.txt", "action": {"exit_code": 0},
        "started_at": _iso(time.time()), "ended_at": _iso(time.time() + 1),
        "pre": pre["a.txt"], "post": fir.observe(tmp_path, ["a.txt"])["a.txt"],
    })
    assert wit is None and why == fir.OUT_OF_WINDOW


def test_witness_refuses_a_failed_action(tmp_path: Path):
    (tmp_path / "a.txt").write_text("ok", encoding="utf-8")
    wit, why = fir.witness(tmp_path, "r1", "C1", _receipt(tmp_path, "a.txt", action={"exit_code": 3}))
    assert wit is None and why == fir.FAILED_ACTION
    wit, why = fir.witness(
        tmp_path, "r1", "C1",
        _receipt(tmp_path, "a.txt", action={"tool": "file_system.write_file", "path": "a.txt", "ok": False}),
    )
    assert wit is None and why == fir.FAILED_ACTION


def test_witness_credits_the_native_write_tool_action_shape(tmp_path: Path):
    (tmp_path / "a.txt").write_text("ok", encoding="utf-8")
    action = {"toolName": "file_system.write_file", "path": "a.txt", "content": "ok"}
    wit, why = fir.witness(tmp_path, "r1", "C1", _receipt(tmp_path, "a.txt", action=action))
    assert wit is not None and why == "" and wit["action"] == action


def test_witness_refuses_an_action_bound_to_a_different_path(tmp_path: Path):
    (tmp_path / "a.txt").write_text("ok", encoding="utf-8")
    wit, why = fir.witness(
        tmp_path, "r1", "C1",
        _receipt(tmp_path, "a.txt", action={"tool": "file_system.write_file", "path": "other.txt"}),
    )
    assert wit is None and why == fir.MISMATCHED_ACTION


def test_witness_refuses_an_escaping_symlink(tmp_path: Path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (outside / "escape.txt").write_text("ok", encoding="utf-8")
    (tmp_path / "link").symlink_to(outside / "escape.txt")
    pre = fir.observe(tmp_path, ["link"])
    (outside / "escape.txt").write_text("ok", encoding="utf-8")
    post = fir.observe(tmp_path, ["link"])
    wit, why = fir.witness(tmp_path, "r1", "C1", {
        "attempt": "write", "path": "link", "action": {"exit_code": 0},
        "started_at": _iso(time.time() - 1), "ended_at": _iso(time.time()),
        "pre": pre["link"], "post": post["link"],
    })
    assert wit is None and why.startswith(fir.UNPROVEN_PATH)


def test_witness_refuses_a_superseded_attempt(tmp_path: Path):
    (tmp_path / "a.txt").write_text("ok", encoding="utf-8")
    wit, why = fir.witness(tmp_path, "r1", "C1", _receipt(tmp_path, "a.txt"), active_attempt="review")
    assert wit is None and why.startswith(fir.SUPERSEDED_ATTEMPT)


def test_witness_refuses_a_later_identical_replacement(tmp_path: Path):
    (tmp_path / "a.txt").write_text("ok", encoding="utf-8")
    rec = _receipt(tmp_path, "a.txt")
    (tmp_path / "a.txt").write_text("ok", encoding="utf-8")  # a peer rewrites the same bytes later
    wit, why = fir.witness(tmp_path, "r1", "C1", rec)
    assert wit is None and why == fir.CURRENT_MOVED


def test_witness_refuses_touch_only_evidence_a_coarse_clock_cannot_separate(tmp_path: Path):
    (tmp_path / "a.txt").write_text("ok", encoding="utf-8")
    obs = fir.observe(tmp_path, ["a.txt"])["a.txt"]
    at = time.time()
    wit, why = fir.witness(tmp_path, "r1", "C1", {
        "attempt": "write", "path": "a.txt", "action": {"exit_code": 0},
        # the rewrite happened in-window but the coarse clock left mtime and inode unchanged
        "started_at": _iso(at - 10), "ended_at": _iso(at + 10), "pre": dict(obs), "post": dict(obs),
    })
    assert wit is None and why == fir.NO_OBSERVABLE_CHANGE


def test_witness_pins_the_window_edges(tmp_path: Path):
    (tmp_path / "a.txt").write_text("ok", encoding="utf-8")
    rec = _receipt(tmp_path, "a.txt")
    mtime = rec["post"]["identity"]["mtime_ns"] / 1e9
    rec["started_at"], rec["ended_at"] = _iso(mtime - 0.001), _iso(mtime + 1)
    wit, why = fir.witness(tmp_path, "r1", "C1", rec)
    assert wit is not None, why
    rec["started_at"], rec["ended_at"] = _iso(mtime + 0.001), _iso(mtime + 1)
    wit, why = fir.witness(tmp_path, "r1", "C1", rec)
    assert wit is None and why == fir.OUT_OF_WINDOW
    rec["started_at"], rec["ended_at"] = _iso(mtime - 60), _iso(mtime - 0.001)
    wit, why = fir.witness(tmp_path, "r1", "C1", rec)
    assert wit is None and why == fir.OUT_OF_WINDOW


def test_witness_refuses_missing_and_malformed_receipts(tmp_path: Path):
    (tmp_path / "a.txt").write_text("ok", encoding="utf-8")
    rec = _receipt(tmp_path, "a.txt")
    wit, why = fir.witness(tmp_path, "r1", "C1", None)
    assert wit is None and why == fir.MISSING_RECEIPT
    wit, why = fir.witness(tmp_path, "r1", "C1", {})
    assert wit is None and why == f"{fir.MISSING_RECEIPT}: attempt"
    for key in ("action", "started_at", "ended_at", "pre", "post"):
        short = {k: v for k, v in rec.items() if k != key}
        wit, why = fir.witness(tmp_path, "r1", "C1", short)
        assert wit is None and why == f"{fir.MISSING_RECEIPT}: {key}", key
    short = dict(rec, post={"fingerprint": rec["post"]["fingerprint"], "identity": None})
    wit, why = fir.witness(tmp_path, "r1", "C1", short)
    assert wit is None and why == f"{fir.MISSING_RECEIPT}: post observation"
    wit, why = fir.witness(tmp_path, "r1", "C1", dict(rec, action="wrote it"))
    assert wit is None and why == f"{fir.MISSING_RECEIPT}: action"
    wit, why = fir.witness(tmp_path, "r1", "C1", dict(rec, action={"tool": "file_system.write_file"}))
    assert wit is None and why == fir.MISMATCHED_ACTION


def test_witness_uses_the_records_own_capture_for_the_family_route(tmp_path: Path):
    (tmp_path / "a.txt").write_text("ok", encoding="utf-8")
    started = _iso(time.time() - 1)
    pre_state = fir.observe(tmp_path, ["a.txt"])
    (tmp_path / "a.txt").write_text("ok", encoding="utf-8")
    post_state = fir.observe(tmp_path, ["a.txt"])
    record = {"stage": "write", "exit_code": 0, "started_at": started, "ended_at": _iso(time.time()),
              fir.PRE_STATE_KEY: pre_state, fir.POST_STATE_KEY: post_state}
    wit, why = fir.witness(tmp_path, "r1", "C1", fir.receipt(record, "a.txt"), active_attempt="write")
    assert wit is not None and why == ""
    assert fir.witnessed_paths(tmp_path, "r1", "C1", record, ["a.txt"]) == frozenset({"a.txt"})
    # a pre-change record without state observations verifies nothing
    old = {k: v for k, v in record.items() if k not in (fir.PRE_STATE_KEY, fir.POST_STATE_KEY)}
    wit, why = fir.witness(tmp_path, "r1", "C1", fir.receipt(old, "a.txt"), active_attempt="write")
    assert wit is None and why == f"{fir.MISSING_RECEIPT}: pre"


def test_the_invoker_credits_an_identical_byte_rewrite_from_its_own_capture(tmp_path: Path):
    from coordinator_core.ops.dispatch_emit import family_invoke

    (tmp_path / "brief.md").write_text("do it", encoding="utf-8")
    (tmp_path / "a.txt").write_text("same", encoding="utf-8")

    def runner(prompt, *, backend, repo_root, artifact_dir, parent_session_id=None, on_spawn=None):
        artifact_dir.mkdir(parents=True, exist_ok=True)
        (artifact_dir / "stdout.jsonl").write_text('{"type":"thread.started","model":"m-1"}\n', encoding="utf-8")
        (repo_root / "a.txt").write_text("same", encoding="utf-8")  # identical bytes, new mtime
        return {"argv": ["cli"], "exit_code": 0, "error": None}

    out = family_invoke.invoke(tmp_path, "r1", "C1", "agy", "write", "brief.md", ["a.txt"], runner=runner)
    assert out["family_authored"] is True and out["verdict"] == "OK"
    record = fir.read(tmp_path, "r1", "C1")[0]
    assert set(fir.RECORD_KEYS) <= set(record)
    assert record[fir.PRE_STATE_KEY]["a.txt"]["fingerprint"] == blob_sha(b"same")
    assert (record[fir.PRE_STATE_KEY]["a.txt"]["identity"]["mtime_ns"]
            != record[fir.POST_STATE_KEY]["a.txt"]["identity"]["mtime_ns"])
    assert fir.witnessed_paths(tmp_path, "r1", "C1", record, ["a.txt"]) == frozenset({"a.txt"})


def test_the_invoker_still_blocks_an_unchanged_path_no_worker_wrote(tmp_path: Path):
    from coordinator_core.ops.dispatch_emit import family_invoke

    (tmp_path / "brief.md").write_text("do it", encoding="utf-8")
    (tmp_path / "a.txt").write_text("same", encoding="utf-8")

    def runner(prompt, *, backend, repo_root, artifact_dir, parent_session_id=None, on_spawn=None):
        artifact_dir.mkdir(parents=True, exist_ok=True)
        (artifact_dir / "stdout.jsonl").write_text('{"type":"thread.started","model":"m-1"}\n', encoding="utf-8")
        return {"argv": ["cli"], "exit_code": 0, "error": None}

    out = family_invoke.invoke(tmp_path, "r1", "C1", "agy", "write", "brief.md", ["a.txt"], runner=runner)
    assert out["family_authored"] is False and out["verdict"] == "BLOCKED"
    assert out["blocked_reason"] == fir.UNCHANGED_CAUSE


def _put(tmp_path, run, row, stage, rec):
    p = fir.record_path(tmp_path, run, row, stage)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rec), encoding="utf-8")
    return p


def test_contract_names():
    assert fir.INVOKE_MODULE == "coordinator_core.ops.dispatch_emit.family_invoke"
    assert sf.FAMILY_AUTHORED_KEY == "family_authored"
    assert sf.VENDOR_MODEL_KEY in fir.RECORD_KEYS
    assert fir.fingerprint is write_baseline.fingerprint


def test_paths_live_under_family_scratch_dir(tmp_path):
    d = tmp_path / sf.family_scratch_dir("C1", "r1")
    assert fir.record_path(tmp_path, "r1", "C1", "write") == d / "write.invocation.json"
    assert fir.raw_stdout_path(tmp_path, "r1", "C1", "write") == d / "write.raw.stdout"
    assert fir.raw_stderr_path(tmp_path, "r1", "C1", "write") == d / "write.raw.stderr"


def test_read_returns_every_stage_in_ended_at_order(tmp_path):
    _put(tmp_path, "r", "C1", "write", {"stage": "write", "ended_at": "2026-01-02T00:00:00Z"})
    _put(tmp_path, "r", "C1", "review", {"stage": "review", "ended_at": "2026-01-01T00:00:00Z"})
    (fir.record_path(tmp_path, "r", "C1", "junk")).write_text("{not json", encoding="utf-8")
    got = fir.read(tmp_path, "r", "C1")
    assert [r["stage"] for r in got] == ["review", "write"]


def test_read_absent_dir_is_empty(tmp_path):
    assert fir.read(tmp_path, "r", "nope") == []


def test_authored_paths_only_changed_on_exit_zero():
    rec = {"exit_code": 0, "pre": {"a": "1", "b": "2", "c": None}, "post": {"a": "1", "b": "3", "c": "9"}}
    assert fir.authored_paths(rec) == frozenset({"b", "c"})


def test_authored_paths_refuses_nonzero_and_malformed():
    base = {"pre": {"a": "1"}, "post": {"a": "2"}}
    assert fir.authored_paths({**base, "exit_code": 1}) == frozenset()
    assert fir.authored_paths({**base}) == frozenset()
    assert fir.authored_paths({"exit_code": 0, "pre": None, "post": {"a": "2"}}) == frozenset()
    assert fir.authored_paths(None) == frozenset()
