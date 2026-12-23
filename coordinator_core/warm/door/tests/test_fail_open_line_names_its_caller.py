"""A door fail-open line names its session, its op, the door's mode and whether our test harness started it, so an
unchecked hook call can be told from a slow status line and from a test. Drives the door built from this tree."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.warm.tests.door_test_support import (
    DOOR_POSIX_C,
    DOOR_WINDOWS_C,
    ReplyingServer,
    make_stub_engine_root,
    pipe_name_for,
    read,
)
from coordinator_core.win_portability import no_console_creationflags

_TEST_VARS = ("PYTEST_CURRENT_TEST", "COORDINATOR_PYTEST_ALLOW_UNSTAMPED_DISPATCH")
_EXE = ".exe" if os.name == "nt" else ""


@pytest.fixture(scope="module")
def built(tmp_path_factory) -> Path:
    root = make_stub_engine_root(tmp_path_factory.mktemp("caller-build"))
    output = root / f"door{_EXE}"
    if os.name == "nt":
        from coordinator_core.warm.door import build

        try:
            compiler = build._find_compiler(None)
        except RuntimeError as exc:
            pytest.skip(str(exc))
        build.build(root, compiler=compiler[1], output=output, windowless=False)
    else:
        from coordinator_core.warm.door import build_posix

        build_posix.build(root, output=output)
    return output


def _line(built: Path, tmp_path: Path, name: str, args: list, payload: dict, *, hook=False, under_test=(), root=None) -> dict:
    """The fields of the one line a door called `name` logs when it finds no engine (or the silent one at `root`)."""
    door = tmp_path / f"{name}{_EXE}"
    shutil.copy2(built, door)
    env = {k: v for k, v in os.environ.items() if not k.startswith("COORDINATOR") and k not in _TEST_VARS}
    settings = tmp_path / "settings"
    settings.mkdir()
    env["COORDINATOR_SETTINGS_HOME"] = str(settings)
    env.update(dict.fromkeys(under_test, "1"))
    if root is not None:
        env["COORDINATOR_DOOR_ENGINE_ROOT"] = str(root)
    if hook:
        env["COORDINATOR_DOOR_STDIN_MODE"] = "hook"
    subprocess.run([str(door), *args], input=json.dumps(payload).encode(), capture_output=True, env=env, cwd=str(tmp_path),
                   timeout=60, **no_console_creationflags())
    (line,) = (settings / "state/door-fail-open.log").read_text(encoding="utf-8").splitlines()
    return dict(re.findall(r"(\S+?)=(\S+)", line.split(" cause=")[0]))


@pytest.mark.parametrize("under_test, expected", [((), "0"), *(((name,), "1") for name in _TEST_VARS)])
@pytest.mark.spawns_process
@pytest.mark.warm_tier
def test_a_hook_line_names_session_op_mode_and_test(built, tmp_path, under_test, expected) -> None:
    payload = {"session_id": "s-1", "hook_event_name": "PostToolUse", "tool_name": "Read", "tool_input": {}}
    got = _line(built, tmp_path, "coordinator-invoke", ["hooks.dispatch_event"], payload, hook=True, under_test=under_test)
    assert (got["session"], got["op"], got["mode"], got["test"]) == ("s-1", "hooks.dispatch_event", "hook", expected)


@pytest.mark.spawns_process
@pytest.mark.warm_tier
def test_a_command_line_call_is_no_hook(built, tmp_path) -> None:
    got = _line(built, tmp_path, "coordinator-invoke", ["ping"], {})
    assert (got["session"], got["op"], got["mode"]) == ("-", "coordinator-invoke", "cli")


class _SilentServer(ReplyingServer):
    def _serve(self) -> None:
        try:
            self._winapi.ConnectNamedPipe(self._handle, False)
            while b"\n" not in self.request:
                self.request += self._winapi.ReadFile(self._handle, 65536)[0]
        except OSError:
            pass


@pytest.mark.skipif(os.name != "nt", reason="named pipe stand-in")
@pytest.mark.spawns_process
@pytest.mark.warm_tier
def test_a_status_line_past_its_500_ms_is_a_relay_not_an_unchecked_hook(built, tmp_path) -> None:
    root = make_stub_engine_root(tmp_path)
    (root / "coordinator/bin/statusline.py").write_text("print('cold')\n", encoding="utf-8")
    server = _SilentServer(pipe_name_for(root), b"")
    try:
        got = _line(built, tmp_path, "statusline", [], {"session_id": "s-2"}, root=root)
    finally:
        server.close()
    assert (got["session"], got["op"], got["mode"], got["kind"]) == ("s-2", "statusline", "relay", "timeout")


@pytest.mark.parametrize("source", [DOOR_WINDOWS_C, DOOR_POSIX_C], ids=lambda p: p.name)
def test_both_doors_write_the_caller_fields_through_the_shared_function(source) -> None:
    text = read(source)
    body = text[text.index("static void door_log_fail_open("):]
    body = body[: body.index("\n}\n")]
    assert "door_log_op_fields(" in body and "g_relay_payload" in body
    assert "DOOR_TEST_ENV_CURRENT" in body and "DOOR_TEST_ENV_SUITE" in body
