import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


def _load(script):
    spec = importlib.util.spec_from_file_location(script, BIN / (script + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_rows(home, idx):
    mod = _load("unimatrix-relay" if idx % 2 else "unimatrix-bridge")
    mod.settings_home = lambda: home
    (home / f"ready-{idx}").touch()
    for _ in range(1000):
        if (home / "go").exists():
            break
        time.sleep(.01)
    else:
        raise RuntimeError("parent did not start writers")
    for n in range(90):
        mod.record_delivery({"id": [idx, n], "error": "x" * (n % 7 * 100)})


@pytest.mark.spawns_process
def test_one_journal_keeps_recent_bridge_and_relay_writes_during_compaction(tmp_path):
    out = tmp_path / "unimatrix" / "deliveries.jsonl"
    out.parent.mkdir()
    out.write_text("".join(json.dumps({"seed": i}) + "\n" for i in range(990)))
    processes = []
    try:
        for i in range(4):
            processes.append(subprocess.Popen([sys.executable, __file__, str(tmp_path), str(i)],
                                              env={**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path)}))
        deadline = time.monotonic() + 10
        while len(list(tmp_path.glob("ready-*"))) != len(processes):
            assert all(p.poll() is None for p in processes) and time.monotonic() < deadline
            time.sleep(.01)
        (tmp_path / "go").touch()
        assert all(p.wait(timeout=15) == 0 for p in processes)
    finally:
        for p in processes:
            if p.poll() is None:
                p.kill()
            p.wait()
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert [r["seed"] for r in rows if "seed" in r] == list(range(501, 990))
    for i in range(4):
        assert [r["id"][1] for r in rows if r.get("id", [-1])[0] == i] == list(range(90))
    assert sum(row.get("side") == "relay-in" for row in rows) == 180


def test_only_recovery_and_compaction_read_history(tmp_path, monkeypatch):
    journal = _load("unimatrix-bridge")._unimatrix_module("journal")
    path = tmp_path / "rows"
    path.write_bytes(b'{}\n' * 10)
    reads = []
    tail = journal._tail

    def counted(file, limit):
        reads.append(limit)
        return tail(file, limit)
    monkeypatch.setattr(journal, "_tail", counted)
    for n in range(11):
        journal.append(path, {"n": n}, keep=10)
    assert reads == [20, 9]
    assert [json.loads(line)["n"] for line in path.read_bytes().splitlines()] == list(range(1, 11))
    stream = io.BytesIO(b'{"i":0}\n' * 500000)


    class TailOnly(io.BytesIO):
        def read(self, size):
            assert self.tell() >= 3_900_000 and size <= 16384
            return super().read(size)
    assert tail(TailOnly(stream.getvalue()), 9) == [b'{"i":0}\n'] * 9


@pytest.mark.parametrize("ending,expected", [(b'{"n":1}', [0, 1, 2]), (b'{"n":', [0, 2])])
def test_adopts_unterminated_valid_rows_and_recovers_an_incomplete_append(tmp_path, ending, expected):
    journal = _load("unimatrix-bridge")._unimatrix_module("journal")
    path = tmp_path / "rows"
    path.write_bytes(b'{"n":0}\n' + ending)
    journal.append(path, {"n": 2})
    assert [json.loads(line)["n"] for line in path.read_bytes().splitlines()] == expected


if __name__ == "__main__":
    _write_rows(Path(sys.argv[1]), int(sys.argv[2]))
