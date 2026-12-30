"""Both publish doors, as subprocesses, from a dirty checkout: published bytes come from the pinned commit.

Everything lives under `tmp_path`: a copy of this checkout's publisher code committed to a fixture
source repo, a bare origin, a mirror with its own bare origin, and an isolated settings home,
home directory and registry. No door can reach a live engine or publish target.

Run: python -m pytest coordinator/bin/tests/test_publish_from_checkout_e2e.py -q
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import land_stamp_ancestry
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import _author, _declare, _land, _record_dir

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_CHECKOUT = Path(__file__).resolve().parents[3]
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_ROW = "fixture-payload"
_KEY = "fixture_mirror"
_DOORS = ("coordinator-publish", "percolate-round")


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, encoding="utf-8", check=True,
        creationflags=_NO_WINDOW,
    ).stdout


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _init(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    for key, value in (("user.email", "t@example.invalid"), ("user.name", "t"), ("commit.gpgsign", "false"),
                       ("core.autocrlf", "false"), ("core.longpaths", "true")):
        _git(root, "config", key, value)


def _commit(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD").strip()


def _bare_origin(repo: Path, bare: Path) -> None:
    bare.mkdir()
    _git(bare, "init", "-q", "--bare", "-b", "main")
    _git(repo, "remote", "add", "origin", bare.as_posix())
    _git(repo, "push", "-q", "-u", "origin", "main")


def _copy_publisher(into: Path) -> None:
    listed = _git(_CHECKOUT, "ls-files", "-z", "-co", "--exclude-standard", "--",
                  "coordinator", "coordinator_core", "pyproject.toml", ".gitignore", ".gitattributes")
    for rel in filter(None, listed.split("\0")):
        source = _CHECKOUT / rel
        if source.is_file():
            dest = into / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)


class World:
    """`main_files` are committed on `main` before the `side` branch is cut, so both carry them."""

    def __init__(self, tmp: Path, main_files: "dict[str, str] | None" = None) -> None:
        self.tmp = tmp
        self.src = tmp / "src"
        self.mirror = tmp / "mirror"
        self.settings = tmp / "settings"
        self.home = tmp / "home"
        self.scratch = tmp / "temp"
        for directory in (self.settings / "machine-local", self.home, self.scratch):
            directory.mkdir(parents=True)

        _init(self.src)
        _copy_publisher(self.src)
        _write(self.src / "setup" / "publish-targets.portable",
               f"{_ROW}|flat-mirror|publish-mirror:{_KEY}|payload|\n")
        _write(self.src / "setup" / "percolate-hooks" / "percolate-store.yaml",
               'schema_version: "1.0.0"\n'
               'base:\n  file_surface:\n    include_extensions: ["*.txt", "*.py"]\n'
               f"targets:\n  {_ROW}:\n    hooks: [substitute]\n")
        _write(self.src / "setup" / ".percolate-identity",
               "PERSONAL_EXPECTED_PATTERNS=(\n)\nPERSONAL_REVIEW_PATTERNS=(\n  'zzfixtureperson'\n)\n")
        _write(self.src / "payload" / ".percolate-ignore", "")
        _write(self.src / "payload" / "notes.txt", "pinned notes\n")
        _write(self.src / "payload" / "tool.py", "VALUE = 'pinned'\n")
        for rel, text in (main_files or {}).items():
            _write(self.src / rel, text)
        _commit(self.src, "source: main")
        _bare_origin(self.src, tmp / "src-origin.git")

        _init(self.mirror)
        _write(self.mirror / "README.md", "seed\n")
        _commit(self.mirror, f"mirror: seed [source-head {_git(self.src, 'rev-parse', 'HEAD').strip()[:12]}]")
        _bare_origin(self.mirror, tmp / "mirror-origin.git")

        _git(self.src, "checkout", "-q", "-b", "side")
        _write(self.src / "payload" / "notes.txt", "side notes\n")
        self.side = _commit(self.src, "source: side")
        _git(self.src, "push", "-q", "-u", "origin", "side")
        _git(self.src, "checkout", "-q", "main")
        self.head = _git(self.src, "rev-parse", "HEAD").strip()

        _write(self.settings / "machine-local" / "registry.toml", "concerns = []\n")
        _write(self.settings / "machine-local" / "registry.local.toml",
               f"[paths]\nscratch_root = '{self.scratch.as_posix()}'\n"
               f"[publish.mirrors.{_KEY}]\npath = '{self.mirror.as_posix()}'\n"
               f"remote = '{(tmp / 'mirror-origin.git').as_posix()}'\n")
        _write(self.home / ".gitconfig",
               "[user]\n\tname = t\n\temail = t@example.invalid\n[core]\n\tlongpaths = true\n")

        # Uncommitted edits: a publisher module, a data file and a payload file.
        for rel in ("coordinator/lib/percolate/targets.py", "coordinator_core/percolate/thin_test_gate.py"):
            with (self.src / rel).open("ab") as handle:
                handle.write(b"\nraise RuntimeError('uncommitted publisher code ran')\n")
        _write(self.src / "payload" / "notes.txt", "uncommitted notes\n")

    def env(self) -> "dict[str, str]":
        keep = ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "NUMBER_OF_PROCESSORS", "LANG")
        env = {k: v for k, v in os.environ.items() if k.upper() in keep}
        live = ("agent-coordinator-settings", "coordinator-claude-settings", "agent-klabauter", ".claude")
        env["PATH"] = os.pathsep.join(
            p for p in os.environ["PATH"].split(os.pathsep) if not any(m in p.lower() for m in live)
        )
        env.update(
            COORDINATOR_SETTINGS_HOME=str(self.settings),
            COORDINATOR_ENGINE_ROOT=str(self.src),
            MACHINE_LOCAL_REGISTRY_DIR=str(self.settings / "machine-local"),
            HOME=str(self.home), USERPROFILE=str(self.home),
            APPDATA=str(self.home / "appdata"), LOCALAPPDATA=str(self.home / "localappdata"),
            TEMP=str(self.scratch), TMP=str(self.scratch), TMPDIR=str(self.scratch),
            PYTHONUTF8="1",
            # Ahead of any `.pth` entry, so an installed engine can never answer `coordinator_core`.
            PYTHONPATH=str(self.src),
        )
        return env

    def run(self, door: str, *args: str) -> subprocess.CompletedProcess:
        env = self.env()
        root = self.tmp.resolve()
        for name in ("COORDINATOR_SETTINGS_HOME", "HOME", "USERPROFILE", "MACHINE_LOCAL_REGISTRY_DIR",
                     "COORDINATOR_ENGINE_ROOT", "PYTHONPATH"):
            assert Path(env[name]).resolve().is_relative_to(root), name
        assert self.mirror.resolve().is_relative_to(root)
        extra = ["--yes"] if door == "percolate-round" else []
        return subprocess.run(
            [sys.executable, str(self.src / "coordinator" / "bin" / f"{door}.py"), _ROW,
             "--percolate-root", str(self.src), *extra, *args],
            cwd=str(self.src), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=600, creationflags=_NO_WINDOW,
        )

    def mirror_head(self) -> str:
        return _git(self.mirror, "rev-parse", "HEAD").strip()

    def mirror_log(self) -> str:
        return _git(self.mirror, "log", "--format=%B")

    def local_only_commit(self) -> str:
        """A commit held by no remote branch; `main` is left checked out."""
        return _git(self.src, "commit-tree", f"{self.side}^{{tree}}", "-p", self.side, "-m", "local only").strip()

    def published(self, name: str) -> bytes:
        return (self.mirror / name).read_bytes()

    def clone_dirs(self) -> "list[str]":
        return [str(p) for base in ("agent-klabauter-commit-clone", "agent-klabauter-publish-engine")
                for p in self.tmp.rglob(base + "*/*") if p.is_dir()]


@pytest.fixture
def tmp(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A short root: a round's mirror clone nests deep enough to pass the Windows path limit."""
    return tmp_path_factory.mktemp("w")


