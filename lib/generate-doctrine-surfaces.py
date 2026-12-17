"""coordinator/lib/generate-doctrine-surfaces.py — emits
coordinator/doctrine-surfaces.json, the DoE-supplied doctrine-surface
manifest consumed by agent-klabauter's
`coordinator_core.ops.verify_skill_anchor_links`.

WHY THIS EXISTS. That gate resolves each `<path>.md § <section>` citation
path-directed, against the file it names. A citation naming
`~/.claude/CLAUDE.md` — a derived artifact with no in-repo file of its own —
resolves to nothing the gate can check, so it is recorded QUALIFIED and
skipped rather than genuinely verified. Only this repo knows that its
in-repo canonical for that derived path is `global-doctrine/AGENTS.md`
(legacy `global-doctrine/CLAUDE.md` while AGENTS.md is absent).
Supplying that mapping, plus the full set of doctrine homes this repo owns,
upgrades those citations from QUALIFIED to real OK/DEAD verdicts.

`surfaces` is DERIVED, never hand-listed: a hand-written index rots into
plausible findings the moment a snippet or wiki page is added or removed
without updating it in lockstep — the exact failure class this manifest
exists to prevent on the consumer side. Re-running this generator is the
only way `surfaces` changes; `coordinator/tests/test_doctrine_surfaces_manifest.py`
fails the pytest tier (which gates merge and percolate) the moment the
committed file drifts from what this generator produces now.

`aliases` carries only mappings that genuinely cannot be derived from a tree
walk — see `_aliases` below for the one entry and why it's there.

No section headings are ever emitted here. The consumer extracts headings
live from the files this manifest names; snapshotting them here would rot
against the very files the manifest indexes.

Usage:
    python coordinator/lib/generate-doctrine-surfaces.py           # write
    python coordinator/lib/generate-doctrine-surfaces.py --check   # verify, exit 1 on drift

Spec backlink: state/plans/2026-08-05-doctrine-surfaces-manifest-emission.md
"""
from __future__ import annotations

import difflib
import json
import os
import sys
from pathlib import Path

SCHEMA_VERSION = 1

MANIFEST_BASENAME = "doctrine-surfaces.json"

#: Mappings that cannot be computed from a repo-tree walk because the cited
#: form names a path that does not exist in this repo at all — it names a
#: DERIVED artifact (a hook-rendered file living outside this repo's own
#: tree) whose in-repo canonical source lives here under a different path.
#: `~/.claude/CLAUDE.md` is re-derived from the global doctrine source
#: (`global-doctrine/AGENTS.md`, legacy `global-doctrine/CLAUDE.md` when
#: AGENTS.md is absent) by a hook (see this repo's own CLAUDE.md, "Four
#: `CLAUDE.md`-class surfaces"); the path-directed resolver has no way to
#: discover that relationship on its own, so `_aliases` supplies it. Do not
#: add entries the path-directed resolver already handles by walking the tree.
DOCTRINE_SOURCE = "global-doctrine/AGENTS.md"
GLOBAL_SOURCE_NAMES = (DOCTRINE_SOURCE.rpartition("/")[2], "CLAUDE.md")
GLOBAL_ALIAS_KEY = "~/.claude/CLAUDE.md"
#: Claude's rendered file name; every other host's slot name comes from `host_doctrine_slots.slot_path`.
CLAUDE_RENDERED_NAME = "CLAUDE.md"
CLAUDE_HOST = "claude"


def _global_source(repo_root: Path) -> str | None:
    """Repo-relative path of the global doctrine source file (AGENTS.md first), or None."""
    for name in GLOBAL_SOURCE_NAMES:
        if (repo_root / "global-doctrine" / name).is_file():
            return f"global-doctrine/{name}"
    return None


def _aliases(repo_root: Path) -> dict:
    return {GLOBAL_ALIAS_KEY: _global_source(repo_root) or f"global-doctrine/{GLOBAL_SOURCE_NAMES[0]}"}


def host_doctrine_paths(repo_root: Path, home=None, env=None) -> dict:
    """Host id -> {"path", "source"} for every registered host, in registry order.

    Each rendered path resolves through the host registry (Claude: its registry home plus CLAUDE.md; every
    other host: `host_doctrine_slots.slot_path`), and every entry carries the same source: the global
    AGENTS.md, or the legacy CLAUDE.md when AGENTS.md is absent. No host is privileged. ImportError when
    the engine's `coordinator_core.install` is not importable."""
    root = str(Path(__file__).resolve().parent.parent.parent)
    if root not in sys.path:
        sys.path.append(root)
    from coordinator_core.install import host_doctrine_slots, host_registry

    source = _global_source(repo_root) or DOCTRINE_SOURCE
    paths = {}
    for host in host_registry.ids():
        if host == CLAUDE_HOST:
            base = host_slot_home(host_registry, host, home, env)
            path = base / CLAUDE_RENDERED_NAME
        else:
            path = host_doctrine_slots.slot_path(host, home, env)
        paths[host] = {"path": str(path), "source": source}
    return paths


