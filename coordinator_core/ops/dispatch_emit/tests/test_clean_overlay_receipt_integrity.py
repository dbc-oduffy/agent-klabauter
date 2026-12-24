"""An overlay verdict names what it could not measure: a run-owned file gone from the tree, a verdict older than a run write, an empty argv, zero collected tests and a timed-out run's partial counts are never a counted verdict."""
from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import test_count_citation as tcc
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _write
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import _isolated_system_temp, _repo  # noqa: F401

RUN = "runReceipt"
MODULE = "t/own_gone_module.py"
OWN = "t/own_written.py"


def _declare(root, *paths):
    manifest = cov.measured_rev_record_path(root, RUN).with_name("manifest.json")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"review_declared_paths": list(paths)}), encoding="utf-8")


def _measured(head):
    return {"sha": head, "base_sha": head, "blobs": {}}


@pytest.mark.spawns_process
def test_a_run_owned_file_gone_from_the_tree_is_own_delta_missing_infrastructure(tmp_path):
    root, head = _repo(tmp_path)
    _declare(root, MODULE)

    out = cov.verify(root, RUN, head, ["t/test_reader.py"])

    assert out.verdict == "inconclusive" and out.cause == tcc.CAUSE_OWN_DELTA_MISSING, out
    assert out.detail.startswith("own_delta_missing: ") and MODULE in out.detail, out
    assert out.argv == ()


@pytest.mark.spawns_process
def test_a_run_owned_file_present_in_the_tree_is_not_own_delta_missing(tmp_path):
    root, head = _repo(tmp_path)
    _write(root, OWN, "VALUE = 1\n")
    _declare(root, OWN)

    assert cov.own_paths_missing(root, root, RUN) == []
    _write(root, "t/test_ok.py", "def test_ok():\n    assert True\n")
    assert cov.verify(root, RUN, head, ["t/test_ok.py"]).cause != tcc.CAUSE_OWN_DELTA_MISSING


def test_a_stored_own_delta_missing_verdict_is_never_a_counted_one(tmp_path):
    measured = _measured("a" * 40)
    cov.write_verdict(
        tmp_path, RUN, measured,
        cov.OverlayVerdict("inconclusive", "own_delta_missing: x", ("t/x.py",), cause=tcc.CAUSE_OWN_DELTA_MISSING),
    )
    got = cov.check_verdict(tmp_path, RUN, measured)
    assert got.verdict == "inconclusive" and got.cause == tcc.CAUSE_OWN_DELTA_MISSING

    cov.write_verdict(
        tmp_path, RUN, measured,
        cov.OverlayVerdict("green", "ok", ("t/x.py",), argv=("pytest t/x.py",), cause=tcc.CAUSE_OWN_DELTA_MISSING),
    )
    assert cov.check_verdict(tmp_path, RUN, measured).verdict == "missing"


def test_a_verdict_older_than_a_run_write_is_stale_and_a_fresh_one_is_kept(tmp_path):
    _write(tmp_path, OWN, "VALUE = 1\n")
    _declare(tmp_path, OWN)
    measured = _measured("a" * 40)
    green = cov.OverlayVerdict("green", "ok", ("t/x.py",), argv=("pytest t/x.py",))

    cov.write_verdict(tmp_path, RUN, measured, green, measured_at=cov.utc_stamp())
    assert cov.check_verdict(tmp_path, RUN, measured).verdict == "green"

    later = time.time() + 60
    os.utime(tmp_path / OWN, (later, later))
    stale = cov.check_verdict(tmp_path, RUN, measured)
    assert stale.verdict == "mismatch", stale
    assert stale.detail == f"stale: {OWN} written after measured_at", stale
    assert stale.seeds == ("t/x.py",)


def test_a_keyed_verdict_without_measured_at_is_stale(tmp_path):
    measured = _measured("a" * 40)
    path = cov.write_verdict(tmp_path, RUN, measured, cov.OverlayVerdict("green", "ok", ("t/x.py",), argv=("p",)))
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["measured_at"]
    path.write_text(json.dumps(data), encoding="utf-8")

    got = cov.check_verdict(tmp_path, RUN, measured)

    assert got.verdict == "mismatch" and got.detail.startswith("stale: "), got


