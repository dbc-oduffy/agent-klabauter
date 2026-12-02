
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from coordinator_core.install import host_sampler_scheduler as hss


@pytest.fixture(autouse=True)
def _kill_switch_off(monkeypatch):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    for var in ("COORDINATOR_SETTINGS_HOME", "CLAUDE_HOME", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(var, raising=False)


def _completed(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["schtasks.exe"], returncode=returncode, stdout=stdout, stderr=stderr
    )


class TestRegisterHostSamplerTask:
    def test_success_invokes_create_with_force_and_returns_true(self, tmp_path):
        fake_py = str(tmp_path / "py.exe")
        written_xml = {}

        real_write_text = Path.write_text

        def _capture_write_text(self, data, *args, **kwargs):
            if self.suffix == ".xml":
                written_xml["path"] = self
                written_xml["content"] = data
            return real_write_text(self, data, *args, **kwargs)

        with mock.patch.object(hss, "_IS_WINDOWS", True):
            with mock.patch("subprocess.run", return_value=_completed(0)) as run_mock:
                with mock.patch.object(Path, "write_text", _capture_write_text):
                    result = hss.register_host_sampler_task(tmp_path, python_exe=fake_py)
        assert result is True
        (argv,), kwargs = run_mock.call_args
        assert argv[0] == "schtasks.exe"
        assert "/Create" in argv
        assert "/F" in argv
        assert hss.TASK_NAME in argv
        assert "/XML" in argv
        xml_content = written_xml["content"]
        assert fake_py in xml_content
        assert str(tmp_path) in xml_content
        assert "<WorkingDirectory>" in xml_content

    def test_task_xml_sets_native_working_directory(self, tmp_path):
        fake_py = str(tmp_path / "py.exe")
        xml = hss._task_xml(fake_py, tmp_path)
        assert f"<WorkingDirectory>{tmp_path}</WorkingDirectory>" in xml
        assert "cmd /c" not in xml
        assert fake_py in xml

    def test_task_xml_command_is_pythonw_sibling_when_present(self, tmp_path):
        py = tmp_path / "python.exe"
        pyw = tmp_path / "pythonw.exe"
        py.write_bytes(b"")
        pyw.write_bytes(b"")
        xml = hss._task_xml(str(py), tmp_path)
        assert f"<Command>{pyw}</Command>" in xml
        assert f"<Command>{py}</Command>" not in xml

    def test_task_xml_keeps_python_exe_when_no_pythonw_sibling(self, tmp_path):
        py = tmp_path / "python.exe"
        py.write_bytes(b"")
        xml = hss._task_xml(str(py), tmp_path)
        assert f"<Command>{py}</Command>" in xml

    def test_schtasks_missing_degrades_to_advisory_false(self, tmp_path):
        with mock.patch.object(hss, "_IS_WINDOWS", True):
            with mock.patch("subprocess.run", side_effect=OSError("not found")):
                result = hss.register_host_sampler_task(tmp_path)
        assert result is False

    def test_nonzero_exit_degrades_to_advisory_false(self, tmp_path):
        with mock.patch.object(hss, "_IS_WINDOWS", True):
            with mock.patch("subprocess.run", return_value=_completed(1, stderr="denied")):
                result = hss.register_host_sampler_task(tmp_path)
        assert result is False


class TestUnregisterHostSamplerTask:
    def test_non_windows_is_success_noop(self, fake_home):
        with mock.patch.object(hss, "_IS_WINDOWS", False), mock.patch.object(hss.sys, "platform", "linux"):
            with mock.patch("subprocess.run") as run_mock:
                result = hss.unregister_host_sampler_task()
        assert result is True
        run_mock.assert_not_called()

    def test_absent_task_is_success(self):
        with mock.patch.object(hss, "_IS_WINDOWS", True):
            with mock.patch(
                "subprocess.run",
                return_value=_completed(
                    1, stderr="ERROR: The system cannot find the file specified."
                ),
            ):
                result = hss.unregister_host_sampler_task()
        assert result is True

    def test_present_task_removed_successfully(self):
        with mock.patch.object(hss, "_IS_WINDOWS", True):
            with mock.patch("subprocess.run", return_value=_completed(0)) as run_mock:
                result = hss.unregister_host_sampler_task()
        assert result is True
        (argv,), kwargs = run_mock.call_args
        assert "/Delete" in argv
        assert hss.TASK_NAME in argv

    def test_genuine_failure_returns_false(self):
        with mock.patch.object(hss, "_IS_WINDOWS", True):
            with mock.patch(
                "subprocess.run", return_value=_completed(1, stderr="access denied")
            ):
                result = hss.unregister_host_sampler_task()
        assert result is False

    def test_schtasks_missing_degrades_to_false(self):
        with mock.patch.object(hss, "_IS_WINDOWS", True):
            with mock.patch("subprocess.run", side_effect=OSError("not found")):
                result = hss.unregister_host_sampler_task()
        assert result is False


class TestKillSwitch:
    def test_register_refuses_without_spawning_schtasks(self, monkeypatch, tmp_path):
        monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
        with mock.patch.object(hss, "_IS_WINDOWS", True):
            with mock.patch("subprocess.run") as run_mock:
                assert hss.register_host_sampler_task(tmp_path) is False
        run_mock.assert_not_called()

    def test_unregister_refuses_without_spawning_schtasks(self, monkeypatch):
        monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
        with mock.patch.object(hss, "_IS_WINDOWS", True):
            with mock.patch("subprocess.run") as run_mock:
                assert hss.unregister_host_sampler_task() is False
        run_mock.assert_not_called()


def _fake_launchctl(loaded=True):
    calls = []

    def run(*args):
        calls.append(args)
        return _completed(0 if loaded or args[0] != "print" else 113)

    return run, calls


@pytest.fixture
def fake_home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


class TestFileBasedRegistration:
    def test_darwin_writes_launch_agent_without_spawning(self, fake_home, tmp_path):
        import plistlib

        with mock.patch.object(hss, "_IS_WINDOWS", False), \
                mock.patch.object(hss.sys, "platform", "darwin"), \
                mock.patch("subprocess.run") as run_mock:
            assert hss.register_host_sampler_task(tmp_path, python_exe="/x/py") is True
        run_mock.assert_not_called()
        data = plistlib.loads((fake_home / "Library/LaunchAgents/com.coordinator.hostsampler.plist").read_bytes())
        assert data["StartInterval"] == hss._INTERVAL_MINUTES * 60
        assert data["ProgramArguments"][0] == "/x/py"
        assert data["ProgramArguments"][1].endswith("host_sampler.py")
        assert data["WorkingDirectory"] == str(tmp_path)

    def test_darwin_is_idempotent(self, fake_home, tmp_path):
        with mock.patch.object(hss, "_IS_WINDOWS", False), mock.patch.object(hss.sys, "platform", "darwin"):
            hss.register_host_sampler_task(tmp_path, python_exe="/x/py")
            first = (fake_home / "Library/LaunchAgents/com.coordinator.hostsampler.plist").read_bytes()
            assert hss.register_host_sampler_task(tmp_path, python_exe="/x/py") is True
        assert (fake_home / "Library/LaunchAgents/com.coordinator.hostsampler.plist").read_bytes() == first

    def test_linux_writes_timer_units_and_enable_symlink(self, fake_home, tmp_path):
        with mock.patch.object(hss, "_IS_WINDOWS", False), mock.patch.object(hss.sys, "platform", "linux"):
            assert hss.register_host_sampler_task(tmp_path, python_exe="/x/py") is True
            assert hss.register_host_sampler_task(tmp_path, python_exe="/x/py") is True
        udir = fake_home / ".config/systemd/user"
        assert f"OnUnitActiveSec={hss._INTERVAL_MINUTES}min" in (udir / "coordinator-host-sampler.timer").read_text()
        assert "ExecStart=/x/py " in (udir / "coordinator-host-sampler.service").read_text()
        link = udir / "timers.target.wants/coordinator-host-sampler.timer"
        assert link.is_symlink() and link.resolve() == (udir / "coordinator-host-sampler.timer").resolve()

    def test_kill_switch_writes_nothing(self, fake_home, tmp_path, monkeypatch):
        monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
        with mock.patch.object(hss, "_IS_WINDOWS", False), mock.patch.object(hss.sys, "platform", "darwin"):
            assert hss.register_host_sampler_task(tmp_path) is False
        assert not (fake_home / "Library").exists()

    def test_unregister_removes_everything_and_tolerates_absence(self, fake_home, tmp_path):
        with mock.patch.object(hss, "_IS_WINDOWS", False), mock.patch.object(hss, "_run_launchctl", _fake_launchctl()[0]):
            with mock.patch.object(hss.sys, "platform", "linux"):
                hss.register_host_sampler_task(tmp_path, python_exe="/x/py")
            with mock.patch.object(hss.sys, "platform", "darwin"):
                hss.register_host_sampler_task(tmp_path, python_exe="/x/py")
            assert hss.unregister_host_sampler_task() is True
            assert hss.unregister_host_sampler_task() is True
        assert not list((fake_home / ".config/systemd/user").rglob("coordinator-host-sampler.*"))
        assert not (fake_home / "Library/LaunchAgents/com.coordinator.hostsampler.plist").exists()

    def test_unregister_boots_the_loaded_job_out_before_unlinking(self, fake_home, tmp_path):
        run, calls = _fake_launchctl()
        plist = fake_home / "Library/LaunchAgents/com.coordinator.hostsampler.plist"
        seen_at_bootout = []

        def run_and_record(*args):
            if args[0] == "bootout":
                seen_at_bootout.append(plist.exists())
            return run(*args)

        with mock.patch.object(hss, "_IS_WINDOWS", False), mock.patch.object(hss.sys, "platform", "darwin"), \
                mock.patch.object(hss, "_run_launchctl", run_and_record):
            hss.register_host_sampler_task(tmp_path, python_exe="/x/py")
            assert hss.unregister_host_sampler_task() is True
        target = f"gui/{os.getuid()}/com.coordinator.hostsampler"
        assert ("bootout", target) in calls
        assert seen_at_bootout == [True]
        assert not plist.exists()

    def test_unregister_skips_bootout_for_a_job_that_is_not_loaded(self, fake_home, tmp_path):
        run, calls = _fake_launchctl(loaded=False)
        with mock.patch.object(hss, "_IS_WINDOWS", False), mock.patch.object(hss.sys, "platform", "darwin"), \
                mock.patch.object(hss, "_run_launchctl", run):
            hss.register_host_sampler_task(tmp_path, python_exe="/x/py")
            assert hss.unregister_host_sampler_task() is True
        assert [c[0] for c in calls] == ["print"]

    def test_unregister_refused_by_kill_switch_names_the_bootout_and_still_unlinks_the_plist(
        self, fake_home, tmp_path, monkeypatch, capsys
    ):
        plist = fake_home / "Library/LaunchAgents/com.coordinator.hostsampler.plist"
        with mock.patch.object(hss, "_IS_WINDOWS", False), mock.patch.object(hss.sys, "platform", "darwin"):
            hss.register_host_sampler_task(tmp_path, python_exe="/x/py")
            assert plist.exists()
            monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
            run, calls = _fake_launchctl()
            with mock.patch.object(hss, "_run_launchctl", run):
                assert hss.unregister_host_sampler_task() is False
        assert calls == []
        assert not plist.exists()
        assert f"launchctl bootout gui/{os.getuid()}/com.coordinator.hostsampler" in capsys.readouterr().err

    def test_unregister_in_a_redirected_install_never_touches_the_real_launchd_domain(
        self, fake_home, tmp_path, monkeypatch, capsys
    ):
        plist = fake_home / "Library/LaunchAgents/com.coordinator.hostsampler.plist"
        run, calls = _fake_launchctl()
        with mock.patch.object(hss, "_IS_WINDOWS", False), mock.patch.object(hss.sys, "platform", "darwin"):
            hss.register_host_sampler_task(tmp_path, python_exe="/x/py")
            monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "sandbox" / "settings"))
            with mock.patch.object(hss, "_run_launchctl", run):
                assert hss.unregister_host_sampler_task() is True
        assert calls == []
        assert not plist.exists()
        assert "[ADVISORY] host-sampler job not booted out: COORDINATOR_SETTINGS_HOME=" in capsys.readouterr().out

    def test_unregister_refused_by_kill_switch_unlinks_linux_units(self, fake_home, tmp_path, monkeypatch):
        with mock.patch.object(hss, "_IS_WINDOWS", False), mock.patch.object(hss.sys, "platform", "linux"):
            hss.register_host_sampler_task(tmp_path, python_exe="/x/py")
            monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
            assert hss.unregister_host_sampler_task() is True
        assert not list((fake_home / ".config/systemd/user").rglob("coordinator-host-sampler.*"))


