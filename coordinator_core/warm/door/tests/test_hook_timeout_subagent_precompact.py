"""What the door answers for SubagentStart and PreCompact when the engine is late or absent.

Companion: docs/reference/warm-hook-migration.md, "SubagentStart and PreCompact when the engine is late".
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.warm.tests.door_test_support import (
    DOOR_CORE_C,
    DOOR_EXE,
    DOOR_POSIX_C,
    DOOR_WINDOWS_C,
    WINDOWS_ONLY,
    make_stub_engine_root,
    pipe_name_for,
)
from coordinator_core.warm.tests.test_door_read_deadline_posix import runtime_base  # noqa: F401 -- fixture
from coordinator_core.win_portability import no_console_creationflags

_DOOR_DIR = DOOR_CORE_C.parent
_EVENTS = ("SubagentStart", "PreCompact")
_OP = "hooks.dispatch_event"
_DECISION_KEYS = ("decision", "continue", "permissionDecision")


def _compiler() -> str:
    found = next((shutil.which(c) for c in ("clang", "cc", "gcc") if shutil.which(c)), None)
    if found is None:
        pytest.skip("no C compiler")
    return found


def _assert_note(stdout: bytes, event: str) -> dict:
    """The door's JSON note on `stdout`, checked to name `event` and carry no decision key."""
    body = json.loads(stdout.decode("utf-8"))
    assert body["hookSpecificOutput"]["hookEventName"] == event
    for key in _DECISION_KEYS:
        assert key not in body and key not in body["hookSpecificOutput"]
    return body


_ENVELOPE_MAIN = r'''
#include <stdio.h>
#include "door_core.h"
int main(int argc, char **argv) {
    buf_t out;
    door_fail_note_t note = {0};
    if (argc < 2 || !buf_init(&out, 1024)) return 2;
    if (!build_hook_engine_failure_allow_envelope(&out, "no response within 8000ms", argv[1], &note)) return 3;
    fwrite(out.data, 1, out.len, stdout);
    return 0;
}
'''


@pytest.fixture(scope="module")
def envelope_builder(tmp_path_factory) -> Path:
    compiler = _compiler()
    work = tmp_path_factory.mktemp("late-envelope")
    main_c = work / "envelope_main.c"
    main_c.write_text(_ENVELOPE_MAIN, encoding="utf-8")
    out = work / ("envelope.exe" if os.name == "nt" else "envelope")
    subprocess.run(
        [compiler, "-O1", "-std=c11", f"-I{_DOOR_DIR}", "-o", str(out), str(main_c), str(DOOR_CORE_C)],
        check=True, capture_output=True, **no_console_creationflags(),
    )
    return out


@pytest.mark.spawns_process
@pytest.mark.warm_tier
@pytest.mark.parametrize("event", _EVENTS)
def test_the_late_engine_note_names_the_event_and_carries_no_decision(envelope_builder, event):
    proc = subprocess.run([str(envelope_builder), event], capture_output=True, timeout=30, **no_console_creationflags())
    assert proc.returncode == 0, proc.stderr
    body = _assert_note(proc.stdout, event)
    assert "did not answer in time" in body["systemMessage"]


def _function(source: Path, signature: str) -> str:
    text = source.read_text(encoding="utf-8")
    body = text[text.index(signature):]
    return body[: body.index("\n}\n")]


@pytest.mark.parametrize("source", [DOOR_WINDOWS_C, DOOR_POSIX_C], ids=lambda p: p.name)
def test_dispatch_event_is_not_re_run_cold_after_delivery_and_advisory_does_not_silence_the_note(source):
    core = DOOR_CORE_C.read_text(encoding="utf-8")
    table = core[core.index("door_hook_reverdict_cold_ops[] = {"):]
    assert _OP not in table[: table.index("};")]
    assert "g_door_advisory" not in _function(source, "static int emit_hook_post_delivery(const char *full_detail) {")


@pytest.mark.parametrize("source", [DOOR_WINDOWS_C, DOOR_POSIX_C], ids=lambda p: p.name)
def test_the_cold_leg_is_held_to_the_hook_deadline_and_an_empty_stdout_is_no_verdict(source):
    text = source.read_text(encoding="utf-8")
    cold = text[text.rindex("static int hook_fall_through("):]
    cold = cold[: cold.index("\n}\n")]
    assert "budget_ms = " in cold and "door_hook_read_deadline_ms()" in cold
    empty = cold[cold.index("if (!answered || i == verdict.len) {"):]
    assert "return emit_cold_guard_failure(why, post_detail, advisory, 0, 0);" in empty
    failure = _function(source, "static int emit_cold_guard_failure(")
    assert failure.index("if (advisory)") < failure.index("door_cold_guard_action(")
    assert failure.index("door_cold_guard_action(") < failure.index("emit_hook_irreversible_unchecked(")
    assert failure.index("emit_hook_irreversible_unchecked(") < failure.index("if (post_detail)")
    assert 'door_log_fail_open("advisory hook: cold guard path gave no verdict")' in failure
    assert cold.count("return emit_cold_guard_failure(") == (6 if source == DOOR_WINDOWS_C else 7)
    assert "door_cold_reply_unjudged(&verdict)" in cold


