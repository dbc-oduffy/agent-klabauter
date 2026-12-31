"""Coverage for `coordinator_core.warm.http_hook_forwarder` -- the fixed-port front door
`type: "http"` hook registrations dial, forwarding to the engine's own ephemeral warm listener.

This module arrived from coordinator-content-repo's `coordinator/hooks/http_hook_forwarder.py`
(docs/plans/2026-09-18-doe-holds-no-scripts.md, row W4-C2): a long-lived fixed-port relay is
engine infrastructure, so it now lives in the engine's own supervised process set. The move
required one substantive change beyond the path, and this file's first section pins it: per that
plan's § Path resolution, the module's DoE-side `_engine_root` sibling-checkout lookup --
resolve-once, cached, invalidated on a debounced ladder, and the exact mechanism behind the
2026-09-01 incident where a resident forwarder answered "no live engine backend reachable" for
~38 minutes against a healthy listener because its cached root had gone stale -- is DELETED, not
ported. `Path(__file__).resolve().parents[2]` **is** the engine root now (the module's own
tree, matching `coordinator_core.ops.invoke_from_argv._ENGINE_ROOT`'s own computation), and a
root that cannot resolve wrong needs no invalidation path.

NOT A FULL PORT of DoE's twelve `test_http_hook_forwarder_*.py` files (2861 lines) -- this
footprint carries one test file. What is ported here is the behaviour that is either
location-independent pure logic (`_apply_registration_op`, the ladder response bodies) or the
one thing this move actually changed (engine-root resolution); DialCounter's zero-discipline is
exercised directly against its public API rather than over a live socket, which the DoE suite's
`test_http_hook_forwarder_dial_counter.py` does and this file does not attempt to re-derive.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.invoke_from_argv import _ENGINE_ROOT as _EXPECTED_ENGINE_ROOT
from coordinator_core.warm import http_hook_forwarder as forwarder
from coordinator_core.warm.engine_root import is_engine_root


# ---------------------------------------------------------------------------
# Engine-root resolution -- the one behaviour the move actually changed.
# ---------------------------------------------------------------------------


def test_engine_root_matches_the_module_tree_computation():
    """`_resolved_engine_root` must agree with the engine's own `_ENGINE_ROOT` constant -- the
    same `Path(__file__).resolve().parents[2]` computation, from a different file two levels
    under the repo root. A divergence here means the two disagree about where the engine lives."""
    assert forwarder._resolved_engine_root() == str(_EXPECTED_ENGINE_ROOT)
    assert forwarder._ENGINE_ROOT == _EXPECTED_ENGINE_ROOT


def test_engine_root_is_never_none():
    """Unlike the retired registry-resolved root, this one cannot fail to resolve -- there is no
    registry read that can come back empty. Every `if not engine_root:` guard downstream of
    `_resolved_engine_root()` is therefore dead on this checkout, by construction, not by luck."""
    for _ in range(5):
        assert forwarder._resolved_engine_root()


def test_engine_root_is_a_well_formed_predicate_call():
    """`_resolve_backend`'s `is_engine_root` gate is called against the fixed root, never against
    a value this module invented -- confirm the call is well-formed (a `bool`, never a raise) for
    the exact path `_resolved_engine_root` hands it. Whether THIS checkout happens to carry a
    stamp is a fact about the checkout (per W4-C1's own spike verdict, an unpublished dev
    checkout does not), not something this move changes or this test should assume either way."""
    result = is_engine_root(Path(forwarder._resolved_engine_root()))
    assert isinstance(result, bool)


def test_engine_root_snapshot_shape_is_stable():
    """Readers of the dial file's `engine` key (schema 5) still get every field the DoE-side
    snapshot promised, even though `resolution_class`/`provenance` are now constants rather than
    values read off a registry ladder."""
    snap = forwarder.engine_root_snapshot()
    assert snap["engine_root"] == str(_EXPECTED_ENGINE_ROOT)
    assert snap["resolution_class"] == "module-tree"
    assert snap["provenance"] == "Path(__file__).resolve().parents[2]"
    assert isinstance(snap["resolved_at"], str) and snap["resolved_at"]
    # discovery_path is memoised lazily by _note_discovery_path; absent until a request notes it.


def test_the_retired_registry_ladder_is_gone():
    """Negative spec: a successor must not reintroduce the cache-with-no-exit this move deleted.
    Pinning by absence rather than by behaviour, since there is no behaviour left to observe."""
    for retired_name in (
        "_ensure_engine_on_sys_path",
        "_ensure_engine_on_sys_path_locked",
        "invalidate_engine_root",
        "_engine_root_cache",
        "_resolve_engine",
    ):
        assert not hasattr(forwarder, retired_name), retired_name


# ---------------------------------------------------------------------------
# _apply_registration_op -- pure, location-independent; ported from DoE's
# test_http_hook_forwarder_registration_op.py.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "incoming, expected",
    [
        ("/hook/hooks.agent_postuse_dispatch", "/hook/hooks.agent_postuse_dispatch"),
        ("/hook/hooks.context_pressure_precompact", "/hook/hooks.context_pressure_precompact"),
        ("/hook/hooks.agent_postuse_dispatch?x=1", "/hook/hooks.agent_postuse_dispatch"),
        ("/hook/hooks.agent_postuse_dispatch#frag", "/hook/hooks.agent_postuse_dispatch"),
    ],
)
def test_a_registration_op_reaches_the_backend_path(incoming, expected):
    assert forwarder._apply_registration_op("/hook", incoming) == expected


@pytest.mark.parametrize(
    "incoming",
    ["/hook", "/hook/", "/hook/notanop", "", None],
)
def test_anything_without_an_op_leaves_the_discovery_path_untouched(incoming):
    """NEGATIVE SPEC. A bare or unrecognized path must change NOTHING -- the forwarder must never
    synthesize an op segment the caller did not send."""
    assert forwarder._apply_registration_op("/hook", incoming) == "/hook"


def test_the_discovery_records_own_hook_path_is_respected_not_hardcoded():
    assert (
        forwarder._apply_registration_op("/custom", "/hook/hooks.agent_postuse_dispatch")
        == "/custom/hooks.agent_postuse_dispatch"
    )
    assert forwarder._apply_registration_op("/custom/", "/hook/hooks.x") == "/custom/hooks.x"


def test_self_path_is_actually_read_by_the_handler():
    """Regression pin for the root cause DoE measured 2026-08-27: the module must reference
    `self.path` at all, or every mapping test above passes while the wiring that feeds them is
    gone."""
    source = Path(forwarder.__file__).read_text(encoding="utf-8")
    assert "_apply_registration_op(hook_path, self.path)" in source


# ---------------------------------------------------------------------------
# Ladder response bodies -- DR-402's shapes.
# ---------------------------------------------------------------------------


def test_deny_body_shape():
    payload = json.loads(forwarder._deny_body("PreToolUse"))
    out = payload["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse"
    assert out["permissionDecision"] == "deny"
    assert out["permissionDecisionReason"] == forwarder.DENY_REASON


def test_proceed_body_never_carries_an_allow_decision():
    """Rung 3 states a reason and authors NO permission decision -- an explicit allow
    auto-approves on PreToolUse, which is strictly more permissive than the guard being absent."""
    payload = json.loads(forwarder._proceed_body("PreToolUse", "some cause"))
    out = payload["hookSpecificOutput"]
    assert "permissionDecision" not in out
    assert out["hookEventName"] == "PreToolUse"
    assert "some cause" in out["additionalContext"]
    assert "guard did not run" in payload["systemMessage"]


@pytest.mark.parametrize("event", ["Stop", "SubagentStop"])
def test_proceed_body_on_a_continuation_event_never_feeds_context(event, monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    payload = json.loads(forwarder._proceed_body(event, "some cause"))
    assert "additionalContext" not in json.dumps(payload)
    assert "decision" not in payload
    assert "guard did not run" in payload["systemMessage"]
    assert "some cause" not in payload["systemMessage"]
    assert "some cause" in (tmp_path / "state" / "door-fail-open.log").read_text()


def test_proceed_body_still_answers_when_hook_http_cannot_be_imported(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def _no_hook_http(name, *args, **kwargs):
        if name.startswith("coordinator_core.warm.hook_http"):
            raise ImportError("hook_http is what failed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_hook_http)
    payload = json.loads(forwarder._proceed_body("Stop", "some cause"))
    assert "additionalContext" not in json.dumps(payload)
    assert "guard did not run" in payload["systemMessage"]


# ---------------------------------------------------------------------------
# DialCounter -- zero-discipline and counting, via the public API directly
# (no live socket; DoE's own socket-based suite is not re-derived here).
# ---------------------------------------------------------------------------


def test_a_bound_counter_reads_zero_not_absent(tmp_path):
    """The file exists with counts already at zero the moment a counter is constructed -- what
    makes zero mean 'bound and undialled' rather than 'never bound'."""
    counter = forwarder.DialCounter(path=tmp_path / "dial-count.json")
    snap = counter.snapshot()
    assert snap["received_total"] == 0
    assert snap["received_by_event"] == {}
    assert snap["bound_at"] is not None
    assert snap["boot_id"]


def test_a_real_arrival_moves_the_count_from_zero_to_one(tmp_path):
    counter = forwarder.DialCounter(path=tmp_path / "dial-count.json")
    at = counter.record_arrival()
    counter.record_event("PreToolUse", at=at)
    counter.record_forwarded("PreToolUse")
    snap = counter.snapshot()
    assert snap["received_total"] == 1
    assert snap["received_by_event"] == {"PreToolUse": 1}
    assert snap["forwarded_by_event"] == {"PreToolUse": 1}


def test_denied_arm_and_cause_are_both_recorded_together(tmp_path):
    """`denied_by_cause` must never undercount `denied_by_arm` -- every `record_denied` needs an
    accompanying `record_cause`, or a reader cannot attribute the denial to a return site."""
    counter = forwarder.DialCounter(path=tmp_path / "dial-count.json")
    counter.record_denied(forwarder.DENY_ARM_NO_BACKEND)
    counter.record_cause(forwarder.CAUSE_NO_ROUTING_KEY)
    snap = counter.snapshot()
    assert snap["denied_by_arm"] == {forwarder.DENY_ARM_NO_BACKEND: 1}
    assert snap["denied_by_cause"] == {forwarder.CAUSE_NO_ROUTING_KEY: 1}


def test_persist_writes_a_readable_file(tmp_path):
    path = tmp_path / "dial-count.json"
    counter = forwarder.DialCounter(path=path)
    counter.record_arrival()
    counter.persist()
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["received_total"] == 1
    assert on_disk["schema"] == 5


# ---------------------------------------------------------------------------
# Module surface -- constants unaffected by the move, sanity-pinned so a future
# edit touching them lands here too.
# ---------------------------------------------------------------------------


def test_fixed_port_constant_unchanged():
    assert forwarder.FIXED_PORT == 47623


def test_health_marker_constants():
    assert forwarder.HEALTH_PATH == "/health"
    assert forwarder.DOOR_PROTOCOL_VERSION_KEY == "door_protocol_version"
    assert isinstance(forwarder.PUBLISHED_DOOR_PROTOCOL_VERSION, int)


def test_module_fingerprint_reads_this_files_own_bytes():
    """`module_fingerprint()` with no argument must hash the module's OWN file, not some other
    path -- it is the fact `sessionstart-ensure-http-forwarder.py`-equivalent callers use to tell
    running code from on-disk code."""
    fp = forwarder.module_fingerprint()
    assert fp is not None
    assert fp == forwarder.module_fingerprint(Path(forwarder.__file__))


# --- hedge to cold when the backend is wedged -------------------------------------------------


def test_a_wedged_backend_is_hedged_to_a_cold_deny_inside_the_deadline(tmp_path, monkeypatch):
    import socket
    import threading
    import time
    from http.client import HTTPConnection

    from coordinator_core import machine_profile

    monkeypatch.setattr(machine_profile, "resolved_level", lambda _n, subagent=False: "floor")
    monkeypatch.delenv("COORDINATOR_OVERRIDE_NO_VERIFY", raising=False)
    monkeypatch.setattr(forwarder, "degrade_log_path", lambda: tmp_path / "degrade.jsonl")

    stub = socket.socket()
    stub.bind(("127.0.0.1", 0))
    stub.listen(8)
    held = []

    def _accept_and_never_answer():
        while True:
            try:
                held.append(stub.accept()[0])
            except OSError:
                return

    threading.Thread(target=_accept_and_never_answer, daemon=True).start()
    stub_port = stub.getsockname()[1]

    monkeypatch.setattr(
        forwarder, "_resolve_backend", lambda _k: (("127.0.0.1", stub_port, "/hook", None), None, None)
    )
    monkeypatch.setattr(forwarder, "_HEDGE_DEADLINE_SECS", 0.5)

    server = forwarder._ExclusiveServer(("127.0.0.1", 0), forwarder._ForwarderHandler)
    server.dial_counter = forwarder.DialCounter(tmp_path / "dial.json")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        event = {
            "hook_event_name": "PreToolUse",
            "session_id": "s-hedge",
            "cwd": "C:/Windows/Temp",
            "tool_name": "Bash",
            "tool_input": {"command": "git commit --no-verify -m x -- foo.py"},
            "env": {},
        }
        conn = HTTPConnection("127.0.0.1", server.server_address[1], timeout=20)
        started = time.monotonic()
        conn.request(
            "POST",
            "/hook",
            body=json.dumps(event),
            headers={"Content-Type": "application/json", forwarder.ROUTING_HEADER_NAME: "x"},
        )
        resp = conn.getresponse()
        data = json.loads(resp.read())
        elapsed = time.monotonic() - started
        conn.close()
    finally:
        server.shutdown()
        server.server_close()
        stub.close()
        for sock in held:
            sock.close()

    assert resp.status == 200
    assert data["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert elapsed < 10
    rows = [json.loads(x) for x in (tmp_path / "degrade.jsonl").read_text().splitlines()]
    assert any(
        r.get("rung") == forwarder.RUNG_COLD and r.get("cause") == forwarder.CAUSE_BACKEND_WEDGED
        for r in rows
    )


# --- the vetoed-channel deny names the installed plugin key -----------------------------------


def _claude_home_with_marketplace(tmp_path, name):
    claude_home = tmp_path / "home" / ".claude"
    location = claude_home / "plugins" / "marketplaces" / name
    (location / ".claude-plugin").mkdir(parents=True)
    (location / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"name": name, "plugins": [{"name": "coordinator"}]}), encoding="utf-8"
    )
    (claude_home / "plugins" / "known_marketplaces.json").write_text(
        json.dumps({name: {"installLocation": str(location)}}), encoding="utf-8"
    )
    return claude_home


def test_a_vetoed_channel_deny_names_the_registered_marketplace_plugin_key(tmp_path, monkeypatch):
    import threading
    from http.client import HTTPConnection

    from coordinator_core.warm import hook_http

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(_claude_home_with_marketplace(tmp_path, "agent-coordinator")))
    server = forwarder._ExclusiveServer(("127.0.0.1", 0), forwarder._ForwarderHandler)
    server.dial_counter = forwarder.DialCounter(tmp_path / "dial.json")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        conn = HTTPConnection("127.0.0.1", server.server_address[1], timeout=20)
        conn.request(
            "POST",
            "/hook",
            body=json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}}),
            headers={
                "Content-Type": "application/json",
                forwarder.ROUTING_HEADER_NAME: "x",
                hook_http.OVERRIDE_CHANNEL_HEADER: "declared",
                hook_http.OVERRIDE_CANARY_HEADER: "",
            },
        )
        data = json.loads(conn.getresponse().read())
        conn.close()
    finally:
        server.shutdown()
        server.server_close()

    reason = data["hookSpecificOutput"]["permissionDecisionReason"]
    assert data["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert 'set "coordinator@agent-coordinator" to false' in reason
    assert "coordinator-claude" not in reason


def test_a_vetoed_channel_deny_names_no_marketplace_it_cannot_resolve(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "empty" / ".claude"))

    reason = forwarder._vetoed_env_reason()

    assert 'set "coordinator@<marketplace>" to false' in reason
    assert "coordinator-claude" not in reason
