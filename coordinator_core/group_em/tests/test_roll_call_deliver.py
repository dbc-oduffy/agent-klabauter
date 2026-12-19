"""Tests for the roll-call far-delivery worker (injected sender and Popen; nothing spawns)."""

from __future__ import annotations

import subprocess
import sys
import types

from coordinator_core.bash_guards import _heavy_command_class as capacity
from coordinator_core.group_em import roll_call, roll_call_deliver

RC = "rc-test-1"


def _open(tmp_path, far, **extra):
    addressees = {"local": [], "far": far, "excluded": []}
    record = roll_call.open_roll_call(RC, addressees, "the ask", home=tmp_path)
    path = roll_call.record_path(RC, tmp_path)
    if extra:
        record.update(extra)
        roll_call.atomic_record.write_json_atomic(path, record)
    return path


def test_each_far_key_gets_one_send_and_outcome_lands_in_record(tmp_path):
    far = [{"key": "b1:s1", "box_id": "b1", "name": "a"}, {"key": "b2:s2", "box_id": "b2", "name": "b"}]
    path = _open(tmp_path, far)
    calls = []

    def send(key, text, from_session):
        calls.append((key, text, from_session))
        return {"ok": key == "b1:s1", "sent": True, "reason": None if key == "b1:s1" else "unknown_box"}

    result = roll_call_deliver.deliver(path, send=send, now=5.0)

    assert result["sent"] == 2
    assert calls == [("b1:s1", "the ask", "roll-call-" + RC), ("b2:s2", "the ask", "roll-call-" + RC)]
    deliveries = roll_call.load_record(RC, tmp_path)["deliveries"]
    assert deliveries["b1:s1"] == {"ok": False, "reason": "enqueued_unconfirmed", "state": "unconfirmed", "at": 5.0}
    assert deliveries["b2:s2"]["ok"] is False and deliveries["b2:s2"]["reason"] == "unknown_box"
    assert deliveries["b2:s2"]["state"] == "failed"


def test_rerun_skips_delivered_and_retries_failed(tmp_path):
    far = [{"key": "b1:s1", "box_id": "b1", "name": "a"}, {"key": "b2:s2", "box_id": "b2", "name": "b"}]
    path = _open(tmp_path, far)
    roll_call_deliver.deliver(
        path, send=lambda k, t, f: {"ok": k == "b1:s1", "sent": True, "reason": "x"}
    )
    calls = []
    roll_call_deliver.deliver(path, send=lambda k, t, f: calls.append(k) or {"ok": True, "sent": True})
    assert calls == ["b2:s2"]
    states = {k: v["state"] for k, v in roll_call.load_record(RC, tmp_path)["deliveries"].items()}
    assert states == {"b1:s1": "unconfirmed", "b2:s2": "unconfirmed"}


def test_a_raising_sender_is_recorded_and_the_rest_still_send(tmp_path):
    far = [{"key": "b1:s1", "box_id": "b1", "name": "a"}, {"key": "b2:s2", "box_id": "b2", "name": "b"}]
    path = _open(tmp_path, far)

    def send(key, text, from_session):
        if key == "b1:s1":
            raise RuntimeError("boom")
        return {"ok": True, "sent": True}

    roll_call_deliver.deliver(path, send=send)
    deliveries = roll_call.load_record(RC, tmp_path)["deliveries"]
    assert deliveries["b1:s1"]["ok"] is False and "boom" in deliveries["b1:s1"]["reason"]
    assert deliveries["b2:s2"]["state"] == "unconfirmed"


def _local_open(tmp_path, local, far=()):
    record = roll_call.open_roll_call(RC, {"local": local, "far": list(far), "excluded": []}, "the ask", home=tmp_path)
    return roll_call.record_path(RC, tmp_path), record