def _hook_env(root: Path, settings: Path) -> dict:
    settings.mkdir(exist_ok=True)
    env = dict(os.environ)
    env["COORDINATOR_DOOR_ENGINE_ROOT"] = str(root)
    env["COORDINATOR_SETTINGS_HOME"] = str(settings)
    return env


def _run(door: Path, env: dict, event: str, root: Path, advisory: bool = False):
    flags = (["--advisory"] if advisory else []) + ["--stdin-hook"]
    payload = json.dumps({"hook_event_name": event, "session_id": "late-test", "cwd": str(root)}).encode()
    return subprocess.run(
        [str(door), *flags, _OP], input=payload, capture_output=True, env=env, cwd=str(root), timeout=40,
        **no_console_creationflags(),
    )


def _silent_hook_run(root: Path) -> None:
    (root / "coordinator" / "bin" / "hook-run.py").write_text("", encoding="utf-8")


def _windows_door(root: Path) -> Path:
    door = root / "hook-run.exe"
    shutil.copy2(DOOR_EXE, door)
    return door


@pytest.mark.spawns_process
@pytest.mark.warm_tier
@WINDOWS_ONLY
@pytest.mark.parametrize("event", _EVENTS)
def test_windows_door_wedged_engine_answers_the_note(tmp_path, event):
    from coordinator_core.warm.tests.test_door_read_deadline import _WedgedServer

    root = make_stub_engine_root(tmp_path)
    door = _windows_door(root)
    wedge = _WedgedServer(pipe_name_for(root))
    try:
        proc = _run(door, _hook_env(root, tmp_path / "settings"), event, root)
    finally:
        wedge.close()
    assert proc.returncode == 0, proc.stderr
    assert "did not answer in time" in _assert_note(proc.stdout, event)["systemMessage"]


@pytest.mark.spawns_process
@pytest.mark.warm_tier
@WINDOWS_ONLY
def test_windows_door_silent_cold_precompact_is_a_note_unless_advisory(tmp_path):
    root = make_stub_engine_root(tmp_path)
    _silent_hook_run(root)
    door = _windows_door(root)
    env = _hook_env(root, tmp_path / "settings")

    loud = _run(door, env, "PreCompact", root)
    assert loud.returncode == 0, loud.stderr
    _assert_note(loud.stdout, "PreCompact")

    quiet = _run(door, env, "PreCompact", root, advisory=True)
    assert quiet.returncode == 0, quiet.stderr
    assert quiet.stdout == b""


@pytest.fixture(scope="module")
def posix_door(tmp_path_factory) -> Path:
    if os.name == "nt":
        pytest.skip("drives the POSIX door")
    compiler = _compiler()
    out = tmp_path_factory.mktemp("posix-door") / "hook-run"
    subprocess.run(
        [compiler, "-O2", "-std=c11", '-DPYTHON_BIN="python3"', "-o", str(out), str(DOOR_POSIX_C), str(DOOR_CORE_C)],
        check=True, capture_output=True, **no_console_creationflags(),
    )
    return out


@pytest.mark.spawns_process
@pytest.mark.warm_tier
@pytest.mark.parametrize("event", _EVENTS)
def test_posix_door_wedged_engine_answers_the_note(posix_door, tmp_path, runtime_base, event):
    from coordinator_core.warm.tests import test_door_read_deadline_posix as posix

    root = posix._make_stub_engine_root(tmp_path)
    sock = posix._socket_path_for(runtime_base, root)
    posix._make_socket_dir(sock)
    env = _hook_env(root, tmp_path / "settings")
    env["COORDINATOR_WARM_RUNTIME_BASE"] = str(runtime_base)
    server = posix._WedgedServer(sock)
    try:
        proc = _run(posix_door, env, event, root)
    finally:
        server.close()
    assert proc.returncode == 0, proc.stderr
    assert "did not answer in time" in _assert_note(proc.stdout, event)["systemMessage"]


@pytest.mark.spawns_process
@pytest.mark.warm_tier
def test_posix_door_silent_cold_precompact_is_a_note_unless_advisory(posix_door, tmp_path, runtime_base):
    from coordinator_core.warm.tests import test_door_read_deadline_posix as posix

    root = posix._make_stub_engine_root(tmp_path)
    _silent_hook_run(root)
    env = _hook_env(root, tmp_path / "settings")
    env["COORDINATOR_WARM_RUNTIME_BASE"] = str(runtime_base)

    loud = _run(posix_door, env, "PreCompact", root)
    assert loud.returncode == 0, loud.stderr
    _assert_note(loud.stdout, "PreCompact")

    quiet = _run(posix_door, env, "PreCompact", root, advisory=True)
    assert quiet.returncode == 0, quiet.stderr
    assert quiet.stdout == b""
