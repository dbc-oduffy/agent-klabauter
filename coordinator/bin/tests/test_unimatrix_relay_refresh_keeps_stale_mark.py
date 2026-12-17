"""A relay mirror's far-liveness re-stamp carries the roster's on-disk `unimatrixStale` mark."""
import importlib.util
import json
import sys
from pathlib import Path

_BIN = Path(__file__).resolve().parents[1]


def _relay():
    spec = importlib.util.spec_from_file_location("relay_refresh_under_test", _BIN / "unimatrix-relay.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _mirror(relay, tmp_path, on_disk):
    entry_path = tmp_path / "1.json"
    entry_path.write_text(json.dumps(on_disk), encoding="utf-8")
    cached = {k: v for k, v in on_disk.items() if k != "unimatrixStale"}
    return relay.Mirror(None, "p", None, str(entry_path), str(tmp_path / "1.key"), cached), entry_path


def test_a_restamp_keeps_a_stale_mark_the_roster_wrote(tmp_path):
    relay = _relay()
    m, path = _mirror(relay, tmp_path, {"name": "x", "unimatrixFarLiveAt": 0, "unimatrixStale": True})
    m.refresh_far_liveness(10_000.0)
    got = json.loads(path.read_text(encoding="utf-8"))
    assert got["unimatrixStale"] is True
    assert got["unimatrixFarLiveAt"] == 10_000.0


def test_a_restamp_of_an_unmarked_entry_adds_no_mark(tmp_path):
    relay = _relay()
    m, path = _mirror(relay, tmp_path, {"name": "x", "unimatrixFarLiveAt": 0})
    m.refresh_far_liveness(10_000.0)
    got = json.loads(path.read_text(encoding="utf-8"))
    assert "unimatrixStale" not in got
    assert got["unimatrixFarLiveAt"] == 10_000.0
