"""The test leg's pytest argv keeps file and node-id targets positional and markers only behind `-m`."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt

FILE_TARGET = "coordinator_core/ops/tests/test_tu_map_dense_validation.py"
NODE_TARGET = "coordinator_core/ops/tests/test_x.py::test_a[p q]"


def test_selector_argv_file_node_id_and_marker():
    flags = ["-rA", "-p", "no:cacheprovider"]
    argv = tlr.selector_argv(flags, [FILE_TARGET, NODE_TARGET], "not slow")
    at = argv.index("--")
    assert argv[:at] == [*flags, "-m", "not slow"]
    assert argv[at + 1:] == [FILE_TARGET, NODE_TARGET]
    assert argv.count("-m") == 1


def test_selector_argv_without_marker_has_no_dash_m():
    argv = tlr.selector_argv(["-rA"], [FILE_TARGET])
    assert "-m" not in argv and argv[-2:] == ["--", FILE_TARGET]


def test_empty_marker_never_leaves_a_bare_dash_m_before_a_target():
    assert tlr._drop_empty_marker(["-q", "-m", "", "--rootdir", "r"]) == ["-q", "--rootdir", "r"]
    assert tlr._drop_empty_marker(["-q", "-m"]) == ["-q"]
    assert tlr._drop_empty_marker(["-m", "not slow", "-q"]) == ["-m", "not slow", "-q"]


def test_pytest_spawn_argv_carries_targets_in_the_ids_file_never_in_flags(tmp_path, monkeypatch):
    seen: dict = {}

    def fake_run(argv, *a, **kw):
        seen["argv"] = list(argv)
        seen["ids"] = Path(argv[3]).read_text(encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout="1 passed in 0.01s\n", stderr="")

    dirs = (tmp_path / "session", tmp_path / "session" / "base", tmp_path / "session" / "tmp")
    monkeypatch.setattr(tlr.scoped_pytest, "per_run_dirs", lambda *_a, **_k: dirs)
    monkeypatch.setattr(tlr.subprocess, "run", fake_run)
    monkeypatch.setattr(tlr, "_gate_env", lambda env, *_a, **_k: env)
    monkeypatch.setattr(tlr, "_RAN_PY", [sys.executable])
    tlr._pytest([FILE_TARGET, NODE_TARGET], str(tmp_path), 60.0)
    argv = seen["argv"]
    assert argv[:3] == [sys.executable, "-c", tlr._IDS_RUNNER]
    flags = argv[4:]
    assert flags.count("-m") == 1 and flags[flags.index("-m") + 1] == ""
    assert FILE_TARGET not in argv and NODE_TARGET not in argv
    assert seen["ids"].split("\n")[:2] == [FILE_TARGET, NODE_TARGET]
    print("built argv:", [argv[0], argv[1], "<_IDS_RUNNER>", "<ids.txt>", *argv[4:]])
    print("ids.txt lines (positional after '--'):", seen["ids"].split("\n")[:2])


def test_the_runner_runs_file_and_node_id_targets_positionally(tmp_path):
    test_file = tmp_path / "test_dense_validation.py"
    test_file.write_text("def test_a():\n    assert True\n\ndef test_b():\n    assert True\n", encoding="utf-8")
    ids = tmp_path / "ids.txt"
    ids.write_text(f"{test_file}\n{test_file}::test_a\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, "-c", tlr._IDS_RUNNER, str(ids), "-p", "no:cacheprovider", "-q",
                           "--rootdir", str(tmp_path)], capture_output=True, text=True, cwd=tmp_path, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "passed" in proc.stdout


def test_rc4_with_zero_tests_is_a_typed_selector_error_never_a_pass():
    lines = ["ERROR: Wrong expression passed to '-m': test_tu_map_dense_validation.py: at column 24"]
    result: dict = {"status_after": "pass"}
    tlr._tally(result, 4, lines, "")
    assert result["tests_run"] == 0
    assert result["status"] == "error"
    assert result["status_after"] == "fail"
    assert result[ltt.ZERO_RUN_CAUSE_KEY] == tlr.ZERO_RUN_SELECTOR_ERROR == "selector-error"
    message = result["failing_detail"][0]["message"]
    assert tlr.SELECTOR_ERROR_TEXT in message
    print("selector refusal text:", message)


def test_rc4_does_not_change_other_zero_run_causes():
    result: dict = {}
    tlr._tally(result, 5, ["no tests ran"], "")
    assert result[ltt.ZERO_RUN_CAUSE_KEY] == ltt.ZERO_RUN_EMPTY
    result = {}
    tlr._tally(result, 3, ["boom"], "")
    assert result[ltt.ZERO_RUN_CAUSE_KEY] == ltt.ZERO_RUN_PROCESS_ERROR
