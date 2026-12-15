"""The nonce probe sends to, and prints, the box-qualified peer a bare name binds to (Gipsy e4c174)."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]


def _probe():
    spec = importlib.util.spec_from_file_location("nonce_probe_under_test", BIN / "unimatrix-nonce-probe.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(monkeypatch, tmp_path, capsys, resolve):
    probe = _probe()
    roster = probe._roster()
    monkeypatch.setattr(roster, "settings_home", lambda: tmp_path)
    monkeypatch.setattr(roster, "resolve_peer_binding", resolve(roster))
    monkeypatch.setattr(probe, "_roster", lambda: roster)
    sent = {}

    def fake_run(cmd, **_kw):
        sent["to"] = cmd[cmd.index("--to") + 1]
        return subprocess.CompletedProcess(cmd, 0, stdout="queued", stderr="")

    monkeypatch.setattr(probe.subprocess, "run", fake_run)
    assert probe.main(["example-stats-repo-17"]) == 0
    return sent["to"], capsys.readouterr().out, roster


def test_bare_name_sends_to_and_records_the_remote_qualified_peer(monkeypatch, tmp_path, capsys):
    to, out, _ = _run(monkeypatch, tmp_path, capsys,
                      lambda _r: lambda name: {"peer": "example-stats-repo-17.machine-a", "bare": "example-stats-repo-17", "box": "machine-a"})
    assert to == "example-stats-repo-17.machine-a"
    assert "bound-peer: example-stats-repo-17.machine-a" in out


def test_unresolved_name_still_sends_as_given(monkeypatch, tmp_path, capsys):
    def refuse(roster):
        def _refuse(name):
            raise roster.PeerBindingError(f"no live peer named {name!r}")
        return _refuse

    to, out, roster = _run(monkeypatch, tmp_path, capsys, refuse)
    assert to == "example-stats-repo-17"
    assert "bound-peer: unresolved" in out
