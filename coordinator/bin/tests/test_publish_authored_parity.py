"""`publish.py :: assert_authored_parity` -- a `source_map` row refuses to publish a status line
that differs from the one authored in the row's own source tree.

Run: python -m pytest coordinator/bin/tests/test_publish_authored_parity.py -q
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, _BIN_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load("publish_authored_parity_under_test", "publish.py")


def _trees(tmp_path: Path, authored: bytes, shipped: bytes | None):
    doe, engine = tmp_path / "doe", tmp_path / "engine"
    (doe / "bin").mkdir(parents=True)
    (engine / "bin").mkdir(parents=True)
    (doe / "bin" / "statusline.py").write_bytes(authored)
    if shipped is not None:
        (engine / "bin" / "statusline.py").write_bytes(shipped)
    return doe, engine


def _target(doe: Path, source_map: str):
    return publish.ResolvedTarget(name=publish._PLUGIN_PAYLOAD_ROW, mode="mirror", source_dir=doe,
                                  dest_dir=doe.parent / "dest", source_map=source_map)


def test_identical_copies_pass(tmp_path):
    doe, engine = _trees(tmp_path, b"rich\n", b"rich\n")
    publish.assert_authored_parity(_target(doe, f"{engine}=bin,lib"))


def test_drifted_copy_refuses_the_row(tmp_path):
    doe, engine = _trees(tmp_path, b"rich\n", b"stripped\n")
    with pytest.raises(publish.EngineUnavailableError, match="bin/statusline.py"):
        publish.assert_authored_parity(_target(doe, f"{engine}=bin,lib"))


def test_missing_shipped_copy_refuses_the_row(tmp_path):
    doe, engine = _trees(tmp_path, b"rich\n", None)
    with pytest.raises(publish.EngineUnavailableError, match="absent"):
        publish.assert_authored_parity(_target(doe, f"{engine}=bin,lib"))


_STUB = (b"# engine-owned statusline. Edit in agent-klabauter.\n"
         b"from coordinator_core import _engine_forward\n")


def test_engine_forward_stub_on_doe_side_passes(tmp_path):
    doe, engine = _trees(tmp_path, _STUB, b"real engine statusline\n")
    publish.assert_authored_parity(_target(doe, f"{engine}=bin,lib"))


def test_real_divergent_doe_file_still_fails(tmp_path):
    doe, engine = _trees(tmp_path, b"authored rich\n", b"real engine statusline\n")
    with pytest.raises(publish.EngineUnavailableError, match="bin/statusline.py"):
        publish.assert_authored_parity(_target(doe, f"{engine}=bin,lib"))


def _git_engine(tmp_path: Path, committed: bytes, subdir: str = ""):
    top = tmp_path / "engine_repo"
    engine = top / subdir if subdir else top
    (engine / "bin").mkdir(parents=True)
    (engine / "bin" / "statusline.py").write_bytes(committed)
    env_args = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for argv in (["init", "-q"], ["add", "-A"], [*env_args, "commit", "-q", "-m", "x"]):
        git_setup.run(["git", "-C", str(top), *argv], check=True, creationflags=flags)
    return engine


def test_uncommitted_engine_edit_does_not_refuse_when_head_matches(tmp_path):
    engine = _git_engine(tmp_path, b"rich\n")
    doe = tmp_path / "doe"
    (doe / "bin").mkdir(parents=True)
    (doe / "bin" / "statusline.py").write_bytes(b"rich\n")
    (engine / "bin" / "statusline.py").write_bytes(b"wip edit\n")
    publish.assert_authored_parity(_target(doe, f"{engine}=bin,lib"))


def test_head_differs_from_authored_refuses_even_if_worktree_matches(tmp_path):
    engine = _git_engine(tmp_path, b"committed\n", subdir="sub")
    doe = tmp_path / "doe"
    (doe / "bin").mkdir(parents=True)
    (doe / "bin" / "statusline.py").write_bytes(b"rich\n")
    (engine / "bin" / "statusline.py").write_bytes(b"rich\n")
    with pytest.raises(publish.EngineUnavailableError, match="differs from"):
        publish.assert_authored_parity(_target(doe, f"{engine}=bin,lib"))


def test_crlf_authored_copy_matches_lf_head_blob(tmp_path):
    engine = _git_engine(tmp_path, b"rich\nline\n")
    doe = tmp_path / "doe"
    (doe / "bin").mkdir(parents=True)
    (doe / "bin" / "statusline.py").write_bytes(b"rich\r\nline\r\n")
    publish.assert_authored_parity(_target(doe, f"{engine}=bin,lib"))


def test_file_untracked_at_head_is_absent(tmp_path):
    engine = _git_engine(tmp_path, b"rich\n")
    (engine / "bin" / "statusline.py").unlink()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    git_setup.run(["git", "-C", str(engine), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "-am", "rm"], check=True, creationflags=flags)
    (engine / "bin" / "statusline.py").write_bytes(b"rich\n")
    doe = tmp_path / "doe"
    (doe / "bin").mkdir(parents=True)
    (doe / "bin" / "statusline.py").write_bytes(b"rich\n")
    with pytest.raises(publish.EngineUnavailableError, match="absent"):
        publish.assert_authored_parity(_target(doe, f"{engine}=bin,lib"))


def test_single_source_row_publishes_the_authored_file_itself(tmp_path):
    doe, _engine = _trees(tmp_path, b"rich\n", b"stripped\n")
    publish.assert_authored_parity(_target(doe, ""))


def test_pinned_trees_decide_parity_not_live_trees_or_head(tmp_path):
    engine = _git_engine(tmp_path, b"head bytes\n")
    doe = tmp_path / "doe"
    (doe / "bin").mkdir(parents=True)
    (doe / "bin" / "statusline.py").write_bytes(b"live doe bytes\n")
    pin_doe, pin_engine = _trees(tmp_path / "pins", b"pinned\r\n", b"pinned\n")
    publish.assert_authored_parity(_target(doe, f"{engine}=bin,lib"), {doe: pin_doe, engine: pin_engine})


def test_pinned_drift_refuses_even_when_live_trees_match(tmp_path):
    doe, engine = _trees(tmp_path, b"same\n", b"same\n")
    pin_doe, pin_engine = _trees(tmp_path / "pins", b"authored at pin\n", b"shipped at pin\n")
    with pytest.raises(publish.EngineUnavailableError, match="pinned ref differs"):
        publish.assert_authored_parity(_target(doe, f"{engine}=bin,lib"), {doe: pin_doe, engine: pin_engine})
