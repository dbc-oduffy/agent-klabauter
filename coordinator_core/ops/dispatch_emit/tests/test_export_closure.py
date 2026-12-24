"""export_closure.test_closure over a tmp_path git repo."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import export_closure as ec
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SEED = "pkg/tests/sub/test_mod.py"


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=root, check=True, capture_output=True, creationflags=_NOWIN,
    )


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _write(tmp_path, "pyproject.toml", "[tool.pytest.ini_options]\n")
    _write(tmp_path, "tox.ini", "")
    _write(tmp_path, "conftest.py", "")
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/mod.py", "from pkg import dep\n")
    _write(tmp_path, "pkg/dep.py", "X = 1\n")
    _write(tmp_path, "pkg/unrelated.py", "Y = 1\n")
    _write(tmp_path, "other/unrelated_too.py", "Z = 1\n")
    _write(tmp_path, "pkg/tests/conftest.py", "")
    _write(tmp_path, "pkg/tests/sub/conftest.py", "")
    _write(tmp_path, "pkg/tests/sub/test_mod.py", "from pkg import mod\n")
    _write(tmp_path, "pkg/tests/sub/test_sibling.py", "")
    _write(tmp_path, "pkg/tests/test_up.py", "")
    _write(tmp_path, "pkg/svc.py", "")
    _write(tmp_path, "pkg/tests/test_svc.py", "")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def test_argv_file_gives_chain_and_excludes_unrelated(repo: Path) -> None:
    c = ec.test_closure(repo, [], ["python", "-m", "pytest", "-q", SEED])
    assert c.paths is not None and c.seeds == (SEED,) and c.note == ""
    assert {
        SEED, "pkg/mod.py", "pkg/dep.py", "pkg/__init__.py",
        "pkg/tests/conftest.py", "pkg/tests/sub/conftest.py", "conftest.py",
        "pyproject.toml", "tox.ini",
    } <= c.paths
    assert not {"pkg/unrelated.py", "other/unrelated_too.py", "pkg/tests/sub/test_sibling.py",
                "pkg/tests/test_up.py"} & c.paths


def test_node_id_and_backslash_token_resolve_to_the_file(repo: Path) -> None:
    c = ec.test_closure(repo, [], ["pytest", "pkg\\tests\\sub\\test_mod.py::test_a[x::y]"])
    assert c.seeds == (SEED,)


def test_declared_test_and_sibling_seed_and_declared_path(repo: Path) -> None:
    c = ec.test_closure(repo, ["pkg/svc.py", "pkg/unrelated.py"], ["pytest"])
    assert c.paths is not None and c.seeds == ("pkg/tests/test_svc.py",)
    assert "pkg/unrelated.py" in c.paths and "pkg/svc.py" in c.paths
    c2 = ec.test_closure(repo, ["pkg/tests/test_up.py"], [])
    assert c2.seeds == ("pkg/tests/test_up.py",) and "pkg/tests/conftest.py" in c2.paths


def test_untracked_root_config_is_not_added(repo: Path) -> None:
    c = ec.test_closure(repo, [], [SEED])
    assert "setup.cfg" not in c.paths and "pytest.ini" not in c.paths


def test_argv_naming_no_test_path_gives_none(repo: Path) -> None:
    for argv in (["python", "-m", "pytest", "-q"], ["pytest", "no/such/test_x.py"]):
        c = ec.test_closure(repo, [], argv)
        assert c.paths is None and c.seeds == () and "full fill" in c.note
    c = ec.test_closure(repo, ["pkg/unrelated.py"], ["pytest"])
    assert c.paths is None


def test_directory_argv_gives_none_even_with_a_declared_test(repo: Path) -> None:
    c = ec.test_closure(repo, [SEED], ["pytest", "pkg/tests"])
    assert c.paths is None and "directory" in c.note


def test_closure_is_frozen(repo: Path) -> None:
    c = ec.test_closure(repo, [], [SEED])
    with pytest.raises(AttributeError):
        c.paths = None  # type: ignore[misc]


def test_conftest_imports_and_sys_path_bare_imports_are_in_the_closure(repo: Path) -> None:
    _write(repo, "conftest.py", "import sys\nsys.path.insert(0, 'tools/lib')\nimport trampoline\nfrom pkg import boot\n")
    _write(repo, "pkg/boot.py", "X = 1\n")
    _write(repo, "tools/lib/trampoline.py", "import helper\n")
    _write(repo, "tools/lib/helper.py", "")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "lib")
    c = ec.test_closure(repo, [], [SEED])
    assert c.paths is not None
    assert {"pkg/boot.py", "tools/lib/trampoline.py", "tools/lib/helper.py"} <= c.paths
    assert "pkg/unrelated.py" not in c.paths


def test_root_conftest_path_loaded_root_sibling_is_in_the_closure(repo: Path) -> None:
    # Witness 779082-2 (ask-20261121T150307-52af06): the root conftest loads drive_root_write_guard.py
    # by file path; a mirror without it fails pytest_configure (exit 3) and the leg runs zero tests.
    _write(repo, "conftest.py", 'path = Path(__file__).parent / "drive_root_write_guard.py"\n')
    _write(repo, "drive_root_write_guard.py", "")
    _write(repo, "unrelated_root.py", "")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "root sibling")
    c = ec.test_closure(repo, [], [SEED])
    assert c.paths is not None
    assert "drive_root_write_guard.py" in c.paths
    assert "unrelated_root.py" not in c.paths


def test_conftest_pytest_plugins_and_their_imports_are_in_the_closure(repo: Path) -> None:
    _write(repo, "conftest.py", 'pytest_plugins = [\n    "pkg.testing.watchdog",\n    "absent.plugin",\n]\n')
    _write(repo, "pkg/testing/__init__.py", "")
    _write(repo, "pkg/testing/watchdog.py", "from pkg import dep\nfrom pkg.testing import timer\n")
    _write(repo, "pkg/testing/timer.py", "")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "plugins")
    c = ec.test_closure(repo, [], [SEED])
    assert c.paths is not None
    assert {"pkg/testing/__init__.py", "pkg/testing/watchdog.py", "pkg/testing/timer.py"} <= c.paths
    assert "pkg/unrelated.py" not in c.paths


def test_conftest_quoted_module_and_its_whole_import_chain_are_in_the_closure(repo: Path) -> None:
    # Witness 6b3402: coordinator_core/conftest.py imports "coordinator_core.sizing_assemble" by
    # importlib, and the depth-capped walk dropped its imports, so the mirror collected 0 tests.
    _write(repo, "conftest.py", 'import importlib\nfor _n in ("pkg.engine",):\n    importlib.import_module(_n)\n')
    _write(repo, "pkg/engine/__init__.py", "from pkg import hop1\n")
    for i in range(1, 6):
        _write(repo, f"pkg/hop{i}.py", f"from pkg import hop{i + 1}\n" if i < 5 else "X = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "deep")
    c = ec.test_closure(repo, [], [SEED])
    assert c.paths is not None
    assert {"pkg/engine/__init__.py", *(f"pkg/hop{i}.py" for i in range(1, 6))} <= c.paths
    assert "pkg/unrelated.py" not in c.paths


def test_bare_dotted_submodule_and_every_package_init_are_in_the_closure(repo: Path) -> None:
    # Witness example-game-repo 036bcf: a conftest under a hyphenated sys.path root imports
    # `from likeness.pipeline import native_postcreate_stage`; the mirror got neither the submodule nor
    # pipeline/__init__.py, so the package resolved as a namespace and 0 tests collected.
    lib = "tools/like-proto"
    _write(repo, f"{lib}/tests/conftest.py", "from likeness.pipeline import native_stage as ns\n")
    _write(repo, f"{lib}/tests/test_x.py", "")
    _write(repo, f"{lib}/likeness/__init__.py", "")
    _write(repo, f"{lib}/likeness/pipeline/__init__.py", "")
    _write(repo, f"{lib}/likeness/pipeline/native_stage.py", "")
    _write(repo, f"{lib}/likeness/pipeline/driver.py", "")
    _write(repo, f"{lib}/likeness/pipeline/unrelated.py", "")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "lib")
    c = ec.test_closure(repo, [f"{lib}/likeness/pipeline/driver.py"], ["pytest", f"{lib}/tests/test_x.py"])
    assert c.paths is not None
    assert {
        f"{lib}/likeness/__init__.py", f"{lib}/likeness/pipeline/__init__.py",
        f"{lib}/likeness/pipeline/native_stage.py", f"{lib}/likeness/pipeline/driver.py",
    } <= c.paths
    assert f"{lib}/likeness/pipeline/unrelated.py" not in c.paths


def _commit(repo: Path, msg: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)


def test_a_prompt_file_the_code_under_test_names_rides_the_closure(repo: Path) -> None:
    _write(repo, "prompts/extract_v1.txt", "p")
    _write(repo, "prompts/other_v1.txt", "q")
    _write(repo, "pkg/loader.py", 'from pathlib import Path\nP = Path(__file__).parent.parent / "prompts" / "extract_v1.txt"\n')
    _write(repo, "pkg/tests/test_load.py", "from pkg import loader\n")
    _commit(repo, "prompt")
    c = ec.test_closure(repo, [], ["pytest", "pkg/tests/test_load.py"])
    assert c.paths is not None and "prompts/extract_v1.txt" in c.paths
    assert "prompts/other_v1.txt" not in c.paths


def test_a_slash_literal_matches_only_that_tracked_path(repo: Path) -> None:
    _write(repo, "prompts/a.txt", "p")
    _write(repo, "elsewhere/a.txt", "q")
    _write(repo, "pkg/tests/test_open.py", 'open("prompts/a.txt")\n')
    _commit(repo, "slash")
    c = ec.test_closure(repo, [], ["pytest", "pkg/tests/test_open.py"])
    assert c.paths is not None and "prompts/a.txt" in c.paths and "elsewhere/a.txt" not in c.paths


def test_source_relative_enumeration_leaves_the_closure_unproven(repo: Path) -> None:
    _write(repo, "pkg/walker.py", "from pathlib import Path\nFILES = list(Path(__file__).parent.parent.rglob('*.txt'))\n")
    _write(repo, "pkg/tests/test_walk.py", "from pkg import walker\n")
    _commit(repo, "walk")
    c = ec.test_closure(repo, [], ["pytest", "pkg/tests/test_walk.py"])
    assert c.paths is None and "pkg/walker.py" in c.note and c.seeds == ("pkg/tests/test_walk.py",)


BLENDER_SHAPE = (
    "import os\nfrom pathlib import Path\n"
    "REPO_ROOT = Path(__file__).resolve().parents[2]\n"
    "def scan():\n    base = Path(os.environ['X']) / 'X'\n    return [p for p in base.iterdir()]\n"
)


def _walk_closure(repo: Path, src: str) -> "ec.Closure":
    _write(repo, "pkg/walker.py", src)
    _write(repo, "pkg/tests/test_walk.py", "from pkg import walker\n")
    _commit(repo, "walk")
    return ec.test_closure(repo, [], ["pytest", "pkg/tests/test_walk.py"])


def test_enumeration_rooted_at_an_env_path_beside_a_file_walk_is_proven(repo: Path) -> None:
    c = _walk_closure(repo, BLENDER_SHAPE)
    assert c.paths is not None and "pkg/walker.py" in c.paths and c.note == ""


@pytest.mark.parametrize(
    "src",
    [
        "from pathlib import Path\nROOT = Path(__file__).parent\nB = ROOT / 'x'\nL = list(B.glob('*'))\n",
        "from pathlib import Path\ndef scan(d):\n    return d.glob('*')\nscan(Path(__file__).parent)\n",
        "from pathlib import Path\nclass H:\n    def __init__(self):\n        self.root = Path(__file__).parent\n"
        "    def go(self):\n        return list(self.root.iterdir())\n",
        "import os\nfrom pathlib import Path\ndef scan(d):\n    return os.listdir(d)\nscan(Path(__file__).parent)\n",
        "import os\nfor r, d, f in os.walk(os.path.dirname(__file__)):\n    pass\n",
        "from pathlib import Path\ndef root():\n    return Path(__file__).parent\nL = list(root().glob('*'))\n",
        "from pathlib import Path\nL = list(Path(__file__).parent.glob('*')\n",
    ],
)
def test_enumeration_rooted_at_file_through_a_name_param_attribute_or_syntax_error_stays_unproven(
    repo: Path, src: str
) -> None:
    c = _walk_closure(repo, src)
    assert c.paths is None and "pkg/walker.py" in c.note


def test_file_walk_without_any_enumeration_stays_proven(repo: Path) -> None:
    c = _walk_closure(repo, "from pathlib import Path\nROOT = Path(__file__).parent\n")
    assert c.paths is not None and c.note == ""


def test_unreferenced_tracked_data_under_a_closure_package_rides_the_closure(repo: Path) -> None:
    _write(repo, "pkg/templates/unnamed.tmpl", "t")
    _write(repo, "pkg/notes.json", "{}")
    _write(repo, "pkg/other/__init__.py", "")
    _write(repo, "pkg/other/blob.json", "{}")
    _write(repo, "other/data.json", "{}")
    _commit(repo, "pkg data")
    c = ec.test_closure(repo, [], [SEED])
    assert c.paths is not None
    assert {"pkg/templates/unnamed.tmpl", "pkg/notes.json"} <= c.paths
    assert not {"pkg/other/blob.json", "other/data.json"} & c.paths


def test_data_beside_a_closure_module_in_a_namespace_dir_rides_the_closure(repo: Path) -> None:
    _write(repo, "ns/helper.py", "X = 1\n")
    _write(repo, "ns/fixture.json", "{}")
    _write(repo, "ns/deep/fixture2.json", "{}")
    _write(repo, "ns2/fixture3.json", "{}")
    _commit(repo, "ns")
    c = ec.test_closure(repo, ["ns/helper.py"], [SEED])
    assert c.paths is not None and "ns/helper.py" in c.paths
    assert {"ns/fixture.json", "ns/deep/fixture2.json"} <= c.paths
    assert "ns2/fixture3.json" not in c.paths


def test_enumeration_on_a_tmp_dir_alone_stays_scoped(repo: Path) -> None:
    _write(repo, "pkg/tests/test_tmp.py", "def test_a(tmp_path):\n    list(tmp_path.glob('*'))\n")
    _commit(repo, "tmp")
    assert ec.test_closure(repo, [], ["pytest", "pkg/tests/test_tmp.py"]).paths is not None


PROBE = "docs/research/x/outputs/probe.py"
GLOBBER = "from pathlib import Path\nFILES = list(Path(__file__).parent.glob('*'))\n"


def test_unreachable_declared_enumerating_probe_rides_unscanned(repo: Path) -> None:
    _write(repo, PROBE, GLOBBER)
    _commit(repo, "probe")
    c = ec.test_closure(repo, ["pkg/mod.py", PROBE], ["pytest", SEED])
    assert c.paths is not None and PROBE in c.paths and c.note == ""


def test_declared_enumerating_module_a_test_imports_still_forces_the_full_fill(repo: Path) -> None:
    _write(repo, "pkg/walker.py", GLOBBER)
    _write(repo, "pkg/tests/test_walk.py", "from pkg import walker\n")
    _commit(repo, "walk")
    c = ec.test_closure(repo, ["pkg/walker.py"], ["pytest", "pkg/tests/test_walk.py"])
    assert c.paths is None and "pkg/walker.py" in c.note


def test_reachable_conftest_glob_resolves_to_the_tracked_files_under_its_dir(repo: Path) -> None:
    _write(repo, "pkg/tests/sub/conftest.py", GLOBBER)
    _write(repo, "pkg/tests/sub/a.json", "{}")
    _write(repo, "pkg/tests/sub/deep/b.json", "{}")
    _write(repo, "other/outside.json", "{}")
    _commit(repo, "conftest glob")
    c = ec.test_closure(repo, [], ["pytest", SEED])
    assert c.paths is not None and c.note == ""
    assert {"pkg/tests/sub/a.json", "pkg/tests/sub/deep/b.json"} <= c.paths
    assert "other/outside.json" not in c.paths


def test_conftest_parent_walk_widens_the_resolved_directory(repo: Path) -> None:
    _write(repo, "pkg/tests/sub/conftest.py", "from pathlib import Path\nX = list(Path(__file__).parent.parent.glob('*'))\n")
    _write(repo, "pkg/tests/extra/helper.py", "X = 1\n")
    _commit(repo, "walk up")
    c = ec.test_closure(repo, [], ["pytest", SEED])
    assert c.paths is not None and "pkg/tests/extra/helper.py" in c.paths
    assert "pkg/unrelated.py" not in c.paths


def test_conftest_dirname_chain_widens_like_a_parent_walk(repo: Path) -> None:
    _write(
        repo, "pkg/tests/sub/conftest.py",
        "import os\nX = os.listdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n",
    )
    _write(repo, "pkg/tests/extra/helper.py", "X = 1\n")
    _commit(repo, "dirname walk")
    c = ec.test_closure(repo, [], ["pytest", SEED])
    assert c.paths is not None and "pkg/tests/extra/helper.py" in c.paths
    assert "pkg/unrelated.py" not in c.paths


def test_conftest_walking_to_the_repo_root_stays_unproven(repo: Path) -> None:
    _write(repo, "pkg/tests/sub/conftest.py", "from pathlib import Path\nX = list(Path(__file__).parents[3].glob('*'))\n")
    _commit(repo, "root walk")
    c = ec.test_closure(repo, [], ["pytest", SEED])
    assert c.paths is None and "pkg/tests/sub/conftest.py" in c.note
    assert ec.test_closure(repo, [], ["pytest", SEED], targeted_only=True).paths is not None


def test_targeted_only_returns_paths_for_a_reachable_enumerating_module(repo: Path) -> None:
    _write(repo, "pkg/walker.py", GLOBBER)
    _write(repo, "pkg/tests/test_walk.py", "from pkg import walker\n")
    _commit(repo, "walk")
    c = ec.test_closure(repo, [], ["pytest", "pkg/tests/test_walk.py"], targeted_only=True)
    assert c.paths is not None and "pkg/walker.py" in c.paths and "pkg/walker.py" in c.note


def test_targeted_only_seeds_a_directory_argv_with_its_tracked_tests(repo: Path) -> None:
    assert ec.test_closure(repo, [], ["pytest", "pkg/tests"]).paths is None
    c = ec.test_closure(repo, [], ["pytest", "pkg/tests"], targeted_only=True)
    assert c.paths is not None and {SEED, "pkg/tests/test_up.py", "pkg/tests/test_svc.py"} <= set(c.seeds)
    assert "pkg/unrelated.py" not in c.paths


def test_targeted_only_with_no_seed_stays_none(repo: Path) -> None:
    assert ec.test_closure(repo, [], ["python", "-c", "pass"], targeted_only=True).paths is None


def test_pytest_plugins_reads_a_bare_string_and_ignores_other_names() -> None:
    assert ec._pytest_plugins('pytest_plugins = "a.b"\nother = ["c.d"]\n') == ["a.b"]
    assert ec._pytest_plugins("x = 1\n") == []
    assert ec._pytest_plugins("pytest_plugins = (\n") == []
