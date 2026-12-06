from __future__ import annotations

from coordinator_core.warm import server


def test_refusal_message_carries_the_holders_the_door_would_drop():
    env = server._pool_saturated_envelope(
        {"id": 1, "method": "dispatch.ask_stage"},
        ["plan.match_candidates"] * 2 + ["review.reverify"],
        "C:/x/stall-dumps",
        hung=["plan.match_candidates"] * 2,
        io_wait=["review.reverify"],
    )
    msg = env["error"]["message"]
    assert "hung: plan.match_candidates x2" in msg
    assert "io-wait: review.reverify" in msg
    assert "stall_dir=C:/x/stall-dumps" in msg


def test_message_without_holder_classes_falls_back_to_holders():
    env = server._pool_saturated_envelope({"id": 1, "method": "x"}, ["a", "b"], None)
    assert "holders: a, b" in env["error"]["message"]


def test_message_says_every_worker_only_when_the_holders_fill_the_worker_pool(monkeypatch):
    monkeypatch.setattr(server, "DISPATCH_PROCESS_POOL_SIZE", 4)
    monkeypatch.setattr(server, "_dispatch_pool_size", lambda: 2)
    some = server._pool_saturated_envelope({"id": 1, "method": "x"}, ["a", "b"], None)
    assert "every dispatch worker" not in some["error"]["message"]
    assert "2 of 2 dispatch slots (gate size; 4 pool workers)" in some["error"]["message"]
    assert some["error"]["data"]["diagnosis"]["pool_size"] == 2
    assert some["error"]["data"]["diagnosis"]["pool_ceiling"] == 4

    every = server._pool_saturated_envelope({"id": 1, "method": "x"}, ["a"] * 4, None)
    assert "every dispatch worker (4) has held a task" in every["error"]["message"]


def test_pool_depth_row_carries_size_ceiling_and_holders_and_dedupes_on_them(tmp_path, monkeypatch):
    from coordinator_core.warm import telemetry

    monkeypatch.setattr(telemetry, "_LAST_DEPTH_WRITE", {})
    for holders in ([], [], ["review.prep"], ["review.prep"], ["review.prep", "x"]):
        telemetry.record_worker_pool_depth(depth=30, pid=5, engine_root=tmp_path, size=1, ceiling=4, holders=holders)
    telemetry.record_worker_pool_depth(depth=30, pid=5, engine_root=tmp_path, size=2, ceiling=4, holders=["review.prep", "x"])
    rows = telemetry.worker_pool_depth_samples(tmp_path)
    assert [(r["size"], r["ceiling"], r["holders"]) for r in rows] == [
        (1, 4, []),
        (1, 4, ["review.prep"]),
        (1, 4, ["review.prep", "x"]),
        (2, 4, ["review.prep", "x"]),
    ]
    assert all(r["depth"] == 30 for r in rows)
