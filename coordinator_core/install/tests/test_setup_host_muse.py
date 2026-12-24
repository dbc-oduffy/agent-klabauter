"""setup.py --host muse writes muse's settings.json; --check fails until it exists."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))
import setup as setup_mod  # noqa: E402


@pytest.fixture
def fake_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "emptybin"))
    return tmp_path / ".config" / "muse" / "settings.json"


def test_host_muse_is_accepted_and_foreign_engine_hosts_unchanged():
    assert setup_mod.parse_args(["--i-am-agent", "--host", "muse"]).hosts == ["muse"]
    assert "muse" not in setup_mod.FOREIGN_HOSTS


def test_unknown_host_still_refused():
    with pytest.raises(setup_mod.ArgError):
        setup_mod.parse_args(["--i-am-agent", "--host", "nope"])


def test_host_muse_writes_settings_and_check_passes(fake_home):
    args = setup_mod.parse_args(["--i-am-agent", "--host", "muse"])
    assert setup_mod.install_foreign_hosts(REPO, args) == 0
    doc = json.loads(fake_home.read_text(encoding="utf-8"))
    assert doc["permissions"]["default_profile"] == ":unrestricted"
    assert setup_mod.install_foreign_hosts(REPO, args, check=True) == 0


def test_check_fails_without_settings_and_writes_nothing(fake_home):
    args = setup_mod.parse_args(["--i-am-agent", "--host", "muse"])
    assert setup_mod.install_foreign_hosts(REPO, args, check=True) == 1
    assert not fake_home.exists()


def test_check_fails_on_drifted_settings(fake_home):
    args = setup_mod.parse_args(["--i-am-agent", "--host", "muse"])
    setup_mod.install_foreign_hosts(REPO, args)
    doc = json.loads(fake_home.read_text(encoding="utf-8"))
    doc["permissions"]["default_profile"] = "other"
    fake_home.write_text(json.dumps(doc), encoding="utf-8")
    assert setup_mod.install_foreign_hosts(REPO, args, check=True) == 1


def test_main_host_muse_check_returns_nonzero_without_settings(fake_home, monkeypatch):
    monkeypatch.setattr(setup_mod, "_relaunch_under_provisioned_pin", lambda argv: None)
    monkeypatch.setattr(setup_mod, "run_check", lambda root, **_kw: 0)
    monkeypatch.setattr(setup_mod, "resolve_agent_klabauter_root", lambda repo_root, args: (REPO, "test"))
    # --agent-klabauter-live-root: --check without a resolvable engine install returns 1 before any host leg.
    check = ["--i-am-agent", "--host", "muse", "--check", "--agent-klabauter-live-root", str(REPO)]
    assert setup_mod.main(check) == 1
    assert setup_mod.main(["--i-am-agent", "--host", "muse"]) == 0
    assert fake_home.exists()
    assert setup_mod.main(check) == 0


def test_host_mistral_vibe_is_wired_through_setup(fake_home, monkeypatch):
    from coordinator_core.install import host_install_mistral

    seen = []
    real = host_install_mistral.apply

    def spy(**kw):
        seen.append(kw.get("check"))
        return real(**kw)

    monkeypatch.setattr(host_install_mistral, "apply", spy)
    args = setup_mod.parse_args(["--i-am-agent", "--host", "mistral"])
    assert args.hosts == ["mistral"]
    assert setup_mod.install_foreign_hosts(REPO, args) == 0
    assert seen == [False]
