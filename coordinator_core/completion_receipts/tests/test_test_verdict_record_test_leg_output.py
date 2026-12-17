"""test_verdict.record accepts test_leg_run's own output (no sidecar_path) and still refuses the rest."""
from __future__ import annotations

import pytest
import yaml

from coordinator_core.completion_receipts.test_verdict import (
    TestVerdictRefused,
    record_test_verdict,
)

LEG_OUTPUT = {"status": "pass", "status_after": "pass", "tests_run": 4, "tests_failed": 0, "targets_run": ["a.py"]}


def _fm(path):
    text = path.read_text(encoding="utf-8")
    return yaml.safe_load(text.split("---\n")[1])


def test_leg_output_without_sidecar_path_is_recorded(tmp_path) -> None:
    out = record_test_verdict(tmp_path, dict(LEG_OUTPUT))
    assert out.is_file() and out.is_relative_to(tmp_path.resolve())
    fm = _fm(out)
    assert fm["test_verdict"] == "pass" and fm["run"] == 4 and fm["failed"] == 0


def test_two_records_mint_distinct_sidecars(tmp_path) -> None:
    assert record_test_verdict(tmp_path, dict(LEG_OUTPUT)) != record_test_verdict(tmp_path, dict(LEG_OUTPUT))


@pytest.mark.parametrize("bad", [None, "", 5])
def test_present_but_unusable_sidecar_path_still_refused(tmp_path, bad) -> None:
    with pytest.raises(TestVerdictRefused, match="no sidecar_path"):
        record_test_verdict(tmp_path, {**LEG_OUTPUT, "sidecar_path": bad})


def test_already_verdicted_sidecar_still_refused(tmp_path) -> None:
    sc = tmp_path / "sc.md"
    sc.write_text("---\nagent_type: coordinator:test-runner\ntest_verdict: pass\n---\n", encoding="utf-8")
    with pytest.raises(TestVerdictRefused, match="already carries"):
        record_test_verdict(tmp_path, {**LEG_OUTPUT, "sidecar_path": "sc.md"})


def test_foreign_owner_still_refused(tmp_path) -> None:
    sc = tmp_path / "sc.md"
    sc.write_text("---\nagent_type: someone-else\n---\n", encoding="utf-8")
    with pytest.raises(TestVerdictRefused, match="not a test-runner"):
        record_test_verdict(tmp_path, {**LEG_OUTPUT, "sidecar_path": "sc.md"})


def test_contradictory_result_without_sidecar_path_mints_nothing(tmp_path) -> None:
    with pytest.raises(TestVerdictRefused):
        record_test_verdict(tmp_path, {**LEG_OUTPUT, "tests_run": 0})
    assert not (tmp_path / ".coordinator-local").exists()
