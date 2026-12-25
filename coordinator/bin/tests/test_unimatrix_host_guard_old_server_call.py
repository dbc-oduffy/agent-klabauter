"""A Codex hook server that outlives an install still gets a verdict from the newer guard file."""
import importlib.util
import inspect
from pathlib import Path

GUARD = Path(__file__).resolve().parents[1] / "unimatrix-host-guard.py"


def test_guard_accepts_the_pending_list_an_older_running_server_passes():
    spec = importlib.util.spec_from_file_location("_host_guard_old_call", GUARD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    inspect.signature(module.guard).bind("codex", "{}", None, pending=[])