@pytest.fixture
def world(tmp: Path) -> World:
    return World(tmp)


def _report(done: subprocess.CompletedProcess) -> str:
    return f"exit {done.returncode}\n--- stdout\n{done.stdout[-6000:]}\n--- stderr\n{done.stderr[-6000:]}"


@pytest.mark.parametrize("door", _DOORS)
def test_dirty_checkout_publishes_the_pinned_head(world: World, door: str) -> None:
    done = world.run(door)

    assert done.returncode == 0, _report(done)
    assert f"running from checkout pinned at {world.head}" in done.stderr, _report(done)
    assert world.published("notes.txt") == b"pinned notes\n"
    assert world.clone_dirs() == []


@pytest.mark.parametrize("door", _DOORS)
def test_a_commit_off_the_checked_out_branch_publishes(world: World, door: str) -> None:
    done = world.run(door, "--source-ref", "origin/side")

    assert done.returncode == 0, _report(done)
    assert f"running from checkout pinned at {world.side}" in done.stderr, _report(done)
    assert world.published("notes.txt") == b"side notes\n"
    assert world.published("tool.py") == b"VALUE = 'pinned'\n"
    assert f"source-head {world.side[:12]}" in world.mirror_log(), _report(done)
    assert world.clone_dirs() == []
    assert "private-name" in done.stdout + done.stderr, _report(done)


def test_land_on_a_branch_lacking_the_published_stamp_commits(world: World, monkeypatch) -> None:
    done = world.run("percolate-round", "--source-ref", "origin/side")
    assert done.returncode == 0, _report(done)
    assert f"source-head {world.side[:12]}" in world.mirror_log(), _report(done)
    monkeypatch.setattr(land_stamp_ancestry, "live_stamp_sha", lambda: world.side)
    # Trap: the land runs every test naming the module's stem; a common word selects the whole suite copied here.
    landed = "src_land/stampless_branch_probe_module.py"
    _author(world.src, landed, "a = 1\n")
    _declare(world.src, landed)
    _record_dir(world.src)
    # The stamp changes this file; a land never merges over an uncommitted edit to it.
    _git(world.src, "checkout", "-q", "--", "payload/notes.txt")

    out = _land(world.src)

    assert out["committed"] is True, out


