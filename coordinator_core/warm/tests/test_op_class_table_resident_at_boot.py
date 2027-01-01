import subprocess
import sys

ENV_CAPS = {
    "OMP_NUM_THREADS": "8", "MKL_NUM_THREADS": "8", "OPENBLAS_NUM_THREADS": "8",
    "NUMEXPR_NUM_THREADS": "8", "VECLIB_MAXIMUM_THREADS": "8",
}


def test_server_boot_loads_op_class_table_so_compute_only_op_is_not_labelled_mutating():
    code = (
        "import sys\n"
        "import coordinator_core.warm.server\n"
        "assert 'coordinator_core.authz.classification' in sys.modules\n"
        "from coordinator_core.warm.client import _op_may_mutate\n"
        "assert _op_may_mutate('session.peer_roster') is False\n"
    )
    import os
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={**os.environ, **ENV_CAPS}, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr


def test_unreadable_table_logs_and_fails_closed(monkeypatch, caplog):
    import builtins
    from coordinator_core.warm import client

    real = builtins.__import__

    def boom(name, *a, **k):
        if name == "coordinator_core.authz.classification":
            raise ImportError("table missing")
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", boom)
    with caplog.at_level("WARNING"):
        assert client._op_may_mutate("session.peer_roster") is True
    assert "table missing" in caplog.text