def host_slot_home(host_registry, host: str, home, env) -> Path:
    """The host's registry state dir; an explicit `home` applies unless the host's home env var is set (as `slot_path` does)."""
    spec = host_registry.spec(host)
    environ = os.environ if env is None else env
    if home is not None and not (spec.home_env and environ.get(spec.home_env)):
        return Path(home) / spec.home_default
    return host_registry.home(spec, env)


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def _walk_wiki_dir(wiki_dir: Path) -> list[Path]:
    """Recursive walk of `docs/wiki/`, `<name>/README.md`-aware.

    A split subdirectory (C10's `generate-doctrine-surface-split.py` shape:
    `<name>/` holding split body files plus a generated `README.md` index)
    contributes only its `README.md` as the surface representing `<name>` —
    sibling body files inside that directory are not separately listed as
    top-level guides. Any other directory, at any depth, lists every `.md`
    file it directly contains except the generated `_index.md` navigation
    page and its `_index-<prefix>.md` shards, which are not doctrine surfaces."""
    found: list[Path] = []
    for dirpath, _dirnames, filenames in os.walk(wiki_dir):
        d = Path(dirpath)
        if d != wiki_dir and "README.md" in filenames:
            found.append(d / "README.md")
            continue
        found.extend(
            d / f for f in sorted(filenames) if f.endswith(".md") and not _is_nav_index(f)
        )
    return found


def _is_nav_index(name: str) -> bool:
    """True for the generated `_index.md` navigation page and its `_index-<prefix>.md` shards."""
    return name == "_index.md" or (name.startswith("_index-") and name.endswith(".md"))


def compute_surfaces(repo_root: Path) -> list[str]:
    """Every doctrine home in this repo, repo-relative, sorted for a stable
    diff. `coordinator/CLAUDE.md` is included only when present — it does
    not exist as of this generator's authoring, but doctrine evolves."""
    surfaces: list[str] = []

    global_source = _global_source(repo_root)
    if global_source is not None:
        surfaces.append(global_source)

    coordinator_claude_md = repo_root / "coordinator" / "CLAUDE.md"
    if coordinator_claude_md.is_file():
        surfaces.append("coordinator/CLAUDE.md")

    snippets_dir = repo_root / "coordinator" / "snippets"
    if snippets_dir.is_dir():
        for f in snippets_dir.glob("*.md"):
            surfaces.append(f.relative_to(repo_root).as_posix())

    wiki_dir = repo_root / "coordinator" / "docs" / "wiki"
    if wiki_dir.is_dir():
        for f in _walk_wiki_dir(wiki_dir):
            surfaces.append(f.relative_to(repo_root).as_posix())

    return sorted(surfaces)


def build_manifest(repo_root: Path) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "surfaces": compute_surfaces(repo_root),
        "aliases": _aliases(repo_root),
    }


def render(manifest: dict) -> str:
    return json.dumps(manifest, indent=2, sort_keys=False) + "\n"


def manifest_path(repo_root: Path) -> Path:
    return repo_root / "coordinator" / MANIFEST_BASENAME


def main(argv: list[str]) -> int:
    repo_root = _repo_root()
    check_mode = "--check" in argv

    manifest = build_manifest(repo_root)
    rendered = render(manifest)
    target = manifest_path(repo_root)

    if check_mode:
        on_disk = target.read_text(encoding="utf-8") if target.is_file() else ""
        if on_disk == rendered:
            return 0
        diff = "".join(
            difflib.unified_diff(
                on_disk.splitlines(keepends=True),
                rendered.splitlines(keepends=True),
                fromfile=str(target),
                tofile="<generated>",
            )
        )
        print(diff, file=sys.stderr)
        return 1

    # LF is pinned here rather than left to `.gitattributes`: universal-newline
    # mode would write os.linesep on a Windows author's machine, making the
    # generator's own output platform-dependent.
    target.write_text(rendered, encoding="utf-8", newline="\n")
    try:
        for host, entry in host_doctrine_paths(repo_root).items():
            print(f"{host}: {entry['path']} <- {entry['source']}")
    except ImportError:
        print("generate-doctrine-surfaces: host paths not listed; the engine is not importable", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
