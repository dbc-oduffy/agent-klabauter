"""A lost or foreign overlay claim, before a spawn or after any pytest exit, never reads as green or red: it is typed infrastructure and named; a real failing test stays red with its id."""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

from coordinator_core import run_scratch
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.interpreter_pin import SOURCE_KEY, TargetedPython
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import (
    READER,
    _HELPER,
    _IMPORTER,
    _importer_repo,
    _isolated_system_temp,  # noqa: F401
    _repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]


@pytest.fixture(autouse=True)
def _scratch_root(tmp_path, monkeypatch):
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", str(tmp_path / "scratch-root"))
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_BUILD_ROOT", str(tmp_path / "build-root"))


def _watch_claim(monkeypatch, tamper):
    """`_claim_run_dirs` hands back the real claim after `tamper(holder)`; returns the launches seen."""
    real = cov._claim_run_dirs
    seen: dict = {"holders": [], "launched": []}

    def claim(root, slug):
        holder, basetemp, tmp = real(root, slug)
        seen["holders"].append(holder)
        tamper(holder)
        return holder, basetemp, tmp

    monkeypatch.setattr(cov, "_claim_run_dirs", claim)
    return seen


def _spy_launch(monkeypatch, seen, after=None):
    real = cov._run_pytest_retrying

    def run(argv, dest, env):
        seen["launched"].append(argv)
        if after is not None:
            return after(argv, dest, env)
        return real(argv, dest, env)

    monkeypatch.setattr(cov, "_run_pytest_retrying", run)


def _declared_pin(monkeypatch):
    """A repo that declares its interpreter: a no-summary pytest exit is then a verdict, not a repo-guard exit."""
    import sys

    monkeypatch.setattr(cov, "resolve_test_runner_python", lambda root: TargetedPython(sys.executable, SOURCE_KEY, None))


def _candidate(root):
    return _git(root, "rev-parse", "HEAD").strip()


def test_parent_deleted_before_launch_is_recreated_and_pytest_launched(tmp_path, monkeypatch):
    root, _ = _repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: shutil.rmtree(holder))
    _spy_launch(monkeypatch, seen)

    out = cov.verify(root, "run1", _candidate(root), [READER])

    assert out.cause != cov.CLAIM_LOST_CAUSE, out
    assert len(seen["launched"]) >= 1
    assert not seen["holders"][0].exists()


def test_parent_deleted_during_both_pytest_runs_is_claim_lost_naming_path(tmp_path, monkeypatch):
    root, _ = _repo(tmp_path)
    _declared_pin(monkeypatch)
    seen = _watch_claim(monkeypatch, lambda holder: None)

    def lose(argv, dest, env):
        shutil.rmtree(seen["holders"][-1])
        text = f"INTERNALERROR> OSError: [WinError 3] The system cannot find the path specified: '{seen['holders'][-1]}'\n"
        return subprocess.CompletedProcess(argv, 1, "", text)

    _spy_launch(monkeypatch, seen, after=lose)

    out = cov.verify(root, "run1", _candidate(root), [READER])

    assert out.verdict == "inconclusive" and out.cause == cov.CLAIM_LOST_CAUSE, out
    assert out.failing == () and len(seen["launched"]) == 2
    assert out.detail.startswith("infrastructure: claim_lost:") and str(seen["holders"][0]) in out.detail


def test_foreign_holder_mark_refused_not_recreated(tmp_path, monkeypatch):
    root, _ = _repo(tmp_path)

    def foreign(holder):
        mark = run_scratch.read_mark(holder)
        run_scratch._write_mark(holder, {**mark, "pid": os.getppid(), "procStart": "someone-else"})

    seen = _watch_claim(monkeypatch, foreign)
    _spy_launch(monkeypatch, seen)

    out = cov.verify(root, "run1", _candidate(root), [READER])

    holder = seen["holders"][0]
    assert out.verdict == "inconclusive" and out.cause == cov.CLAIM_LOST_CAUSE, out
    assert "held by pid" in out.detail
    assert seen["launched"] == []
    assert holder.is_dir() and run_scratch.read_mark(holder)["pid"] == os.getppid()


