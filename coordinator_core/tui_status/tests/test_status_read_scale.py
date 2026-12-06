"""The status-read scale falsifier reports the owner run per scenario, zero spawns, and refuses without its key."""
import json

import pytest

from coordinator_core import machine_resolver
from coordinator_core.tui_status import status_read_scale as scale


def test_every_scenario_reports_the_owner_run_with_zero_spawns(tmp_path):
    rows = {row["scenario"]: row for row in scale.measure(20, tmp_path)}
    assert set(rows) == set(scale.SCENARIOS)
    for name, row in rows.items():
        assert row["run_id"] == row["expected_run_id"], name
        assert row["spawns"] == 0, name
        assert row["records_read"] >= 1, name
    assert rows["two_active"]["run_id"] == "run-old"
    assert list(tmp_path.iterdir()) == []


def test_same_name_replace_reads_the_post_replace_owner_run_every_trial(tmp_path):
    row = {r["scenario"]: r for r in scale.measure(10, tmp_path)}["same_name_replace"]
    n = scale.REPLACE_TRIALS
    assert row["trials"] == n
    assert row["correct_trials"] == n
    assert row["run_id"] == row["expected_run_id"] == f"run-replace-{n - 1:02d}"
    assert row["spawns"] == 0


def test_a_stale_read_is_not_counted_correct(tmp_path, monkeypatch):
    monkeypatch.setattr(scale, "_measure_read", lambda sid: {"records_read": 1, "cpu_ms": 0.0, "spawns": 0,
                                                             "run_id": "run-own"})
    row = {r["scenario"]: r for r in scale.measure(0, tmp_path)}["same_name_replace"]
    assert row["correct_trials"] == 0


def test_unrelated_records_do_not_change_the_reported_run(tmp_path):
    small = {row["scenario"]: row["run_id"] for row in scale.measure(0, tmp_path)}
    large = {row["scenario"]: row["run_id"] for row in scale.measure(60, tmp_path)}
    assert small == large


def test_unset_scratch_key_is_a_typed_refusal_naming_the_key(monkeypatch, capsys):
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key: None)
    assert scale.main(["--unrelated", "1"]) == 2
    assert scale.SCRATCH_ROOT_KEY in capsys.readouterr().err
    with pytest.raises(machine_resolver.SettingsKeyMissing):
        scale.measure(1)


def test_main_prints_one_json_object_per_scenario(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key: str(tmp_path))
    assert scale.main(["--unrelated", "0,5"]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(row["unrelated"], row["scenario"]) for row in lines] == [
        (size, name) for size in (0, 5) for name in scale.SCENARIOS]
    assert all({"records_read", "cpu_ms", "spawns", "run_id"} <= set(row) for row in lines)
