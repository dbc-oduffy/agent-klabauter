import json
import os
import subprocess
import sys
import threading
import time

import psutil
import pytest

from coordinator_core.ops import engine_children as ec
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from pathlib import Path


def _setup(tmp_path):
    (tmp_path / "plan.md").write_bytes(b"plan v1")
    (tmp_path / "sizing.yaml").write_bytes(b"sizing v1")
    return hrr.fingerprint_of(tmp_path, "plan.md", "sizing.yaml", "abc123")


def _record(fp):
    return hrr.build_record(
        composed_script_rel="s.py", hoisted_fragments={"p-f": "0" * 64}, gate_verdict={"ok": True},
        landed_state_sha="deadbeef", fingerprint=fp,
    )


def test_inherited_stop_after_keeps_a_sized_xs_park_but_not_a_plain_one(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import STOP_AFTER_PLAN, record_dir, write_stop_after_marker

    rd = record_dir(tmp_path, "warp-2026-12-19-x-20261219T010000-aaaaaa")
    rd.mkdir(parents=True)
    write_stop_after_marker(rd, "plan", "test")
    halted_run._write(rd, {"halted": "parked"})
    assert hrr.inherited_stop_after(tmp_path, rd) is None
    halted_run._write(rd, {"halted": "parked", "sized_xs": True})
    assert hrr.inherited_stop_after(tmp_path, rd) == STOP_AFTER_PLAN


def test_round_trip(tmp_path: Path) -> None:
    fp = _setup(tmp_path)
    rd = tmp_path / "run"
    hrr.write(rd, _record(fp))
    rec = hrr.read(rd, 1000)
    assert rec["composed_script_rel"] == "s.py" and rec["landed_state_sha"] == "deadbeef"
    assert rec["hoisted_fragments"] == {"p-f": "0" * 64}
    assert hrr.matches(rec, fp)


@pytest.mark.parametrize("field", ["plan", "sizing", "head"])
def test_fingerprint_mismatch_on_each_input(tmp_path: Path, field) -> None:
    fp = _setup(tmp_path)
    rec = _record(fp)
    if field == "plan":
        (tmp_path / "plan.md").write_bytes(b"plan v2")
    elif field == "sizing":
        (tmp_path / "sizing.yaml").write_bytes(b"sizing v2")
    now = hrr.fingerprint_of(tmp_path, "plan.md", "sizing.yaml", "other" if field == "head" else "abc123")
    assert not hrr.matches(rec, now)
    assert hrr.matches(rec, fp)


def test_none_halt_head_never_matches(tmp_path: Path) -> None:
    fp = hrr.fingerprint_of(tmp_path, None, None, None)
    assert not hrr.matches(_record(fp), fp)


def test_record_built_before_a_revise_is_not_served_after_it(tmp_path: Path) -> None:
    import json

    from coordinator_core.ops.dispatch_emit import halted_run

    (tmp_path / "plan.md").write_bytes(b"p")
    (tmp_path / "sizing.yaml").write_bytes(b"s")
    rd = tmp_path / "rd"
    rd.mkdir()
    (rd / "halted.json").write_text(json.dumps({"status": "halted", "run_base_sha": "a" * 40, "plan": None}))
    stored = hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md", "land1")
    rec = hrr.build_record(
        composed_script_rel="s", hoisted_fragments={}, gate_verdict={}, landed_state_sha="land1",
        fingerprint=stored, resume_plan_rel="plan.md",
    )
    assert hrr.matches(rec, hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md"))
    assert halted_run.mark_revised(rd, "2026-10-29T10:00:00Z")
    after = hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md")
    assert after["revised_at"] == "2026-10-29T10:00:00Z"
    assert not hrr.matches(rec, after)
    rebuilt = hrr.build_record(
        composed_script_rel="s", hoisted_fragments={}, gate_verdict={}, landed_state_sha="land1",
        fingerprint=hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md", "land1"), resume_plan_rel="plan.md",
    )
    assert hrr.matches(rebuilt, after)


def test_record_built_before_a_revise_on_a_resumed_marker_is_not_served_after_it(tmp_path: Path) -> None:
    import json

    from coordinator_core.ops.dispatch_emit import halted_run

    (tmp_path / "plan.md").write_bytes(b"p")
    (tmp_path / "sizing.yaml").write_bytes(b"s")
    rd = tmp_path / "rd"
    rd.mkdir()
    (rd / "halted.json").write_text(json.dumps({"status": "halted", "run_base_sha": "a" * 40, "plan": None}))
    assert halted_run.mark_resumed(rd)
    stored = hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md", "land1")
    rec = hrr.build_record(
        composed_script_rel="s", hoisted_fragments={}, gate_verdict={}, landed_state_sha="land1",
        fingerprint=stored, resume_plan_rel="plan.md",
    )
    assert hrr.matches(rec, hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md"))
    assert halted_run.mark_revised(rd, "2026-11-17T09:04:00Z")
    after = hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md")
    assert after["revised_at"] == "2026-11-17T09:04:00Z"
    assert not hrr.matches(rec, after)


def test_changed_resume_plan_resolution_with_same_bytes_mismatches(tmp_path: Path) -> None:
    import json

    (tmp_path / "plan.md").write_bytes(b"same")
    (tmp_path / "other.md").write_bytes(b"same")
    (tmp_path / "sizing.yaml").write_bytes(b"s")
    rd = tmp_path / "rd"
    rd.mkdir()
    (rd / "halted.json").write_text(json.dumps({"status": "halted", "run_base_sha": "a" * 40, "plan": None}))
    stored = hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md", "land1")
    rec = hrr.build_record(
        composed_script_rel="s", hoisted_fragments={}, gate_verdict={}, landed_state_sha="land1",
        fingerprint=stored, resume_plan_rel="plan.md",
    )
    assert hrr.matches(rec, hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md"))
    assert not hrr.matches(rec, hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "other.md"))
    assert not hrr.matches(rec, hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md", "land2"))
    assert hrr.matches(rec, hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md", "land1"))
    rec["landed_state_sha"] = "tampered"
    assert not hrr.matches(rec, hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md"))


def test_resolver_follows_sizing_edge_and_a_changed_resolution_is_not_served(tmp_path: Path) -> None:
    import json

    (tmp_path / "a.md").write_bytes(b"a")
    (tmp_path / "b.md").write_bytes(b"b")
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    sizing = tmp_path / "state" / "sizings" / "z.yaml"
    sizing.write_text("plan: a.md\n", encoding="utf-8")
    rd = tmp_path / "rd"
    rd.mkdir()
    (rd / "halted.json").write_text(json.dumps({"status": "halted", "run_base_sha": "a" * 40, "plan": "m.md"}))
    plan = hrr.resolve_fingerprint_plan(tmp_path, rd, "state/sizings/z.yaml")
    assert plan == "a.md"
    rec = _record(hrr.fingerprint_for_run(tmp_path, rd, "state/sizings/z.yaml", plan))
    rec["resume_plan_rel"] = plan
    assert hrr.matches(rec, hrr.fingerprint_for_run(tmp_path, rd, "state/sizings/z.yaml", hrr.resolve_fingerprint_plan(tmp_path, rd, "state/sizings/z.yaml")))
    sizing.write_text("plan: b.md\n", encoding="utf-8")
    now_plan = hrr.resolve_fingerprint_plan(tmp_path, rd, "state/sizings/z.yaml")
    assert now_plan == "b.md"
    assert not hrr.matches(rec, hrr.fingerprint_for_run(tmp_path, rd, "state/sizings/z.yaml", now_plan))


def test_in_backoff_honours_the_window() -> None:
    assert hrr.in_backoff({"retry_not_before": 100.0}, 99.0)
    assert not hrr.in_backoff({"retry_not_before": 100.0}, 100.0)
    assert not hrr.in_backoff({"retry_not_before": None}, 0.0)
    assert not hrr.in_backoff({}, 0.0)


def test_missing_and_corrupt(tmp_path: Path) -> None:
    assert hrr.read(tmp_path, 1000) is hrr.MISSING
    (tmp_path / hrr.RESUME_FILE).write_text("{not json")
    assert hrr.read(tmp_path, 1000) is hrr.MISSING
    (tmp_path / hrr.RESUME_FILE).write_text('{"schema": "x"}')
    assert hrr.read(tmp_path, 1000) is hrr.MISSING


@pytest.mark.deliberate_wall_clock(reason="bounds a stalled record read that must return the sentinel at its deadline")
def test_stalled_read_returns_sentinel_without_raising_and_one_in_flight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "f.bin").write_bytes(b"x")
    gate = threading.Event()
    monkeypatch.setattr(hrr, "_read_file", lambda p: (gate.wait(5), b"x")[1])
    t0 = time.perf_counter()
    assert hrr.bounded_read(tmp_path / "f.bin", 50) is hrr.STALLED
    assert time.perf_counter() - t0 < 1
    t1 = time.perf_counter()
    assert hrr.bounded_read(tmp_path / "f.bin", 5000) is hrr.STALLED  # outstanding read: immediate
    assert time.perf_counter() - t1 < 0.5
    gate.set()
    for _ in range(100):
        if hrr.bounded_read(tmp_path / "f.bin", 1000) == b"x":
            break
        time.sleep(0.02)
    else:
        pytest.fail("in-flight slot never freed")


def test_stalled_record_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fp = _setup(tmp_path)
    hrr.write(tmp_path / "run", _record(fp))
    gate = threading.Event()
    monkeypatch.setattr(hrr, "_read_file", lambda p: (gate.wait(5), b"")[1])
    assert hrr.read(tmp_path / "run", 30) is hrr.STALLED
    gate.set()
    time.sleep(0.1)


def test_fingerprint_for_run_is_stable_when_head_advances(tmp_path: Path) -> None:
    import json

    (tmp_path / "plan.md").write_bytes(b"plan v1")
    (tmp_path / "sizing.yaml").write_bytes(b"sizing v1")
    rd = tmp_path / "rd"
    rd.mkdir()
    (rd / "halted.json").write_text(json.dumps({"status": "halted", "run_base_sha": "a" * 40, "plan": None}))
    producer = hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md")
    record = hrr.build_record(
        composed_script_rel=None, hoisted_fragments={}, gate_verdict={}, landed_state_sha=None,
        fingerprint=producer, resume_plan_rel="plan.md",
    )
    consumer = hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", record["resume_plan_rel"])
    assert producer == consumer and producer["halt_head"] == "a" * 40
    assert hrr.matches(record, consumer)


def _lineage_run(root, run_id, halted: str = "criterion", **links):
    import json

    from coordinator_core.ops.dispatch_emit.ask_contract import STOP_AFTER_PLAN, record_dir, write_stop_after_marker

    rd = record_dir(root, run_id)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run.json").write_text(json.dumps(links))
    (rd / "halted.json").write_text(json.dumps({"status": "halted", "halted": halted, "run_base_sha": "a" * 40}))
    return rd, lambda: write_stop_after_marker(rd, STOP_AFTER_PLAN)


def test_inherited_stop_after_follows_the_ancestor_chain_and_ends_at_a_discharged_park(tmp_path: Path) -> None:
    parent, mark = _lineage_run(tmp_path, "ask-parent")
    mark()
    child, _ = _lineage_run(tmp_path, "warp-child", chain_parent="ask-parent")
    assert hrr.inherited_stop_after(tmp_path, child) == "plan"
    parked, _ = _lineage_run(tmp_path, "warp-parked", halted="parked", chain_parent="ask-parent")
    assert hrr.inherited_stop_after(tmp_path, parked) is None
    free, _ = _lineage_run(tmp_path, "warp-free")
    assert hrr.inherited_stop_after(tmp_path, free) is None


def test_a_record_built_before_the_lineage_gained_a_park_is_not_served_after_it(tmp_path: Path) -> None:
    (tmp_path / "plan.md").write_bytes(b"plan v1")
    (tmp_path / "sizing.yaml").write_bytes(b"sizing v1")
    parent, mark = _lineage_run(tmp_path, "ask-parent")
    child, _ = _lineage_run(tmp_path, "warp-child", chain_parent="ask-parent")
    before = hrr.fingerprint_for_run(tmp_path, child, "sizing.yaml", "plan.md")
    record = hrr.build_record(
        composed_script_rel=None, hoisted_fragments={}, gate_verdict={}, landed_state_sha=None,
        fingerprint=before, resume_plan_rel="plan.md", stop_after=before["stop_after"],
    )
    assert record["stop_after"] is None
    assert hrr.matches(record, hrr.fingerprint_for_run(tmp_path, child, "sizing.yaml", "plan.md"))
    mark()
    after = hrr.fingerprint_for_run(tmp_path, child, "sizing.yaml", "plan.md")
    assert after["stop_after"] == "plan" and not hrr.matches(record, after)


def test_a_record_composed_by_another_engine_is_not_served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    (tmp_path / "plan.md").write_bytes(b"plan v1")
    (tmp_path / "sizing.yaml").write_bytes(b"sizing v1")
    rd = tmp_path / "rd"
    rd.mkdir()
    (rd / "halted.json").write_text(json.dumps({"status": "halted", "run_base_sha": "a" * 40, "plan": None}))
    monkeypatch.setattr(hrr, "engine_sha", lambda: "e" * 40)
    old = hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md")
    record = {**_record(old), "resume_plan_rel": "plan.md"}
    assert old["engine_sha"] == "e" * 40 and hrr.matches(record, hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md"))
    monkeypatch.setattr(hrr, "engine_sha", lambda: "f" * 40)
    assert not hrr.matches(record, hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md"))
    legacy = {k: v for k, v in old.items() if k != "engine_sha"}
    assert not hrr.matches({**_record(legacy), "resume_plan_rel": "plan.md"}, hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md"))


def test_hint_round_trips_per_sizing_and_refuses_an_unsafe_id(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr

    hrr.write_hint(tmp_path, "state/a.yaml", "warp-a-20261029T010101-abc123")
    assert hrr.read_hint(tmp_path, "state/a.yaml") == "warp-a-20261029T010101-abc123"
    assert hrr.read_hint(tmp_path, "state/b.yaml") is None
    hrr.write_hint(tmp_path, "state/c.yaml", "../escape")
    assert hrr.read_hint(tmp_path, "state/c.yaml") is None


def test_refire_record_names_script_sha_engine_and_time(tmp_path: Path) -> None:
    import hashlib

    script = tmp_path / "s.mjs"
    script.write_bytes(b"// body")
    rd = tmp_path / "run"
    hrr.write_refire_record(rd, script, "stored", "c" * 40, 123.5)
    hrr.write_refire_record(rd, script, "launcher", None, 124.5)
    lines = [json.loads(x) for x in (rd / hrr.REFIRE_LOG_FILE).read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2
    assert lines[0]["script_path"] == script.as_posix()
    assert lines[0]["script_sha256"] == hashlib.sha256(b"// body").hexdigest()
    assert lines[0]["composed_by_engine_sha"] == "c" * 40
    assert lines[0]["engine_sha"] == hrr.engine_sha()
    assert lines[0]["launched_at"] == 123.5
    assert lines[1]["kind"] == "launcher" and lines[1]["composed_by_engine_sha"] is None


def test_latest_launcher_returns_the_newest_line_and_none_on_missing_or_corrupt(tmp_path: Path) -> None:
    script = tmp_path / "s.mjs"
    script.write_bytes(b"// body")
    rd = tmp_path / "run"
    assert hrr.latest_launcher(rd) is None
    hrr.write_refire_record(rd, script, "stored", None, 1.0)
    hrr.write_refire_record(rd, script, "launcher", None, 2.5)
    assert hrr.latest_launcher(rd) == {"script_path": script.as_posix(), "launched_at": 2.5, "kind": "launcher"}
    log = rd / hrr.REFIRE_LOG_FILE
    with open(log, "a", encoding="utf-8") as fh:
        fh.write("{not json\n\n")
    assert hrr.latest_launcher(rd) is None
    log.write_text("", encoding="utf-8")
    assert hrr.latest_launcher(rd) is None
    log.write_text('{"script_path": "x"}\n', encoding="utf-8")
    assert hrr.latest_launcher(rd) is None


def test_latest_launcher_reads_only_the_tail_of_a_long_log(tmp_path: Path) -> None:
    rd = tmp_path / "run"
    rd.mkdir()
    old = json.dumps({"script_path": "old", "launched_at": 1.0, "kind": "stored", "pad": "x" * 100})
    new = json.dumps({"script_path": "new", "launched_at": 9.0, "kind": "launcher"})
    (rd / hrr.REFIRE_LOG_FILE).write_text((old + "\n") * 2000 + new + "\n", encoding="utf-8")
    assert hrr.latest_launcher(rd) == {"script_path": "new", "launched_at": 9.0, "kind": "launcher"}


def test_bounded_reads_reuse_one_worker_thread(tmp_path: Path) -> None:
    f = tmp_path / "a.json"
    f.write_bytes(b"{}")
    hrr.bounded_read(f, 1000)
    before = threading.active_count()
    for _ in range(20):
        assert hrr.bounded_read(f, 1000) == b"{}"
    assert threading.active_count() <= before


def test_stalled_read_does_not_block_the_next_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    slow, fast = tmp_path / "slow.json", tmp_path / "fast.json"
    slow.write_bytes(b"s")
    fast.write_bytes(b"f")
    release = threading.Event()
    real = hrr._read_file

    def gated(path) -> bytes:
        if path.name == "slow.json":
            release.wait(5)
        return real(path)

    monkeypatch.setattr(hrr, "_read_file", gated)
    try:
        assert hrr.bounded_read(slow, 20) is hrr.STALLED
        assert hrr.bounded_read(fast, 1000) == b"f"
    finally:
        release.set()


@pytest.mark.parametrize("status,written", [("landed", False), ("closed", False), ("halted", True), ("resumed", True)])
def test_write_drops_the_record_of_a_finished_run(tmp_path: Path, status, written) -> None:
    fp = _setup(tmp_path)
    rd = tmp_path / "run"
    rd.mkdir()
    (rd / "halted.json").write_text(json.dumps({"status": status}))
    target = hrr.write(rd, _record(fp))
    assert target == rd / "resume.json"
    assert target.exists() is written


@pytest.mark.parametrize("status,written", [("landed", False), ("closed", False), ("halted", True)])
def test_refire_record_dropped_for_a_finished_run(tmp_path: Path, status, written) -> None:
    rd = tmp_path / "run"
    rd.mkdir()
    (rd / "halted.json").write_text(json.dumps({"status": status}))
    script = tmp_path / "s.py"
    script.write_text("x")
    hrr.write_refire_record(rd, script, "stored", None, 1.0)
    assert (rd / hrr.REFIRE_LOG_FILE).exists() is written


def test_write_without_a_marker_still_writes_the_record(tmp_path: Path) -> None:
    fp = _setup(tmp_path)
    assert hrr.write(tmp_path / "fresh", _record(fp)).exists()


def test_await_inflight_waits_for_the_stalled_read_and_plain_reads_still_refuse(tmp_path, monkeypatch):
    f = tmp_path / "m.json"
    f.write_bytes(b'{"k": 1}')
    gate = threading.Event()
    real = hrr._read_file
    monkeypatch.setattr(hrr, "_read_file", lambda p: (gate.wait(5), real(p))[1])
    try:
        assert hrr.bounded_json_state(f, 20) is hrr.STALLED
        assert hrr.bounded_json_state(f, 20, await_inflight=False) is hrr.STALLED  # plain retry stays deduped
        assert hrr.bounded_json_state(f, 60, await_inflight=True) is hrr.STALLED  # still stalled: bounded
        threading.Timer(0.1, gate.set).start()
        assert hrr.bounded_json_state(f, 2000, await_inflight=True) == {"k": 1}
    finally:
        gate.set()


def test_json_state_tells_missing_malformed_and_object_apart(tmp_path):
    assert hrr.bounded_json_state(tmp_path / "none.json") is hrr.MISSING
    bad, arr, big = tmp_path / "bad.json", tmp_path / "arr.json", tmp_path / "big.json"
    bad.write_bytes(b"{nope")
    arr.write_bytes(b"[1]")
    big.write_bytes(b'{"k": "' + b"x" * 100 + b'"}')
    assert hrr.bounded_json_state(bad) is hrr.MALFORMED
    assert hrr.bounded_json_state(arr) is hrr.MALFORMED
    assert hrr.bounded_json_state(big, max_bytes=20) is hrr.MALFORMED
    assert hrr.bounded_json_object(bad) is None and hrr.bounded_json_object(tmp_path / "none.json") is None


def _roll_to(monkeypatch: pytest.MonkeyPatch, sha: str) -> None:
    monkeypatch.setattr(hrr, "_ENGINE_IDENTITY", [{"sha": sha, "basis": "published-stamp", "source_head": sha}])


def test_engine_sha_is_the_resolver_identity_sha(monkeypatch: pytest.MonkeyPatch) -> None:
    _roll_to(monkeypatch, "a" * 40)
    assert hrr.engine_sha() == "a" * 40


def test_first_write_pins_launch_identity_and_adds_no_terminal_sha(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _roll_to(monkeypatch, "a" * 40)
    rd = tmp_path / "run"
    hrr.write(rd, _record(_setup(tmp_path)))
    rec = hrr.read(rd, 1000)
    assert rec["launch_engine_identity"]["sha"] == "a" * 40
    assert "terminal_engine_sha" not in rec


def test_a_later_write_after_a_roll_keeps_launch_identity_and_names_terminal_sha(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fp = _setup(tmp_path)
    rd = tmp_path / "run"
    _roll_to(monkeypatch, "a" * 40)
    hrr.write(rd, _record(fp))
    _roll_to(monkeypatch, "b" * 40)
    hrr.write(rd, _record(fp))
    rec = hrr.read(rd, 1000)
    assert rec["launch_engine_identity"]["sha"] == "a" * 40
    assert rec["terminal_engine_sha"] == "b" * 40
    _roll_to(monkeypatch, "a" * 40)
    hrr.write(rd, _record(fp))
    rec = hrr.read(rd, 1000)
    assert rec["launch_engine_identity"]["sha"] == "a" * 40 and "terminal_engine_sha" not in rec


def test_the_fingerprint_engine_sha_still_reads_a_foreign_record_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rd = tmp_path / "run"
    _setup(tmp_path)
    _roll_to(monkeypatch, "a" * 40)
    record = _record(hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md"))
    hrr.write(rd, record)
    _roll_to(monkeypatch, "b" * 40)
    assert not hrr.matches(record, hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md"))


def _provider_plugin(tmp_path: Path, agent_text: str) -> Path:
    plugin = tmp_path / "plug"
    (plugin / "agents").mkdir(parents=True, exist_ok=True)
    (plugin / "pre-planning-stage.json").write_text(json.dumps({"selects": "plug:belt"}), encoding="utf-8")
    (plugin / "agents" / "belt.md").write_text(agent_text, encoding="utf-8")
    return plugin


def test_provider_prompt_hash_changes_with_the_selected_agent_file_and_the_declaration(tmp_path: Path) -> None:
    plugin = _provider_plugin(tmp_path, "old role")
    first = hrr.provider_prompt_sha256(roots=[plugin])
    assert first == hrr.provider_prompt_sha256(roots=[plugin])
    (plugin / "agents" / "belt.md").write_text("new role", encoding="utf-8")
    second = hrr.provider_prompt_sha256(roots=[plugin])
    assert second != first
    (plugin / "pre-planning-stage.json").write_text(json.dumps({"selects": "plug:belt", "model": "opus"}), encoding="utf-8")
    assert hrr.provider_prompt_sha256(roots=[plugin]) != second


def test_provider_prompt_hash_reads_an_unresolved_agent_unequal_to_a_resolved_one(tmp_path: Path) -> None:
    plugin = _provider_plugin(tmp_path, "role")
    resolved = hrr.provider_prompt_sha256(roots=[plugin])
    (plugin / "agents" / "belt.md").unlink()
    assert hrr.provider_prompt_sha256(roots=[plugin]) != resolved


def test_fingerprint_stores_provider_hash_and_a_record_without_it_is_stale(tmp_path: Path) -> None:
    rd = tmp_path / "run"
    rd.mkdir()
    fp = hrr.fingerprint_for_run(tmp_path, rd, "sizing.yaml", "plan.md", provider_text="p" * 64)
    assert fp["provider_prompt_sha256"] == "p" * 64
    fp["halt_head"] = "h" * 40
    rec = {**_record({**fp}), "resume_plan_rel": "plan.md"}
    assert hrr.matches(rec, dict(fp))
    assert not hrr.matches(rec, {**fp, "provider_prompt_sha256": "q" * 64})
    legacy = {k: v for k, v in fp.items() if k != "provider_prompt_sha256"}
    assert not hrr.matches({**_record(legacy), "resume_plan_rel": "plan.md"}, dict(fp))


_NOW = 100000.0


def _run_dir(tmp_path: Path, status=None) -> Path:
    rd = tmp_path / "run-abc"
    rd.mkdir()
    if status:
        (rd / "halted.json").write_text(json.dumps({"status": status}))
    return rd


def _claim(rd: Path, **fields) -> None:
    (rd / hrr.BUILDING_FILE).write_text(json.dumps(fields))


def _self_owner() -> dict:
    return {"pid": os.getpid(), "birth": hrr._process_birth(os.getpid())}


def _spent_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    p.wait()
    return p.pid


def _receipts(rd: Path) -> list:
    path = rd / hrr.RECLAIM_RECEIPTS_FILE
    return [json.loads(ln) for ln in path.read_text().splitlines()] if path.exists() else []


def test_an_expired_claim_is_reclaimed_with_one_receipt_and_its_live_owner_is_not_signalled(tmp_path: Path) -> None:
    rd = _run_dir(tmp_path, "halted")
    _claim(rd, at=_NOW - 1000, deadline_at=_NOW - 700, owner=None, **_self_owner())
    receipt = hrr.reclaim_recompose(rd, _NOW)
    assert receipt is not None
    assert receipt["reason"] == "expired" and receipt["owner_alive"] is True
    assert receipt["outcome"] == "respooled" and receipt["run_id"] == "run-abc"
    assert not (rd / hrr.BUILDING_FILE).exists()
    assert _receipts(rd) == [receipt]
    assert psutil.pid_exists(os.getpid())
    assert hrr.reclaim_recompose(rd, _NOW) is None
    assert len(_receipts(rd)) == 1


def test_a_dead_owner_is_reclaimed_before_its_deadline(tmp_path: Path) -> None:
    rd = _run_dir(tmp_path, "halted")
    _claim(rd, at=_NOW - 10, deadline_at=_NOW + 290, pid=_spent_pid(), birth=1.0, owner=None)
    receipt = hrr.reclaim_recompose(rd, _NOW)
    assert receipt is not None and receipt["reason"] == "owner_gone" and receipt["owner_alive"] is False
    assert [r["reason"] for r in _receipts(rd)] == ["owner_gone"]
    assert not (rd / hrr.BUILDING_FILE).exists()


def test_a_birth_mismatched_owner_is_reclaimed_before_its_deadline(tmp_path: Path) -> None:
    rd = _run_dir(tmp_path, "halted")
    me = _self_owner()
    _claim(rd, at=_NOW - 10, deadline_at=_NOW + 290, pid=me["pid"], birth=me["birth"] - 5000, owner=None)
    receipt = hrr.reclaim_recompose(rd, _NOW)
    assert receipt is not None and receipt["reason"] == "owner_mismatch"
    assert len(_receipts(rd)) == 1


@pytest.mark.parametrize("status,reason", [("landed", "run_landed"), ("closed", "run_closed")])
def test_any_claim_on_a_finished_run_is_reclaimed_and_reported(tmp_path: Path, status, reason) -> None:
    rd = _run_dir(tmp_path, status)
    _claim(rd, at=_NOW - 5, deadline_at=_NOW + 295, owner=None, **_self_owner())
    receipt = hrr.reclaim_recompose(rd, _NOW)
    assert receipt is not None and receipt["reason"] == reason and receipt["outcome"] == "reported"
    assert not (rd / hrr.BUILDING_FILE).exists()
    assert [r["reason"] for r in _receipts(rd)] == [reason]


def test_a_live_in_deadline_owner_on_a_halted_run_is_not_reclaimed(tmp_path: Path) -> None:
    rd = _run_dir(tmp_path, "halted")
    _claim(rd, at=_NOW - 10, deadline_at=_NOW + 290, owner=None, **_self_owner())
    assert hrr.reclaim_recompose(rd, _NOW) is None
    assert (rd / hrr.BUILDING_FILE).exists() and _receipts(rd) == []


def test_no_claim_reclaims_nothing(tmp_path: Path) -> None:
    assert hrr.reclaim_recompose(_run_dir(tmp_path, "halted"), _NOW) is None


def test_a_legacy_bare_timestamp_claim_reads_a_default_deadline(tmp_path: Path) -> None:
    rd = _run_dir(tmp_path, "halted")
    stamp = rd / hrr.BUILDING_FILE
    stamp.write_text(str(_NOW - 10))
    assert hrr._read_claim(stamp)[3] == _NOW - 10 + hrr.RECOMPOSE_TTL_S
    assert hrr.reclaim_recompose(rd, _NOW) is None
    stamp.write_text(json.dumps({"at": _NOW - 1000}))
    receipt = hrr.reclaim_recompose(rd, _NOW)
    assert receipt is not None and receipt["reason"] == "expired"


def test_claim_and_stamp_carry_the_deadline_and_owner_record(tmp_path: Path) -> None:
    rd = _run_dir(tmp_path, "halted")
    assert hrr.claim_recompose(rd, _NOW, hrr.RECOMPOSE_TTL_S) is True
    claim = json.loads((rd / hrr.BUILDING_FILE).read_text())
    assert claim["at"] == _NOW and claim["deadline_at"] == _NOW + hrr.RECLAIM_DEADLINE_S and claim["owner"] is None
    hrr.stamp_recompose_builder(rd, os.getpid())
    stamped = json.loads((rd / hrr.BUILDING_FILE).read_text())
    assert stamped["pid"] == os.getpid() and stamped["deadline_at"] == claim["deadline_at"]
    assert stamped["owner"].startswith(f"{os.getpid()}:")


def test_recompose_in_flight_honours_the_deadline(tmp_path: Path) -> None:
    rd = _run_dir(tmp_path, "halted")
    _claim(rd, at=_NOW - 10, deadline_at=_NOW + 5, **_self_owner())
    assert hrr.recompose_in_flight(rd, _NOW) is True
    assert hrr.recompose_in_flight(rd, _NOW + 6) is False


def test_stale_claim_is_cleared_handed_back_child_survives_and_only_the_abandoned_one_is_reaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "settings-home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.delenv(ec.OWNER_ENV, raising=False)
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    sleeper = [sys.executable, "-c", "import time; time.sleep(120)"]
    keep = ec.spawn_recorded(sleeper, "n1-owner", **kw)
    drop = ec.spawn_recorded(sleeper, "n1-owner", **kw)
    try:
        birth = ec.process_birth(keep.pid)
        handed = ec.hand_back("n1-owner", keep.pid, "project-rag", {"pid": keep.pid, "birth": birth})
        assert handed["ok"] is True
        rd = _run_dir(tmp_path, "halted")
        _claim(rd, at=_NOW - 1000, deadline_at=_NOW - 700, pid=_spent_pid(), birth=1.0, owner="n1-owner")
        receipt = hrr.reclaim_recompose(rd, _NOW)
        assert receipt is not None and receipt["reason"] == "owner_gone"
        assert [r["pid"] for r in receipt["reaped"]] == [drop.pid]
        assert not (rd / hrr.BUILDING_FILE).exists() and _receipts(rd) == [receipt]
        drop.wait(timeout=10)
        assert ec._alive(keep.pid) and not ec._alive(drop.pid)
        hb = (home / ec.LEDGER_KEY / ec.HANDBACKS_FILE).read_text().splitlines()
        assert json.loads(hb[0])["child_pid"] == keep.pid
    finally:
        for p in (keep, drop):
            try:
                p.kill()
                p.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass


def _bump(path: Path, data: bytes) -> None:
    """Rewrite `path` with `data` and move its mtime forward, so the stat key changes on any filesystem."""
    before = path.stat().st_mtime_ns
    path.write_bytes(data)
    os.utime(path, ns=(before + 5_000_000_000, before + 5_000_000_000))


def _plugin(tmp_path: Path, name: str = "plug", agent: bytes = b"agent v1") -> Path:
    root = tmp_path / name
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name}))
    (root / "agents").mkdir()
    (root / "agents" / "reviewer.md").write_bytes(agent)
    (root / "pre-planning-stage.json").write_text(json.dumps({"selects": f"{name}:reviewer"}))
    for f in root.rglob("*"):
        _age(f)
    return root


def _age(path: Path) -> None:
    """Back-date `path` past the racy window so its stat signature may key a memo entry."""
    old = time.time_ns() - 60_000_000_000
    os.utime(path, ns=(old, old))


@pytest.fixture
def fresh_memos():
    hrr._FILE_SHA_MEMO.clear()
    hrr._WORKFLOW_SHA_MEMO.clear()
    hrr._PROVIDER_ROOT_MEMO.clear()
    yield
    hrr._FILE_SHA_MEMO.clear()
    hrr._WORKFLOW_SHA_MEMO.clear()
    hrr._PROVIDER_ROOT_MEMO.clear()


def test_unchanged_file_is_not_rehashed_and_an_edit_changes_the_hash(tmp_path: Path, fresh_memos, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = tmp_path / "plan.md"
    plan.write_bytes(b"plan v1")
    _age(plan)
    first = hrr.fingerprint_of(tmp_path, "plan.md", None, "h")
    reads: list = []
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: (reads.append(self), real(self))[1])
    assert hrr.fingerprint_of(tmp_path, "plan.md", None, "h") == first
    assert plan not in reads
    _bump(plan, b"plan v2")
    second = hrr.fingerprint_of(tmp_path, "plan.md", None, "h")
    assert second["plan_sha256"] != first["plan_sha256"] and plan in reads
    plan.unlink()
    assert hrr.fingerprint_of(tmp_path, "plan.md", None, "h")["plan_sha256"] is None


def test_same_size_rewrite_with_a_new_mtime_is_rehashed(tmp_path: Path, fresh_memos) -> None:
    plan = tmp_path / "plan.md"
    plan.write_bytes(b"aaaa")
    _age(plan)
    first = hrr.fingerprint_of(tmp_path, "plan.md", None, "h")["plan_sha256"]
    _bump(plan, b"bbbb")
    assert hrr.fingerprint_of(tmp_path, "plan.md", None, "h")["plan_sha256"] != first


def test_a_just_written_file_is_never_memoised(tmp_path: Path, fresh_memos) -> None:
    plan = tmp_path / "plan.md"
    plan.write_bytes(b"aaaa")
    stat = plan.stat()
    first = hrr.fingerprint_of(tmp_path, "plan.md", None, "h")["plan_sha256"]
    plan.write_bytes(b"bbbb")
    os.utime(plan, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert hrr.fingerprint_of(tmp_path, "plan.md", None, "h")["plan_sha256"] != first
    assert hrr._FILE_SHA_MEMO == {}


def test_provider_hash_is_memoised_and_follows_declaration_agent_and_root_changes(tmp_path: Path, fresh_memos, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _plugin(tmp_path)
    base = hrr.provider_prompt_sha256([root])
    reads: list = []
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: (reads.append(self), real(self))[1])
    assert hrr.provider_prompt_sha256([root]) == base and reads == []
    _bump(root / "agents" / "reviewer.md", b"agent v2")
    changed_agent = hrr.provider_prompt_sha256([root])
    assert changed_agent != base and reads
    _bump(root / "pre-planning-stage.json", json.dumps({"selects": "plug:other", "x": 1}).encode())
    changed_decl = hrr.provider_prompt_sha256([root])
    assert changed_decl != changed_agent
    other = _plugin(tmp_path, "second")
    added = hrr.provider_prompt_sha256([root, other])
    assert added != changed_decl
    assert hrr.provider_prompt_sha256([root]) == changed_decl


def test_memoised_provider_hash_equals_the_uncached_recomputation(tmp_path: Path, fresh_memos) -> None:
    roots = [_plugin(tmp_path, "a"), _plugin(tmp_path, "b", agent=b"other")]
    warm = hrr.provider_prompt_sha256(roots)
    assert hrr.provider_prompt_sha256(roots) == warm
    hrr._PROVIDER_ROOT_MEMO.clear()
    assert hrr.provider_prompt_sha256(roots) == warm


def test_a_moved_git_index_mtime_does_not_invalidate_the_memo(tmp_path: Path, fresh_memos, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".git").mkdir()
    index = tmp_path / ".git" / "index"
    index.write_bytes(b"i")
    (tmp_path / "plan.md").write_bytes(b"plan")
    _age(tmp_path / "plan.md")
    _age(index)
    first = hrr.fingerprint_of(tmp_path, "plan.md", None, "h")
    _bump(index, b"ii")
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail(f"rehashed {self}"))
    assert hrr.fingerprint_of(tmp_path, "plan.md", None, "h") == first


def test_workflow_hash_is_memoised_and_follows_the_source_files(tmp_path: Path, fresh_memos, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit.ask_roadmap import ROADMAP_BLITZ_SOURCE
    from coordinator_core.warm import caller_context

    wf = tmp_path / "workflows"
    wf.mkdir()
    (wf / "plan-blitz.mjs").write_text("plan v1", encoding="utf-8")
    rb = tmp_path.joinpath(*ROADMAP_BLITZ_SOURCE)
    rb.write_text("roadmap v1", encoding="utf-8")
    _age(wf / "plan-blitz.mjs")
    _age(rb)
    ctx = caller_context.CallerContext(plugin_root=str(tmp_path), cwd=None, session_id=None, agent_id=None, pid=None)
    monkeypatch.setattr(caller_context, "resolve_caller_context", lambda payload=None: ctx)
    first = hrr.workflow_text_sha256()
    reads: list = []
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: (reads.append(self), real(self, *a, **k))[1])
    assert hrr.workflow_text_sha256() == first and reads == []
    _bump(wf / "plan-blitz.mjs", b"plan v2")
    assert hrr.workflow_text_sha256() != first
    hrr._WORKFLOW_SHA_MEMO.clear()
    assert hrr.workflow_text_sha256() == hrr.workflow_text_sha256()


def test_a_patched_loader_is_never_served_from_the_memo(tmp_path: Path, fresh_memos, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import ask_plan_blitz

    text = {"v": "one"}
    monkeypatch.setattr(ask_plan_blitz, "load_plan_blitz_text", lambda plugin_root=None: text["v"])
    first = hrr.workflow_text_sha256()
    text["v"] = "two"
    assert hrr.workflow_text_sha256() != first


def test_two_readers_at_once_both_get_a_healthy_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "f.bin").write_bytes(b"x")
    began, gate = threading.Event(), threading.Event()
    monkeypatch.setattr(hrr, "_read_file", lambda p: (began.set(), gate.wait(5), b"x")[2])
    said: list = []
    first = threading.Thread(target=lambda: said.append(hrr.bounded_read(tmp_path / "f.bin", 5000)))
    first.start()
    assert began.wait(5)
    threading.Timer(0.05, gate.set).start()
    assert hrr.bounded_read(tmp_path / "f.bin", 5000) == b"x"
    first.join(5)
    assert said == [b"x"]