def test_a_stored_green_with_an_empty_argv_is_missing_not_green(tmp_path):
    measured = _measured("a" * 40)
    cov.write_verdict(tmp_path, RUN, measured, cov.OverlayVerdict("green", "ok", ("t/x.py",)))

    got = cov.check_verdict(tmp_path, RUN, measured)

    assert got.verdict == "missing" and got.cause == tcc.CAUSE_EMPTY_ARGV, got


def test_a_green_over_no_seeds_keeps_its_empty_argv(tmp_path):
    measured = _measured("a" * 40)
    cov.write_verdict(tmp_path, RUN, measured, cov.OverlayVerdict("green", "every seed deleted", ()))

    assert cov.check_verdict(tmp_path, RUN, measured).verdict == "green"


@pytest.mark.spawns_process
def test_a_verify_that_launched_no_pytest_is_inconclusive_empty_argv(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)
    monkeypatch.setattr(cov, "_pytest_argv", lambda *a, **k: [])
    monkeypatch.setattr(cov, "_observe_launch", lambda *a, **k: None)
    monkeypatch.setattr(
        cov, "_run_pytest_retrying", lambda *a, **k: subprocess.CompletedProcess([], 0, "1 passed in 0.01s\n", ""),
    )

    out = cov.verify(root, RUN, head, ["t/test_reader.py"])

    assert out.verdict == "inconclusive" and out.cause == tcc.CAUSE_EMPTY_ARGV, out


@pytest.mark.spawns_process
def test_a_timed_out_verdict_records_the_partial_counts_in_its_summaries(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)

    def stalled(argv, *a, **k):
        raise cov.PytestStalled(argv, 120, 130, "3 test result(s) reported", b"..F\n")

    monkeypatch.setattr(cov, "_run_pytest_retrying", stalled)

    out = cov.verify(root, RUN, head, ["t/test_reader.py"])

    assert out.verdict == "inconclusive" and out.timed_out, out
    assert out.summaries == ("seeds: partial counts (timed out): 2 passed, 1 failed",), out
    measured = _measured(head)
    cov.write_verdict(root, RUN, measured, out)
    assert cov.check_verdict(root, RUN, measured).summaries == out.summaries


def test_partial_counts_names_a_run_that_printed_no_result():
    assert cov.partial_counts(b"") == "partial counts (timed out): no test result reported"
    assert cov.partial_counts("..\n.F [ 50%]\n") == "partial counts (timed out): 3 passed, 1 failed"


