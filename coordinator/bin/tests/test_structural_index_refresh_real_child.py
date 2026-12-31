"""structural-index-refresh end to end: real launcher, real detached wrapper, real export child.

Engine-site (in a temporary settings home) and the project path hold conflicting parser
versions; the export child must see the project's, and the receipt must report the launch and
the final export status as separate facts. Only the memory admission and its START notice are
replaced; no Popen is faked and the index repo is a stand-in.
"""
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_REPO = Path(__file__).resolve().parents[3]
_LAUNCHER = _REPO / "coordinator" / "bin" / "structural-index-refresh.py"
_BOUND_S = 90.0

_ENGINE = {"tree-sitter": "0.27.0", "tree-sitter-markdown": "0.5.4"}
_PROJECT = {"tree-sitter": "0.26.1", "tree-sitter-markdown": "0.5.1"}

# Replaces the memory admission and the START notice, then runs the real launcher's main().
_DRIVER = textwrap.dedent(
    """
    import importlib.util, sys
    repo, src, *argv = sys.argv[1:]
    sys.path.insert(0, repo)
    from coordinator_core.ops.ceremony import post_close_admission as adm
    adm.read_available = lambda: (100000, True)
    adm.notice = lambda *a, **k: None
    spec = importlib.util.spec_from_file_location("structural_index_refresh_cli", src)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sys.exit(mod.main(argv))
    """
)

# The stand-in export: checks parser versions, imports coordinator_core and a submodule, checks again.
_ENSURE = textwrap.dedent(
    """
    import json, os, sys, time
    from importlib import metadata
    sys.path.insert(0, os.environ["SI_ENGINE_ROOT"])
    root = sys.argv[sys.argv.index("--root") + 1]

    def seen():
        import tree_sitter, tree_sitter_markdown
        return {
            "dist": [metadata.version("tree-sitter"), metadata.version("tree-sitter-markdown")],
            "module": [tree_sitter.__version__, tree_sitter_markdown.__version__],
            "origin": [tree_sitter.__file__, tree_sitter_markdown.__file__],
        }

    before = seen()
    import coordinator_core
    import coordinator_core.install.engine_interpreter
    after = seen()
    site = os.environ["SI_ENGINE_SITE"]
    out = {
        "before": before, "after": after, "interp": list(sys.version_info[:2]),
        "engine_site_on_path": site in sys.path,
        "engine_site_last": sys.path.index(site) > sys.path.index(os.environ["SI_PROJECT_PATH"]),
    }
    with open(os.environ["SI_OUT"], "w", encoding="utf-8") as fh:
        json.dump(out, fh)
    mode = os.environ["SI_MODE"]
    if mode == "hold":
        open(os.environ["SI_STARTED"], "w").close()
        deadline = time.monotonic() + 120
        while not os.path.exists(os.environ["SI_RELEASE"]) and time.monotonic() < deadline:
            time.sleep(0.05)
    if mode == "fail":
        sys.exit(7)
    os.makedirs(os.path.join(root, ".structural-index"), exist_ok=True)
    with open(os.path.join(root, ".structural-index", "status.json"), "w", encoding="utf-8") as fh:
        json.dump({"full_rebuild_required": False, "refresh": {"mode": "incremental"}}, fh)
    """
)


def _package(base: Path, module: str, dist: str, version: str) -> None:
    """A stand-in package with its own dist-info, importable and visible to importlib.metadata."""
    (base / module).mkdir(parents=True)
    (base / module / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    info = base / f"{module}-{version}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {dist}\nVersion: {version}\n", encoding="utf-8"
    )


