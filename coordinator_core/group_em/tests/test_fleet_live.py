"""fleet_live record contract: field set, timed_out row, normalization."""

import json
import os
import subprocess

import pytest

from coordinator_core.group_em import box_registry, box_transport
from coordinator_core.group_em import fleet_live as fl

LAST = {
    "cores": 24,
    "cpu_model": "X",
    "ram_total_mb": 98304,
    "commit_limit_mb": 120000,
    "gpus": [{"index": 0, "name": "G", "vram_total_mib": 24576, "vram_used_mib": 900, "util_pct": 7}],
    "disks": [{"mount": "C:", "total_gb": 1000, "free_gb": 50, "floor_gb": 20}],
    "load5": 3.0,
    "commit_used_mb": 5000,
}


def test_fields_cover_brief_axes_and_commit():
    for f in ("box", "state", "cores", "cpu_model", "ram_total_mb", "commit_limit_mb", "gpus", "disks",
              "load5", "ram_free_mb", "commit_used_mb", "vram_used_mib", "sessions", "gpu_slot_holder",
              "editor_slot_holder", "top_cpu", "top_ram", "maxima_source"):
        assert f in fl.FIELDS
    assert len(set(fl.FIELDS)) == len(fl.FIELDS)
    assert fl.STATES == ("ok", "timed_out", "unreachable", "error", "op_missing", "busy")
    for f in ("alias", "os", "cpu_pct", "gpu_util_pct", "jobs", "sampled_at", "last_seen"):
        assert f in fl.FIELDS


def test_box_alias_derivation():
    assert fl.box_alias({"alias": " Gipsy "}) == "gipsy"
    ssh = lambda h: {"transport": {"kind": "ssh", "host": h}}  # noqa: E731
    assert fl.box_alias(ssh("Mini.local")) == "mini"
    assert fl.box_alias(ssh("user@Machine-b.lan")) == "machine-b"
    assert fl.box_alias(ssh("10.0.0.5"), local_hostname="MACHINE-A.corp") == "machine-a"
    assert fl.box_alias({"box_id": "x"}, local_hostname="Machine-a") == "machine-a"
    assert fl.box_alias({}, local_hostname="") == "local"


def test_timed_out_row_carries_identity_and_last_seen():
    lk = dict(LAST, alias="gipsy", os="windows", last_seen="2026-11-22T00:00:00Z")
    row = fl.timed_out_row("b", lk, state="op_missing")
    assert row["state"] == "op_missing"
    assert row["alias"] == "gipsy" and row["os"] == "windows" and row["last_seen"] == "2026-11-22T00:00:00Z"
    for f in fl.USE_FIELDS + ("sampled_at",):
        assert row[f] is None


def test_last_known_round_trip_and_unreadable(tmp_path):
    path = tmp_path / "group-em" / "fleet-capacity-cache.json"
    assert fl.read_last_known(path) == {}
    ok = fl.normalize_row("b", dict(LAST, state="ok", alias="b", os="linux", sampled_at="T1", cpu_pct=9))
    assert ok["last_seen"] == "T1"
    rec = fl.maxima_record(ok)
    assert rec["gpus"][0]["vram_used_mib"] is None and "cpu_pct" not in rec and rec["last_seen"] == "T1"
    fl.write_last_known({"b": rec}, path)
    assert fl.read_last_known(path) == {"b": rec}
    path.write_text("{not json", "utf-8")
    assert fl.read_last_known(path) == {}
    path.write_text("[1]", "utf-8")
    assert fl.read_last_known(path) == {}
    path.write_text('{"a": 1, "b": {"cores": 2}}', "utf-8")
    assert fl.read_last_known(path) == {"b": {"cores": 2}}


def test_last_known_path_under_settings_home(tmp_path):
    p = fl.last_known_path(tmp_path)
    assert p == tmp_path / "group-em" / "fleet-capacity-cache.json"


def test_timed_out_row_carries_maxima_and_nulls_use():
    row = fl.timed_out_row("gipsy", LAST, maxima_source="record:gipsy")
    assert set(row) == set(fl.FIELDS)
    assert row["state"] == "timed_out" and row["box"] == "gipsy"
    assert row["cores"] == 24 and row["ram_total_mb"] == 98304 and row["commit_limit_mb"] == 120000
    assert row["maxima_source"] == "record:gipsy"
    for f in fl.USE_FIELDS:
        assert row[f] is None
    assert row["gpus"][0]["vram_total_mib"] == 24576 and row["gpus"][0]["vram_used_mib"] is None
    assert row["disks"][0]["total_gb"] == 1000 and row["disks"][0]["free_gb"] is None
    assert LAST["gpus"][0]["vram_used_mib"] == 900


def test_timed_out_row_without_last_known_has_null_source():
    for lk in (None, {}, "junk"):
        row = fl.timed_out_row("b", lk)
        assert row["state"] == "timed_out" and row["maxima_source"] is None
        assert all(row[f] is None for f in fl.MAXIMA_FIELDS)


def test_unreachable_state_and_unknown_state_fallback():
    assert fl.timed_out_row("b", LAST, state="unreachable")["state"] == "unreachable"
    assert fl.timed_out_row("b", LAST, state="bogus")["state"] == "timed_out"


def _fresh(box, **over):
    return dict(LAST, cores=8, alias=box, os="linux", cpu_pct=10, ram_free_mb=2048, vram_used_mib=900,
                gpu_util_pct=7, sessions=2, jobs=[{"a": 1}], sampled_at=1000.0, **over)


def _recs(*ids):
    return [{"box_id": i, "transport": {"kind": "ssh", "host": f"{i}.lan"}} for i in ids]


def _gather(invoke, cache, ids=("far",), **kw):
    return fl.gather(_recs("me", *ids), timeout=kw.pop("timeout", 1.0), invoke=invoke, cache_path=cache,
                     local_sample=lambda: _fresh("me"), local_id="me", now=1000.0, **kw)


def _by(rows):
    return {r["box"]: r for r in rows}


