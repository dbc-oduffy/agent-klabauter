from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.testing import git_setup
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

# Declared, not excused: the end-to-end tests below (see the "end-to-end
# (real subprocess spawn of coordinator_core.invoke)" section) spawn a real
# `git`-backed repo and a real `coordinator_core.invoke` engine subprocess
# because the property under test is the cartography CLI's real spawn
# contract (argv building, real op dispatch through the engine, real
# file-index results against actual git-tracked files), which no mock
# stands in for. `_init_repo` is invoked per-test, not hoisted to module
# scope, since each end-to-end test seeds different tracked files. The
# spawn ratchet's `_BASELINE` is shrink-only pre-existing residue and is
# explicitly not the route for this file --
# coordinator_core/tests/test_no_new_spawning_tests.py Rule 2.
pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_BIN_DIR = Path(__file__).parent.parent


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "cartography_cli",
        _BIN_DIR / "cartography.py",
    )
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


_mod = _load_module()


def test_cartography_ops_derived_from_registry_map_not_hardcoded() -> None:
    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    expected = sorted(op for op in OP_MODULE_MAP if op.startswith("cartography."))
    assert _mod._cartography_ops() == expected
    for suffix in (
        "file_index",
        "symbols",
        "chunk_table",
    ):
        assert f"cartography.{suffix}" in expected


def test_resolve_op_name_accepts_bare_suffix() -> None:
    known = ["cartography.file_index", "cartography.chunk_table"]
    assert _mod._resolve_op_name("file_index", known) == "cartography.file_index"


def test_resolve_op_name_accepts_fully_qualified() -> None:
    known = ["cartography.file_index", "cartography.chunk_table"]
    assert _mod._resolve_op_name("cartography.chunk_table", known) == "cartography.chunk_table"


def test_resolve_op_name_unknown_exits_1() -> None:
    known = ["cartography.file_index", "cartography.chunk_table"]
    with pytest.raises(SystemExit) as exc:
        _mod._resolve_op_name("bogus", known)
    assert exc.value.code == 1


def test_main_list_prints_known_ops_and_exits_0(capsys: pytest.CaptureFixture[str]) -> None:
    rc = _mod.main(["--list"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "cartography.file_index" in out
    assert "cartography.chunk_table" in out


def test_main_missing_op_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    rc = _mod.main([])
    assert rc == 1
    assert "an <op> is required" in capsys.readouterr().err


def test_main_missing_target_root_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    rc = _mod.main(["file_index"])
    assert rc == 1
    assert "--target-root is required" in capsys.readouterr().err


def test_main_malformed_params_json_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    rc = _mod.main(["file_index", "--target-root", "/tmp", "--params", "not-json"])
    assert rc == 1
    assert "--params must be valid JSON" in capsys.readouterr().err


def test_main_params_non_object_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    rc = _mod.main(["file_index", "--target-root", "/tmp", "--params", "[1, 2]"])
    assert rc == 1
    assert "must decode to a JSON object" in capsys.readouterr().err


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git_setup.run(["git", "init", "-q", str(repo)], check=True, **no_console_creationflags())
    git_setup.run(
        ["git", "-C", str(repo), "config", "user.email", "t@example.com"],
        check=True,
        **no_console_creationflags(),
    )
    git_setup.run(
        ["git", "-C", str(repo), "config", "user.name", "Test"],
        check=True,
        **no_console_creationflags(),
    )
    (repo / "a.py").write_text("print(1)\n")
    git_setup.run(["git", "-C", str(repo), "add", "a.py"], check=True, **no_console_creationflags())
    git_setup.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "init"],
        check=True,
        **no_console_creationflags(),
    )
    return repo


def test_end_to_end_file_index_against_tmp_git_repo(tmp_path: Path, stamped_engine_env: str) -> None:
    repo = _init_repo(tmp_path)

    proc = subprocess.run(
        [
            sys.executable,
            str(_BIN_DIR / "cartography.py"),
            "file_index",
            "--target-root",
            str(repo),
        ],
        capture_output=True,
        text=True,
        check=False,
        **no_console_creationflags(),
    )

    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["file_count"] == 1
    assert "a.py" in result["index"]


def test_end_to_end_unknown_op_exits_1(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)

    proc = subprocess.run(
        [
            sys.executable,
            str(_BIN_DIR / "cartography.py"),
            "not-a-real-op",
            "--target-root",
            str(repo),
        ],
        capture_output=True,
        text=True,
        check=False,
        **no_console_creationflags(),
    )

    assert proc.returncode == 1
    assert "unknown op" in proc.stderr
