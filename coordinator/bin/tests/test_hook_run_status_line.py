"""`hooks.status_line` outside a warm worker prints nothing and reads nothing."""
import importlib.util
from pathlib import Path


def test_a_cold_status_line_says_nothing(monkeypatch, capsys):
    path = Path(__file__).resolve().parents[1] / "hook-run.py"
    spec = importlib.util.spec_from_file_location("_hook_run_status", path)
    hook_run = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook_run)
    monkeypatch.delenv("COORDINATOR_SERVED_ENTRYPOINT", raising=False)

    assert hook_run.main(["hook-run", "--advisory", "--stdin-hook", "hooks.status_line"]) == 1
    assert capsys.readouterr().out == ""
