"""Regression: the identity checker's git-less fallback enumeration must not
resurface gitignored runtime state as a false-positive finding, while still
catching a real leak in published-surface content.

ROOT CAUSE THIS PINS
---------------------
`percolate`'s publish staging trees (`_create_publish_staging_dir`,
`coordinator/bin/publish.py`) carry no `.git`. `check-persona-names.py`'s file
enumeration (`_repo.repo_files`) is git-aware when `.git` is present (`git
ls-files --cached --others --exclude-standard`, which DOES honor
`.gitignore`), but falls back to a plain `_walk_files` filesystem walk -- with
NO gitignore awareness at all -- whenever `.git` is absent, which is exactly
a staging tree's shape. A stray, gitignored runtime-state file
(`state/session-hierarchy.<codename>.json`, observed live 2026-08-13) that
reached such a tree tripped a FILE-PATH finding on a path that was never
publishable in the first place (`state/` is gitignored by this repo's own
tracked `.gitignore`).

Spec backlink: state/audits/2026-08-13-persona-guard-staging-gitignore-gap.md
"""
from __future__ import annotations

import importlib.util
import pathlib

import pytest
from pathlib import Path
from typing import TYPE_CHECKING
from coordinator_core.testing import git_setup

if TYPE_CHECKING:
    from types import ModuleType

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_REPO_MODULE_PATH = (
    pathlib.Path(__file__).resolve().parents[3]
    / "dist"
    / "mirror-native"
    / "agent-klabauter"
    / ".github"
    / "scripts"
    / "_repo.py"
)