def test_real_failing_test_is_red_with_failed_id(tmp_path):
    root, _ = _repo(tmp_path, data="broken\n")

    out = cov.verify(root, "run1", _candidate(root), [READER])

    assert out.verdict == "red" and out.cause == "", out
    assert out.failing == (f"{READER}::test_reads_data",)


def test_red_without_failed_id_is_infrastructure(tmp_path, monkeypatch):
    root, _ = _repo(tmp_path)
    _declared_pin(monkeypatch)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    _spy_launch(monkeypatch, seen, after=lambda argv, dest, env: subprocess.CompletedProcess(argv, 1, "", "pytest: no summary\n"))

    out = cov.verify(root, "run1", _candidate(root), [READER])

    assert out.verdict == "red" and out.cause == cov.ZERO_RUN_TEST_INFRA and out.failing == (), out
    assert "infrastructure" in out.detail


def test_summaryless_or_oserror_shard_is_infrastructure_naming_error(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    _declared_pin(monkeypatch)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    real = cov._run_pytest_retrying

    def run(argv, dest, env):
        if _IMPORTER in argv:
            raise OSError("[WinError 3] The system cannot find the path specified")
        return real(argv, dest, env)

    monkeypatch.setattr(cov, "_run_pytest_retrying", run)

    out = _verify_with_shard(root, head)

    assert out.verdict != "red", out
    assert "importer shard did not complete" in out.detail and "infrastructure" in out.detail and "WinError 3" in out.detail, out.detail


def test_every_claim_and_cleanup_records_a_bounded_identity(tmp_path):
    root, _ = _repo(tmp_path)

    cov.verify(root, "run1", _candidate(root), [READER])

    log = run_scratch.kind_dir_for(cov._repo_segment(root), cov.RUN_HOLDER_KIND).parent / f"{cov.RUN_HOLDER_KIND}.identity.jsonl"
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [r["action"] for r in rows if r["action"] in ("claim", "finish")] == ["claim", "finish"]
    assert all(r["pid"] == os.getpid() and r["path"] and r["at"] and "procStart" in r for r in rows)

    for n in range(run_scratch.IDENTITY_LOG_CAP + 25):
        run_scratch.append_identity(log, {"action": "claim", "path": f"p{n}"})
    assert len(log.read_text(encoding="utf-8").splitlines()) == run_scratch.IDENTITY_LOG_CAP


def _shard_then(monkeypatch, seen, tamper):
    """The importer shard runs for real (printing its pass summary), then `tamper(holder)` runs after it exits."""
    real = cov._run_pytest_retrying

    def run(argv, dest, env):
        done = real(argv, dest, env)
        if _IMPORTER in argv:
            tamper(seen["holders"][-1])
        return done

    monkeypatch.setattr(cov, "_run_pytest_retrying", run)


def _identity_rows(root):
    log = run_scratch.kind_dir_for(cov._repo_segment(root), cov.RUN_HOLDER_KIND).parent / f"{cov.RUN_HOLDER_KIND}.identity.jsonl"
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def _verify_with_shard(root, head):
    return cov.verify(root, "run1", head, [READER], touched=[_HELPER, READER])


def test_a_shard_that_exits_with_its_holder_intact_is_green_without_an_infrastructure_note(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    _shard_then(monkeypatch, seen, lambda holder: None)

    out = _verify_with_shard(root, head)

    assert out.verdict == "green", out
    assert "importer shard did not complete" not in out.detail, out.detail


def test_a_holder_gone_after_a_shard_that_printed_a_summary_is_typed_shard_infrastructure(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    _shard_then(monkeypatch, seen, shutil.rmtree)

    out = _verify_with_shard(root, head)

    assert "importer shard did not complete" in out.detail and "infrastructure" in out.detail, out.detail
    assert "claim parent missing" in out.detail and str(seen["holders"][0]) in out.detail, out.detail
    assert "1 file(s) unverified" in out.detail


def test_a_foreign_holder_mark_after_a_shard_that_printed_a_summary_is_typed_shard_infrastructure(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: None)

    def foreign(holder):
        mark = run_scratch.read_mark(holder)
        run_scratch._write_mark(holder, {**mark, "pid": os.getppid(), "procStart": "someone-else"})

    _shard_then(monkeypatch, seen, foreign)

    out = _verify_with_shard(root, head)

    assert "importer shard did not complete" in out.detail and "held by pid" in out.detail, out.detail


def test_the_holder_mark_is_recorded_before_each_spawn_and_cleanup_carries_run_pid_birth_and_call_site(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    _shard_then(monkeypatch, seen, lambda holder: None)

    _verify_with_shard(root, head)

    rows = _identity_rows(root)
    spawns = [r for r in rows if r["action"] == "spawn_mark"]
    assert [r["site"] for r in spawns] == ["seeds_spawn", "shard_spawn"]
    assert all(r["runId"] == "run1" and r["holder_pid"] == os.getpid() and r["holder_start"] == r["procStart"] for r in spawns)
    finish = [r for r in rows if r["action"] == "finish"]
    assert finish and all(r["runId"] == "run1" and r["site"] == "verify" and r["pid"] == os.getpid() and "procStart" in r for r in finish)


def _seeds_then(monkeypatch, seen, tamper):
    """The seeds run for real (printing its pass summary), then `tamper(holder)` runs after it exits."""
    real = cov._run_pytest_retrying

    def run(argv, dest, env):
        done = real(argv, dest, env)
        tamper(seen["holders"][-1])
        return done

    monkeypatch.setattr(cov, "_run_pytest_retrying", run)


def test_a_holder_gone_after_seeds_printed_a_green_summary_is_claim_lost_not_green(tmp_path, monkeypatch):
    root, _ = _repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    _seeds_then(monkeypatch, seen, shutil.rmtree)

    out = cov.verify(root, "run1", _candidate(root), [READER])

    assert out.verdict == "inconclusive" and out.cause == cov.CLAIM_LOST_CAUSE, out
    assert "infrastructure" in out.detail and "claim parent missing" in out.detail and str(seen["holders"][0]) in out.detail


def test_a_holder_rewritten_to_a_foreign_scheme_after_seeds_exit_is_claim_lost_not_green(tmp_path, monkeypatch):
    root, _ = _repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: None)

    def foreign(holder):
        mark = run_scratch.read_mark(holder)
        run_scratch._write_mark(holder, {**mark, "procStartScheme": "foreign-scheme"})

    _seeds_then(monkeypatch, seen, foreign)

    out = cov.verify(root, "run1", _candidate(root), [READER])

    assert out.verdict == "inconclusive" and out.cause == cov.CLAIM_LOST_CAUSE, out
    assert "procStartScheme" in out.detail and "held by pid" in out.detail


def test_a_seeds_gap_after_a_passing_summary_stops_the_shard_from_spawning(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    _seeds_then(monkeypatch, seen, shutil.rmtree)
    _spy_launch(monkeypatch, seen, after=cov._run_pytest_retrying)

    out = _verify_with_shard(root, head)

    assert out.cause == cov.CLAIM_LOST_CAUSE, out
    assert not any(_IMPORTER in argv for argv in seen["launched"])


def test_the_spawn_mark_is_returned_with_pid_start_and_scheme_and_logged(tmp_path):
    root, _ = _repo(tmp_path)
    holder = tmp_path / "holder"
    holder.mkdir()
    run_scratch._write_mark(holder, {"pid": os.getpid(), "procStart": "tok", "procStartScheme": run_scratch.proc_start_scheme()})

    recorded = cov._record_holder_mark(root, holder, "runX", "seeds_spawn")

    assert recorded == {"pid": os.getpid(), "procStart": "tok", "procStartScheme": run_scratch.proc_start_scheme()}
    row = _identity_rows(root)[-1]
    assert row["action"] == "spawn_mark" and row["runId"] == "runX" and row["site"] == "seeds_spawn"
    assert row["holder_pid"] == os.getpid() and row["holder_start"] == "tok" and row["holder_scheme"] == run_scratch.proc_start_scheme()


def test_post_exit_gap_names_absent_holder_and_each_field_mismatch_and_passes_an_intact_one(tmp_path):
    holder = tmp_path / "holder"
    holder.mkdir()
    recorded = {"pid": os.getpid(), "procStart": "tok", "procStartScheme": "posix-ns"}
    run_scratch._write_mark(holder, dict(recorded))

    assert cov._post_exit_gap(holder, recorded) == ""
    for field_name, value in (("pid", os.getppid()), ("procStart", "other"), ("procStartScheme", "win-filetime")):
        run_scratch._write_mark(holder, {**recorded, field_name: value})
        gap = cov._post_exit_gap(holder, recorded)
        assert field_name in gap and "held by pid" in gap, gap
    (holder / run_scratch.MARK_FILE).unlink()
    assert "no holder mark" in cov._post_exit_gap(holder, recorded)
    shutil.rmtree(holder)
    assert "claim parent missing" in cov._post_exit_gap(holder, recorded)


def test_the_pytest_child_env_pins_scratch_and_build_roots_at_one_path_under_the_run_tmp(tmp_path):
    env = cov._pytest_env(tmp_path / "tmp", tmp_path / "dest", ["x_test.py"])

    for kind, pin in ((run_scratch.SCRATCH, run_scratch.SCRATCH_PIN_ENV), (run_scratch.BUILD, run_scratch.BUILD_PIN_ENV)):
        want = str(tmp_path / "tmp" / "child-scratch" / kind)
        assert env[pin] == want and env[run_scratch.root_env_name(kind)] == want


RUN = "warp-2026-11-12-lost-abc123"
_PEER = {"t/data.txt": {"owner": "run-peer", "lines": "1", "split": False}}
_MAY_BELONG = "the red may belong to"


def _main_with_peer_hunks(root, head, paths):
    """`main` at default arguments over a measured-rev record carrying an unsplit peer hunk; `(exit, verdict file)`."""
    record = cov.measured_rev_record_path(root, RUN)
    record.parent.mkdir(parents=True, exist_ok=True)
    measured = {"sha": head, "base_sha": head, "paths": paths, "blobs": {}, "peer_hunks": _PEER}
    record.write_text(json.dumps(measured), encoding="utf-8")
    code = cov.main(["--run-id", RUN, "--repo-root", str(root)])
    return code, json.loads(cov.verdict_path(root, RUN).read_text(encoding="utf-8"))


def _losing(monkeypatch, seen, *, when):
    """Each launch runs for real; the current holder is removed after those `when(argv, n)` selects."""
    real = cov._run_pytest_retrying

    def run(argv, dest, env):
        seen["launched"].append(argv)
        done = real(argv, dest, env)
        if when(argv, len(seen["launched"])):
            shutil.rmtree(seen["holders"][-1])
        return done

    monkeypatch.setattr(cov, "_run_pytest_retrying", run)


def _assert_claim_lost_leads(body):
    assert body["verdict"] == "inconclusive" and body["zero_run_cause"] == cov.CLAIM_LOST_CAUSE, body
    assert body["detail"].startswith("infrastructure: claim_lost:") and _MAY_BELONG not in body["detail"], body["detail"]
    assert "run-peer" in body["detail"], body["detail"]


def test_a_holder_lost_during_the_first_run_only_is_re_run_and_the_second_run_decides(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    _losing(monkeypatch, seen, when=lambda argv, n: n == 1)

    code, body = _main_with_peer_hunks(root, head, [READER])

    assert code == 0 and body["verdict"] == "green", body
    assert len(seen["launched"]) == 2 and len(seen["holders"]) == 2
    assert [r["action"] for r in _identity_rows(root)].count("post_exit_gap") == 1


def test_a_holder_lost_during_both_runs_leads_with_claim_lost_over_the_peer_facts(tmp_path, monkeypatch):
    root, head = _repo(tmp_path, data="broken\n")
    seen = _watch_claim(monkeypatch, lambda holder: None)
    _losing(monkeypatch, seen, when=lambda argv, n: True)

    code, body = _main_with_peer_hunks(root, head, [READER])

    assert code == 2 and len(seen["launched"]) == 2, seen["launched"]
    _assert_claim_lost_leads(body)
    assert "lost again on the retry" in body["detail"]
    assert [r["action"] for r in _identity_rows(root)].count("post_exit_gap") == 2


def test_a_genuine_red_with_intact_holders_keeps_the_peer_text(tmp_path, monkeypatch):
    root, head = _repo(tmp_path, data="broken\n")
    seen = _watch_claim(monkeypatch, lambda holder: None)
    _losing(monkeypatch, seen, when=lambda argv, n: False)

    code, body = _main_with_peer_hunks(root, head, [READER])

    assert code == 2 and body["verdict"] == "inconclusive" and len(seen["launched"]) == 1, body
    assert _MAY_BELONG in body["detail"] and "zero_run_cause" not in body, body


def test_a_shard_holder_lost_during_both_shard_runs_is_claim_lost_naming_the_unverified_files(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    _losing(monkeypatch, seen, when=lambda argv, n: _IMPORTER in argv)

    code, body = _main_with_peer_hunks(root, head, [_HELPER, READER])

    assert code == 2 and sum(_IMPORTER in argv for argv in seen["launched"]) == 2, seen["launched"]
    _assert_claim_lost_leads(body)
    assert f"1 file(s) unverified: {_IMPORTER}" in body["detail"], body["detail"]


def _lose_then_stall(monkeypatch, seen):
    def stall(argv, dest, env):
        seen["launched"].append(argv)
        shutil.rmtree(seen["holders"][-1])
        raise cov.PytestStalled(argv, 1.0, 1.0, "t/test_reader.py", b"")

    monkeypatch.setattr(cov, "_run_pytest_retrying", stall)


def test_a_lost_holder_that_stalls_twice_is_claim_lost_not_a_timeout(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    _lose_then_stall(monkeypatch, seen)

    code, body = _main_with_peer_hunks(root, head, [READER])

    assert code == 2 and len(seen["launched"]) == 2 and body["timed_out"] is False, body
    _assert_claim_lost_leads(body)


@pytest.mark.parametrize("stalls", [False, True])
def test_a_real_tree_run_whose_holder_is_lost_twice_is_claim_lost_never_none(tmp_path, monkeypatch, stalls):
    root, _ = _repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    if stalls:
        _lose_then_stall(monkeypatch, seen)
    else:
        _losing(monkeypatch, seen, when=lambda argv, n: True)

    out = cov._real_tree_verdict(root, "run1", [READER], None, "peer_mod", ())

    assert out is not None and out.verdict == "inconclusive" and out.cause == cov.CLAIM_LOST_CAUSE, out
    assert out.detail.startswith("infrastructure: claim_lost:") and len(seen["launched"]) == 2 == len(out.argv), out


def test_a_shard_that_loses_its_holder_and_stalls_twice_is_claim_lost(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    real = cov._run_pytest_retrying

    def run(argv, dest, env):
        seen["launched"].append(argv)
        if _IMPORTER not in argv:
            return real(argv, dest, env)
        shutil.rmtree(seen["holders"][-1])
        raise cov.PytestStalled(argv, 1.0, 1.0, _IMPORTER, b"")

    monkeypatch.setattr(cov, "_run_pytest_retrying", run)

    code, body = _main_with_peer_hunks(root, head, [_HELPER, READER])

    assert code == 2 and sum(_IMPORTER in argv for argv in seen["launched"]) == 2, seen["launched"]
    _assert_claim_lost_leads(body)
    assert f"1 file(s) unverified: {_IMPORTER}" in body["detail"] and body["timed_out"] is False, body["detail"]


def test_a_setup_infra_red_keeps_its_verdict_and_leads_over_unsplit_peer_hunks():
    red = cov.OverlayVerdict("red", "no test ran; setup failed", (READER,), cause=cov.ZERO_RUN_TEST_INFRA)

    out = cov.name_peer_owners(red, {"peer_hunks": _PEER})

    assert out.verdict == "red" and out.cause == cov.ZERO_RUN_TEST_INFRA, out
    assert out.detail.startswith(red.detail) and "run-peer" in out.detail and _MAY_BELONG not in out.detail, out.detail