class _Router:
    """A router seam: records ``(to, text)`` per call and answers ``ok`` unless the name is in ``refuse``."""

    def __init__(self, refuse=(), raises=()):
        self.calls = []
        self.ids = []
        self.refuse = set(refuse)
        self.raises = set(raises)

    def __call__(self, to, text, roll_call_id=None):
        self.calls.append((to, text))
        self.ids.append(roll_call_id)
        if to in self.raises:
            raise OSError("router down")
        if to in self.refuse:
            return {"ok": False, "error": "no such peer"}
        return {"ok": True, "msg_id": "m"}


def _reply(tmp_path, key, now):
    stored = roll_call.upsert_reply(RC, key, None, eta="soon", now=now, home=tmp_path)
    assert stored["ok"] is True


def test_deliver_local_skips_claude_and_routes_others(tmp_path):
    local = [
        {"session_id": "c1", "name": "claude-em", "kind": "claude"},
        {"session_id": "x1", "name": "codex-em", "kind": "codex"},
        {"session_id": "x2", "name": "grok-em", "kind": "grok"},
        {"session_id": "x3", "name": "unbound", "kind": "agy"},
        {"session_id": "x4", "name": "refused-em", "kind": "codex"},
    ]
    _, record = _local_open(tmp_path, local)
    routed, waited = [], []

    def route(msg):
        routed.append((msg.to_identity, msg.content))
        status = "refused" if msg.to_identity == "refused-em" else "handed-off"
        return types.SimpleNamespace(
            status=status, reason="loop" if status == "refused" else None, wait=lambda t=None: waited.append(msg.to_identity)
        )

    resolve = lambda name: None if name == "unbound" else {"kind": "codex"}  # noqa: E731
    out = roll_call_deliver.deliver_local(record, route=route, resolve=resolve)

    assert "c1" not in out
    assert out["x1"]["ok"] and out["x2"]["ok"]
    assert out["x3"] == {"ok": False, "reason": "no_binding", "state": "failed"}
    assert out["x4"] == {"ok": False, "reason": "refused:loop", "state": "failed"}
    assert [r[0] for r in routed] == ["codex-em", "grok-em", "refused-em"]
    assert waited == ["codex-em", "grok-em"]


def test_grok_row_name_from_the_registry_resolves_through_the_real_roster(tmp_path, monkeypatch):
    from coordinator_core.session import host_session_registry

    name = "repo-grok-box-1"
    row = {"provider": "grok", "session_id": "11111111-1111-4111-8111-111111111111", "name": name}
    monkeypatch.setattr(host_session_registry, "lookup", lambda key: None)
    monkeypatch.setattr(host_session_registry, "snapshot", lambda: {row["session_id"]: row})
    _, record = _local_open(tmp_path, [{"session_id": row["session_id"], "name": name, "kind": "grok"}])
    routed = []

    def route(msg):
        routed.append(msg.to_identity)
        return types.SimpleNamespace(status="delivered", reason=None, wait=lambda t=None: None)

    out = roll_call_deliver.deliver_local(record, route=route)

    assert out[row["session_id"]] == {"ok": True, "reason": None, "state": "confirmed"}
    assert routed == [name]


def test_deliver_local_failures_are_outcomes_not_raises():
    def route(msg):
        raise OSError("disk")

    local = [{"session_id": "x1", "name": "a", "kind": "codex"}, {"session_id": "x2", "name": "b", "kind": "codex"}]
    out = roll_call_deliver.deliver_local(
        {"text": "t", "addressees": {"local": local}}, route=route, resolve=lambda n: {"kind": "codex"}
    )
    assert set(out) == {"x1", "x2"}
    assert all(not v["ok"] and "disk" in v["reason"] for v in out.values())


