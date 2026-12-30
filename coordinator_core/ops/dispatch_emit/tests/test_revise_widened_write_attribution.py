"""A path `workflow.revise` added to a run's writes is attributed like a planned write: its clean bytes are
registered in the run's write prints at revise time, the landing carries its bytes once the run wrote them,
and the landing reports an advisory `declared-write-unattributed` naming a widened path left dirty with no
attributed bytes. A landing that carries a test file runs the scoped tests and flags a red HEAD."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import in_run_widen, land_run, own_edit_journal, run_write_prints
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.tests.test_land_run_subject_rows_declared_writes_land import (  # noqa: F401
    CODE_THREE,
    RUN,
    _dirty,
    _git,
    _land,
    _write,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _widen(root: Path, rel: str = CODE_THREE) -> Path:
    run_dir = root / RUN_DIR_ROOT / RUN
    in_run_widen.record_widen(run_dir, "W1", rel)
    return run_dir


def _own_write(root: Path, text: str, rel: str = CODE_THREE) -> None:
    """The run's own write of `rel`: the bytes, the own-edit journal entry and the write print."""
    old = (root / rel).read_text(encoding="utf-8")
    _write(root, rel, text)
    own_edit_journal.append(record_dir(root, RUN), rel, "write", old, text, run_id=RUN)
    run_write_prints.record(root, RUN, [rel])


def test_a_widened_write_with_attributed_bytes_lands_with_the_commit(repo, monkeypatch):
    _widen(repo)
    _own_write(repo, "c = 100\n")

    out = _land(repo, checkpoint=False, held="", monkeypatch=monkeypatch)

    assert out["committed"] is True, out
    assert CODE_THREE in _git(repo, "show", "--name-only", "--format=", out["sha"]).split(), out
    assert not _dirty(repo, CODE_THREE), out


def test_a_widened_write_with_no_attributed_bytes_is_an_advisory_naming_the_path(repo, monkeypatch):
    _widen(repo)
    _write(repo, CODE_THREE, "c = 100\n")

    out = _land(repo, checkpoint=False, held="", monkeypatch=monkeypatch)

    assert out.get("refused") != land_run.DECLARED_WRITE_UNATTRIBUTED, out
    advisory = out.get("declared_write_unattributed")
    assert advisory is not None, out
    assert advisory["reason"] == land_run.DECLARED_WRITE_UNATTRIBUTED == "declared-write-unattributed", out
    assert advisory["paths"] == [CODE_THREE], out
    assert CODE_THREE in advisory["detail"], out
    assert CODE_THREE not in _git(repo, "show", "--name-only", "--format=", "HEAD").split(), out
    assert _dirty(repo, CODE_THREE)


def test_a_widened_write_printed_but_not_journaled_is_never_landed(repo, monkeypatch):
    _widen(repo)
    _write(repo, CODE_THREE, "c = 100\n")
    run_write_prints.record(repo, RUN, [CODE_THREE])
    _write(repo, CODE_THREE, "c = 2000\n")

    out = _land(repo, checkpoint=False, held="", monkeypatch=monkeypatch)

    assert out["committed"] is True, out
    assert CODE_THREE not in _git(repo, "show", "--name-only", "--format=", "HEAD").split(), out
    assert CODE_THREE in (out.get("withheld") or {}), out
    assert _dirty(repo, CODE_THREE)


def test_the_declared_write_advisory_never_denies_a_land():
    from coordinator_core.ops.dispatch_emit import land_refusal_registry as reg

    entry = reg._CLASSES[land_run.DECLARED_WRITE_UNATTRIBUTED]
    assert entry.denies is False and entry.engine_bug is False


def test_a_path_never_widened_and_dirty_is_not_refused_as_a_declared_write(repo, monkeypatch):
    out = _land(repo, checkpoint=False, held="", monkeypatch=monkeypatch)

    assert out["committed"] is True, out
    assert out.get("refused") != land_run.DECLARED_WRITE_UNATTRIBUTED, out


def test_revise_registers_a_clean_widened_path_in_the_run_write_prints(repo):
    run_dir = _widen(repo)
    outcome: dict = {}

    registered = rl._attribute_widened(repo, run_dir, RUN, outcome)

    assert registered == [CODE_THREE], registered
    assert outcome["widened_attributed"] == [CODE_THREE]
    assert CODE_THREE in (run_write_prints.read(repo, RUN) or {})
    assert run_write_prints._run_holds(repo, RUN, CODE_THREE)


def test_revise_does_not_print_a_widened_path_whose_bytes_are_not_head(repo):
    run_dir = _widen(repo)
    _write(repo, CODE_THREE, "c = 100\n")

    assert rl._attribute_widened(repo, run_dir, RUN, None) == []
    assert CODE_THREE not in (run_write_prints.read(repo, RUN) or {})


_TEST_REL = "coordinator_core/tests/test_three.py"


def _owed_files(repo: Path) -> list:
    return list((repo / "state" / "owed-legs").glob("*post-land-scoped-tests*.yaml"))


def test_a_green_post_land_run_reports_passed_and_opens_no_owed_leg(repo):
    _write(repo, _TEST_REL, "def test_x():\n    pass\n")
    seen: list = []

    def runner(root, tests):
        seen.append(list(tests))
        return 0, "1 passed"

    item = land_run._post_land_scoped_tests(repo, RUN, "docs/plans/p.md", "abc1234", [CODE_THREE, _TEST_REL], runner)

    assert seen == [[_TEST_REL]], seen
    assert item["files"] == [_TEST_REL] and item["sha"] == "abc1234" and item["status"] == "passed", item
    assert not _owed_files(repo)


def test_a_red_post_land_run_flags_a_red_head_and_opens_the_owed_leg(repo):
    _write(repo, _TEST_REL, "def test_x():\n    assert False\n")

    item = land_run._post_land_scoped_tests(
        repo, RUN, "docs/plans/p.md", "abc1234", [_TEST_REL], lambda root, tests: (1, "1 failed")
    )

    assert item["status"] == "red" and item["red_head"] is True and item["returncode"] == 1, item
    assert _owed_files(repo)


def test_a_post_land_run_that_gave_no_verdict_stays_owed(repo):
    _write(repo, _TEST_REL, "def test_x():\n    pass\n")

    item = land_run._post_land_scoped_tests(
        repo, RUN, None, "abc1234", [_TEST_REL], lambda root, tests: (None, "timed out")
    )

    assert item["status"] == "owed" and "timed out" in item["reason"], item
    assert "red_head" not in item
    assert _owed_files(repo)


def test_the_real_post_land_runner_runs_pytest_on_the_landed_file(repo):
    _write(repo, _TEST_REL, "def test_x():\n    pass\n")

    item = land_run._post_land_scoped_tests(repo, RUN, None, "abc1234", [_TEST_REL])

    assert item["status"] == "passed", item


def test_a_landing_with_no_test_file_owes_no_scoped_tests(repo):
    assert land_run._post_land_scoped_tests(repo, RUN, None, "abc1234", [CODE_THREE]) == {}
