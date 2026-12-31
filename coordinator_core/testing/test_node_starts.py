"""node_starts against real node, each test on a private Recorder."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.testing import node_starts
from coordinator_core.testing.node_starts import Recorder, is_test_code

NODE = shutil.which("node")
_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
    pytest.mark.skipif(NODE is None, reason="node not installed"),
]

PROCESS_LOAD_STOP_FOR = {"test-node-starts": "test_a_file_that_starts_node_per_case_turns_red"}

_THIS_FILE = "coordinator_core/testing/test_node_starts.py"
_CAPTURE = {"capture_output": True, "text": True, "creationflags": _NOWIN}


@pytest.fixture(autouse=True)
def _no_node_options(monkeypatch) -> None:
    """The box's own NODE_OPTIONS would turn the host off."""
    monkeypatch.delenv("NODE_OPTIONS", raising=False)


@pytest.fixture
def recording(request, monkeypatch):
    """Swap in a private Recorder, so these starts never count against the running session."""

    def make(mode: str | None = None) -> Recorder:
        private = Recorder(mode, NODE, root=str(Path(__file__).resolve().parents[2]))
        private.current = request.node.nodeid
        monkeypatch.setattr(node_starts, "_recorder", private)
        return private

    return make


def _start_native() -> None:
    with subprocess.Popen([NODE, "-e", "0"], creationflags=_NOWIN) as child:
        child.wait(timeout=60)


def _file_of(recorder: Recorder) -> str:
    return recorder.current.split("::", 1)[0]


def test_a_file_that_starts_node_per_case_turns_red(recording) -> None:
    private = recording()
    _start_native()
    with pytest.raises(AssertionError) as raised:
        _start_native()
    assert _file_of(private) in str(raised.value) and "node_host" in str(raised.value)
    private.violations.clear()


def test_one_native_start_passes(recording) -> None:
    private = recording()
    _start_native()
    private.fail_swallowed()
    assert private.report()["native_by_file"] == {_file_of(private): 1}


def test_a_swallowed_failure_still_fails(recording) -> None:
    private = recording()
    _start_native()
    try:
        _start_native()
    except AssertionError:
        pass
    with pytest.raises(AssertionError, match="node_host"):
        private.fail_swallowed()


def test_a_product_code_start_is_counted_not_limited(recording) -> None:
    private = recording()
    product = str(Path(private.root) / "coordinator_core" / "some_product.py")
    source = (
        "for _ in range(2):\n"
        "    with subprocess.Popen([NODE, '-e', '0'], creationflags=FLAGS) as child:\n"
        "        child.wait(timeout=60)\n"
    )
    exec(compile(source, product, "exec"), {"subprocess": subprocess, "NODE": NODE, "FLAGS": _NOWIN})
    assert private.native_by_product == {"coordinator_core/some_product.py": 2}
    assert not private.native_by_file and not private.violations