def test_deliver_records_one_row_per_local_far_and_unreachable_key(tmp_path):
    local = [{"session_id": "c1", "name": "a", "kind": "claude"}]
    far = [
        {"key": "b1:s1", "box_id": "b1", "name": "f"},
        {"key": "b2:s2", "box_id": "b2", "name": "g", "unreachable": True},
    ]
    path, _ = _local_open(tmp_path, local, far)
    sent = []

    def send(key, text, from_session):
        sent.append(key)
        return {"ok": True, "sent": True, "reason": None}

    router = _Router()
    result = roll_call_deliver.deliver(path, send=send, now=9.0, router=router)

    assert sent == ["b1:s1"] and router.calls == [("a", "the ask")]
    deliveries = roll_call.load_record(RC, tmp_path)["deliveries"]
    assert set(deliveries) == {"c1", "b1:s1", "b2:s2"}
    assert deliveries["c1"] == {"ok": True, "reason": None, "state": "handed-off", "at": 9.0}
    assert deliveries["b2:s2"] == {"ok": False, "reason": "box_unreachable", "state": "failed", "at": 9.0}
    assert result["sent"] == 3


def test_deliver_rerun_skips_handed_off_and_retries_failed_router_sends(tmp_path):
    local = [{"session_id": "c1", "name": "a", "kind": "claude"}, {"session_id": "c2", "name": "b", "kind": "claude"}]
    path, _ = _local_open(tmp_path, local)
    roll_call_deliver.deliver(path, send=lambda *a: {"ok": True}, now=1.0, router=_Router(raises={"b"}))
    first = roll_call.load_record(RC, tmp_path)["deliveries"]
    assert first["c1"]["state"] == "handed-off" and first["c2"]["state"] == "failed"
    assert "router_failed:OSError" in first["c2"]["reason"]
    again = _Router()
    roll_call_deliver.deliver(path, send=lambda *a: {"ok": True}, now=2.0, router=again)
    assert [c[0] for c in again.calls] == ["b"]
    assert roll_call.load_record(RC, tmp_path)["deliveries"]["c2"]["state"] == "handed-off"


def test_claude_row_goes_through_the_router_seam_with_its_unimatrix_address_and_no_watcher(tmp_path):
    local = [{"session_id": "c1", "name": "a-name", "kind": "claude", "unimatrix_address": "a-addr"}]
    path, _ = _local_open(tmp_path, local)
    router = _Router()
    roll_call_deliver.deliver(path, router=router, now=0.0)
    assert router.calls == [("a-addr", "the ask")]
    assert roll_call.load_record(RC, tmp_path)["deliveries"]["c1"]["state"] == "handed-off"


def test_a_reply_inside_the_window_flips_handed_off_to_confirmed_and_sends_nothing_again(tmp_path):
    path, _ = _local_open(tmp_path, [{"session_id": "c1", "name": "a", "kind": "claude"}])
    roll_call_deliver.deliver(path, router=_Router(), now=0.0)
    _reply(tmp_path, "c1", 90.0)
    again = _Router()
    roll_call_deliver.deliver(path, router=again, now=90.0)
    row = roll_call.load_record(RC, tmp_path)["deliveries"]["c1"]
    assert (row["ok"], row["state"]) == (True, "confirmed") and again.calls == []


def test_no_reply_past_the_window_is_not_picked_up_and_inside_it_stays_handed_off(tmp_path):
    path, _ = _local_open(tmp_path, [{"session_id": "c1", "name": "a", "kind": "claude"}])
    roll_call_deliver.deliver(path, router=_Router(), now=0.0)
    roll_call_deliver.deliver(path, router=_Router(), now=roll_call_deliver.CLAUDE_PICKUP_WINDOW_S - 1)
    assert roll_call.load_record(RC, tmp_path)["deliveries"]["c1"]["state"] == "handed-off"
    pending = _Router()
    roll_call_deliver.deliver(path, router=pending, now=roll_call_deliver.CLAUDE_PICKUP_WINDOW_S + 1)
    row = roll_call.load_record(RC, tmp_path)["deliveries"]["c1"]
    assert (row["ok"], row["state"], row["reason"]) == (False, "failed", "not_picked_up")
    assert pending.calls == []


