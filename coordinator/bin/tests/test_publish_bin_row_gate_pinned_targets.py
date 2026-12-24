"""The BIN_ROW gate reads the lib row's field 7 from the round's pinned commit, not the working tree.

Run: python -m pytest coordinator/bin/tests/test_publish_bin_row_gate_pinned_targets.py -q
"""

from __future__ import annotations

import importlib.util
import io
import subprocess
import sys
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

_BIN_DIR = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_bin_row_pinned_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()
publish._bootstrap_engine()
bin_lib_imports = publish.bin_lib_imports

_LIB_ROW_LINE = f"{bin_lib_imports.LIB_ROW}|a|b|c|d|e|alpha.py,beta.py,!gone.py\n"
_OTHER_ROW_LINE = "some-other-row|a|b|c|d|e|x.py\n"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True, creationflags=_NO_WINDOW
    ).stdout


def _percolate_root(tmp_path: Path, committed: str, working: str) -> publish.ResolvedTarget:
    root = tmp_path / "root"
    (root / "setup").mkdir(parents=True)
    (root / "coordinator" / "bin").mkdir(parents=True)
    _git(root, "init", "-b", "main")
    for key, value in (("user.email", "t@t.test"), ("user.name", "t"), ("commit.gpgsign", "false")):
        _git(root, "config", key, value)
    portable = root / "setup" / "publish-targets.portable"
    portable.write_text(committed, encoding="utf-8")
    _git(root, "add", "setup/publish-targets.portable")
    _git(root, "commit", "-m", "init")
    portable.write_text(working, encoding="utf-8")
    return publish.ResolvedTarget(
        name=bin_lib_imports.BIN_ROW,
        mode="mirror",
        source_dir=root / "coordinator" / "bin",
        dest_dir=tmp_path / "dest",
    )


def test_working_tree_missing_the_row_still_reads_it_from_the_pinned_commit(tmp_path):
    target = _percolate_root(tmp_path, _LIB_ROW_LINE + _OTHER_ROW_LINE, _OTHER_ROW_LINE)
    sha = _git(target.source_dir.parents[1], "rev-parse", "HEAD").strip()
    err = io.StringIO()
    got = publish._pinned_lib_row_field7(target, sha, {}, out=io.StringIO(), err=err)
    assert got == {"alpha.py", "beta.py"}
    assert err.getvalue() == ""


def test_a_pinned_commit_missing_the_row_refuses_naming_file_row_and_sha(tmp_path):
    target = _percolate_root(tmp_path, _OTHER_ROW_LINE, _LIB_ROW_LINE)
    sha = _git(target.source_dir.parents[1], "rev-parse", "HEAD").strip()
    err = io.StringIO()
    assert publish._pinned_lib_row_field7(target, sha, {}, out=io.StringIO(), err=err) is None
    text = err.getvalue()
    assert "setup/publish-targets.portable" in text
    assert bin_lib_imports.LIB_ROW in text
    assert sha in text


def test_an_unreadable_pinned_sha_refuses_never_falls_back_to_the_working_tree(tmp_path):
    target = _percolate_root(tmp_path, _OTHER_ROW_LINE, _LIB_ROW_LINE)
    err = io.StringIO()
    bogus = "0" * 40
    assert publish._pinned_lib_row_field7(target, bogus, {}, out=io.StringIO(), err=err) is None
    assert bogus in err.getvalue()


def test_field7_missing_row_raises_a_keyerror_naming_file_label_and_row():
    with pytest.raises(KeyError) as info:
        bin_lib_imports.field7(_OTHER_ROW_LINE, bin_lib_imports.LIB_ROW)
    assert isinstance(info.value, bin_lib_imports.MissingTargetsRowError)
    assert "setup/publish-targets.portable" in str(info.value)
    assert bin_lib_imports.LIB_ROW in str(info.value)
    with pytest.raises(KeyError, match="custom/label"):
        bin_lib_imports.field7(_OTHER_ROW_LINE, "x", "custom/label")
