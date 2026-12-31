"""pinned_source: publisher code and data read from a pinned commit while the process stays in the
checkout. Every case runs in a child interpreter against a small repo under tmp_path, loading the
loader out of that repo's commit the way a door does."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from ._git_template import copy_repo, template_repo
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]

_LOADER = Path(__file__).resolve().parents[1] / "lib" / "pinned_source.py"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_DRIVER = """\
import importlib.util, os, sys
loader, root, sha, body = sys.argv[1:5]
spec = importlib.util.spec_from_file_location("_boot", loader)
boot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(boot)
ps = boot.load_from_git(root, sha)
def at(rel):
    return os.path.join(root, *rel.split("/"))
if os.environ.get("MODE") != "entry":
    ps.activate(root, sha)
    sys.path[:0] = [root, at("coordinator/lib"), at("coordinator/bin/lib")]
exec(open(body, encoding="utf-8").read())
"""


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _git(cwd: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True, creationflags=_NO_WINDOW
    ).stdout.strip()


def _build_repo(root: Path) -> None:
    _write(root, ".gitignore", "__pycache__/\n")
    _write(root, "coordinator/bin/lib/pinned_source.py", _LOADER.read_text(encoding="utf-8"))
    _write(root, "coordinator/bin/lib/helper.py", "VALUE = 'committed'\n")
    _write(root, "coordinator/bin/data/shape.json", "committed\n")
    _write(root, "coordinator/bin/only_pinned.txt", "kept\n")
    _write(root, "coordinator/bin/who.py", "from coordinator_core import mod\nprint('WHO=' + mod.VALUE)\n")
    _write(root, "coordinator/bin/entry.py", (
        "import os, sys\nfrom pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[2]))\n"
        "from coordinator_core import mod\n"
        "print('ENTRY=' + mod.VALUE + ' ' + ' '.join(sys.argv[1:]))\nsys.exit(3)\n"
    ))
    _write(root, "coordinator/bin/boom.py", "import coordinator_core.mod\nraise KeyError('boom')\n")
    _write(root, "coordinator/bin/child.py", (
        "import subprocess, sys\nfrom pathlib import Path\n"
        "here = Path(__file__).resolve().parent\n"
        "sys.path.insert(0, str(here.parents[1]))\n"
        "from coordinator_core import mod\n"
        "print('DEPTH=' + sys.argv[1] + ' ' + mod.VALUE, flush=True)\n"
        "if sys.argv[1] == '1':\n"
        "    subprocess.run([sys.executable, str(here / 'child.py'), '2'], check=True)\n"
    ))
    _write(root, "coordinator/lib/percolate/__init__.py", "")
    _write(root, "coordinator/lib/percolate/targets.py", "VALUE = 'committed'\n")
    _write(root, "coordinator_core/__init__.py", "")
    _write(root, "coordinator_core/mod.py", "VALUE = 'committed'\n")
    _write(root, "coordinator_core/pinned_only.py", "VALUE = 'pinned-only'\n")
    _write(root, "coordinator_core/warm/probe.py", (
        "import os, sys\nsys.path.insert(0, os.getcwd())\n"
        "from coordinator_core import mod\nprint('WARM=' + mod.VALUE + ' ' + str('pinned-source' in os.environ.get('PYTHONPATH', '')))\n"
    ))
    _write(root, "setup/round-thin-tests.txt", "tests/test_committed.py\n")
    _write(root, "pyproject.toml", "[project]\nname = 'x'\n")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "one")


@pytest.fixture()
def repo(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    return copy_repo(template_repo(tmp_path_factory, "pinned-source:repo", _build_repo), tmp_path / "live")


def _run(repo: Path, body: str, *, mode: str = "activate", env: dict | None = None) -> str:
    driver = repo.parent / "driver.py"
    driver.write_text(_DRIVER, encoding="utf-8")
    script = repo.parent / "body.py"
    script.write_text(body, encoding="utf-8")
    head = _git(repo, "rev-parse", "HEAD")
    done = subprocess.run(
        [sys.executable, str(driver), str(repo / "coordinator/bin/lib/pinned_source.py"), str(repo), head, str(script)],
        cwd=str(repo), capture_output=True, text=True, creationflags=_NO_WINDOW,
        env={**os.environ, "MODE": mode, **(env or {})},
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout + done.stderr


def _dirty(repo: Path, rel: str, text: str = "VALUE = 'dirty'\n") -> None:
    _write(repo, rel, text)


def test_dirty_modules_load_the_committed_source(repo: Path) -> None:
    for rel in ("coordinator_core/mod.py", "coordinator/bin/lib/helper.py", "coordinator/lib/percolate/targets.py"):
        _dirty(repo, rel)
    out = _run(repo, (
        "from coordinator_core import mod\nimport helper\nfrom percolate import targets\n"
        "print(mod.VALUE, helper.VALUE, targets.VALUE, mod.__file__ == at('coordinator_core/mod.py'))\n"
    ))
    assert "committed committed committed True" in out


def test_dirty_by_path_load_and_dirty_data_read_the_commit(repo: Path) -> None:
    _dirty(repo, "coordinator_core/mod.py")
    _dirty(repo, "coordinator/bin/data/shape.json", "dirty\n")
    out = _run(repo, (
        "import importlib.util, io\nfrom pathlib import Path\n"
        "spec = importlib.util.spec_from_file_location('by_path', at('coordinator_core/mod.py'))\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "data = at('coordinator/bin/data/shape.json')\n"
        "print(m.VALUE, open(data).read().strip(), Path(data).read_text().strip(), io.open(data, 'rb').read().strip())\n"
        "print('READ=' + ps.read_bytes('coordinator/bin/data/shape.json').decode().strip())\n"
        "print(ps.list_paths('coordinator/bin/data'), ps.active().sha == sha)\n"
    ))
    assert "committed committed committed b'committed'" in out
    assert "READ=committed" in out
    assert "['coordinator/bin/data/shape.json'] True" in out


def test_untracked_module_raises_and_untracked_data_reads_as_absent(repo: Path) -> None:
    _dirty(repo, "coordinator_core/untracked.py")
    _dirty(repo, "coordinator/bin/lib/loose.py")
    _dirty(repo, "coordinator/bin/data/loose.json", "x\n")
    out = _run(repo, (
        "import os\nfrom pathlib import Path\n"
        "for name in ('coordinator_core.untracked', 'loose'):\n"
        "    try:\n        __import__(name)\n    except ModuleNotFoundError:\n        print('NOMODULE', name)\n"
        "data = at('coordinator/bin/data/loose.json')\n"
        "print('ABSENT', os.path.exists(data), Path(data).is_file(), sorted(os.listdir(at('coordinator/bin/data'))))\n"
        "try:\n    open(data)\nexcept FileNotFoundError:\n    print('REFUSED')\n"
    ))
    assert "NOMODULE coordinator_core.untracked" in out and "NOMODULE loose" in out
    assert "ABSENT False False ['shape.json']" in out
    assert "REFUSED" in out


def test_pinned_files_the_checkout_lacks_load_exist_and_list(repo: Path) -> None:
    (repo / "coordinator_core/pinned_only.py").unlink()
    (repo / "coordinator/bin/only_pinned.txt").unlink()
    out = _run(repo, (
        "import os\nfrom pathlib import Path\n"
        "from coordinator_core import pinned_only\nprint(pinned_only.VALUE)\n"
        "gate = at('coordinator/bin/only_pinned.txt')\n"
        "names = [e.name for e in os.scandir(at('coordinator/bin')) if e.is_file()]\n"
        "print(os.path.isfile(gate), Path(gate).stat().st_size, 'only_pinned.txt' in names,\n"
        "      'only_pinned.txt' in [p.name for p in Path(at('coordinator/bin')).glob('*.txt')])\n"
    ))
    assert "pinned-only" in out
    assert "True 5 True True" in out


def test_clean_file_comes_from_the_checkout_and_a_later_edit_does_not(repo: Path) -> None:
    out = _run(repo, (
        "pin = ps.active()\n"
        "print('LIVE', pin.source('coordinator_core/mod.py')[1] is not None)\n"
        "open(at('coordinator/bin/scratch.out'), 'w').write('mine')\n"
        "print('WROTE', open(at('coordinator/bin/scratch.out')).read())\n"
        "import subprocess, sys\n"
        "subprocess.run([sys.executable, '-c', 'import sys; open(sys.argv[1], \"w\").write(\"VALUE = 9\\\\n\")', at('coordinator_core/mod.py')], cwd=os.path.dirname(root), check=True)\n"
        "from coordinator_core import mod\nprint('AFTER', mod.VALUE, pin.source('coordinator_core/mod.py')[1] is None)\n"
    ))
    assert "LIVE True" in out
    assert "WROTE mine" in out
    assert "AFTER committed True" in out


def test_crlf_checkout_counts_as_clean_and_reads_the_committed_bytes(repo: Path) -> None:
    (repo / "coordinator_core/mod.py").write_bytes(b"VALUE = 'committed'\r\n")
    out = _run(repo, (
        "print('LIVE', ps.active().source('coordinator_core/mod.py')[1] is not None)\n"
        "print(repr(ps.read_bytes('coordinator_core/mod.py')))\n"
    ))
    assert "LIVE True" in out
    assert "b\"VALUE = 'committed'\\n\"" in out


def test_os_open_of_a_dirty_file_is_refused_and_of_a_clean_one_is_not(repo: Path) -> None:
    _dirty(repo, "coordinator_core/mod.py")
    out = _run(repo, (
        "import os\n"
        "try:\n    os.open(at('coordinator_core/mod.py'), os.O_RDONLY)\n"
        "except ps.PinnedSourceError:\n    print('REFUSED')\n"
        "os.close(os.open(at('coordinator_core/pinned_only.py'), os.O_RDONLY))\nprint('OPENED')\n"
    ))
    assert "REFUSED" in out and "OPENED" in out


def test_a_same_second_same_size_edit_runs_no_stale_bytecode(repo: Path) -> None:
    mod = repo / "coordinator_core/mod.py"
    committed = mod.read_bytes()
    mod.write_bytes(committed.replace(b"committed", b"stale_pyc"))
    stamp = mod.stat().st_mtime
    subprocess.run(
        [sys.executable, "-c", "import py_compile, sys; py_compile.compile(sys.argv[1], doraise=True)", str(mod)],
        check=True, creationflags=_NO_WINDOW,
    )
    mod.write_bytes(committed)
    os.utime(mod, (stamp, stamp))
    assert "committed" in _run(repo, "from coordinator_core import mod\nprint(mod.VALUE)\n")


def test_dirty_thin_tests_manifest_reads_as_pinned(repo: Path) -> None:
    _dirty(repo, "setup/round-thin-tests.txt", "tests/test_dirty.py\n")
    out = _run(repo, "from pathlib import Path\nprint(Path(at('setup/round-thin-tests.txt')).read_text())\n")
    assert "tests/test_committed.py" in out and "test_dirty" not in out


def test_run_entry_runs_the_pinned_entry_and_restores_the_caller(repo: Path) -> None:
    _dirty(repo, "coordinator/bin/entry.py", "raise SystemExit('live entry ran')\n")
    _dirty(repo, "coordinator_core/mod.py")
    out = _run(repo, (
        "import builtins, io\n"
        "def state():\n"
        "    return (list(sys.path), dict(os.environ), sys.modules.get('coordinator_core'), list(sys.meta_path),\n"
        "            io.open, builtins.open, os.stat, os.listdir, ps.active())\n"
        "before = state()\n"
        "print('RC', ps.run_entry(root, sha, 'coordinator/bin/entry.py', ['x', 'a', 'b']))\n"
        "print('SAME', before == state())\n"
        "try:\n    ps.run_entry(root, sha, 'coordinator/bin/boom.py', ['x'])\n"
        "except KeyError:\n    print('RAISED', before == state())\n"
        "try:\n    ps.run_entry(root, sha, 'coordinator/bin/nope.py', ['x'])\n"
        "except ps.PinnedSourceError:\n    print('NOENTRY', before == state())\n"
    ), mode="entry")
    assert "ENTRY=committed a b" in out and "RC 3" in out
    assert f"running from checkout pinned at {_git(repo, 'rev-parse', 'HEAD')}" in out
    assert "SAME True" in out and "RAISED True" in out and "NOENTRY True" in out


def test_child_and_grandchild_stay_pinned(repo: Path) -> None:
    _dirty(repo, "coordinator_core/mod.py")
    _dirty(repo, "coordinator/bin/child.py", "raise SystemExit('live child ran')\n")
    out = _run(repo, (
        "import subprocess\n"
        "r = subprocess.run(ps.child_argv(at('coordinator/bin/child.py'), ['1']), env=ps.child_env(os.environ),\n"
        "                   capture_output=True, text=True)\nprint(r.stdout + r.stderr)\n"
        "r = subprocess.run([sys.executable, at('coordinator/bin/child.py'), '2'], capture_output=True, text=True)\n"
        "print('DIRECT ' + r.stdout + r.stderr)\n"
    ))
    assert "DEPTH=1 committed" in out and "DEPTH=2 committed" in out
    assert "DIRECT DEPTH=2 committed" in out


def test_a_warm_child_is_unpinned(repo: Path) -> None:
    _dirty(repo, "coordinator_core/mod.py")
    out = _run(repo, (
        "import subprocess\n"
        "r = subprocess.run([sys.executable, at('coordinator_core/warm/probe.py')], env=ps.child_env(),\n"
        "                   capture_output=True, text=True)\nprint(r.stdout + r.stderr)\n"
    ))
    assert "WARM=dirty False" in out


def test_a_pytest_child_in_another_tree_imports_that_trees_copy(repo: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    _write(other, "coordinator_core/__init__.py", "")
    _write(other, "coordinator_core/mod.py", "VALUE = 'destination'\n")
    _write(other, "conftest.py", "")
    _write(other, "test_dest.py", "from coordinator_core import mod\ndef test_dest():\n    assert mod.VALUE == 'destination'\n")
    out = _run(repo, (
        "import subprocess\n"
        f"r = subprocess.run([sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', 'test_dest.py'], cwd={str(other)!r},\n"
        "                   env=ps.child_env(), capture_output=True, text=True)\nprint('RC', r.returncode, r.stdout + r.stderr)\n"
    ))
    assert "RC 0" in out


def test_an_import_from_a_tree_ahead_on_sys_path_keeps_that_trees_module(repo: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    _write(other, "coordinator_core/__init__.py", "")
    _write(other, "coordinator_core/mod.py", "VALUE = 'destination'\n")
    out = _run(repo, f"sys.path.insert(0, {str(other)!r})\nfrom coordinator_core import mod\nprint(mod.VALUE)\n")
    assert "destination" in out


def test_the_child_chains_to_the_sitecustomize_it_shadows(repo: Path, tmp_path: Path) -> None:
    shadowed = tmp_path / "shadowed"
    _write(shadowed, "sitecustomize.py", "print('SHADOWED RAN')\n")
    out = _run(repo, (
        "import subprocess\n"
        "r = subprocess.run([sys.executable, '-c', 'print(1)'], env=ps.child_env(), capture_output=True, text=True)\n"
        "print('CHILD ' + r.stdout + r.stderr)\n"
    ), env={"PYTHONPATH": str(shadowed)})
    assert "CHILD SHADOWED RAN" in out


_WHO = "from coordinator_core import mod; print('WHO=' + mod.VALUE)"


@pytest.mark.parametrize("form", ["-m", "-c", "script"])
def test_a_child_whose_git_fails_exits_nonzero_and_runs_nothing(repo: Path, tmp_path: Path, form: str) -> None:
    _dirty(repo, "coordinator_core/mod.py")
    argv = {
        "-m": "[sys.executable, '-m', 'coordinator.bin.who']",
        "-c": f"[sys.executable, '-c', {_WHO!r}]",
        "script": "ps.child_argv(at('coordinator/bin/child.py'), ['2'])",
    }[form]
    out = _run(repo, (
        "import subprocess\n"
        f"broken = {{**ps.child_env(), 'GIT_DIR': {str(tmp_path / 'no-such-git')!r}}}\n"
        "for env in (ps.child_env(), broken):\n"
        f"    r = subprocess.run({argv}, cwd=root, env=env, capture_output=True, text=True)\n"
        "    print('RC', r.returncode, r.stdout.split('=')[0], 'committed' in r.stdout, 'PinnedSourceError' in r.stderr)\n"
    ))
    assert f"RC 0 {'DEPTH' if form == 'script' else 'WHO'} True False" in out
    assert "RC 1  False True" in out


def test_a_pinned_child_starts_git_once_and_an_unpinned_one_never(repo: Path, tmp_path: Path) -> None:
    out = _run(repo, (
        "import subprocess\n"
        "cases = {'script': (ps.child_argv(at('coordinator/bin/child.py'), ['2']), root),\n"
        f"         'code': ([sys.executable, '-c', {_WHO!r}], root),\n"
        "         'warm': ([sys.executable, at('coordinator_core/warm/probe.py')], root),\n"
        "         'elsewhere': ([sys.executable, '-c', 'print(1)'], os.path.dirname(root))}\n"
        "for name, (argv, cwd) in cases.items():\n"
        f"    trace = os.path.join({str(tmp_path)!r}, 'trace-' + name)\n"
        "    os.mkdir(trace)\n"
        "    subprocess.run(argv, cwd=cwd, env={**ps.child_env(), 'GIT_TRACE2_EVENT': trace}, check=True)\n"
        "    print('STARTS', name, len(os.listdir(trace)))\n"
    ))
    assert [line for line in out.splitlines() if line.startswith("STARTS")] == [
        "STARTS script 1", "STARTS code 1", "STARTS warm 0", "STARTS elsewhere 0",
    ]


def test_a_broken_shadowed_sitecustomize_does_not_unpin_the_child(repo: Path, tmp_path: Path) -> None:
    _dirty(repo, "coordinator_core/mod.py")
    shadowed = tmp_path / "shadowed"
    _write(shadowed, "sitecustomize.py", "raise RuntimeError('broken sitecustomize')\n")
    out = _run(repo, (
        "import subprocess\n"
        f"r = subprocess.run([sys.executable, '-c', {_WHO!r}], cwd=root, env=ps.child_env(), capture_output=True, text=True)\n"
        "print('CHILD', r.returncode, r.stdout, 'broken sitecustomize' in r.stderr)\n"
    ), env={"PYTHONPATH": str(shadowed)})
    assert "CHILD 0 WHO=committed" in out


def test_the_rounds_scratch_directory_is_removed(repo: Path) -> None:
    out = _run(repo, (
        "from pathlib import Path\n"
        "runner = Path(ps.child_argv(at('coordinator/bin/who.py'))[1])\n"
        "print('MADE', runner.is_file())\nps.deactivate()\nprint('GONE', not runner.parent.exists())\n"
    ))
    assert "MADE True" in out and "GONE True" in out


def test_an_activate_only_round_removes_its_scratch_at_exit(repo: Path) -> None:
    out = _run(repo, "print('RUNNER=' + ps.child_argv(at('coordinator/bin/who.py'))[1])\n")
    runner = Path(out.split("RUNNER=", 1)[1].splitlines()[0])
    assert not runner.parent.exists()


def test_code_commit_falls_back_to_head_for_a_commit_without_the_loader(repo: Path) -> None:
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "rm", "-q", "--cached", "coordinator/bin/lib/pinned_source.py")
    bare = _git(repo, "commit-tree", _git(repo, "write-tree"), "-m", "no loader")
    _git(repo, "reset", "-q")
    out = _run(repo, f"print('A', ps.code_commit(root, sha))\nprint('B', ps.code_commit(root, {bare!r}))\n")
    assert f"A {head}" in out and f"B {head}" in out
    assert "publisher code comes from HEAD" in out