def test_a_popen_init_wrapper_is_not_taken_for_the_caller(recording, monkeypatch) -> None:
    private = recording()
    inner = subprocess.Popen.__init__

    def spy(self, *args, **kwargs) -> None:
        inner(self, *args, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", spy)
    product = str(Path(private.root) / "coordinator_core" / "some_product.py")
    source = "with subprocess.Popen([NODE, '-e', '0'], creationflags=FLAGS) as child:\n    child.wait(timeout=60)\n"
    exec(compile(source, product, "exec"), {"subprocess": subprocess, "NODE": NODE, "FLAGS": _NOWIN})
    assert private.native_by_product == {"coordinator_core/some_product.py": 1}


def test_a_function_in_place_of_popen_is_not_taken_for_the_caller(recording, monkeypatch) -> None:
    private = recording()
    real = subprocess.Popen

    def stand_in(*args, **kwargs) -> subprocess.Popen:
        return real(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", stand_in)
    product = str(Path(private.root) / "coordinator_core" / "some_product.py")
    source = "with subprocess.Popen([NODE, '-e', '0'], creationflags=FLAGS) as child:\n    child.wait(timeout=60)\n"
    exec(compile(source, product, "exec"), {"subprocess": subprocess, "NODE": NODE, "FLAGS": _NOWIN})
    assert private.native_by_product == {"coordinator_core/some_product.py": 1}
    _start_native()
    assert private.native_by_file == {_file_of(private): 1}


def test_a_plain_run_is_served_by_the_host(recording) -> None:
    private = recording()
    for n in ("1", "2", "3"):
        out = subprocess.run([NODE, "-e", f"console.log({n})"], **_CAPTURE)
        assert out.stdout == n + "\n"
    assert (private.served, sum(private.native_by_file.values())) == (3, 0)
    assert private.scripts_by_test == {private.current: 3}


@pytest.mark.parametrize("mode, limited", [("native", True), ("count", False)])
def test_with_the_host_off_runs_are_native(mode, limited, recording) -> None:
    private = recording(mode)
    probe = [NODE, "-e", "0"]
    subprocess.run(probe, **_CAPTURE)
    if limited:
        with pytest.raises(AssertionError, match="test_node_starts.py"):
            subprocess.run(probe, **_CAPTURE)
        private.violations.clear()
    else:
        subprocess.run(probe, **_CAPTURE)
    assert private.served == 0 and private.native_by_file == {_file_of(private): 2}


@pytest.mark.parametrize("where", ["environment", "call"])
def test_node_options_turns_the_host_off_without_a_failure(where, recording, monkeypatch) -> None:
    private = recording()
    monkeypatch.delenv("NODE_OPTIONS", raising=False)
    options = {**os.environ, "NODE_OPTIONS": "--no-warnings"}
    if where == "environment":
        monkeypatch.setenv("NODE_OPTIONS", options["NODE_OPTIONS"])
    env = {"env": options} if where == "call" else {}
    for _ in range(3):
        subprocess.run([NODE, "-e", "0"], check=True, **env, **_CAPTURE)
    assert private.served == 0 and private.native_by_file == {_file_of(private): 3}
    monkeypatch.delenv("NODE_OPTIONS", raising=False)
    _start_native()
    private.fail_swallowed()


def test_the_hosts_own_start_is_not_a_native_start(recording) -> None:
    private = recording()
    served = node_starts.node_host.NodeHost(NODE)
    try:
        served.run([NODE, "--version"], **_CAPTURE)
        served.run([NODE, "-e", "0"], **_CAPTURE)
    finally:
        served.close()
    assert private.hosts == 1 and not private.native_by_file and not private.native_by_product


@pytest.mark.parametrize("mode, options, served_count", [(None, None, 1), ("count", None, 0), (None, "--no-warnings", 0)])
def test_a_live_pipe_script_is_counted_once_per_route(mode, options, served_count, recording, monkeypatch) -> None:
    private = recording(mode)
    if options:
        monkeypatch.setenv("NODE_OPTIONS", options)
    if mode:
        monkeypatch.setenv(node_starts.MODE_VAR, mode)
    else:
        monkeypatch.delenv(node_starts.MODE_VAR, raising=False)
    served = node_starts.node_host.NodeHost(NODE)
    pipes = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.PIPE)
    try:
        child = served.open([NODE, "-e", "0"], creationflags=_NOWIN, **pipes)
        child.stdin.close()
        assert child.wait(timeout=60) == 0
    finally:
        served.close()
    assert private.served == served_count
    assert private.scripts_by_test == {private.current: 1}


def test_a_patched_which_is_left_alone(recording, monkeypatch, tmp_path) -> None:
    private = recording()
    fake = str(tmp_path / "node")
    monkeypatch.setattr(shutil, "which", lambda *a, **k: fake)
    with pytest.raises(OSError):
        subprocess.run([shutil.which("node"), "-e", "0"], **_CAPTURE)
    assert shutil.which("node") == fake and private.served == 0


def test_a_patched_popen_is_not_bypassed(recording, monkeypatch) -> None:
    private = recording()
    seen: list = []

    class Fake(subprocess.Popen):
        def __init__(self, args, *a, **kw) -> None:
            seen.append(args)
            raise LookupError("faked")

    monkeypatch.setattr(subprocess, "Popen", Fake)
    with pytest.raises(LookupError):
        subprocess.run([NODE, "-e", "0"], **_CAPTURE)
    assert seen and private.served == 0


def test_the_session_has_the_hooks(request) -> None:
    assert request.config.pluginmanager.is_registered(node_starts)


@pytest.mark.parametrize(
    "path, expected",
    [
        ("coordinator_core/testing/test_node_starts.py", True),
        ("coordinator_core/conftest.py", True),
        ("coordinator_core/ops/dispatch_emit/tests/_node_support.py", True),
        ("coordinator_core/ops/workflow_fire/headless.py", False),
        ("coordinator_core/testing/node_host.py", False),
    ],
)
def test_is_test_code(path, expected) -> None:
    assert is_test_code(path) is expected


def test_each_worker_writes_one_report(recording, monkeypatch, tmp_path) -> None:
    private = recording()
    private.served = 4
    monkeypatch.setenv(node_starts.REPORT_VAR, str(tmp_path))
    monkeypatch.delenv(node_starts._DEPTH_VAR, raising=False)

    class Config:
        workerinput = {"workerid": "gw3"}

    node_starts._write_report(private, Config())
    (written,) = tmp_path.glob("node-starts-gw3-*.json")
    assert json.loads(written.read_text(encoding="utf-8"))["served"] == 4


def test_a_pytest_started_by_a_test_writes_no_report(recording, monkeypatch, tmp_path) -> None:
    private = recording()
    monkeypatch.setenv(node_starts.REPORT_VAR, str(tmp_path))
    monkeypatch.setenv(node_starts._DEPTH_VAR, "0")
    monkeypatch.setenv("COORDINATOR_PYTEST_DEPTH", "1")

    class Config:
        workerinput = {"workerid": "gw0"}

    node_starts._write_report(private, Config())
    assert not os.listdir(tmp_path)
