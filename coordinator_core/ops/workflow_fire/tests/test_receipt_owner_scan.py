"""receipt_owner_scan agrees with fire._read_record on owner keys and refuses what it cannot parse."""
import json

import pytest

from coordinator_core.ops.workflow_fire import fire
from coordinator_core.ops.workflow_fire.receipt_owner_scan import OWNER_KEYS, owner_fields

BASE = {
    "executor": "headless",
    "caller_session_id": "sess-1",
    "fire_id": "f" * 32,
    "run_id": "run-1",
    "state": "running",
    "registration_generation": "gen-7",
    "started_at": "2026-12-04T08:00:00Z",
    "log_path": 'a "quoted" back\\slash é中.log',
    "stage": {"run_id": "nested", "state": "x", "fire_id": "nested", "items": [1, {"run_id": "deep"}]},
    "_readme": "line one\nline two\n  \"run_id\": \"fake\",",
}


def _write(tmp_path, record, name="r.json"):
    path = tmp_path / name
    path.write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8", newline="\n")
    return path


def _expected(path):
    record = fire._read_record(path)
    return {k: record[k] for k in OWNER_KEYS if k in record}


@pytest.mark.parametrize("variant", [
    {},
    {"registration_generation": None},
    {"started_at": 1764835200.5},
    {"run_id": None, "state": "pending"},
    {"zzz_last": 1},
    {"aaa_first": "x"},
])
def test_agrees_with_read_record(tmp_path, variant):
    record = {**BASE, **variant}
    path = _write(tmp_path, record)
    assert owner_fields(path.read_bytes()) == _expected(path)


def test_absent_keys_are_absent(tmp_path):
    record = {k: v for k, v in BASE.items() if k not in ("registration_generation", "run_id")}
    path = _write(tmp_path, record)
    got = owner_fields(path.read_bytes())
    assert got == _expected(path)
    assert "registration_generation" not in got and "run_id" not in got


def test_nested_keys_do_not_leak(tmp_path):
    record = {"stage": {"run_id": "nested", "state": "x"}, "fire_id": "top"}
    path = _write(tmp_path, record)
    assert owner_fields(path.read_bytes()) == {"fire_id": "top"}


@pytest.mark.parametrize("raw", [
    b"",
    b"not json",
    b"[]",
    b"{}",
    b'{"run_id": "x"}',
    b"\xff\xfe",
    b'{\n  "run_id": "x"',
    b'{\n  "run_id": "x",\n  "run_id": "y"\n}',
    b'{\n  "run_id": {\n    "a": 1\n  }\n}',
    b'{\n  "run_id": [\n    1\n  ]\n}',
    b'{\n  "run_id": "unterminated\n}',
    b'{\n  "run_id": nope\n}',
])
def test_returns_none_on_doubt(raw):
    assert owner_fields(raw) is None


def test_matches_write_record_output(tmp_path, monkeypatch):
    from types import SimpleNamespace
    stub = SimpleNamespace(record_owner_entry=lambda *a, **k: None, invalidate_bootstrap=lambda *a, **k: None)
    monkeypatch.setattr(fire, "fire_owner_index", stub, raising=False)
    path = tmp_path / "w.json"
    fire._write_record(path, {**BASE, "fire_id": "w"})
    assert owner_fields(path.read_bytes()) == _expected(path)