def _load_repo_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_repo", _REPO_MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _make_gitless_tree(tmp_path: pathlib.Path) -> pathlib.Path:
    (tmp_path / ".gitignore").write_text("state/\n*.bak\n.DS_Store\n", encoding="utf-8")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "session-hierarchy.machine-b-local.json").write_text("[]\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("hello\n", encoding="utf-8")
    return tmp_path


def test_gitless_walk_excludes_gitignored_state_dir(tmp_path: Path) -> None:
    module = _load_repo_module()
    root = _make_gitless_tree(tmp_path)
    paths = module.repo_files(root)
    assert not any(p.startswith("state/") for p in paths), (
        f"gitignored state/ leaked through the git-less fallback walk: {paths}"
    )
    assert "README.md" in paths


def test_gitless_walk_excludes_extension_glob_pattern(tmp_path: Path) -> None:
    module = _load_repo_module()
    root = tmp_path
    (root / ".gitignore").write_text("*.bak\n", encoding="utf-8")
    (root / "scratch.bak").write_text("stray\n", encoding="utf-8")
    (root / "keep.py").write_text("pass\n", encoding="utf-8")
    paths = module.repo_files(root)
    assert "scratch.bak" not in paths
    assert "keep.py" in paths


def test_gitless_walk_excludes_globbed_directory_pattern(tmp_path: Path) -> None:
    module = _load_repo_module()
    root = tmp_path
    (root / ".gitignore").write_text(".fleet-env.gen-*/\n", encoding="utf-8")
    gen = root / ".fleet-env.gen-123-abc" / "Lib"
    gen.mkdir(parents=True)
    (gen / "site.py").write_text("pass\n", encoding="utf-8")
    (root / "keep.py").write_text("pass\n", encoding="utf-8")
    paths = module.repo_files(root)
    assert paths == [".gitignore", "keep.py"]


def test_gitless_walk_still_enumerates_a_non_ignored_leak_path(tmp_path: Path) -> None:
    module = _load_repo_module()
    root = _make_gitless_tree(tmp_path)
    leak_dir = root / "coordinator_core"
    leak_dir.mkdir()
    codename_dirname = "mak" + "ima"
    leaked = leak_dir / f"{codename_dirname}-notes.txt"
    leaked.write_text("published content\n", encoding="utf-8")
    paths = module.repo_files(root)
    assert f"coordinator_core/{codename_dirname}-notes.txt" in paths, (
        "a genuinely publishable path carrying a codename must still be enumerated "
        f"(narrowing regressed real-leak coverage): {paths}"
    )


def test_git_aware_walk_excludes_publish_staging_dir(tmp_path: Path) -> None:
    """`_create_publish_staging_dir` mints `.{dest_dir.name}.publish-staging-
    <random>` destination-ADJACENT (`coordinator/bin/publish.py`) -- untracked,
    and NOT covered by any `.gitignore` entry, so `_git_files`'s own
    `--others --exclude-standard` genuinely returns its contents. A checker
    that scans them fails the round on bytes that never ship (§ this repo's
    dispatch notes, `state/audits/` staging-identity-check incident).

    Uses a real `git init` tree (not the gitless-walk fixture above) because
    the actual incident hit `_git_files`, not `_walk_files` -- the target
    repo has a `.git` and no matching `.gitignore` entry, so the git-aware
    path is exercised here, matching production."""
    module = _load_repo_module()
    root = tmp_path
    import subprocess

    git_setup.run(
        ["git", "-C", str(root), "init", "-q"], check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    staging_dir = root / "coordinator" / ".bin.publish-staging-gr7j6dpy"
    staging_dir.mkdir(parents=True)
    codename_dirname = "mak" + "ima"
    (staging_dir / f"{codename_dirname}-notes.txt").write_text("scratch\n", encoding="utf-8")
    paths = module.repo_files(root)
    assert not any("publish-staging-" in p for p in paths), (
        f"publish-staging scratch dir leaked into repo_files(): {paths}"
    )
    assert "README.md" in paths


def test_tracked_publish_staging_dir_is_scanned_and_flagged(tmp_path: Path) -> None:
    """The staging skip's premise is "these bytes never ship", and that holds
    only while the directory is UNTRACKED. Once a blanket `git add` puts it
    in the index it IS the published payload -- pre-transform source bytes,
    at that -- and a checker that still declines to walk it reports green
    over exactly the content it exists to vet.

    Measured 2026-08-26: 4045 such files reached a PUBLIC remote under
    `.coordinator_core.publish-staging-4f5zkrth/` while the identity check
    reported exit 0 / 4620 files scanned. Sibling spec: the test above, which
    pins that an UNtracked staging dir is still skipped -- both halves are
    load-bearing and each is the other's negative spec."""
    module = _load_repo_module()
    root = tmp_path
    import subprocess

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    git_setup.run(
        ["git", "-C", str(root), "init", "-q"], check=True, creationflags=creationflags,
    )
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    staging_dir = root / ".coordinator_core.publish-staging-4f5zkrth"
    staging_dir.mkdir()
    codename_dirname = "mak" + "ima"
    leaked = staging_dir / f"{codename_dirname}-notes.txt"
    leaked.write_text("pre-transform source\n", encoding="utf-8")
    git_setup.run(
        ["git", "-C", str(root), "add", "-A", "-f"], check=True, creationflags=creationflags,
    )

    paths = module.repo_files(root)
    rel = f".coordinator_core.publish-staging-4f5zkrth/{codename_dirname}-notes.txt"
    assert rel in paths, (
        "a TRACKED publish-staging path is published payload and must be scanned; "
        f"the checker skipped it: {paths}"
    )
    assert module.tracked_publish_staging_paths(root) == [rel]


def test_untracked_publish_staging_dir_is_absent_from_the_tracked_enumeration(tmp_path: Path) -> None:
    module = _load_repo_module()
    root = tmp_path
    import subprocess

    git_setup.run(
        ["git", "-C", str(root), "init", "-q"], check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    staging_dir = root / ".bin.publish-staging-gr7j6dpy"
    staging_dir.mkdir()
    (staging_dir / "scratch.txt").write_text("scratch\n", encoding="utf-8")
    assert module.tracked_publish_staging_paths(root) == []


def test_basename_containing_publish_staging_is_still_included(tmp_path: Path) -> None:
    """Negative spec (§ module docstring's `SKIP_DIR_NAMES` discipline): a
    genuinely shipped FILE whose own basename contains `publish-staging-`
    must not be dropped -- only a directory COMPONENT is staging scratch."""
    module = _load_repo_module()
    root = tmp_path
    import subprocess

    git_setup.run(["git", "init", "-q", str(root)], check=True)
    payload = root / "coordinator" / "x-publish-staging-y.py"
    payload.parent.mkdir(parents=True)
    payload.write_text("pass\n", encoding="utf-8")
    paths = module.repo_files(root)
    assert "coordinator/x-publish-staging-y.py" in paths, (
        f"a shipped file whose basename merely contains publish-staging- was wrongly excluded: {paths}"
    )


def test_unrecognized_gitignore_shapes_are_not_filtered(tmp_path: Path) -> None:
    module = _load_repo_module()
    root = tmp_path
    (root / ".gitignore").write_text("/anchored-dir/\nnested/path/\n!keep-me\n", encoding="utf-8")
    anchored = root / "anchored-dir"
    anchored.mkdir()
    (anchored / "file.txt").write_text("x\n", encoding="utf-8")
    paths = module.repo_files(root)
    assert "anchored-dir/file.txt" in paths