class TestRedirectedInstallSkipsRegistration:
    @pytest.mark.parametrize("platform", ["darwin", "linux"])
    def test_file_based_leaves_existing_job_untouched(self, fake_home, tmp_path, monkeypatch, capsys, platform):
        if platform == "darwin":
            existing = fake_home / "Library/LaunchAgents/com.coordinator.hostsampler.plist"
        else:
            existing = fake_home / ".config/systemd/user/coordinator-host-sampler.timer"
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"real-box-job")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "sandbox" / ".claude"))
        with mock.patch.object(hss, "_IS_WINDOWS", False), mock.patch.object(hss.sys, "platform", platform):
            assert hss.register_host_sampler_task(tmp_path, python_exe="/x/py") is False
        assert existing.read_bytes() == b"real-box-job"
        assert "[ADVISORY] host-sampler job not registered: CLAUDE_CONFIG_DIR=" in capsys.readouterr().out

    def test_win32_does_not_call_schtasks(self, fake_home, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "sandbox" / "settings"))
        with mock.patch.object(hss, "_IS_WINDOWS", True), \
                mock.patch.object(hss.sys, "platform", "win32"), \
                mock.patch.object(hss, "_run_schtasks") as schtasks:
            assert hss.register_host_sampler_task(tmp_path, python_exe="py.exe") is False
        schtasks.assert_not_called()
        assert "[ADVISORY] host-sampler job not registered: COORDINATOR_SETTINGS_HOME=" in capsys.readouterr().out

    def test_override_equal_to_default_still_registers(self, fake_home, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fake_home / ".claude"))
        with mock.patch.object(hss, "_IS_WINDOWS", False), mock.patch.object(hss.sys, "platform", "darwin"):
            assert hss.register_host_sampler_task(tmp_path, python_exe="/x/py") is True
        assert (fake_home / "Library/LaunchAgents/com.coordinator.hostsampler.plist").exists()
