"""verify_red_detail: section lookup, exception type, environment record and red classification."""

from __future__ import annotations

import subprocess
import sys

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import verify_red_detail as vrd

OUTPUT = """\
EF.EF                                                                    [100%]
==================================== ERRORS ====================================
_________________________ ERROR at setup of test_setup _________________________

    @pytest.fixture
    def stalled():
>       raise PackReadDeadline("pack read ran past the wall")
E       coordinator_core.git.git_objects.PackReadDeadline: pack read ran past the wall

t/test_probe.py:8: PackReadDeadline
_________________________ ERROR at teardown of test_td _________________________

>       raise ValueError("td")
E       ValueError: td

t/test_probe.py:24: ValueError
________________________ ERROR collecting t/test_imp.py ________________________
ImportError while importing test module '/r/t/test_imp.py'.
Traceback:
t/test_imp.py:1: in <module>
    import nope
E   ModuleNotFoundError: No module named 'nope'
=================================== FAILURES ===================================
______________________________ TestK.test_m[a b] _______________________________

>       assert v == "x", "nope"
E       AssertionError: nope
E       assert 'a b' == 'x'

t/test_probe.py:18: AssertionError
_ test_a_very_long_test_name_that_fills_the_whole_terminal_width_and_then_more _

>       _deep()

t/test_probe.py:37:
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _

>       raise Custom("deep")
E       pkg.errs.Custom: deep

t/test_probe.py:32: Custom
----------------------------- Captured stdout call -----------------------------
x.py:3: Warning
E   Decoy: printed
__________________________________ test_same ___________________________________

E       assert 1 == 2

a/test_same.py:2: AssertionError
__________________________________ test_same ___________________________________

E       KeyError: 'k'

b/test_same.py:2: KeyError
___________________________________ test_bare __________________________________

E       assert False
___________________________________ test_line __________________________________

E       socket.timeout: slow
=========================== short test summary info ============================
FAILED t/test_probe.py::test_gone - RuntimeError: gone
2 failed, 1 passed, 2 errors in 0.02s
"""


def _one(node_id: str) -> dict:
    (entry,) = vrd.red_details(OUTPUT, (node_id,))
    return entry


@pytest.mark.parametrize(("node_id", "exception_type", "within"), [
    ("t/test_probe.py::test_setup", "PackReadDeadline", "pack read ran past the wall"),
    ("t/test_probe.py::test_td", "ValueError", "ValueError: td"),
    ("t/test_imp.py", "ModuleNotFoundError", "No module named 'nope'"),
    ("t/test_probe.py::TestK::test_m[a b]", "AssertionError", "assert 'a b' == 'x'"),
    (
        "t/test_probe.py::test_a_very_long_test_name_that_fills_the_whole_terminal_width_and_then_more",
        "Custom", "t/test_probe.py:32: Custom",
    ),
    ("t/test_x.py::test_bare", "AssertionError", "assert False"),
    ("t/test_x.py::test_line", "timeout", "socket.timeout: slow"),
])
def test_each_id_reads_its_own_section(node_id, exception_type, within):
    entry = _one(node_id)

    assert entry["node_id"] == node_id and entry["exception_type"] == exception_type
    assert within in entry["tail"]
    assert "Decoy" not in entry["tail"]


def test_two_files_with_one_test_name_are_told_apart_by_the_locator():
    got = vrd.red_details(OUTPUT, ("b/test_same.py::test_same", "a/test_same.py::test_same"))

    assert [e["exception_type"] for e in got] == ["KeyError", "AssertionError"]


def test_same_name_sections_with_no_matching_file_are_consumed_in_order():
    got = vrd.red_details(OUTPUT, ("c/test_same.py::test_same", "d/test_same.py::test_same"))

    assert [e["exception_type"] for e in got] == ["AssertionError", "KeyError"]


def test_an_id_with_no_section_is_kept_with_its_summary_line():
    got = vrd.red_details(OUTPUT, ("t/test_probe.py::test_gone", "t/test_probe.py::test_never"))

    assert got[0] == {
        "node_id": "t/test_probe.py::test_gone", "exception_type": "",
        "tail": "FAILED t/test_probe.py::test_gone - RuntimeError: gone",
    }
    assert got[1]["exception_type"] == "" and got[1]["tail"] == ""


def test_the_tail_is_capped_in_lines_and_characters_and_keeps_the_locator():
    long = "\n".join(f"E   line {i} " + "y" * 200 for i in range(80))
    output = f"____ test_big ____\n\n{long}\n\nt/test_big.py:2: ValueError\n"

    (entry,) = vrd.red_details(output, ("t/test_big.py::test_big",))

    assert len(entry["tail"]) <= 4000 and len(entry["tail"].splitlines()) <= 40
    assert entry["tail"].startswith("E   line 0 ") and entry["tail"].endswith("t/test_big.py:2: ValueError")


