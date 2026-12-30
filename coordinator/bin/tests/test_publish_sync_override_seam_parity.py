
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_BIN_DIR = Path(__file__).resolve().parents[1]
_COORDINATOR_LIB = _BIN_DIR.parent / "lib"
if str(_COORDINATOR_LIB) not in sys.path:
    sys.path.insert(0, str(_COORDINATOR_LIB))

from percolate.publish_sync_contract import (  # noqa: E402
    accepted_keywords as _accepted_keywords,
    would_refuse as _would_refuse,
)
from coordinator_core.testing import git_setup


def _load_publish_module():
    spec = importlib.util.spec_from_file_location(
        "publish_override_seam_parity_under_test", _BIN_DIR / "publish.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()

_OVERRIDE_RELATIVE_PATHS = (
    Path("setup") / "publish_sync.py",
    Path("coordinator") / "templates" / "setup" / "publish_sync.py",
)


def _declared_roots() -> "list[Path]":
    roots: "list[Path]" = []
    pointer = publish._read_content_root_pointer()
    if pointer:
        roots.append(Path(pointer))
    return roots


def _resolvable_overrides() -> "list[Path]":
    return [
        root / relative
        for root in _declared_roots()
        for relative in _OVERRIDE_RELATIVE_PATHS
        if (root / relative).is_file()
    ]


def test_no_resolvable_override_would_refuse_a_round():
    overrides = _resolvable_overrides()
    if not overrides:
        pytest.skip(
            "no percolate root resolves on this box (content-root pointer unset or absent) — "
            "nothing to compare against; this is a machine fact, not a pass"
        )
    refusing = {
        str(path): reasons
        for path in overrides
        if (reasons := _would_refuse(path))
    }
    assert not refusing, (
        "percolate root(s) carry a publish_sync.py override that agent-klabauter's own "
        f"dispatch contract WOULD REFUSE: {refusing}. The seam changed here and "
        "these copies did not follow. Port the BODIES, not just the parameters — "
        "a signature-only patch satisfies this check while silently not doing "
        f"the work. Engine module: {publish._ENGINE_PUBLISH_SYNC_PATH}."
    )


def test_the_engine_module_satisfies_its_own_contract():
    assert _would_refuse(publish._ENGINE_PUBLISH_SYNC_PATH) == []


def test_a_stale_override_is_caught(tmp_path):
    stale = tmp_path / "publish_sync.py"
    stale.write_text(
        "def sync_mirror(src, dest, *, copy_file=None, renamed_dir_names=None):\n"
        "    pass\n"
        "def sync_flat_mirror(src, dest, *, copy_file=None):\n"
        "    pass\n"
        "def sync_repo_cut(src, dest, *, dry_run=False):\n"
        "    pass\n"
        "def load_ignore(path):\n"
        "    pass\n",
        encoding="utf-8",
    )
    reasons = _would_refuse(stale)
    assert len(reasons) == 1
    assert "renamed_file_names" in reasons[0]
    assert "sweep_top_level_orphans" in reasons[0]


def test_a_bare_wrapper_does_not_pass_as_acceptance(tmp_path):
    wrapper = tmp_path / "publish_sync.py"
    wrapper.write_text(
        "def sync_mirror(*args, **kwargs):\n    pass\n"
        "def sync_flat_mirror(*args, **kwargs):\n    pass\n"
        "def sync_repo_cut(*args, **kwargs):\n    pass\n"
        "def load_ignore(*args, **kwargs):\n    pass\n",
        encoding="utf-8",
    )
    reasons = _would_refuse(wrapper)
    assert len(reasons) == 4
    assert all("bare" in reason for reason in reasons)


def _repo_with_committed_override(tmp_path, monkeypatch):
    import subprocess

    root = tmp_path / "repo"
    setup = root / "setup"
    setup.mkdir(parents=True)

    def git(*args):
        git_setup.run(["git", "-C", str(root), *args], capture_output=True, check=True)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (setup / "publish_sync.py").write_text("COMMITTED = True\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "override")
    monkeypatch.setattr(publish, "_SETUP_REF_SHAS", {})
    monkeypatch.setattr(publish, "_SETUP_FILE_STATES", {})
    monkeypatch.setattr(publish, "_source_ref_override", "")
    monkeypatch.setattr(publish, "_round_ref_arg", "")
    return setup


def test_a_dirty_override_is_not_the_module_a_round_runs(tmp_path, monkeypatch):
    setup = _repo_with_committed_override(tmp_path, monkeypatch)
    (setup / "publish_sync.py").write_text("DIRTY = True\n", encoding="utf-8")
    resolved = publish._resolve_publish_sync_module_path(setup)
    assert resolved != setup / "publish_sync.py"
    assert resolved.read_text(encoding="utf-8") == "COMMITTED = True\n"


def test_an_override_the_commit_lacks_falls_back_to_the_engine_module(tmp_path, monkeypatch):
    setup = _repo_with_committed_override(tmp_path, monkeypatch)
    (setup / "publish_sync.py").unlink()
    (setup / "other.py").write_text("x = 1\n", encoding="utf-8")
    import subprocess

    subprocess.run(["git", "-C", str(setup.parent), "rm", "-q", "--cached", "setup/publish_sync.py"], check=True, capture_output=True)
    git_setup.run(["git", "-C", str(setup.parent), "commit", "-q", "-m", "drop"], check=True, capture_output=True)
    (setup / "publish_sync.py").write_text("UNTRACKED = True\n", encoding="utf-8")
    monkeypatch.setattr(publish, "_SETUP_REF_SHAS", {})
    monkeypatch.setattr(publish, "_SETUP_FILE_STATES", {})
    assert publish._resolve_publish_sync_module_path(setup) == publish._ENGINE_PUBLISH_SYNC_PATH


def test_an_override_outside_git_is_used_from_disk(tmp_path):
    setup = tmp_path / "setup"
    setup.mkdir()
    (setup / "publish_sync.py").write_text("DISK = True\n", encoding="utf-8")
    assert publish._resolve_publish_sync_module_path(setup) == setup / "publish_sync.py"
