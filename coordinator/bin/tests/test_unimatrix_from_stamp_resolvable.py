"""The `from=` a recipient is handed resolves through the resolver `unimatrix-send --to` uses."""
import importlib.util
import json
import os
import socket
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
HOST = "Mac-mini"
SENDER = "coordinator-content-repo-b86a"


def _load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def router(monkeypatch, tmp_path):
    monkeypatch.setattr(socket, "gethostname", lambda: HOST)
    mod = _load("unimatrix-peer-router.py", "unimatrix_peer_router_from_stamp")
    return mod, mod.Router([], sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state", endpoint_dir=tmp_path)


def _local_row(name, sock="/tmp/from-stamp-local.sock"):
    return {"pid": os.getpid(), "name": name, "messagingSocketPath": sock, "vendor": "claude", "sessionId": "local-1"}


def _far_row(mod, name, box="Machine-a", sock="/tmp/from-stamp-far.sock"):
    roster = mod._roster()
    return {"pid": os.getpid(), "name": name, "unimatrixFarName": name.partition(".")[0],
            "messagingSocketPath": sock, "macSocketPath": "/far/cc-msg-1.sock", "farPid": 1,
            "unimatrixRemote": f"{box}-lan", "box": box.lower(), "unimatrixBox": box.lower(), "vendor": "claude",
            "sessionId": "far-1", **roster.supervisor_fields(), **roster.far_seen_fields()}


def test_same_box_sender_is_stamped_with_the_name_the_resolver_accepts(router):
    mod, r = router
    rows = [_local_row(SENDER)]
    labelled = mod.far_session_name(SENDER)
    assert labelled == f"{SENDER}.{HOST}"
    assert not r.resolve_send_target(labelled, rows=rows)["ok"]  # the pre-fix stamp: no live session
    stamped = r.stamp_address(SENDER, False, rows=rows)
    assert stamped == SENDER
    assert r.resolve_send_target(stamped, rows=rows)["ok"]


def test_stamping_does_not_disturb_the_resolver_state_of_the_send(router):
    mod, r = router
    r.last_resolved_far, r.last_resolved_row, r.last_refusal = True, ("keep", "box"), "kept"
    r.stamp_address(SENDER, False, rows=[_local_row(SENDER)])
    assert (r.last_resolved_far, r.last_resolved_row, r.last_refusal) == (True, ("keep", "box"), "kept")


def test_a_far_receiver_is_still_handed_the_labelled_spelling(router):
    mod, r = router
    assert r.stamp_address(SENDER, True) == f"{SENDER}.{HOST}"
    assert r.stamp_address("", True) == ""


def test_an_off_box_sender_stamp_resolves_and_a_case_only_box_difference_resolves(router):
    mod, r = router
    rows = [_far_row(mod, "far-claude-1a.Machine-a")]
    assert r.resolve_send_target("far-claude-1a.Machine-a", rows=rows)["ok"]
    cased = r.resolve_send_target("far-claude-1a.MACHINE-A", rows=rows)
    assert cased["ok"], cased
    assert cased["endpoint"] == "/tmp/from-stamp-far.sock"


def test_case_folding_never_reaches_the_stem_or_a_bare_name(router):
    mod, r = router
    rows = [_far_row(mod, "far-claude-1a.Machine-a"), _local_row("Alpha-1", "/tmp/from-stamp-alpha.sock")]
    assert not r.resolve_send_target("Far-Claude-1a.machine-a", rows=rows)["ok"]
    contract = mod._contract()
    assert contract.address_matches("x-1.MACHINE-A", "x-1.Machine-a")
    assert not contract.address_matches("X-1.machine-a", "x-1.Machine-a")
    assert not contract.address_matches("x-1", "x-1.Machine-a")


def test_bridge_writes_the_from_name_as_the_roster_spells_it(tmp_path, monkeypatch):
    bridge = _load("unimatrix-bridge.py", "unimatrix_bridge_from_stamp")
    content = '<cross-session-message from="uds:/far/x.sock" from-name="far-claude-1a.machine-a">\nhi\n</cross-session-message>'
    msg = {"from": "uds:/far/x.sock", "message": {"role": "user", "content": content}}
    named = bridge._name_routed(json.loads(json.dumps(msg)), "/far/x.sock", [{"name": "far-claude-1a.Machine-a"}])
    assert 'from="far-claude-1a.Machine-a"' in named["message"]["content"]
    plain = bridge._name_routed(json.loads(json.dumps(msg)), "/far/x.sock", [{"name": "other-1.Machine-a"}])
    assert 'from="far-claude-1a.machine-a"' in plain["message"]["content"]


def test_spell_address_respells_one_match_and_leaves_ambiguous_or_boxless_names(router):
    mod, _ = router
    spell = mod._contract().spell_address
    assert spell("x-1.machine-a", ["x-1.Machine-a", "y-2.Machine-a"]) == "x-1.Machine-a"
    assert spell("x-1.machine-a", ["x-1.Machine-a", "x-1.MACHINE-A"]) == "x-1.machine-a"
    assert spell("x-1.machine-a", ["x-1.machine-a", "x-1.Machine-a"]) == "x-1.machine-a"
    assert spell("x-1", ["x-1.Machine-a"]) == "x-1"
    assert spell("X-1.machine-a", ["x-1.Machine-a"]) == "X-1.machine-a"
