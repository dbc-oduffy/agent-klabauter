"""A server's fork server and the workers it forks are not taken for a server.

Their command lines, as Linux's Python 3.14 writes them, end with the server's own script path."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from coordinator_core.warm import pair_stop

_FORK_SERVER_CODE = (
    "import sys; from multiprocessing.forkserver import main; "
    "main(19, 66, ['__main__'], sys_argv=sys.argv[1:], **{'main_path': '%s', 'authkey_r': 71})"
)


class _Psutil:
    NoSuchProcess = type("NoSuchProcess", (Exception,), {})
    AccessDenied = type("AccessDenied", (Exception,), {})

    def __init__(self, *cmdlines):
        self._procs = [
            SimpleNamespace(info={"pid": pid, "name": "python3.14"}, cmdline=lambda argv=argv: argv)
            for pid, argv in enumerate(cmdlines, start=100)
        ]

    def process_iter(self, _attrs):
        return iter(self._procs)


@pytest.fixture
def table(tmp_path):
    script = str(tmp_path.joinpath("coordinator_core", "warm", "server.py"))
    python = "/usr/bin/python3.14"
    return _Psutil(
        [python, script],
        [python, "-c", _FORK_SERVER_CODE % script, script],
        [python, "-u", "-X", "utf8", script, "--flag"],
    )


def test_only_the_process_running_the_script_is_the_server(tmp_path, table):
    found = pair_stop.find_pair_processes(tmp_path, psutil_module=table)
    assert [(p.pid, p.role) for p in found] == [(100, "server"), (102, "server")]


def test_the_other_roots_scan_skips_the_fork_server_too(tmp_path, table):
    found = pair_stop.find_servers_under_other_roots(tmp_path / "elsewhere", psutil_module=table)
    assert [pid for pid, _root in found] == [100, 102]