def test_a_router_refusal_is_failed_with_the_router_error(tmp_path):
    path, _ = _local_open(tmp_path, [{"session_id": "c1", "name": "a", "kind": "claude"}])
    roll_call_deliver.deliver(path, router=_Router(refuse={"a"}), now=0.0)
    row = roll_call.load_record(RC, tmp_path)["deliveries"]["c1"]
    assert (row["ok"], row["state"], row["reason"]) == (False, "failed", "no such peer")


def test_a_far_unimatrix_row_uses_the_router_seam_not_send_pass(tmp_path):
    far = [
        {"key": "b1:s1", "box_id": "b1", "name": "f", "session_id": "s1", "unimatrix_address": "f-addr", "via": "unimatrix"},
        {"key": "b2:s2", "box_id": "b2", "name": "g"},
    ]
    path = _open(tmp_path, far)
    router, sent = _Router(), []
    roll_call_deliver.deliver(path, send=lambda k, t, f: sent.append(k) or {"ok": True, "sent": True}, router=router, now=0.0)
    assert router.calls == [("f-addr", "the ask")] and sent == ["b2:s2"]
    d = roll_call.load_record(RC, tmp_path)["deliveries"]
    assert d["b1:s1"]["state"] == "handed-off" and d["b2:s2"]["state"] == "unconfirmed"
    _reply(tmp_path, "s1", 5.0)
    roll_call_deliver.deliver(path, send=lambda *a: {"ok": True, "sent": True}, router=_Router(), now=5.0)
    assert roll_call.load_record(RC, tmp_path)["deliveries"]["b1:s1"]["state"] == "confirmed"


def test_router_send_posts_one_op_send_through_the_loaded_router(monkeypatch):
    seen = []
    fake = types.SimpleNamespace(
        ROUTER_ENDPOINT_SEED="seed",
        endpoint_path=lambda seed, d: f"ep:{seed}:{d}",
        request_line=lambda ep, req: seen.append((ep, req)) or {"ok": True},
    )
    monkeypatch.setattr(roll_call_deliver, "_router_module", fake)
    assert roll_call_deliver.router_send("peer", "hi", "rc-9") == {"ok": True}
    assert seen == [
        ("ep:seed:None", {"op": "send", "to": "peer", "text": "hi", "as": "roll-call-rc-9", "roll_call_id": "rc-9"})
    ]


def test_claude_row_is_sent_as_the_per_call_party_for_its_roll_call_id(tmp_path):
    path, _ = _local_open(tmp_path, [{"session_id": "c1", "name": "a", "kind": "claude", "unimatrix_address": "a-addr"}])
    router = _Router()
    roll_call_deliver.deliver(path, router=router, now=0.0)
    assert router.ids == [RC]
    assert not hasattr(roll_call_deliver, "LOCAL_SENDER")


def test_a_non_claude_local_row_is_sent_from_the_per_call_sender(tmp_path):
    _, record = _local_open(tmp_path, [{"session_id": "x1", "name": "codex-em", "kind": "codex"}])
    senders = []

    def route(msg):
        senders.append(msg.from_identity)
        return types.SimpleNamespace(status="queued", reason=None)

    roll_call_deliver.deliver_local(record, route=route, resolve=lambda n: {"kind": "codex"})
    assert senders == ["roll-call-" + record["roll_call_id"]]


def test_no_send_of_any_kind_happens_without_an_open_record(tmp_path):
    missing = roll_call.record_path("rc-none", tmp_path)
    router, sent = _Router(), []
    out = roll_call_deliver.deliver(missing, send=lambda *a: sent.append(a), router=router)
    assert out == {"ok": False, "reason": "unknown_roll_call"}
    assert router.calls == [] and sent == []


