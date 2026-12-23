"""Session-cached template git repo: a test copies it instead of spawning `git init`.

Each `git init` spawns git plus a conhost on Windows; a per-session template built once turns every
later repo into a file copy. The template's own `.git/config` carries `gc.auto=0` and
`maintenance.auto=false`, so a copy never starts `git maintenance run --auto --detach`.
"""

from __future__ import annotations

import atexit
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

GC_PIN_CONFIG = "[gc]\n\tauto = 0\n[maintenance]\n\tauto = false\n"

_templates: dict[bool, Path] = {}
_scratch_root: Path | None = None


def _scratch() -> Path:
    global _scratch_root
    if _scratch_root is None:
        _scratch_root = Path(tempfile.mkdtemp(prefix="git-template-"))
        atexit.register(shutil.rmtree, _scratch_root, True)
    return _scratch_root


@pytest.fixture(scope="session", autouse=True)
def git_template_session(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Roots the template under pytest's session basetemp so the managed-temp leak check sees nothing left.

    A test module imports this name into its namespace to activate it; without it the helper
    falls back to a process-lifetime temp dir.
    """
    global _scratch_root
    _scratch_root = tmp_path_factory.mktemp("git-template")
    _templates.clear()
    yield _scratch_root
    _scratch_root = None
    _templates.clear()


def _template(bare: bool) -> Path:
    cached = _templates.get(bare)
    if cached is not None and cached.is_dir():
        return cached
    root = _scratch() / ("bare" if bare else "work")
    empty_templates = _scratch() / "empty-templates"
    empty_templates.mkdir(exist_ok=True)
    root.mkdir()
    cmd = ["git", "init", "-q", f"--template={empty_templates}"]
    if bare:
        cmd.append("--bare")
    cmd.append(str(root))
    subprocess.run(
        cmd, check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    config = (root / "config") if bare else (root / ".git" / "config")
    with config.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(GC_PIN_CONFIG)
    _templates[bare] = root
    return root


def _config_text(config: dict[str, str]) -> str:
    sections: dict[str, list[str]] = {}
    for dotted, value in config.items():
        section, _, key = dotted.partition(".")
        sections.setdefault(section, []).append(f"\t{key} = {value}\n")
    return "".join(f"[{name}]\n{''.join(lines)}" for name, lines in sections.items())


def seed_commit(dest: Path, files: tuple[str, ...] = ()) -> str:
    """The sha HEAD names at `dest`, making a repo and one commit there when absent; spawns no process.

    `files` (repo-relative, forward slashes) adds a commit on top of HEAD whose tree holds exactly
    those files as they are on disk; the index is not written.
    """
    from coordinator_core.git.git_objects import build_tree, write_object

    gitdir = Path(dest) / ".git"
    if not gitdir.is_dir():
        init_repo_from_template(dest)
    head = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
    ref = gitdir / head.removeprefix("ref: ") if head.startswith("ref: ") else gitdir / "HEAD"
    parent = ref.read_text(encoding="utf-8").strip() if ref.is_file() else ""
    if parent.startswith("ref: "):
        parent = ""
    if parent and not files:
        return parent
    if files:
        entries = {
            rel: (0o100644, write_object(gitdir, b"blob", (Path(dest) / rel).read_bytes())) for rel in files
        }
        tree = build_tree(gitdir, entries)
    else:
        tree = write_object(gitdir, b"tree", b"")
    who = "t <t@example.invalid> 0 +0000"
    parents = f"parent {parent}\n" if parent else ""
    body = f"tree {tree}\n{parents}author {who}\ncommitter {who}\n\nseed\n"
    sha = write_object(gitdir, b"commit", body.encode("utf-8"))
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.write_text(sha + "\n", encoding="utf-8", newline="\n")
    return sha


def init_repo_from_template(
    dest: Path,
    *,
    branch: str | None = None,
    bare: bool = False,
    config: dict[str, str] | None = None,
) -> Path:
    """Materialize an empty repo at `dest` by copying the session template; spawns no process.

    `branch` rewrites HEAD to an unborn branch of that name (the template keeps git's default
    otherwise). `config` is `{"section.key": value}` appended to the repo's own config.
    """
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    source = _template(bare)
    target = dest if bare else dest / ".git"
    shutil.copytree(source if bare else source / ".git", target, dirs_exist_ok=True)
    if branch is not None:
        (target / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8", newline="\n")
    if config:
        with (target / "config").open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(_config_text(config))
    return dest