class World:
    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "project"
        self.root.mkdir()
        self.home = tmp_path / "settings-home"
        self.site = self.home / "engine-site"
        self.proj = tmp_path / "project-site"
        self.rag = tmp_path / "index-repo"
        self.out = tmp_path / "seen.json"
        self.started = tmp_path / "started"
        self.release = tmp_path / "release"
        self.driver = tmp_path / "driver.py"
        self.site.mkdir(parents=True)
        self.proj.mkdir()
        major, minor = sys.version_info[:2]
        (self.site / ".engine-site-stamp").write_text(f"{major}.{minor}\n", encoding="utf-8")
        for dist, version in _ENGINE.items():
            _package(self.site, dist.replace("-", "_"), dist, version)
        for dist, version in _PROJECT.items():
            _package(self.proj, dist.replace("-", "_"), dist, version)
        script = self.rag / "project_rag_scripts" / "structural_index_refresh.py"
        script.parent.mkdir(parents=True)
        script.write_text(_ENSURE, encoding="utf-8")
        self.driver.write_text(_DRIVER, encoding="utf-8")

    def env(self, mode: str) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.startswith("COORDINATOR_STRUCTURAL")}
        env.update(
            PYTHONPATH=str(self.proj),
            COORDINATOR_SETTINGS_HOME=str(self.home),
            COORDINATOR_ENGINE_ROOT=str(_REPO),
            MACHINE_LOCAL_REPOS_EXAMPLE_RETRIEVAL_REPO=str(self.rag),
            MACHINE_LOCAL_EXAMPLE_RETRIEVAL_REPO_PYTHON=sys.executable,
            SI_ENGINE_ROOT=str(_REPO), SI_ENGINE_SITE=str(self.site), SI_PROJECT_PATH=str(self.proj),
            SI_OUT=str(self.out), SI_MODE=mode,
            SI_STARTED=str(self.started), SI_RELEASE=str(self.release),
        )
        return env

    def launch(self, mode: str, timeout: str, warm: bool) -> subprocess.CompletedProcess:
        if warm:
            index = self.root / ".structural-index"
            index.mkdir()
            (index / "status.json").write_text(
                json.dumps({"full_rebuild_required": False, "refresh": {"mode": "incremental"}}),
                encoding="utf-8",
            )
        return subprocess.run(
            [sys.executable, str(self.driver), str(_REPO), str(_LAUNCHER),
             "--root", str(self.root), "--timeout", timeout],
            env=self.env(mode), cwd=str(self.root), capture_output=True, text=True, timeout=_BOUND_S,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def receipt(self):
        try:
            return json.loads((self.root / ".structural-index" / "refresh-last.json").read_text("utf-8"))
        except (OSError, ValueError):
            return None

    def seen(self) -> dict:
        return json.loads(self.out.read_text(encoding="utf-8"))


def _until(predicate) -> bool:
    """Poll `predicate` until true or the bound passes."""
    deadline = time.monotonic() + _BOUND_S
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _finished(world: World) -> bool:
    rec = world.receipt()
    return bool(rec) and not rec.get("pending") and rec.get("finished_at") is not None


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.release.write_text("", encoding="utf-8")
    _until(lambda: _finished(w) or w.receipt() is None)


def _assert_project_versions_won(world: World) -> None:
    seen = world.seen()
    assert seen["interp"] == list(sys.version_info[:2])
    assert seen["engine_site_on_path"], "engine-site never joined sys.path: the check is vacuous"
    assert seen["engine_site_last"]
    for phase in ("before", "after"):
        assert seen[phase]["dist"] == list(_PROJECT.values())
        assert seen[phase]["module"] == list(_PROJECT.values())
        for origin in seen[phase]["origin"]:
            assert Path(origin).resolve().is_relative_to(world.proj.resolve())


def test_conflicting_parser_versions_finish_with_project_pins(world):
    proc = world.launch("ok", "60", warm=True)
    assert proc.returncode == 0, proc.stderr
    assert _until(lambda: _finished(world))
    rec = world.receipt()
    assert rec["exit_code"] == 0 and not rec.get("pending") and "deferred" not in rec
    _assert_project_versions_won(world)
    assert "pending" not in proc.stdout and "exited" not in proc.stdout
    assert "refreshed (incremental)" in proc.stdout


def test_failed_export_ends_non_zero_and_is_not_reported_as_success(world):
    proc = world.launch("fail", "60", warm=True)
    assert proc.returncode == 0, proc.stderr
    assert _until(lambda: _finished(world))
    rec = world.receipt()
    assert rec["exit_code"] == 7 and not rec.get("pending")
    _assert_project_versions_won(world)
    assert "exited 7" in proc.stdout
    assert "refreshed" not in proc.stdout


def test_held_open_export_reads_launched_pending_then_finished(world):
    proc = world.launch("hold", "600", warm=False)
    assert proc.returncode == 0, proc.stderr
    assert "launched" in proc.stdout and "pending" in proc.stdout
    assert str(world.root / ".structural-index" / "refresh-last.json") in proc.stdout
    assert _until(world.started.exists)
    rec = world.receipt()
    assert rec["pending"] is True and rec["exit_code"] is None and rec["finished_at"] is None
    world.release.write_text("", encoding="utf-8")
    assert _until(lambda: _finished(world))
    rec = world.receipt()
    assert rec["exit_code"] == 0 and not rec.get("pending")
    _assert_project_versions_won(world)
