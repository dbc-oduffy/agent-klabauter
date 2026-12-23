"""A launcher refresh after an engine roll installs, and so probes, the image once for all names."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.install import door_install, forwarder_self_heal, substrate


@pytest.fixture
def bin_dst(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(door_install, "launcher_engine_stamp_drift", lambda *_a: None)
    monkeypatch.setattr(forwarder_self_heal, "_refresh_attempt_path", lambda b: b / "attempt")
    monkeypatch.setattr(forwarder_self_heal, "_engine_stamp_text", lambda _root: "stamp")
    return tmp_path


def test_every_name_is_linked_to_the_one_installed_image(bin_dst, monkeypatch):
    installs, linked = [], []
    monkeypatch.setattr(door_install, "install_door", lambda b, root: installs.append((b, root)) or b / "door.exe")
    monkeypatch.setattr(
        substrate, "_cut_over_to_native_door", lambda name, *_a, source, **_k: linked.append((name, source)) or source
    )
    written: set[str] = set()
    forwarder_self_heal._refresh_drifted_door(bin_dst, bin_dst, ["a", "b", "c"], written)
    assert installs == [(bin_dst, bin_dst)]
    assert linked == [(name, bin_dst / "door.exe") for name in "abc"]
    assert written == {"a", "b", "c"}


@pytest.mark.parametrize("fault", [SystemExit(1), OSError("busy")])
def test_a_failed_install_is_not_repeated_per_name(bin_dst, monkeypatch, fault):
    installs = []

    def fail(*_a):
        installs.append(1)
        raise fault

    monkeypatch.setattr(door_install, "install_door", fail)
    monkeypatch.setattr(substrate, "_cut_over_to_native_door", lambda *_a, **_k: pytest.fail("no image to cut over to"))
    written: set[str] = set()
    forwarder_self_heal._refresh_drifted_door(bin_dst, bin_dst, ["a", "b"], written)
    assert installs == [1]
    assert written == set()