def test_env_delta_names_keys_without_values(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")

    assert vrd.env_delta({"A": "1", "B": "secret", "c": "3"}, {"B": "other", "C": "3"}) == {
        "added": ["A", "c"], "removed": ["C"], "changed": ["B"],
    }


def test_env_delta_ignores_key_case_on_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")

    assert vrd.env_delta({"Path": "x"}, {"PATH": "x"}) == {"added": [], "removed": [], "changed": []}


def test_leg_env_and_env_mismatch_report_only_the_unexpected():
    record = vrd.leg_env(
        sys.executable, "/c", "/b", {"ISO": "1", "STRAY": "2"}, {"GONE": "3"}, ("p", "q"), {"ISO", "ABSENT"},
    )

    assert record["expected"] == ["ISO"] and record["cwd"] == "/c" and record["basetemp"] == "/b"
    assert vrd.env_mismatch(record, sys.executable, ("q", "r")) == (
        "plugins: leg-only=p host-only=r", "env STRAY: added", "env GONE: removed",
    )


def test_env_mismatch_reports_another_interpreter_and_unreadable_plugins(tmp_path):
    other = str(tmp_path / "python")
    record = vrd.leg_env(other, "/c", "/b", {}, {}, None, ())

    assert vrd.env_mismatch(record, sys.executable, ()) == (
        f"interpreter: leg={other} host={sys.executable}", "plugins: unreadable",
    )


def test_plugins_of_this_interpreter_spawns_nothing(monkeypatch):
    monkeypatch.setattr(vrd.subprocess, "run", lambda *a, **k: pytest.fail("spawned"))

    assert isinstance(vrd.plugins_of(sys.executable), tuple)


def test_plugins_of_another_interpreter_is_spawned_once(tmp_path, monkeypatch):
    calls = []

    def fake(argv, **kwargs):
        calls.append(kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0, '["a", "b"]\n', "")

    monkeypatch.setattr(vrd.subprocess, "run", fake)
    other = str(tmp_path / "python")

    assert vrd.plugins_of(other) == ("a", "b") == vrd.plugins_of(other)
    assert calls == [10]


def test_plugins_of_a_timed_out_interpreter_is_none(tmp_path, monkeypatch):
    def fake(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(vrd.subprocess, "run", fake)

    assert vrd.plugins_of(str(tmp_path / "slow-python")) is None


ID = "t/test_a.py::test_x"


@pytest.mark.parametrize(("returncode", "output", "rerun_failing", "expected"), [
    (0, "1 passed in 0.01s\n", (), "environment_divergent"),
    (0, "3 skipped in 0.01s\n", (), "unclassified"),
    (0, "", (), "unclassified"),
    (1, "1 failed in 0.01s\n", ("t/test_b.py::test_y",), "environment_divergent"),
    (1, "1 failed in 0.01s\n", (ID,), "product"),
    (2, "____ ERROR collecting t/test_a.py ____\n", ("t/test_a.py",), "product"),
    (2, "Interrupted: KeyboardInterrupt\n", (ID,), "unclassified"),
    (2, "____ ERROR collecting t/test_b.py ____\n", ("t/test_b.py",), "unclassified"),
    (4, "usage error\n", (), "unclassified"),
    (1, "python: No module named pytest\n", (), "unclassified"),
])
def test_classify_red(returncode, output, rerun_failing, expected):
    assert vrd.classify_red(returncode, output, rerun_failing, (ID,)) == expected


def test_a_rerun_argv_over_the_cap_targets_the_files_and_still_judges_by_id(tmp_path, monkeypatch):
    ids = tuple(f"t/test_a.py::test_{n}_{'x' * 200}" for n in range(200))
    ran = []

    def fake(root, run_id, paths, argv, overrides):
        ran.append(argv)
        return subprocess.CompletedProcess(argv, 1, f"FAILED {ids[0]} - boom\n1 failed in 0.01s\n", "")

    monkeypatch.setattr(cov, "own_delta", lambda *a: ([], {}))
    monkeypatch.setattr(cov, "_gate_python", lambda root: sys.executable)
    monkeypatch.setattr(cov, "run_in_export", fake)

    out = cov.classify_red_verdict(tmp_path, "run1", cov.OverlayVerdict("red", "d", (), failing=ids), [])

    assert ran[0][-1] == "t/test_a.py" and len(subprocess.list2cmdline(ran[0])) < 30000
    assert out.red_class == "product" and out.detail.endswith(f"failed again: {ids[0]})")
