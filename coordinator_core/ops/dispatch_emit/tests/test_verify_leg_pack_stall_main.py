"""Through `clean_overlay_verify.main`: a pack read deadline is written as `pack-read-stall` wherever it is
raised, and `check_verdict` returns the red detail, leg environment and red class that `main` wrote. The targeted retest (`retest_targeted`) types the same stall the same way."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import landing_reach, retest_targeted
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git, _write, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import _repo

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SEED = "t/test_seed_stall.py"
_RUN = "warp-2026-12-23-stall-abc123"
# The fixture repo's `coordinator_core` is an empty directory on the leg's PYTHONPATH, so the seed adds the
# engine's own package directory to it before importing the real exception.
_ENGINE_PACKAGE = str(Path(cov.__file__).resolve().parents[2])
_DEADLINE_IMPORT = (
    f"import coordinator_core\n\ncoordinator_core.__path__.append({_ENGINE_PACKAGE!r})\n"
    "from coordinator_core.git.git_objects import PackReadDeadline\n"
)


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


def _fixture_raising(raised: str) -> str:
    return (
        f"import pytest\n{_DEADLINE_IMPORT}\n\n@pytest.fixture\ndef broken():\n    raise {raised}\n\n\n"
        "def test_x(broken):\n    pass\n"
    )


def _run_main(tmp_path, source: str) -> tuple:
    root, base = _repo(tmp_path)
    _write(root, SEED, source)
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed")
    head = _git(root, "rev-parse", "HEAD").strip()
    record = cov.measured_rev_record_path(root, _RUN)
    record.parent.mkdir(parents=True, exist_ok=True)
    measured = {"sha": head, "base_sha": base, "paths": [SEED], "blobs": {SEED: "b"}}
    record.write_text(json.dumps(measured), encoding="utf-8")
    code = cov.main(["--run-id", _RUN, "--repo-root", str(root)])
    return code, json.loads(cov.verdict_path(root, _RUN).read_text(encoding="utf-8")), root, measured


def test_a_fixture_raising_the_deadline_is_pack_read_stall(tmp_path):
    code, sidecar, _, _ = _run_main(tmp_path, _fixture_raising("PackReadDeadline('read budget spent')"))

    assert code == 1 and sidecar["verdict"] == "red"
    assert sidecar["zero_run_cause"] == "pack-read-stall"
    assert sidecar["red_class"] == "unclassified"


def test_a_fixture_raising_any_other_error_stays_test_infra_failure(tmp_path):
    code, sidecar, _, _ = _run_main(tmp_path, _fixture_raising("PermissionError('denied')"))

    assert code == 1 and sidecar["zero_run_cause"] == "test_infra_failure"


def test_a_deadline_in_the_engine_still_writes_a_verdict(tmp_path, monkeypatch):
    from coordinator_core.git.git_objects import PackReadDeadline

    def stalled(*_a, **_k):
        raise PackReadDeadline("read budget spent")

    monkeypatch.setattr(landing_reach, "seeds_for_landing", stalled)

    code, sidecar, _, _ = _run_main(tmp_path, "def test_ok():\n    pass\n")

    assert code == 2 and sidecar["verdict"] == "inconclusive"
    assert sidecar["zero_run_cause"] == "pack-read-stall"
    assert "read budget spent" in sidecar["detail"]


def test_a_deadline_raised_at_import_of_the_seed_is_pack_read_stall(tmp_path):
    source = f"{_DEADLINE_IMPORT}raise PackReadDeadline('read budget spent')\n"

    _, sidecar, _, _ = _run_main(tmp_path, source)

    assert sidecar["verdict"] == "red" and sidecar["zero_run_cause"] == "pack-read-stall"


def test_check_verdict_returns_the_red_detail_main_wrote(tmp_path):
    _, sidecar, root, measured = _run_main(tmp_path, "def test_bad():\n    assert 1 == 2\n")

    read = cov.check_verdict(root, _RUN, measured)

    assert read.verdict == "red", read
    assert list(read.red_details) == sidecar["red_details"]
    assert read.leg_env == sidecar["leg_env"]
    assert list(read.env_mismatch) == sidecar["env_mismatch"]
    assert read.red_class == sidecar["red_class"] == "product"


def _session_log(tmp_path, exc_line: str, closing: str = "==== 2 errors in 7.78s ====") -> Path:
    log = tmp_path / "session.log"
    log.write_text(
        "==== ERRORS ====\n____ ERROR at setup of test_x ____\n\n    def fix(tmp_path):\n"
        f"E       {exc_line}\n\nt/test_reader.py:3: Error\n"
        "==== short test summary info ====\nERROR t/test_reader.py::test_x - setup failed\n"
        f"{closing}\n",
        encoding="utf-8",
    )
    return log


_STALL_LINE = "coordinator_core.git.git_objects.PackReadDeadline: read budget spent"


@pytest.mark.parametrize(
    "exc_line, cause",
    [(_STALL_LINE, "pack-read-stall"), ("PermissionError: [WinError 5] Access is denied", "test_infra_failure")],
)
def test_retest_types_a_zero_test_setup_error_session(tmp_path, exc_line, cause):
    record: dict = {}

    retest_targeted._stamp_session_facts(record, _session_log(tmp_path, exc_line), True, [1])

    assert record["zero_run_cause"] == cause
    assert record["reason"].startswith(f"ran zero tests ({cause}):")


def test_retest_types_a_deadline_at_collection_as_the_stall(tmp_path):
    log = tmp_path / "session.log"
    log.write_text(
        f"____ ERROR collecting t/test_x.py ____\nE   {_STALL_LINE}\n!!! Interrupted: 1 error during collection !!!\n"
        "==== 1 error in 0.10s ====\n",
        encoding="utf-8",
    )
    record = {"zero_run_cause": "collection-failure"}

    retest_targeted._stamp_session_facts(record, log, True, [2])

    assert record["zero_run_cause"] == "pack-read-stall"


def test_retest_leaves_a_session_that_completed_a_test_untyped(tmp_path):
    record: dict = {}
    log = _session_log(tmp_path, _STALL_LINE, "==== 1 passed, 1 error in 7.78s ====")

    retest_targeted._stamp_session_facts(record, log, True, [1])

    assert "zero_run_cause" not in record


def test_retest_still_retries_a_stalled_zero_test_pass(tmp_path):
    log = _session_log(tmp_path, _STALL_LINE)

    assert retest_targeted._is_zero_test_infra(("fail", "", [1], True), log, tmp_path)
