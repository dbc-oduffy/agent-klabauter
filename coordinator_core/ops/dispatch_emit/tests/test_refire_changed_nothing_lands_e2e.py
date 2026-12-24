"""A halted run refired with a worker that changes nothing still reviews and lands its prior attempt's own work:
the review overlay (`clean_overlay_verify.main`) carries the run's new module and its test and the test passes,
and `land_run` commits both. Drives the halt's evict and withheld-own-delta writers, the refire's restore, the
measured-rev record, the verify stage and the landing handler; no inner-function shortcut stands in for them."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import halt_tree_evict, halted_record_commit, measured_rev, own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import RUN
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import repo  # noqa: F401
from coordinator_core.ops.dispatch_emit import land_run

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

MODULE = "pk/m.py"
TEST = "pk/tests/test_m.py"
LANE = "pk/lane.py"
LANE_TEST = "pk/tests/test_lane.py"
SHARED = "pk/shared.py"
MODULE_SRC = "VALUE = 7\n"
TEST_SRC = "from pk.m import VALUE\n\n\ndef test_value():\n    assert VALUE == 7\n"
LANE_HEAD = "A = 1\n"
LANE_OWN = "A = 1\nB = 2\n"
LANE_TEST_SRC = "from pk.lane import B\n\n\ndef test_b():\n    assert B == 2\n"
SHARED_HEAD = "".join(f"line{i}\n" for i in range(1, 9))
SHARED_BOTH = SHARED_HEAD.replace("line2\n", "PEER\n").replace("line7\n", "OWN\n")
SHARED_OWN = SHARED_HEAD.replace("line7\n", "OWN\n")
SHARED_TEST_SRC = (
    "import pathlib\n\n\ndef test_the_shared_file_holds_the_runs_hunk():\n"
    "    text = (pathlib.Path(__file__).parent.parent / 'shared.py').read_text()\n"
    "    assert 'OWN' in text\n"
)
PEER_RUN = "plan-20261021T110000-bbbbbb"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch) -> None:
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    monkeypatch.setattr(land_run, "_new_red_gate", lambda *a, **k: {})
    monkeypatch.setattr(land_run, "_ledger_gate", lambda *a, **k: (None, None, []))


def _seed(root: Path, **files: str) -> None:
    prod._write(root, "pk/__init__.py", "")
    prod._write(root, "pk/tests/__init__.py", "")
    for rel, text in files.items():
        prod._write(root, rel, text)
    prod._git(["add", "."], root)
    prod._git(["commit", "-q", "-m", "seed pk"], root)


def _record(root: Path, name: str, doc: object) -> None:
    prod._write(root, f"{RECORD_DIR_ROOT}/{RUN}/{name}", json.dumps(doc))


def _halt(root: Path, paths: list[str], baseline: dict, *, kept: bool, withheld: bool = True) -> None:
    """The halt as `land_run_halt` records it: manifest, kept.json, the evict, the withheld-own-delta writer."""
    base = prod._git(["rev-parse", "HEAD"], root).strip()
    _record(root, "manifest.json", {"rows": [], "doc_writes": [], "write_baseline": baseline, "review_declared_paths": paths, "head_sha": base})
    _record(root, "halted.json", {"status": "halted", "run_base_sha": base})
    if kept:
        _record(root, "kept.json", {"chunks": {"C0": {"paths": {p: blob_sha((root / p).read_bytes()) for p in paths}}}, "plan_gate": None})
    rec_rel = f"{RECORD_DIR_ROOT}/{RUN}"
    halt_tree_evict.evict(root, root / rec_rel, paths)
    if withheld:
        err = halted_record_commit._record_withheld_own_delta(root, rec_rel, {}, [], RUN, kept=paths if kept else (), own=paths)
        assert err is None, err


def _park_and_refire(root: Path, paths: list[str]) -> dict:
    """The tree loses the run's files (parked by the halt), then the refire's stage restores them; the worker changes nothing."""
    for rel in paths:
        (root / rel).unlink()
    return halt_tree_evict.restore_own_delta(root, record_dir(root, RUN), RUN)


def _verify(root: Path, paths: list[str], capsys) -> tuple[int, str]:
    """`(exit code, stdout plus the verdict record the detail line names)` of the verify stage over the measured paths."""
    measured = measured_rev.measured_rev(RUN, paths, root)
    assert "error" not in measured, measured
    code = cov.main(["--run-id", RUN, "--repo-root", str(root)])
    out = capsys.readouterr().out
    named = [line.split("detail:", 1)[1].strip() for line in out.splitlines() if line.startswith("detail:")]
    record = Path(named[0]) if named else cov.measured_rev_record_path(root, RUN)
    return code, out + record.read_text(encoding="utf-8")


def test_a_zero_change_refire_overlays_the_prior_attempts_module_and_test_and_lands_them(repo, capsys) -> None:  # noqa: F811
    _seed(repo)
    prod._author(repo, MODULE, MODULE_SRC)
    prod._author(repo, TEST, TEST_SRC)
    paths = [MODULE, TEST]
    prod._declare(repo, *paths)
    _halt(repo, paths, {MODULE: None, TEST: None}, kept=True)
    _park_and_refire(repo, paths)

    code, out = _verify(repo, paths, capsys)

    assert code == 0 and "overlay verdict: green" in out, out
    assert MODULE in out and TEST in out, out
    prod._record_dir(repo)
    landed = prod._land(repo, inline_review=reviewed())
    assert landed["committed"] is True and landed.get("refused") is None, landed
    assert {MODULE, TEST} <= set(prod._tree(repo, landed["sha"])), landed


def test_a_zero_change_refire_of_a_halt_that_recorded_no_withheld_delta_still_overlays_and_lands_the_evicted_own_files(repo, capsys) -> None:  # noqa: F811
    _seed(repo)
    prod._author(repo, MODULE, MODULE_SRC)
    prod._author(repo, TEST, TEST_SRC)
    paths = [MODULE, TEST]
    prod._declare(repo, *paths)
    _halt(repo, paths, {MODULE: None, TEST: None}, kept=True, withheld=False)
    _park_and_refire(repo, paths)

    code, out = _verify(repo, paths, capsys)

    assert code == 0 and "overlay verdict: green" in out, out
    assert MODULE in out and TEST in out, out
    prod._record_dir(repo)
    landed = prod._land(repo, inline_review=reviewed())
    assert landed["committed"] is True and landed.get("refused") is None, landed
    assert {MODULE, TEST} <= set(prod._tree(repo, landed["sha"])), landed


def test_a_zero_change_refire_whose_prior_change_lives_only_in_the_own_edit_journal_overlays_it(repo, capsys) -> None:  # noqa: F811
    _seed(repo, **{LANE: LANE_HEAD})
    prod._author(repo, LANE, LANE_OWN)
    prod._author(repo, LANE_TEST, LANE_TEST_SRC)
    own_edit_journal.append(record_dir(repo, RUN), LANE, "edit", LANE_HEAD, LANE_OWN)
    paths = [LANE, LANE_TEST]
    prod._declare(repo, *paths)
    _halt(repo, paths, {LANE: blob_sha(LANE_HEAD.encode()), LANE_TEST: None}, kept=False)

    code, out = _verify(repo, paths, capsys)

    assert code == 0 and "overlay verdict: green" in out, out
    assert LANE in out and LANE_TEST in out, out


def test_a_peers_hunk_in_a_shared_file_the_run_also_edited_is_named_by_the_verify_and_never_lands(repo, capsys, monkeypatch) -> None:  # noqa: F811
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    _seed(repo, **{SHARED: SHARED_HEAD})
    prod._author(repo, SHARED, SHARED_BOTH)
    prod._author(repo, "pk/tests/test_shared.py", SHARED_TEST_SRC)
    own_edit_journal.append(record_dir(repo, RUN), SHARED, "edit", "line7", "OWN")
    own_edit_journal.append(record_dir(repo, PEER_RUN), SHARED, "edit", "line2", "PEER")
    monkeypatch.setattr(
        co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: tuple(r for r in (PEER_RUN,) if r != exclude_run_id)
    )
    paths = [SHARED, "pk/tests/test_shared.py"]
    prod._declare(repo, *paths)
    _halt(repo, paths, {SHARED: blob_sha(SHARED_HEAD.encode()), "pk/tests/test_shared.py": None}, kept=False)

    code, out = _verify(repo, paths, capsys)

    # the verify runs in the live tree (clean_export yields it), so the peer's line is on disk there; it is named, not run without
    assert code == 0 and "overlay verdict: green" in out, out
    peer = json.loads(cov.measured_rev_record_path(repo, RUN).read_text(encoding="utf-8"))["peer_hunks"][SHARED]
    assert peer["owner"] == PEER_RUN and peer["split"] is True, peer
    prod._ask_script(repo, *paths)
    prod._record_dir(repo)
    landed = prod._land(repo, inline_review=reviewed())
    assert landed["committed"] is True, landed
    assert prod._git(["show", f"{landed['sha']}:{SHARED}"], repo) == SHARED_OWN
