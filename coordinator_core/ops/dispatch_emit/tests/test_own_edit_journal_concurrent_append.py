"""Several processes append large lines to one run edit journal at once; every line must stay whole."""
import json
import multiprocessing

from coordinator_core.ops.dispatch_emit import own_edit_journal as j

_WORKERS = 6
_CALLS = 30
_SIZES = (6_000, 20_000, 64_000, 130_000, 300_000)
_START_SECS = 60
_JOIN_SECS = 120


def _payload(wid: int, i: int) -> str:
    head = f"w{wid}:{i}:"
    size = _SIZES[(wid + i) % len(_SIZES)]
    return head + "abcdefgh"[wid % 8] * (size - len(head))


def _worker(record_dir: str, wid: int, barrier) -> None:
    barrier.wait(_START_SECS)
    for i in range(_CALLS):
        j.append(record_dir, f"f{wid}.py", "edit", f"{wid}:{i}", _payload(wid, i))


def test_concurrent_appends_leave_every_line_whole(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(_WORKERS)
    workers = [ctx.Process(target=_worker, args=(str(tmp_path), w, barrier)) for w in range(_WORKERS)]
    for p in workers:
        p.start()
    try:
        for p in workers:
            p.join(_JOIN_SECS)
        assert [p.exitcode for p in workers] == [0] * _WORKERS
    finally:
        for p in workers:
            if p.is_alive():
                p.terminate()

    raw = j.journal_path(tmp_path).read_bytes()
    damaged = 0
    for line in raw.split(b"\n")[:-1]:
        try:
            json.loads(line)
        except ValueError:
            damaged += 1
    got = j.entries(tmp_path)
    found = {e["old"]: e["new"] for rows in got.values() for e in rows}
    expected = {f"{w}:{i}": _payload(w, i) for w in range(_WORKERS) for i in range(_CALLS)}
    missing = sorted(k for k, v in expected.items() if found.get(k) != v)
    assert (damaged, missing) == (0, [])
    assert raw.endswith(b"\n")
    assert b"\r" not in raw