def test_gather_ok_writes_cache_and_local_is_in_process(tmp_path):
    cache = tmp_path / "c.json"
    calls = []

    def invoke(box, op, params, timeout):
        calls.append((box["box_id"], op, params))
        return {"ok": True, "reply": {"row": _fresh("far")}}

    rows = _by(_gather(invoke, cache))
    assert calls == [("far", "groupem.capacity_local", {})]
    assert rows["me"]["state"] == rows["far"]["state"] == "ok"
    assert set(fl.read_last_known(cache)) == {"me", "far"}


def test_gather_timeout_returns_fast_and_keeps_last_known(tmp_path):
    import time

    cache = tmp_path / "c.json"
    fl.write_last_known({"far": fl.maxima_record(fl.normalize_row("far", _fresh("far", state="ok")))}, cache)

    def invoke(box, op, params, timeout):
        time.sleep(3)
        return {"ok": True, "reply": {"row": _fresh("far")}}

    t0 = time.monotonic()
    rows = _by(_gather(invoke, cache, timeout=0.4))
    assert time.monotonic() - t0 < 2.5  # under the 3s hang: proves the call did not wait for it
    far = rows["far"]
    assert far["state"] == "timed_out" and far["cores"] == 8 and far["last_seen"] == 1000.0
    assert far["cpu_pct"] is None and rows["me"]["state"] == "ok"


def test_gather_failure_reason_mapping(tmp_path):
    cases = [
        ({"ok": False, "state": "unknown", "reason": "ssh_timeout"}, "timed_out"),
        ({"ok": False, "state": "unknown", "reason": "remote_error"}, "op_missing"),
        ({"ok": False, "state": "unknown", "reason": "ssh_exit_1",
          "stderr": "Method not found: 'groupem.capacity_local'"}, "op_missing"),
        ({"ok": False, "state": "unknown", "reason": "box_busy"}, "busy"),
        ({"ok": False, "state": "unknown", "reason": "rate_limited"}, "busy"),
        ({"ok": False, "state": "unknown", "reason": "box_lock_unavailable"}, "busy"),
        ({"ok": False, "state": "unknown", "reason": "ssh_exit_255"}, "unreachable"),
        ({"ok": True, "reply": {"error": "boom"}}, "error"),
    ]
    for reply, state in cases:
        row =_by(_gather(lambda b, o, p, timeout, r=reply: r, tmp_path / "c.json"))["far"]
        assert row["state"] == state, reply
        assert row["maxima_source"] is None and row["reason"]


def test_gather_ok_then_unreachable_carries_maxima_and_flags_power_on(tmp_path):
    cache = tmp_path / "c.json"
    _gather(lambda b, o, p, timeout: {"ok": True, "reply": {"row": _fresh("far")}}, cache)
    down = {"ok": False, "state": "unknown", "reason": "ssh_exit_255"}
    rows = _gather(lambda b, o, p, timeout: down, cache)
    far = _by(rows)["far"]
    assert far["state"] == "unreachable" and far["cores"] == 8 and far["last_seen"] == 1000.0
    assert far["maxima_source"] == "last_known"
    assert fl.read_last_known(cache)["far"]["cores"] == 8
    items = fl.power_on_items(rows)
    assert len(items) == 1 and "far" in items[0] and "power it on?" in items[0]


def test_busy_and_op_missing_get_no_power_on_item(tmp_path):
    for reason in ("box_busy", "remote_error"):
        rows = _gather(lambda b, o, p, timeout, r=reason: {"ok": False, "reason": r}, tmp_path / "c.json")
        assert fl.power_on_items(rows) == []


def test_render_lines_and_never_drops_a_box(tmp_path):
    cache = tmp_path / "c.json"
    _gather(lambda b, o, p, timeout: {"ok": True, "reply": {"row": _fresh("far")}}, cache)
    rows = _gather(lambda b, o, p, timeout: {"ok": False, "reason": "ssh_exit_255"}, cache)
    text = fl.render(rows, now=1060.0)
    lines = text.splitlines()
    assert lines[0] == "FLEET CAPACITY"
    body = [ln for ln in lines[1:] if not ln.startswith("power it on?")]
    assert len(body) == 2
    far = next(ln for ln in body if ln.startswith("far"))
    assert "unknown (ssh_exit_255)" in far and "UNREACHABLE" in far and "MAX 8c" in far
    assert "last seen 1m ago" in far
    me = next(ln for ln in body if ln.startswith("me"))
    assert "NOW cpu 10%" in me and "sess 2" in me and "jobs 1" in me and me.endswith("1m ago")
    assert sum(ln.startswith("power it on?") for ln in lines) == 1


def test_normalize_row():
    row = fl.normalize_row("b", {"state": "ok", "cores": 4, "extra": 1})
    assert set(row) == set(fl.FIELDS) and row["cores"] == 4 and row["box"] == "b"
    assert fl.normalize_row("b", {"state": "weird"})["state"] == "ok"
    assert fl.normalize_row("b", None)["state"] == "error"


def _home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    box_registry.ensure_identity(home)
    return home


def _reg(home, box_id, root, host, at):
    box_registry.register(root, {}, directory=home / "state" / "group-em", box_id=box_id,
                          transport={"kind": "ssh", "host": host})
    path = home / "state" / "group-em" / "boxes" / f"{box_id}.json"
    rec = json.loads(path.read_text("utf-8"))
    rec["registered_at"] = at
    path.write_text(json.dumps(rec), "utf-8")