def test_round_refuses_a_commit_on_no_live_remote_branch(world: World) -> None:
    sha = world.local_only_commit()
    before = world.mirror_head()

    done = world.run("percolate-round", "--source-ref", sha)

    assert done.returncode != 0, _report(done)
    assert "refused" in done.stderr, _report(done)
    assert "Step 1" not in done.stdout, _report(done)
    assert world.mirror_head() == before


def test_publish_pushes_the_publish_ref_for_a_commit_on_no_branch(world: World) -> None:
    sha = world.local_only_commit()

    done = world.run("coordinator-publish", "--source-ref", sha)

    assert done.returncode == 0, _report(done)
    assert _git(world.src, "ls-remote", "origin", f"refs/heads/publish/{sha}").startswith(sha)


def test_publish_refuses_before_any_mirror_commit_when_the_ref_push_fails(world: World) -> None:
    sha = world.local_only_commit()
    _git(world.src, "remote", "set-url", "origin", (world.tmp / "missing.git").as_posix())
    before = world.mirror_head()

    done = world.run("coordinator-publish", "--source-ref", sha)

    assert done.returncode != 0, _report(done)
    assert "could not be pushed" in done.stdout + done.stderr, _report(done)
    assert world.mirror_head() == before


@pytest.mark.parametrize("door", _DOORS)
def test_a_seeded_private_name_refuses(tmp: Path, door: str) -> None:
    world = World(tmp, {"payload/leak.txt": "see " + "doe" + "-claude for details\n"})
    before = world.mirror_head()

    done = world.run(door)

    assert done.returncode != 0, _report(done)
    assert "private-name gate FAILED" in done.stdout + done.stderr, _report(done)
    assert world.mirror_head() == before


@pytest.mark.parametrize("door", _DOORS)
def test_a_seeded_missing_import_refuses(tmp: Path, door: str) -> None:
    # A row whose source dir is `coordinator_core` is what arms the publisher's import-name gate.
    world = World(tmp, {
        "setup/publish-targets.portable":
            f"{_ROW}|flat-mirror|publish-mirror:{_KEY}|payload|\n"
            f"fixture-engine|mirror|publish-mirror:{_KEY}|payload/coordinator_core|coordinator_core\n",
        "setup/percolate-hooks/percolate-store.yaml":
            'schema_version: "1.0.0"\n'
            'base:\n  file_surface:\n    include_extensions: ["*.txt", "*.py"]\n'
            f"targets:\n  {_ROW}:\n    hooks: [substitute]\n  fixture-engine:\n    hooks: [substitute]\n",
        "payload/coordinator_core/__init__.py": "",
        "payload/coordinator_core/good.py": "present = 1\n",
        "payload/coordinator_core/broken.py": "from coordinator_core.good import thing\n",
        "payload/entry.py": "from coordinator_core.broken import thing\n",
    })
    # A mirror carrying `coordinator_core` is published on its `candidate` branch.
    _git(world.mirror, "checkout", "-q", "-b", "candidate")
    _git(world.mirror, "push", "-q", "-u", "origin", "candidate")

    done = world.run(door)

    assert done.returncode != 0, _report(done)
    assert "broken.py" in done.stdout + done.stderr, _report(done)
    # The refused row ships nothing; a row that passed may still commit.
    shipped = _git(world.mirror, "ls-tree", "-r", "--name-only", "HEAD", "--", "coordinator_core")
    assert "coordinator_core/broken.py" not in shipped.split(), _report(done)


def test_the_thin_gate_fails_on_a_destination_only_failure(tmp: Path) -> None:
    world = World(tmp, {
        f"setup/{_ROW}-thin-tests.txt": "tests/test_thin.py\n",
        "payload/tests/test_thin.py":
            "from pathlib import Path\n\n\ndef test_not_in_the_mirror():\n"
            "    assert Path(__file__).resolve().parents[1].name != 'mirror'\n",
    })

    done = world.run("percolate-round")

    assert done.returncode != 0, _report(done)
    assert "THIN-GATE-SUMMARY passed=0 failed=1" in done.stderr, _report(done)


@pytest.mark.parametrize("door", _DOORS)
def test_a_commit_without_the_loader_publishes_with_heads_code(world: World, door: str) -> None:
    _git(world.src, "checkout", "-q", "--", "payload/notes.txt")
    _git(world.src, "checkout", "-q", "-b", "old", world.side)
    _git(world.src, "rm", "-q", "--cached", "coordinator/bin/lib/pinned_source.py")
    _git(world.src, "commit", "-q", "-m", "source: predates the loader")
    old = _git(world.src, "rev-parse", "HEAD").strip()
    _git(world.src, "push", "-q", "origin", "old")
    _git(world.src, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(world.src, "reset", "-q", "--mixed")

    done = world.run(door, "--source-ref", "origin/old")

    assert done.returncode == 0, _report(done)
    assert f"publisher code comes from HEAD {world.head}" in done.stderr, _report(done)
    assert f"source-head {old[:12]}" in world.mirror_log(), _report(done)
    assert world.clone_dirs() == []