def test_router_send_loads_the_real_router_script(monkeypatch):
    monkeypatch.setattr(roll_call_deliver, "_router_module", None)
    try:
        roll_call_deliver.router_send("nobody", "x", "rc-x")
    except OSError:
        pass
    finally:
        loaded = roll_call_deliver._router_module
    assert hasattr(loaded, "request_line") and loaded.ROUTER_ENDPOINT_SEED


def test_unknown_record_is_a_reply_not_a_raise(tmp_path):
    missing = roll_call.record_path("rc-nope", tmp_path)
    assert roll_call_deliver.deliver(missing, send=lambda *a: {"ok": True}) == {
        "ok": False,
        "reason": "unknown_roll_call",
    }


def test_main_rejects_wrong_arity():
    assert roll_call_deliver.main([]) == 2


def test_crashing_worker_records_a_failure_for_every_undelivered_addressee(tmp_path, monkeypatch):
    local = [{"session_id": "c1", "name": "a", "kind": "claude"}]
    far = [{"key": "b1:s1", "box_id": "b1", "name": "f"}]
    path, _ = _local_open(tmp_path, local, far)

    def boom(*a, **k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(roll_call_deliver, "deliver", boom)

    assert roll_call_deliver.main([str(path)]) == 1
    deliveries = roll_call.load_record(RC, tmp_path)["deliveries"]
    assert set(deliveries) == {"c1", "b1:s1"}
    assert all(
        not v["ok"] and v["state"] == "failed" and "worker_failed:RuntimeError:kaboom" in v["reason"]
        for v in deliveries.values()
    )


def test_worker_failure_keeps_keys_already_delivered_ok(tmp_path):
    local = [{"session_id": "c1", "name": "a", "kind": "claude"}, {"session_id": "c2", "name": "b", "kind": "claude"}]
    path, _ = _local_open(tmp_path, local)
    roll_call.record_deliveries(RC, {"c1": {"ok": True, "reason": None}}, home=tmp_path)

    roll_call_deliver.record_worker_failure(path, ValueError("x"), now=3.0)

    deliveries = roll_call.load_record(RC, tmp_path)["deliveries"]
    assert deliveries["c1"]["ok"] is True
    assert deliveries["c2"] == {
        "ok": False,
        "reason": "worker_failed:ValueError:x",
        "state": "failed",
        "at": 3.0,
    }


def test_record_worker_failure_on_missing_record_is_a_reply_not_a_raise(tmp_path):
    missing = roll_call.record_path("rc-nope", tmp_path)
    assert roll_call_deliver.record_worker_failure(missing, OSError("z")) == {
        "ok": False,
        "reason": "unknown_roll_call",
    }


def test_default_deliver_over_local_and_far_records_one_entry_per_addressee(tmp_path, monkeypatch):
    from coordinator_core.group_em import send_pass

    local = [{"session_id": "c1", "name": "a", "kind": "claude"}, {"session_id": "c2", "name": "b", "kind": "claude"}]
    far = [{"key": "b1:s1", "box_id": "b1", "name": "f"}, {"key": "b2:s2", "box_id": "b2", "name": "g"}]
    path, _ = _local_open(tmp_path, local, far)
    monkeypatch.setattr(send_pass, "send_to_peer", lambda key, text, frm: {"ok": True, "sent": True, "reason": None})
    router = _Router()
    monkeypatch.setattr(roll_call_deliver, "router_send", router)

    result = roll_call_deliver.deliver(path)

    assert result["sent"] == 4
    assert set(roll_call.load_record(RC, tmp_path)["deliveries"]) == {"c1", "c2", "b1:s1", "b2:s2"}
    assert [c[0] for c in router.calls] == ["a", "b"]


def test_detach_kwargs_per_platform():
    nt = roll_call_deliver.detach_kwargs("nt")
    assert nt["creationflags"] & 0x08000000 and not nt["creationflags"] & 0x00000008
    assert roll_call_deliver.detach_kwargs("posix") == {"start_new_session": True}


def _stub_capacity(monkeypatch):
    monkeypatch.setattr(capacity, "_load_box_memory_host", lambda: object())
    monkeypatch.setattr(capacity, "register_spawn", lambda *a, **k: True)
    monkeypatch.setattr(capacity, "release_spawn", lambda *a, **k: None)


def test_launch_starts_one_closed_argv_child_and_does_not_wait(tmp_path, monkeypatch):
    _stub_capacity(monkeypatch)
    seen = {}

    def popen(argv, **kwargs):
        seen["argv"], seen["kwargs"] = argv, kwargs
        return types.SimpleNamespace(pid=4242)

    admit = lambda key, peak, **kw: types.SimpleNamespace(admitted=True, reason="", peak_gib=peak)
    path = tmp_path / "roll-call" / "rc-x.json"

    result = roll_call_deliver.launch(path, popen=popen, admit=admit)

    assert result == {"launched": True, "pid": 4242}
    assert seen["argv"] == [sys.executable, "-m", "coordinator_core.group_em.roll_call_deliver", str(path)]
    assert seen["kwargs"].get("shell") is None
    assert seen["kwargs"]["stdin"] == subprocess.DEVNULL


def test_launch_held_admission_spawns_nothing(tmp_path, monkeypatch):
    _stub_capacity(monkeypatch)

    def popen(*a, **k):
        raise AssertionError("must not spawn on a held admission")

    admit = lambda key, peak, **kw: types.SimpleNamespace(admitted=False, reason="HOLD", peak_gib=peak)
    result = roll_call_deliver.launch(tmp_path / "x.json", popen=popen, admit=admit)
    assert result["launched"] is False and "HOLD" in result["reason"]


def test_launch_spawn_failure_is_a_reply(tmp_path, monkeypatch):
    _stub_capacity(monkeypatch)

    def popen(*a, **k):
        raise OSError("nope")

    admit = lambda key, peak, **kw: types.SimpleNamespace(admitted=True, reason="", peak_gib=peak)
    result = roll_call_deliver.launch(tmp_path / "x.json", popen=popen, admit=admit)
    assert result["launched"] is False and "nope" in result["reason"]


def _fast_wait(monkeypatch):
    monkeypatch.setattr(roll_call_deliver, "CONFIRM_WAIT_S", 0.05)


def test_handed_off_leg_still_running_at_the_deadline_stays_handed_off_not_confirmed(tmp_path, monkeypatch):
    import threading

    _fast_wait(monkeypatch)
    release = threading.Event()
    thread = threading.Thread(target=release.wait, daemon=True)
    thread.start()
    _, record = _local_open(tmp_path, [{"session_id": "x1", "name": "codex-em", "kind": "codex"}])
    route = lambda msg: types.SimpleNamespace(  # noqa: E731
        status="handed-off", reason=None, handle=thread, wait=lambda t=None: thread.join(t)
    )
    try:
        out = roll_call_deliver.deliver_local(record, route=route, resolve=lambda n: {"kind": "codex"})
    finally:
        release.set()
    assert out["x1"]["state"] == "handed-off" and out["x1"]["reason"] == "leg_running"


def _ended_thread():
    import threading

    thread = threading.Thread(target=lambda: None)
    thread.start()
    thread.join()
    return thread


def test_a_codex_leg_that_ended_in_error_is_failed_never_confirmed(tmp_path):
    # rc-pm-59623e2660cb: "thread not found" was swallowed in the leg thread and the ended thread read as confirmed.
    _, record = _local_open(tmp_path, [{"session_id": "x1", "name": "codex-em", "kind": "codex"}])
    thread = _ended_thread()
    route = lambda msg: types.SimpleNamespace(  # noqa: E731
        status="handed-off", reason=None, handle=thread, wait=lambda t=None: None,
        leg_error={"error": "thread not found: x1"},
    )
    out = roll_call_deliver.deliver_local(record, route=route, resolve=lambda n: {"kind": "codex"})
    assert out["x1"]["ok"] is False and out["x1"]["state"] == "failed"
    assert "thread not found" in out["x1"]["reason"]


def test_a_codex_leg_that_ended_clean_is_confirmed_and_a_queued_one_is_only_queued(tmp_path):
    local = [
        {"session_id": "x1", "name": "ok-em", "kind": "codex"},
        {"session_id": "x2", "name": "queued-em", "kind": "codex"},
    ]
    _, record = _local_open(tmp_path, local)
    thread = _ended_thread()

    def route(msg):
        if msg.to_identity == "queued-em":
            return types.SimpleNamespace(status="queued", reason=None, wait=lambda t=None: None)
        return types.SimpleNamespace(status="handed-off", reason=None, handle=thread, wait=lambda t=None: None, leg_error={})

    out = roll_call_deliver.deliver_local(record, route=route, resolve=lambda n: {"kind": "codex"})
    assert out["x1"]["state"] == "confirmed"
    assert out["x2"]["ok"] is True and out["x2"]["state"] == "queued"


def test_a_queued_row_is_confirmed_by_a_reply_or_failed_after_the_window(tmp_path):
    local = [{"session_id": "x1", "name": "a", "kind": "codex"}, {"session_id": "x2", "name": "b", "kind": "codex"}]
    path, _ = _local_open(tmp_path, local)
    roll_call.record_deliveries(RC, {k: {"ok": True, "state": "queued"} for k in ("x1", "x2")}, now=1.0, home=tmp_path)
    roll_call.upsert_reply(RC, "x1", None, eta="soon", now=2.0, home=tmp_path)
    roll_call_deliver.deliver(
        path, send=lambda *a: {"ok": True}, now=1.0 + roll_call_deliver.CLAUDE_PICKUP_WINDOW_S + 5,
        router=_Router(), resolve=lambda n: None, route=lambda m: None,
    )
    states = {k: v["state"] for k, v in roll_call.load_record(RC, tmp_path)["deliveries"].items()}
    assert states == {"x1": "confirmed", "x2": "failed"}


def test_local_row_with_an_ip_label_address_is_sent_by_its_bare_name(tmp_path):
    local = [{"session_id": "c1", "name": "agent-klabauter-d8", "kind": "claude",
              "unimatrix_address": "agent-klabauter-d8.192-168-0-243"}]
    path, _ = _local_open(tmp_path, local)
    router = _Router()
    roll_call_deliver.deliver(path, send=lambda *a: {"ok": True}, now=1.0, router=router)
    assert [c[0] for c in router.calls] == ["agent-klabauter-d8"]


def test_a_local_codex_peer_with_a_unimatrix_address_goes_through_the_router_not_the_bridge(tmp_path):
    local = [{"session_id": "x1", "name": "cdx-238", "kind": "codex", "unimatrix_address": "cdx-238"}]
    path, _ = _local_open(tmp_path, local)
    router = _Router()
    bridged = []
    roll_call_deliver.deliver(
        path, send=lambda *a: {"ok": True}, now=1.0, router=router,
        route=lambda m: bridged.append(m), resolve=lambda n: {"kind": "codex"},
    )
    assert [c[0] for c in router.calls] == ["cdx-238"] and bridged == []
    assert roll_call.load_record(RC, tmp_path)["deliveries"]["x1"]["state"] == "handed-off"


def test_far_reply_classification(tmp_path):
    far = [{"key": f"b{i}:s", "box_id": f"b{i}", "name": "n"} for i in range(3)]
    path = _open(tmp_path, far)
    replies = {
        "b0:s": {"ok": True, "sent": False, "reason": "far_busy"},
        "b1:s": {"ok": False, "reason": "unknown_box"},
        "b2:s": {"ok": True, "sent": True},
    }
    roll_call_deliver.deliver(path, send=lambda k, t, f: replies[k])
    d = roll_call.load_record(RC, tmp_path)["deliveries"]
    assert (d["b0:s"]["ok"], d["b0:s"]["state"]) == (False, "failed")
    assert (d["b1:s"]["ok"], d["b1:s"]["state"]) == (False, "failed")
    assert (d["b2:s"]["ok"], d["b2:s"]["state"]) == (False, "unconfirmed")


def test_far_reply_classification_reads_sent_from_the_nested_transport_reply(tmp_path):
    far = [{"key": f"b{i}:s", "box_id": f"b{i}", "name": "n"} for i in range(2)]
    path = _open(tmp_path, far)
    replies = {
        "b0:s": {"ok": True, "reply": {"sent": False, "reason": "far_busy"}},
        "b1:s": {"ok": True, "reply": {"sent": True}},
    }
    roll_call_deliver.deliver(path, send=lambda k, t, f: replies[k])
    d = roll_call.load_record(RC, tmp_path)["deliveries"]
    assert (d["b0:s"]["state"], d["b0:s"]["reason"]) == ("failed", "far_busy")
    assert d["b1:s"]["state"] == "unconfirmed"


def test_unconfirmed_far_key_is_not_resent_on_rerun(tmp_path):
    path = _open(tmp_path, [{"key": "b1:s1", "box_id": "b1", "name": "a"}])
    roll_call_deliver.deliver(path, send=lambda k, t, f: {"ok": True, "sent": True})
    calls = []
    roll_call_deliver.deliver(path, send=lambda k, t, f: calls.append(k) or {"ok": True, "sent": True})
    assert calls == []


def test_a_grok_face_row_is_routed_and_told_the_session_key_to_reply_with(tmp_path):
    local = [
        {"session_id": "peer-grok-g.box-1", "name": "grok-g", "kind": "grok", "unimatrix_address": "grok-g"},
        {"session_id": "peer-grok-h.box-2", "name": "grok-h", "kind": "grok", "unimatrix_address": None},
        {"session_id": "real-grok-3", "name": "grok-r", "kind": "grok", "unimatrix_address": "grok-r"},
        {"session_id": "c1", "name": "c", "kind": "claude", "unimatrix_address": "c-addr"},
    ]
    path, _ = _local_open(tmp_path, local)
    router = _Router()
    bridged = []
    roll_call_deliver.deliver(path, router=router, now=0.0, route=lambda m: bridged.append(m), resolve=lambda n: {})
    sent = dict(router.calls)
    assert bridged == []
    assert "session_key = grok-g" in sent["grok-g"]
    assert "session_key = grok-h" in sent["grok-h"]
    assert "session_key = grok-r" not in sent["grok-r"]
    assert "session_key = c" not in sent["c-addr"]


def test_each_row_gets_its_own_harness_step_one(tmp_path):
    text = roll_call.render_ask(RC)
    local = [
        {"session_id": "c1", "name": "c", "kind": "claude", "unimatrix_address": "c-addr"},
        {"session_id": "x1", "name": "x", "kind": "codex", "unimatrix_address": "x-addr"},
        {"session_id": "a1", "name": "a", "kind": "agy", "unimatrix_address": "a-addr"},
    ]
    far = [{"key": "b:g", "box_id": "b", "name": "g", "unimatrix_address": "g-addr", "kind": "grok", "via": "unimatrix"}]
    addressees = {"local": local, "far": far, "excluded": []}
    roll_call.open_roll_call(RC, addressees, text, home=tmp_path)
    router = _Router()
    roll_call_deliver.deliver(roll_call.record_path(RC, tmp_path), router=router, now=0.0)
    sent = dict(router.calls)
    assert "TaskCreate" in sent["c-addr"]
    assert "update_plan" in sent["x-addr"] and "TaskCreate" not in sent["x-addr"]
    assert "todo_write" in sent["g-addr"]
    assert "no task-list tool" in sent["a-addr"]
