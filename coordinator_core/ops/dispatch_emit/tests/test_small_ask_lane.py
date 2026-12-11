"""small_ask_lane: policy constants and the one-module footprint decision, both sides."""

from __future__ import annotations

import subprocess
from pathlib import Path

from coordinator_core.ops.dispatch_emit import small_ask_lane as lane
from coordinator_core.ops.dispatch_emit.small_ask_lane import one_module_footprint


def test_policy_constants() -> None:
    assert lane.S_PLAN_AUTHOR_MODEL == "sonnet"
    assert lane.SMALL_ARM_CODE_REVIEWERS == 1


def test_one_file_is_one_module() -> None:
    assert one_module_footprint(["pkg/foo.py"]) is True
    assert one_module_footprint(["pkg/foo.py", "pkg/foo.py"]) is True


def test_source_plus_its_test_is_one_module() -> None:
    assert one_module_footprint(["pkg/foo.py", "pkg/tests/test_foo.py"]) is True
    assert one_module_footprint(["pkg/foo.py", "pkg/tests/test_foo.py", "pkg/tests/test_foo_more.py"]) is True


def test_refused_shapes() -> None:
    assert one_module_footprint([]) is False
    assert one_module_footprint(["pkg/foo.py", "pkg/bar.py"]) is False
    assert one_module_footprint(["pkg/foo.py", "pkg/bar.py", "pkg/tests/test_foo.py"]) is False
    assert one_module_footprint(["pkg/foo.py", "pkg/tests/test_bar.py"]) is False
    assert one_module_footprint(["pkg/tests/test_foo.py", "pkg/tests/test_bar.py"]) is False


def test_tests_must_exist_at_head(tmp_path: Path) -> None:
    (tmp_path / "pkg" / "tests").mkdir(parents=True)
    (tmp_path / "pkg" / "foo.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "pkg" / "tests" / "test_foo.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    for args in (["init", "-q"], ["add", "."], ["-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", "i"]):
        subprocess.run(
            ["git", "-C", str(tmp_path), *args], check=True, capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    root = str(tmp_path)
    assert one_module_footprint(["pkg/foo.py", "pkg/tests/test_foo.py"], root) is True
    assert one_module_footprint(["pkg/foo.py", "pkg/tests/test_foo_new.py"], root) is False
