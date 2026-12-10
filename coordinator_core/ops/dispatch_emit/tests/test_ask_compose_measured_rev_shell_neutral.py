"""The measured-rev instruction a worker runs must parse in both bash and PowerShell."""

from coordinator_core.ops.dispatch_emit import ask_compose


def test_measured_rev_instruction_is_shell_neutral_on_windows(monkeypatch):
    monkeypatch.setattr(ask_compose, "_VERIFIER_POWERSHELL", True)
    text = ask_compose._measured_instruction_js("some/repo")
    assert "& (" not in text and "Join-Path" not in text and "$env:" not in text
    launcher = ask_compose.measured_rev_native_launcher()
    assert "\\" not in launcher and launcher.endswith("/bin/coordinator-invoke.exe")
    assert launcher in text