def _config_repo(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8")
    (tmp_path / "conftest.py").write_text('collect_ignore_glob = ["tests/deferred/*"]\ncollect_ignore = ["tests/skipped.py"]\n', encoding="utf-8")
    return tmp_path


def test_a_seed_the_repo_config_excludes_never_reaches_argv(tmp_path):
    root = _config_repo(tmp_path)
    seeds = ["tests/test_ok.py", "tests/deferred/test_judge.py", "tests/skipped.py", "eval/oracle/test_scorer.py", "tests/test_ok.py::test_a"]

    kept, excluded = cov.config_excluded_seeds(root, seeds)

    assert kept == ["tests/test_ok.py", "tests/test_ok.py::test_a"], kept
    assert excluded == ["tests/deferred/test_judge.py", "tests/skipped.py", "eval/oracle/test_scorer.py"], excluded


def test_a_repo_without_collection_config_keeps_every_seed(tmp_path):
    seeds = ["a/test_x.py", "b/test_y.py"]

    assert cov.config_excluded_seeds(tmp_path, seeds) == (seeds, [])


def test_a_landing_set_wholly_excluded_by_config_is_inconclusive_with_no_argv(tmp_path):
    root = _config_repo(tmp_path)

    out = cov.verify(root, RUN, "0" * 40, ["eval/oracle/test_scorer.py"])

    assert out.verdict == "inconclusive" and out.cause == tcc.CAUSE_EMPTY_ARGV and out.argv == (), out
    assert "eval/oracle/test_scorer.py" in out.detail


N7_RUN = "runJournalOnly"
N7_TEST = "t/test_journal_only_new.py"
N7_SRC = "def test_journal_only():\n    assert True\n"


def _journaled_new_test(tmp_path):
    from coordinator_core.ops.dispatch_emit import own_edit_journal
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    root, head = _repo(tmp_path)
    own_edit_journal.append(record_dir(root, N7_RUN), N7_TEST, "write", "", N7_SRC, run_id=N7_RUN, agent_id="exec")
    return root, head


@pytest.mark.spawns_process
def test_a_new_untracked_test_known_only_to_the_own_edits_journal_is_overlaid_and_run(tmp_path):
    root, head = _journaled_new_test(tmp_path)
    _write(root, N7_TEST, N7_SRC)

    out = cov.verify(root, N7_RUN, head, [N7_TEST], touched=[N7_TEST])

    assert out.verdict == "green", out
    assert N7_TEST in " ".join(out.argv) and out.cause != tcc.CAUSE_OWN_DELTA_MISSING, out


@pytest.mark.spawns_process
def test_the_same_journaled_test_absent_from_the_tree_is_own_delta_missing_never_a_pytest_exit_4_red(tmp_path):
    root, head = _journaled_new_test(tmp_path)

    out = cov.verify(root, N7_RUN, head, [N7_TEST], touched=[N7_TEST])

    assert out.verdict == "inconclusive" and out.cause == tcc.CAUSE_OWN_DELTA_MISSING, out
    assert N7_TEST in out.detail and out.argv == (), out


N9_RUN = "runTrackedOwn"
N9_MODULE = "t/n9_product.py"
N9_TEST = "t/test_n9_needs_edit.py"
N9_TEST_SRC = "from n9_product import FOLLOW_UP\n\n\ndef test_follow_up():\n    assert FOLLOW_UP == 'x'\n"


def _tracked_edit_world(tmp_path):
    from coordinator_core.ops.dispatch_emit import own_edit_journal, run_write_prints
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
    from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git

    root, _ = _repo(tmp_path)
    _write(root, N9_MODULE, "BASE = 1\n")
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "tracked")
    head = _git(root, "rev-parse", "HEAD").strip()
    edited = "BASE = 1\nFOLLOW_UP = 'x'\n"
    _write(root, N9_MODULE, edited)
    _write(root, N9_TEST, N9_TEST_SRC)
    own_edit_journal.append(record_dir(root, N9_RUN), N9_MODULE, "write", "", edited, run_id=N9_RUN, agent_id="exec")
    own_edit_journal.append(record_dir(root, N9_RUN), N9_TEST, "write", "", N9_TEST_SRC, run_id=N9_RUN, agent_id="exec")
    prints = record_dir(root, N9_RUN) / run_write_prints.PRINTS_FILE
    prints.parent.mkdir(parents=True, exist_ok=True)
    prints.write_text(json.dumps({N9_MODULE: blob_sha(edited.encode()), N9_TEST: blob_sha(N9_TEST_SRC.encode())}), encoding="utf-8")
    return root, head


@pytest.mark.spawns_process
def test_a_tracked_product_edit_and_its_new_test_both_reach_the_overlay_at_run_bytes(tmp_path):
    root, head = _tracked_edit_world(tmp_path)

    out = cov.verify(root, N9_RUN, head, [N9_TEST], touched=[N9_TEST])

    assert out.verdict == "green", out
    assert out.cause != tcc.CAUSE_OWN_DELTA_MISSING, out


def test_a_tracked_own_path_the_mirror_holds_at_head_bytes_is_own_delta_missing(tmp_path):
    root, _head = _tracked_edit_world(tmp_path)
    dest = tmp_path / "mirror"
    _write(dest, N9_MODULE, "BASE = 1\n")
    _write(dest, N9_TEST, N9_TEST_SRC)

    assert cov.own_paths_missing(root, dest, N9_RUN) == [N9_MODULE]

    _write(dest, N9_MODULE, "BASE = 1\nFOLLOW_UP = 'x'\n")

    assert cov.own_paths_missing(root, dest, N9_RUN) == []
