"""Regression for the e4c174 shape: a bare peer name with one live remote holder binds box-qualified."""
import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "unimatrix_roster_e4c174", Path(__file__).resolve().parents[1] / "unimatrix-roster.py")
ur = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ur)

REMOTE = [("example-stats-repo-17", "machine-a\0/far/sock"), ("other", None)]


def test_bare_name_binds_to_sole_remote_peer_and_accepts_its_reply():
    binding = ur.resolve_peer_binding("example-stats-repo-17", REMOTE)
    assert binding["peer"] == "example-stats-repo-17.machine-a"
    assert ur.reply_from_bound_peer(binding, "example-stats-repo-17.machine-a")


def test_reply_from_another_peer_or_box_is_refused():
    binding = ur.resolve_peer_binding("example-stats-repo-17", REMOTE)
    assert not ur.reply_from_bound_peer(binding, "example-stats-repo-17.elsewhere")
    assert not ur.reply_from_bound_peer(binding, "other")
    assert not ur.reply_from_bound_peer(binding, None)


def test_qualified_name_binds_on_its_box():
    assert ur.resolve_peer_binding("example-stats-repo-17.machine-a", REMOTE)["box"] == "machine-a"
    with pytest.raises(ur.PeerBindingError):
        ur.resolve_peer_binding("example-stats-repo-17.elsewhere", REMOTE)


def test_local_peer_binds_bare():
    binding = ur.resolve_peer_binding("other", REMOTE)
    assert binding == {"peer": "other", "bare": "other", "box": ""}
    assert ur.reply_from_bound_peer(binding, "other")


def _bind(argv, scan, capsys):
    code = ur.bind_peer_cli(argv, scan)
    return code, __import__("json").loads(capsys.readouterr().out)


def test_bind_peer_entry_accepts_e4c174_nonce_reply_from_remote_peer(capsys):
    code, out = _bind(["example-stats-repo-17", "--reply-from", "example-stats-repo-17.machine-a"], REMOTE, capsys)
    assert code == 0 and out["peer"] == "example-stats-repo-17.machine-a" and out["reply_accepted"] is True


def test_bind_peer_entry_refuses_wrong_sender_and_unbound_names(capsys):
    code, out = _bind(["example-stats-repo-17", "--reply-from", "example-stats-repo-17.elsewhere"], REMOTE, capsys)
    assert code == 1 and out["reply_accepted"] is False
    code, out = _bind(["example-stats-repo-17"], REMOTE + [("example-stats-repo-17", None)], capsys)
    assert code == 2 and out["bound"] is False


def test_main_routes_bind_peer_subcommand(monkeypatch):
    monkeypatch.setattr(ur, "live_sessions", lambda: REMOTE)
    with pytest.raises(SystemExit) as ex:
        ur.main(["bind-peer", "example-stats-repo-17", "--reply-from", "example-stats-repo-17.machine-a"])
    assert ex.value.code == 0


def test_ambiguous_and_missing_names_refuse():
    scan = REMOTE + [("example-stats-repo-17", None)]
    with pytest.raises(ur.PeerBindingError):
        ur.resolve_peer_binding("example-stats-repo-17", scan)
    two_remote = REMOTE + [("example-stats-repo-17", "mini\0/s2")]
    with pytest.raises(ur.PeerBindingError):
        ur.resolve_peer_binding("example-stats-repo-17", two_remote)
    with pytest.raises(ur.PeerBindingError):
        ur.resolve_peer_binding("absent", REMOTE)
    assert ur.resolve_peer_binding("example-stats-repo-17.mini", two_remote)["peer"] == "example-stats-repo-17.mini"
