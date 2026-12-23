"""The floor runner finds the plugin's decider, judges its line, and never raises."""

from __future__ import annotations

import subprocess
import sys

import pytest

from coordinator_core.install import engine_floor_decide as efd

pytestmark = pytest.mark.spawns_process


def _decider(root, body, *, sub=("coordinator", "bin")):
    directory = root.joinpath(*sub)
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / efd.SCRIPT_NAME
    script.write_text(body, encoding="utf-8")
    return script


@pytest.mark.parametrize("sub", [("coordinator", "bin"), ("bin",)])
def test_the_decider_is_found_in_either_place_and_clean_is_fine(tmp_path, sub):
    _decider(tmp_path, "import sys\nprint('clean: engine x')\nsys.stderr.write('indeterminate notice')\n", sub=sub)
    assert efd.decide_engine_floor(tmp_path, sys.executable) == efd.FloorDecision(efd.CLEAN, "clean: engine x")


@pytest.mark.parametrize("word", ["behind", "undecided", "indeterminate"])
def test_any_other_first_word_is_a_warning(tmp_path, word):
    _decider(tmp_path, f"print('{word}: engine x')\n")
    assert efd.decide_engine_floor(tmp_path, sys.executable) == efd.FloorDecision(efd.WARNING, f"{word}: engine x")


def test_stderr_alone_is_not_the_result(tmp_path):
    _decider(tmp_path, "import sys\nsys.stderr.write('clean: not stdout')\n")
    got = efd.decide_engine_floor(tmp_path, sys.executable)
    assert got.status == efd.WARNING and "printed nothing" in got.line and "not stdout" not in got.line


@pytest.mark.parametrize("root", [None, "", "empty"])
def test_no_content_root_or_no_script_skips_and_starts_nothing(tmp_path, monkeypatch, root):
    monkeypatch.setattr(efd.subprocess, "run", lambda *a, **k: pytest.fail("started"))
    got = efd.decide_engine_floor(tmp_path if root == "empty" else root, sys.executable)
    assert got.status == efd.SKIPPED and got.line and "\n" not in got.line


def test_a_timeout_is_a_warning(tmp_path):
    _decider(tmp_path, "import time\ntime.sleep(30)\n")
    got = efd.decide_engine_floor(tmp_path, sys.executable, timeout_s=0.5)
    assert got.status == efd.WARNING and "ran past" in got.line


def test_a_failed_start_is_a_warning(tmp_path):
    _decider(tmp_path, "print('clean: x')\n")
    got = efd.decide_engine_floor(tmp_path, str(tmp_path / "no-such-python"))
    assert got.status == efd.WARNING


def test_the_child_gets_the_no_window_flag_and_a_console_interpreter(tmp_path, monkeypatch):
    _decider(tmp_path, "")
    (tmp_path / "python.exe").write_bytes(b"")
    seen = {}

    def run(argv, **kw):
        seen.update(kw, argv=argv)
        return subprocess.CompletedProcess(argv, 0, "clean: x\n", "")

    monkeypatch.setattr(efd.subprocess, "run", run)
    monkeypatch.setattr(efd.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    assert efd.decide_engine_floor(tmp_path, str(tmp_path / "pythonw.exe")).status == efd.CLEAN
    assert seen["creationflags"] == 0x08000000
    assert seen["argv"][0] == str(tmp_path / "python.exe")
    assert seen["timeout"] > 30