@pytest.mark.skipif(os.name != "nt", reason="a POSIX root is absolute-and-resolvable only off Windows; the collision needs a drive")
def test_far_posix_root_is_not_taken_for_this_box(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    local = box_registry.local_box_id(home)
    _reg(home, "machine-a", str(home), "u@machine-a.local", 5)
    _reg(home, "Mac-mini", "/" + "/".join(home.resolve().parts[1:]), "u@Mac-mini.local", 4)
    boxes = fl.registered_boxes(home)
    assert sorted(b["box_id"] for b in boxes) == sorted([local, "Mac-mini"])
    assert [b["registered_as"] for b in boxes if b["box_id"] == local] == ["machine-a"]


def test_far_windows_box_sharing_this_settings_root_is_its_own_box(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    monkeypatch.setattr(fl.socket, "gethostname", lambda: "machine-a")
    local = box_registry.local_box_id(home)
    _reg(home, "machine-a", str(home), "u@machine-a.local", 5)
    _reg(home, "gipsy", str(home), "gipsy-lan", 6)
    boxes = fl.registered_boxes(home)
    assert sorted(b["box_id"] for b in boxes) == sorted([local, "gipsy"])


def test_alias_rows_of_one_host_collapse_to_the_freshest(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    _reg(home, "gipsy", str(tmp_path / "a"), "u@gipsy.lan", 1)
    _reg(home, "gipsy-windows", str(tmp_path / "b"), "u@gipsy.lan", 9)
    far = [b for b in fl.registered_boxes(home) if b["box_id"] != box_registry.local_box_id(home)]
    assert [b["box_id"] for b in far] == ["gipsy-windows"] and far[0]["aliases"] == ["gipsy"]


def test_gather_on_the_raw_registry_samples_the_local_box_once(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    monkeypatch.setattr(fl.socket, "gethostname", lambda: "machine-a")
    local = box_registry.local_box_id(home)
    _reg(home, "machine-a", str(home), "u@machine-a.local", 5)
    samples = []
    rows = fl.gather(timeout=1.0, invoke=lambda *a, **k: {"ok": False}, cache_path=tmp_path / "c" / "c.json",
                     local_sample=lambda: samples.append(1) or _fresh(local), now=1000.0)
    assert [r["box"] for r in rows] == [local] and len(samples) == 1


def test_gather_persists_the_live_snapshot_and_a_local_only_call_keeps_far_boxes(tmp_path):
    cache = tmp_path / "g" / "c.json"
    snap = tmp_path / "g" / "fleet-live-snapshot.json"
    ok = lambda box, op, params, timeout: {"ok": True, "reply": {"row": _fresh("far")}}  # noqa: E731
    _gather(ok, cache)
    rows = {r["box"]: r for r in fl.read_live_snapshot(60.0, now=1010.0, path=snap)}
    assert set(rows) == {"me", "far"}
    assert rows["far"]["ram_free_mb"] == 2048 and rows["far"]["gpu_util_pct"] == 7
    assert rows["far"]["vram_used_mib"] == 900 and rows["far"]["cpu_pct"] == 10
    assert rows["far"]["age_s"] == 10.0 and rows["far"]["stale"] is False
    fl.gather([], timeout=1.0, cache_path=cache, local_sample=lambda: {**_fresh("me"), "sampled_at": 2000.0}, local_id="me", now=2000.0)
    later = {r["box"]: r for r in fl.read_live_snapshot(60.0, now=2000.0, path=snap)}
    assert set(later) == {"me", "far"} and later["far"]["stale"] is True and later["me"]["stale"] is False


def test_a_down_box_is_persisted_by_state_never_as_free(tmp_path):
    from coordinator_core.group_em import fleet_balance

    cache = tmp_path / "g" / "c.json"
    down = lambda box, op, params, timeout: {"ok": False, "reason": "ssh_unreachable"}  # noqa: E731
    _gather(down, cache)
    rows = {r["box"]: r for r in fl.read_live_snapshot(60.0, now=1001.0, path=tmp_path / "g" / "fleet-live-snapshot.json")}
    assert rows["far"]["state"] == "unreachable"
    assert fleet_balance.is_idle(rows["far"], now=1001.0) is False
    assert rows["me"]["state"] == "ok"
    assert fleet_balance.is_idle({**rows["me"], "sessions": 0, "jobs": []}, now=1001.0) is True


def test_read_live_snapshot_missing_or_malformed_is_empty(tmp_path):
    assert fl.read_live_snapshot(60.0, path=tmp_path / "none.json") == []
    bad = tmp_path / "bad.json"
    bad.write_text("[1]", "utf-8")
    assert fl.read_live_snapshot(60.0, path=bad) == []


_CLASSES = {"p": [0, 1], "e": [2, 3, 4]}


def test_core_classes_validation_refuses_a_guess():
    assert fl.valid_core_classes(_CLASSES) == _CLASSES
    for bad in (None, {"p": [0, 1]}, {"p": [0, 1], "e": [1, 2]}, {"p": [], "e": [1]}, {"p": [True], "e": [1]}):
        assert fl.valid_core_classes(bad) is None


def test_class_use_counts_free_cores_per_class_and_refuses_uncovered_busy():
    total, free = fl.class_use(_CLASSES, [90.0, 10.0, 0.0, 50.0, 24.0])
    assert total == {"p": 2, "e": 3} and free == {"p": 1, "e": 2}
    assert fl.class_use(_CLASSES, [0.0, 0.0]) == ({"p": 2, "e": 3}, None)


def test_a_declared_box_row_carries_per_class_cores_and_an_undeclared_one_stays_a_count():
    raw = {"cores": 5}
    out = fl.with_core_classes(raw, _CLASSES, lambda: [0.0] * 5)
    assert out["core_classes"] == _CLASSES and out["free_cores_by_class"] == {"p": 2, "e": 3}
    assert out["cores_by_class"] == {"p": 2, "e": 3}
    assert fl.with_core_classes(raw, {"p": [0, 1]}, lambda: [0.0] * 5) is raw


def test_local_box_json_declares_the_split(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    assert fl.read_core_classes(home) is None
    path = home / "state" / "group-em" / "box.json"
    data = json.loads(path.read_text("utf-8"))
    data["capability"] = {"core_classes": _CLASSES}
    path.write_text(json.dumps(data), "utf-8")
    assert fl.read_core_classes(home) == _CLASSES


def test_class_fields_survive_a_down_box_as_maxima_and_render(tmp_path):
    cache = tmp_path / "g" / "c.json"
    split = _fresh("far", core_classes=_CLASSES, cores_by_class={"p": 2, "e": 3}, free_cores_by_class={"p": 1, "e": 3})
    ok = lambda box, op, params, timeout: {"ok": True, "reply": {"row": split}}  # noqa: E731
    first = {r["box"]: r for r in _gather(ok, cache)}
    assert first["far"]["free_cores_by_class"] == {"p": 1, "e": 3}
    text = fl.render(list(first.values()))
    assert "2p+3e" in text and "freecores 1p/3e" in text
    down = lambda box, op, params, timeout: {"ok": False, "reason": "ssh_unreachable"}  # noqa: E731
    again = {r["box"]: r for r in _gather(down, cache)}
    assert again["far"]["cores_by_class"] == {"p": 2, "e": 3} and again["far"]["free_cores_by_class"] is None


def _roster(monkeypatch, *members):
    """Patch the signed-membership roster: each member is ``(box_id, [names])``."""
    from coordinator_core.group_em import member_box

    monkeypatch.setattr(member_box, "member_roster",
                        lambda home=None, run=None: [{"box_id": b, "names": list(n)} for b, n in members])


NO_ROUTE = {"ok": False, "reason": "no_member_route:no_member"}


@pytest.fixture(autouse=True)
def _no_real_member_route(monkeypatch):
    monkeypatch.setattr(box_transport, "query_specs_member", lambda box, names, **k: dict(NO_ROUTE))


def test_known_boxes_adds_each_member_once_and_folds_the_local_box(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    monkeypatch.setattr(fl.socket, "gethostname", lambda: "machine-a")
    local = box_registry.local_box_id(home)
    _reg(home, "machine-a", str(home), "u@machine-a.local", 5)
    _reg(home, "Mac-mini", "/far/root", "u@Mac-mini.local", 4)
    _roster(monkeypatch, ("Machine-b", ["Machine-b", "Machine-b.local"]), ("Mac-mini", ["Mac-mini", "mac-mini.local"]),
            ("gipsy-windows", ["gipsy", "gipsy-windows", "gipsy.local"]), ("machine-a", ["machine-a"]))
    boxes = fl.known_boxes(home)
    ids = [b["box_id"] for b in boxes]
    assert sorted(ids) == sorted([local, "Mac-mini", "Machine-b", "gipsy-windows"])
    assert len(set(ids)) == len(ids)
    assert {b["box_id"]: b.get("roster_only") for b in boxes if b.get("roster_only")} == {
        "Machine-b": True, "gipsy-windows": True}
    gipsy = next(b for b in boxes if b["box_id"] == "gipsy-windows")
    assert "gipsy" in gipsy["aliases"] and gipsy["alias"] == "gipsy-windows"


def test_an_unverifiable_membership_keeps_the_box_specs_peers_listed(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    _roster(monkeypatch)
    specs = home / "state" / "box-specs.json"
    specs.parent.mkdir(parents=True, exist_ok=True)
    specs.write_text('{"peers": ["Machine-b", "machine-a"]}', encoding="utf-8")
    assert {"Machine-b", "machine-a"} <= {b["box_id"] for b in fl.known_boxes(home) if b.get("roster_only")}
    _roster(monkeypatch, ("Gipsy", ["Gipsy"]))
    assert [b["box_id"] for b in fl.known_boxes(home) if b.get("roster_only")] == ["Gipsy"]


def test_a_routeless_box_reads_its_fresh_box_specs_sample_and_not_a_stale_one(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    specs = home / "state" / "box-specs.json"
    specs.parent.mkdir(parents=True, exist_ok=True)
    record = {"box_id": "Machine-b", "alias": "machine-b", "roster_only": True, "unverified": True}

    def row(age, record=record):
        stamp = fl.datetime.fromtimestamp(fl.time.time() - age, fl.timezone.utc).isoformat()
        specs.write_text(fl.json.dumps({"boxes": {"Machine-b": {"ram_gb": 64, "cpu_cores": 16, "sampled_at": stamp}}}),
                         encoding="utf-8")
        return fl._far_row(record, 1.0, None)

    assert row(5)["_row"]["maxima_source"] == "box_specs"
    assert row(fl.BOX_SPECS_FRESH_S + 60)["reason"].startswith("no_member_route")
    verified = {k: v for k, v in record.items() if k != "unverified"}
    assert row(5, verified)["reason"].startswith("no_member_route")


def test_a_roster_box_nobody_can_route_is_an_error_row_with_no_power_on_line(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    local = box_registry.local_box_id(home)
    _roster(monkeypatch, ("Machine-b", ["Machine-b"]))
    calls = []
    rows = fl.gather(fl.known_boxes(home), timeout=1.0, invoke=lambda *a, **k: calls.append(a) or {"ok": True},
                     cache_path=tmp_path / "c" / "c.json", local_sample=lambda: _fresh(local), local_id=local,
                     now=1000.0)
    by = _by(rows)
    assert sorted(by) == sorted([local, "Machine-b"]) and calls == []
    assert by["Machine-b"]["state"] == "error" and by["Machine-b"]["alias"] == "machine-b"
    assert by["Machine-b"]["reason"].startswith("no_member_route")
    assert by[local]["state"] == "ok"
    assert fl.power_on_items(rows) == []


MAC_REC = {"box_id": "Mac-mini", "transport": {"kind": "ssh", "host": "mac-mini-lan", "relay_key": "/keys/unimatrix"}}
MAC_SPECS = {"box": "Mac-mini", "ram_gb": 64.0, "ram_available_gb": 39.5, "cpu_cores": 18,
             "gpu": "Apple M5 Pro", "sampled_at": "2026-11-28T23:47:18+00:00"}
MAC_EPOCH = 1795909638.0


def _relay_specs(reply, calls=None):
    def runner(argv, timeout, stdin_text):
        if calls is not None:
            calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps(reply) + "\n", "")

    return lambda rec, timeout: box_transport.query_specs(rec, runner=runner, timeout=timeout)


def _gather_far(rec, tmp_path, specs=None, member_specs=None, invoke=None, now=MAC_EPOCH + 5):
    def no_invoke(box, op, params, timeout):
        raise AssertionError("a relay or roster row never runs the capacity op")

    return _by(fl.gather([rec], timeout=1.0, invoke=invoke or no_invoke, cache_path=tmp_path / "c.json",
                         local_sample=lambda: _fresh("me"), local_id="me", now=now, specs=specs,
                         member_specs=member_specs))


def test_a_relay_key_box_reads_its_own_maxima_over_the_specs_route(tmp_path, monkeypatch):
    monkeypatch.setattr(box_registry, "read_boxes", lambda directory=None: [dict(MAC_REC)])
    calls = []
    row = _gather_far(MAC_REC, tmp_path, specs=_relay_specs(MAC_SPECS, calls))["Mac-mini"]
    assert calls[0][-1] == "specs"
    assert row["state"] == "ok" and row["box"] == "Mac-mini" and row.get("reason") is None
    assert row["cores"] == 18 and row["ram_total_mb"] == 64 * 1024 and row["ram_free_mb"] == 39.5 * 1024
    assert row["gpus"][0]["name"] == "Apple M5 Pro" and row["maxima_source"] == "relay_specs"
    assert row["sampled_at"] == MAC_EPOCH and row["jobs"] is None


def test_a_relay_reply_carries_a_macs_load_and_top_cpu_into_the_row(tmp_path, monkeypatch):
    monkeypatch.setattr(box_registry, "read_boxes", lambda directory=None: [dict(MAC_REC)])
    top = [{"pid": 41, "comm": "ffmpeg", "pcpu": 380.0, "session": "s1", "repo": "x"}]
    reply = {**MAC_SPECS, "os": "Darwin", "cpu_pct": 97.5, "load5": 23.4, "top_cpu": top}
    row = _gather_far(MAC_REC, tmp_path, specs=_relay_specs(reply))["Mac-mini"]
    assert (row["os"], row["cpu_pct"], row["load5"], row["cores"]) == ("Darwin", 97.5, 23.4, 18)
    assert row["top_cpu"] == top


def test_an_old_relay_reply_without_load_keys_gives_none(tmp_path, monkeypatch):
    monkeypatch.setattr(box_registry, "read_boxes", lambda directory=None: [dict(MAC_REC)])
    row = _gather_far(MAC_REC, tmp_path, specs=_relay_specs(MAC_SPECS))["Mac-mini"]
    assert row["state"] == "ok"
    assert row["cpu_pct"] is None and row["load5"] is None and row["top_cpu"] is None


def test_a_relay_reply_naming_another_box_is_an_error_row_never_its_maxima(tmp_path, monkeypatch):
    monkeypatch.setattr(box_registry, "read_boxes", lambda directory=None: [dict(MAC_REC)])
    row = _gather_far(MAC_REC, tmp_path, specs=_relay_specs({**MAC_SPECS, "box": "gipsy"}))["Mac-mini"]
    assert row["state"] == "error" and row["reason"] == "wrong_box" and row["cores"] is None


def test_a_relay_key_box_whose_runner_fails_is_an_error_row_naming_box_and_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(box_registry, "read_boxes", lambda directory=None: [dict(MAC_REC)])

    def runner(argv, timeout, stdin_text):
        return subprocess.CompletedProcess(argv, 255, "", "Connection refused")

    specs = lambda rec, timeout: box_transport.query_specs(rec, runner=runner, timeout=timeout)  # noqa: E731
    row = _gather_far(MAC_REC, tmp_path, specs=specs)["Mac-mini"]
    assert row["box_id"] == "Mac-mini" and row["reason"] and row["reason"] != "no_invoke_path"
    assert row["state"] != "ok" and row["cores"] is None


def test_a_relay_reply_folding_to_the_record_host_label_is_accepted(tmp_path, monkeypatch):
    monkeypatch.setattr(box_registry, "read_boxes", lambda directory=None: [dict(MAC_REC)])
    row = _gather_far(MAC_REC, tmp_path, specs=_relay_specs({**MAC_SPECS, "box": "Mac-mini.local"}))["Mac-mini"]
    assert row["state"] == "ok"


def test_a_record_with_an_invoke_path_still_runs_the_capacity_op(tmp_path):
    rec = {**MAC_REC, "transport": {**MAC_REC["transport"], "invoke": "/x/coordinator-invoke"}}
    seen = []

    def invoke(box, op, params, timeout):
        seen.append(op)
        return {"ok": True, "reply": {"row": _fresh("Mac-mini")}}

    rows = _by(fl.gather([rec], timeout=1.0, invoke=invoke, cache_path=tmp_path / "c.json",
                         local_sample=lambda: _fresh("me"), local_id="me", now=1000.0,
                         specs=lambda *a, **k: pytest.fail("specs route taken")))
    assert seen == ["groupem.capacity_local"] and rows["Mac-mini"]["state"] == "ok"


@pytest.mark.parametrize("sent,carried", [
    ("NameError: x\n  is\tnot defined", "NameError: x is not defined"),
    ("y" * 500, "y" * 200),
])
def test_a_relay_engine_sample_error_reaches_the_row_and_one_table_line(tmp_path, monkeypatch, sent, carried) -> None:
    monkeypatch.setattr(box_registry, "read_boxes", lambda directory=None: [dict(MAC_REC)])
    row = _gather_far(MAC_REC, tmp_path, specs=_relay_specs({**MAC_SPECS, "engine_sample_error": sent}))["Mac-mini"]
    assert row["state"] == "ok" and row["engine_sample_error"] == carried
    lines = fl.render([row], now=MAC_EPOCH + 5).splitlines()
    assert len(lines) == 2 and lines[1].endswith(f"ago | engine sample: {carried}")


@pytest.mark.parametrize("extra", [{}, {"engine_sample_error": None}, {"engine_sample_error": "  \n"},
                                   {"engine_sample_error": {"a": 1}}])
def test_a_relay_reply_without_usable_error_text_gives_a_row_without_the_key(tmp_path, monkeypatch, extra) -> None:
    monkeypatch.setattr(box_registry, "read_boxes", lambda directory=None: [dict(MAC_REC)])
    row = _gather_far(MAC_REC, tmp_path, specs=_relay_specs({**MAC_SPECS, **extra}))["Mac-mini"]
    assert row["state"] == "ok" and "engine_sample_error" not in row
    assert "engine sample" not in fl.render([row], now=MAC_EPOCH + 5)


def test_the_engine_sample_error_survives_the_machine_fold(tmp_path) -> None:
    reply = {**SPECS_ENTRY, "box": "zz-one", "engine_sample_error": "engine sample lacks growth"}
    rows = _by(fl.gather([*_recs("zz-one-lan"), {"box_id": "zz-one", "roster_only": True}], timeout=1.0,
                         invoke=_answering(), cache_path=tmp_path / "c.json", member_specs=_member(reply, names=("zz-one",)),
                         local_sample=lambda: _fresh("me"), local_id="me", now=1000.0))
    kept = [r for r in rows.values() if r.get("folded")]
    assert len(kept) == 1 and kept[0]["engine_sample_error"] == "engine sample lacks growth"


ROSTER = {"box_id": "Machine-b", "alias": "machine-b", "roster_only": True}
SPECS_ENTRY = {"box": "Machine-b", "ram_gb": 24.0, "ram_available_gb": 8.0, "cpu_cores": 15,
               "gpu": "Apple M5 Pro", "sampled_at": "2026-11-28T23:47:17+00:00"}


def _member(reply, names=("Machine-b",)):
    """A ``member_specs`` stub answering ``reply``; ``calls`` records ``(box, names)``."""
    calls = []

    def member_specs(box, name_list, timeout=None, **k):
        calls.append((box, list(name_list)))
        return {"ok": True, "reply": reply, "names": list(names)}

    member_specs.calls = calls
    return member_specs


def _failing(res):
    calls = []

    def member_specs(box, name_list, timeout=None, **k):
        calls.append(name_list)
        return dict(res)

    member_specs.calls = calls
    return member_specs


def _down(res):
    return lambda box, op, params, timeout: dict(res)


def test_a_roster_box_that_answers_is_ok_over_the_member_route(tmp_path):
    member = _member(SPECS_ENTRY)
    row = _gather_far(ROSTER, tmp_path, member_specs=member, now=MAC_EPOCH)["Machine-b"]
    assert row["state"] == "ok" and row["maxima_source"] == "relay_specs" and row.get("reason") is None
    assert row["cores"] == 15 and row["ram_total_mb"] == 24 * 1024
    assert member.calls == [({"box_id": "Machine-b"}, ["Machine-b", "machine-b"])]


def test_an_old_box_specs_file_changes_no_row_and_no_power_on_line(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / "state").mkdir(exist_ok=True)
    (home / "state" / "box-specs.json").write_text(json.dumps({"peers": ["Machine-b", "ghost"], "boxes": {
        "Machine-b": {**SPECS_ENTRY, "sampled_at": "2026-01-01T00:00:00+00:00"}}}), "utf-8")
    up = _gather_far(ROSTER, tmp_path, member_specs=_member(SPECS_ENTRY), now=MAC_EPOCH)["Machine-b"]
    assert up["state"] == "ok"
    ghost = {"box_id": "ghost", "alias": "ghost", "roster_only": True}
    rows = fl.gather([ghost], timeout=1.0, invoke=_down({"ok": False}), cache_path=tmp_path / "g.json",
                     local_sample=lambda: _fresh("me"), local_id="me", now=MAC_EPOCH, member_specs=_failing(NO_ROUTE))
    assert _by(rows)["ghost"]["state"] == "error" and fl.power_on_items(rows) == []
    assert not [r for r in rows if r.get("reason") == "box_specs_stale"]


GIPSY_LAN = {"box_id": "gipsy-lan", "transport": {"kind": "ssh", "host": "example-operator@192.168.0.144"}}
GIPSY_REPLY = {**SPECS_ENTRY, "box": "gipsy", "cpu_cores": 24, "ram_gb": 91.5}
REFUSED = {"ok": False, "reason": "ssh_exit_255", "stderr": "example-operator@192.168.0.144: Permission denied (publickey)."}


def test_a_registry_route_refused_falls_back_to_the_member_route_and_reads_ok(tmp_path):
    member = _member(GIPSY_REPLY, names=("gipsy", "gipsy-windows"))
    row = _gather_far(GIPSY_LAN, tmp_path, invoke=_down(REFUSED), member_specs=member, now=MAC_EPOCH)["gipsy-lan"]
    assert row["state"] == "ok" and row["cores"] == 24 and row["maxima_source"] == "relay_specs"
    assert len(member.calls) == 1


def test_members_sharing_a_dial_name_add_no_second_row_and_accept_the_shared_reply(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    _roster(monkeypatch, ("gipsy-windows", ["gipsy", "gipsy-windows", "gipsy.local"]))
    boxes = fl.known_boxes(home)
    assert [b["box_id"] for b in boxes if b.get("roster_only")] == ["gipsy-windows"]
    rec = next(b for b in boxes if b.get("roster_only"))
    ok = _gather_far(rec, tmp_path, member_specs=_member({**GIPSY_REPLY, "box": "gipsy"}, names=rec["aliases"]),
                     now=MAC_EPOCH)["gipsy-windows"]
    assert ok["state"] == "ok"
    bad = _gather_far(rec, tmp_path, member_specs=_member({**GIPSY_REPLY, "box": "machine-a"}, names=rec["aliases"]),
                      now=MAC_EPOCH)["gipsy-windows"]
    assert bad["state"] == "error" and bad["reason"] == "wrong_box" and bad["cpu_pct"] is None


@pytest.mark.parametrize("res,state,power", [
    ({"ok": False, "reason": "ssh_exit_255", "stderr": "ssh: Could not resolve hostname x"}, "unreachable", True),
    ({"ok": False, "reason": "ssh_timeout"}, "timed_out", True),
    ({"ok": False, "reason": "ssh_exit_255", "stderr": "Permission denied (publickey)"}, "error", False),
    ({"ok": False, "reason": "ssh_exit_255", "stderr": "Connection refused"}, "error", False),
    ({"ok": False, "reason": "ssh_exit_1", "stderr": "boom"}, "error", False),
    ({"ok": False, "reason": "bad_reply"}, "error", False),
    ({"ok": False, "reason": "no_member_route:no_member"}, "error", False),
    ({"ok": False, "reason": "not_ssh_transport"}, "error", False),
    ({"ok": False, "reason": "no_invoke_path"}, "error", False),
    ({"ok": False, "reason": "ssh_absent"}, "error", False),
    ({"ok": False, "reason": "box_busy"}, "busy", False),
    ({"ok": False, "reason": "rate_limited"}, "busy", False),
    ({"ok": False, "reason": "ssh_spawn_failed:OSError"}, "error", False),
    ({"ok": False, "reason": "some_new_reason"}, "error", False),
    ({"ok": False, "reason": "ssh_unreachable"}, "unreachable", True),
])
def test_each_failure_reason_maps_to_one_state_and_only_a_failed_connection_asks_for_power(tmp_path, res, state, power):
    rows = fl.gather([ROSTER], timeout=1.0, invoke=_down({"ok": False}), cache_path=tmp_path / "c.json",
                     local_sample=lambda: _fresh("me"), local_id="me", now=1000.0, member_specs=_failing(res))
    row = _by(rows)["Machine-b"]
    assert row["state"] == state and row["reason"] == res["reason"]
    assert bool(fl.power_on_items(rows)) is power


def test_a_refused_registry_leg_plus_an_unresolved_member_name_is_error_with_no_power_on_line(tmp_path):
    unresolved = {"ok": False, "reason": "ssh_exit_255", "stderr": "ssh: Could not resolve hostname gipsy"}
    rows = fl.gather([GIPSY_LAN], timeout=1.0, invoke=_down(REFUSED), cache_path=tmp_path / "c.json",
                     local_sample=lambda: _fresh("me"), local_id="me", now=1000.0, member_specs=_failing(unresolved))
    row = _by(rows)["gipsy-lan"]
    assert row["state"] == "error" and row["reason"] == "ssh_exit_255; unimatrix ssh_exit_255"
    assert fl.power_on_items(rows) == []


def test_a_registry_leg_that_never_connected_and_a_member_leg_that_timed_out_is_timed_out(tmp_path):
    rows = fl.gather([GIPSY_LAN], timeout=1.0, invoke=_down({"ok": False, "reason": "ssh_exit_255", "stderr": "No route"}),
                     cache_path=tmp_path / "c.json", local_sample=lambda: _fresh("me"), local_id="me", now=1000.0,
                     member_specs=_failing({"ok": False, "reason": "ssh_timeout"}))
    assert _by(rows)["gipsy-lan"]["state"] == "timed_out"
    assert len(fl.power_on_items(rows)) == 1


def test_no_member_route_leaves_the_registry_leg_alone(tmp_path):
    rows = fl.gather([GIPSY_LAN], timeout=1.0, invoke=_down(REFUSED), cache_path=tmp_path / "c.json",
                     local_sample=lambda: _fresh("me"), local_id="me", now=1000.0, member_specs=_failing(NO_ROUTE))
    row = _by(rows)["gipsy-lan"]
    assert row["state"] == "error" and row["reason"] == "ssh_exit_255"


@pytest.mark.parametrize("res", [{"ok": False, "reason": "box_busy"}, {"ok": False, "reason": "remote_error"}])
def test_busy_and_op_missing_do_not_trigger_the_member_fallback(tmp_path, res):
    member = _failing(NO_ROUTE)
    rows = fl.gather([GIPSY_LAN], timeout=1.0, invoke=_down(res), cache_path=tmp_path / "c.json",
                     local_sample=lambda: _fresh("me"), local_id="me", now=1000.0, member_specs=member)
    assert _by(rows)["gipsy-lan"]["state"] in ("busy", "op_missing") and member.calls == []


def test_sample_local_carries_ability_and_the_growth_of_this_boxs_grants(tmp_path, monkeypatch):
    from coordinator_core.group_em import box_registry, capacity_admit, capacity_probe

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    local = box_registry.ensure_identity(tmp_path)
    monkeypatch.setattr(capacity_probe, "sample", lambda: fl.empty_row(local, fl.STATE_OK))
    for run, box in (("mine", local), ("far", "machine-a")):
        sample = {"box_id": box, "stale": False, "ram_avail_mb": 9000, "gpus": [], "jobs": []}
        assert capacity_admit.admit(run, "t", sample, None, home=tmp_path, declared={"ram_mb": 700})["grant"]
    row = fl.sample_local()
    assert row["growth"] == {"ram_mb": 700.0, "vram_mib": {}}
    assert set(row["ability"]) == {"cuda", "metal", "ue", "p4", "arch"} and set(row) == set(fl.FIELDS)
    monkeypatch.setattr(fl, "local_ability", lambda gpus: 1 / 0)
    assert fl.sample_local()["ability"] is None


def test_unreal_is_found_through_the_machine_registry(tmp_path, monkeypatch):
    from coordinator_core import machine_resolver
    from coordinator_core.group_em import box_probe

    monkeypatch.setattr(box_probe, "_has_ue", lambda: False)
    keys = {"unreal.engines.5_8.root": str(tmp_path / "gone")}
    monkeypatch.setattr(machine_resolver, "merged_flat_registry", lambda: keys)
    assert fl._has_unreal() is False
    keys["unreal.install_root"] = str(tmp_path)
    assert fl._has_unreal() is True


def test_a_specs_reply_brings_card_memory_growth_and_ability_and_an_older_one_only_the_name():
    gpus = [{"index": 0, "name": "RTX", "vram_total_mib": 32768, "vram_used_mib": 100, "util_pct": 1}]
    new = fl._specs_row({"gpu": "RTX", "gpus": gpus, "growth": {"ram_mb": 1}, "ability": {"cuda": True}}, "relay")
    assert (new["gpus"], new["growth"], new["ability"]) == (gpus, {"ram_mb": 1}, {"cuda": True})
    old = fl._specs_row({"gpu": "RTX"}, "relay")
    assert old["gpus"][0]["name"] == "RTX" and old["gpus"][0]["vram_total_mib"] is None and old["growth"] is None


def _answering(*up, at=None):
    """An ``invoke`` stub: the boxes in ``up`` answer, every other is unreachable."""
    def invoke(box, op, params, timeout):
        if box["box_id"] not in up:
            return {"ok": False, "reason": "ssh_unreachable"}
        row = _fresh(box["box_id"])
        row["sampled_at"] = (at or {}).get(box["box_id"], 1000.0)
        return {"ok": True, "reply": {"row": row}}

    return invoke


def _snap(tmp_path):
    return {r["box"] for r in fl.read_live_snapshot(10 ** 9, path=tmp_path / "fleet-live-snapshot.json")}


def test_one_machine_under_two_names_keeps_the_ok_row(tmp_path):
    rows = _by(_gather(_answering("zz-one"), tmp_path / "c.json", ids=("zz-one-lan", "zz-one", "zz-two")))
    assert set(rows) == {"me", "zz-one", "zz-two"}
    assert rows["zz-one"]["state"] == "ok" and rows["zz-one"]["folded"] == ["zz-one-lan"]
    assert "folded" not in rows["zz-two"] and "folded" not in rows["me"]
    assert _snap(tmp_path) == {"me", "zz-one", "zz-two"}


def test_two_ok_rows_keep_the_newest_sample(tmp_path):
    invoke = _answering("zz-one", "zz-one-lan", at={"zz-one": 900.0, "zz-one-lan": 950.0})
    rows = _by(_gather(invoke, tmp_path / "c.json", ids=("zz-one", "zz-one-lan")))
    assert set(rows) == {"me", "zz-one-lan"} and rows["zz-one-lan"]["folded"] == ["zz-one"]


def test_both_down_keeps_the_newest_last_seen(tmp_path):
    cache = tmp_path / "c.json"
    fl.write_last_known({"zz-one": {"last_seen": 500.0}, "zz-one-lan": {"last_seen": 800.0}}, cache)
    rows = _by(_gather(_answering(), cache, ids=("zz-one", "zz-one-lan")))
    assert set(rows) == {"me", "zz-one-lan"} and rows["zz-one-lan"]["state"] == "unreachable"
    assert set(fl.read_last_known(cache)) >= {"zz-one", "zz-one-lan"}


def test_the_local_box_row_is_always_the_kept_one(tmp_path):
    rows = _by(_gather(_answering("me-lan", at={"me-lan": 5000.0}), tmp_path / "c.json", ids=("me-lan",)))
    assert set(rows) == {"me"} and rows["me"]["folded"] == ["me-lan"]


def test_the_membership_links_two_registry_records_and_the_answering_system_wins(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    local = box_registry.local_box_id(home)
    _reg(home, "zz-first", str(tmp_path / "a"), "u@zz-first", 1)
    _reg(home, "zz-second", str(tmp_path / "b"), "u@zz-second", 2)
    _roster(monkeypatch, ("zz-second", ["zz-first", "zz-second"]))
    boxes = fl.known_boxes(home)
    assert not [b for b in boxes if b.get("roster_only")]

    def run(up, at):
        return _by(fl.gather(boxes, timeout=1.0, invoke=_answering(up, at={up: at}), cache_path=tmp_path / "c.json",
                             local_sample=lambda: _fresh(local), local_id=local, now=at))

    first = run("zz-first", 1000.0)
    assert set(first) == {local, "zz-first"} and _snap(tmp_path) == {local, "zz-first"}
    second = run("zz-second", 2000.0)
    assert set(second) == {local, "zz-second"} and second["zz-second"]["folded"] == ["zz-first"]
    assert _snap(tmp_path) == {local, "zz-second"}


def test_a_linked_record_accepts_a_reply_naming_the_other_system(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    _reg(home, "zz-first", str(tmp_path / "a"), "u@zz-first", 1)
    _roster(monkeypatch, ("zz-second", ["zz-first", "zz-second"]))
    rec = next(b for b in fl.known_boxes(home) if b["box_id"] == "zz-first")
    row = _gather_far(rec, tmp_path, invoke=_down(REFUSED), now=MAC_EPOCH,
                      member_specs=_member({**SPECS_ENTRY, "box": "zz-second"}, names=()))["zz-first"]
    assert row["state"] == "ok"


def test_a_wrong_box_reply_never_joins_two_machines(tmp_path):
    specs = _member({**SPECS_ENTRY, "box": "zz-one"}, names=())
    rows = _by(fl.gather([*_recs("zz-one"), {"box_id": "zz-two", "roster_only": True}], timeout=1.0,
                         invoke=_answering("zz-one"), cache_path=tmp_path / "c.json", member_specs=specs,
                         local_sample=lambda: _fresh("me"), local_id="me", now=1000.0))
    assert set(rows) == {"me", "zz-one", "zz-two"} and rows["zz-two"]["reason"] == "wrong_box"


@pytest.mark.parametrize("local_only", [False, True])
def test_a_leftover_snapshot_entry_goes_only_when_a_current_record_names_it(tmp_path, local_only):
    snap = tmp_path / "fleet-live-snapshot.json"
    old = [fl.empty_row("zz-one-lan"), dict(fl.empty_row("zz-old"), alias="zz-one"), fl.empty_row("zz-gone")]
    fl.write_live_snapshot(old, 900.0, snap)
    fl.gather([] if local_only else _recs("zz-one"), timeout=1.0, invoke=_answering("zz-one"),
              cache_path=tmp_path / "c.json", local_sample=lambda: _fresh("me"), local_id="me", now=1000.0)
    expected = {"me", "zz-gone", "zz-one-lan", "zz-old"} if local_only else {"me", "zz-gone", "zz-one"}
    assert _snap(tmp_path) == expected


def test_refresh_writes_a_held_kept_row_that_has_no_snapshot_entry(tmp_path, monkeypatch):
    cache, snap = tmp_path / "c.json", tmp_path / "fleet-live-snapshot.json"
    held = {"_row": _fresh("zz-one")}
    (tmp_path / fl.DIAL_STATE_NAME).write_text(json.dumps(
        {"zz-one": {"at": 1000.0, "wait": 30.0, "out": held}, "zz-one-lan": {"at": 1000.0, "wait": 30.0, "out": {
            "_fail": "unreachable", "reason": "ssh_unreachable"}}}), "utf-8")
    fl.write_live_snapshot([fl.empty_row("zz-one-lan")], 900.0, snap)
    rows = _by(_gather(_answering(), cache, ids=("zz-one", "zz-one-lan"), refresh=True))
    assert set(rows) == {"me", "zz-one"} and _snap(tmp_path) == {"me", "zz-one"}
