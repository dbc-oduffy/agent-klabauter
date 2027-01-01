"""scan_report: line shape, list cap, and the priority read back from a live child."""

import subprocess
import sys

from coordinator_core.testing import scan_report


def test_render_no_child_and_no_whole_tree():
    line = scan_report.render("verify", ["a.py"], ["b.py", "c.py"], None, None)
    assert line == "verify: scanned=1 [a.py] needs=2 [b.py, c.py] whole_tree=no priority=none"


def test_render_names_whole_tree_reason_and_priority():
    line = scan_report.render("overlay", [], [], "needs every module name", "nice 10")
    assert "whole_tree=needs every module name" in line and line.endswith("priority=nice 10")


def test_render_caps_long_lists_at_twenty():
    paths = [f"p{i}.py" for i in range(25)]
    line = scan_report.render("verify", paths, [], None, "none")
    assert "scanned=25 [" in line and "p19.py" in line and "p20.py" not in line


def test_read_priority_reads_the_live_child():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        got = scan_report.read_priority(child.pid)
    finally:
        child.kill()
        child.wait()
    assert got != "unknown"
    if sys.platform != "win32":
        assert got.startswith("nice ")


def test_read_priority_of_an_exited_child_is_unknown():
    child = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    child.wait()
    assert scan_report.read_priority(child.pid) == "unknown"
