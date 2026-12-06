"""setup.py accepts `vibe` as an alias of the mistral host at both host-id parse sites."""
from __future__ import annotations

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
    return tmp_path


def test_host_vibe_resolves_to_mistral():
    assert setup_mod.parse_args(["--i-am-agent", "--host", "vibe"]).hosts == ["mistral"]


def test_skip_hosts_vibe_resolves_to_mistral():
    assert setup_mod.parse_args(["--i-am-agent", "--skip-hosts", "vibe"]).skip_hosts == ["mistral"]


def test_vibe_and_mistral_dedupe_to_one_entry():
    assert setup_mod.parse_args(["--i-am-agent", "--host", "vibe,mistral"]).hosts == ["mistral"]
    assert setup_mod.parse_args(["--i-am-agent", "--skip-hosts", "mistral,vibe"]).skip_hosts == ["mistral"]


def test_unknown_host_still_refused_and_lists_accepted_ids():
    for flag in ("--host", "--skip-hosts"):
        with pytest.raises(setup_mod.ArgError) as exc:
            setup_mod.parse_args(["--i-am-agent", flag, "nope"])
        assert "unknown host" in str(exc.value)
        assert "mistral" in str(exc.value)


def test_help_names_vibe_alias():
    assert "`vibe` is accepted as an alias of mistral" in setup_mod.HELP_TEXT


def test_host_vibe_installs_and_check_verifies(fake_home, monkeypatch):
    from coordinator_core.install import host_install_mistral

    seen = []
    real = host_install_mistral.apply

    def spy(**kw):
        seen.append(kw.get("check"))
        return real(**kw)

    monkeypatch.setattr(host_install_mistral, "apply", spy)
    args = setup_mod.parse_args(["--i-am-agent", "--host", "vibe"])
    assert args.hosts == ["mistral"]
    assert setup_mod.install_foreign_hosts(REPO, args) == 0
    assert setup_mod.install_foreign_hosts(REPO, args, check=True) == 0
    assert seen == [False, True]
