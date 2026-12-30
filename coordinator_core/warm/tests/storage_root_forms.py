"""Recursive deletes of registered storage roots: one table for the Python judges and the launcher.

`{w}` is a made-up folder; HOME is `{w}/home` and holds the registry folder. `FOLDERS`, `FILES` and `LINKS` exist in
it, every `CASES` entry is (name, registry files, questions). Nothing runs the questions.

The rules the table pins:
- An entry of `paths.protected_roots` is refused, and so are its contents and every folder that contains it. Written
  with a trailing `/*` or backslash-star it also keeps its first-level folders. An entry with any other `*` or `?`
  adds nothing. It is a list or a plain string. It holds below every other root too, and wins over `rebuildable`.
- `paths.durable_root`, `build_root`, `scratch_root`, `repos.*` and `stores.*.path` are refused the same way, except
  below a scratch root. The durable root keeps its first-level folders. Set nowhere, it is `<home>/durable`.
- `paths.tools_root` is held like the durable root. Set nowhere, it adds nothing, and it does not stand in for that one.
- First level: a folder that holds something, or cannot be listed, is refused with its contents. An empty one, a file,
  a store marked rebuildable that holds no other root, and everything deeper are judged as before.
- `stores.<name>.rebuildable = true` takes that store out. All files are read before anything is judged; of two values
  the later file wins, in the order registry.toml, registry.local.toml, paths.toml, paths.local.toml, and in one file
  the later line. Roots add up over all files.
- A root that is a file, or is not there, adds nothing, not for itself and not for the folders above it. One that
  cannot be looked up, or lies on a network drive, counts without a look.
- A value with `$` in it and a relative one name nothing. An unreadable file adds nothing; a list that ends early
  keeps the entries read so far.
- Links: the target counts by its name and by its real path. A root counts by its real path too when it is on the
  drive of the real target; a root that is a link onto another drive does not protect the folder it leads to. A link
  that is deleted without a trailing slash goes alone and is free."""

from __future__ import annotations

import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator, List, Tuple

import pytest

REFUSED, FREE = "refused", "free"
Row = Tuple[str, str]

@contextmanager
def open_ground(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A folder no scratch or temp exemption covers, and the temp folders moved out of it.
    trap: below /tmp the repositories of a table are throwaway ones by the folder's name, and no row about them holds."""
    aside = tmp_path / "temporary"
    aside.mkdir()
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(aside))
    monkeypatch.setattr(tempfile, "tempdir", str(aside))
    base = tmp_path.resolve()
    if {"scratch", "temp", "tmp"}.isdisjoint(base.as_posix().casefold().split("/")):
        yield base
        return
    if not os.path.isdir("/dev/shm"):
        pytest.skip("pytest's temp folder lies in a scratch or temp folder; give --basetemp a folder outside")
    made = Path(tempfile.mkdtemp(prefix="open-ground-", dir="/dev/shm"))
    try:
        yield made
    finally:
        shutil.rmtree(made)


FOLDERS: List[str] = [
    "home/durable/mine/deep", "home/durable/empty", "disk/durable/kept/deep", "disk/durable/empty", "disk/builds/job",
    "disk/scratch/job", "disk/scratch/held/deep", "disk/people/pictures/2026", "disk/people/empty",
    "disk/people/keep/bulk/sub", "disk/code/app/sub", "disk/code/app/.git/objects",
    "disk/free/sub", "disk/named/only", "disk/odd/no#1/sub",
    "disk/again/cache/sub", "disk/again/other/sub", "disk/[x]", "disk/two/full/sub", "disk/durable/more/inner",
    "disk/scratch/big/sealed/one/deep", "disk/scratch/big/beside", "disk/locks", "disk/one", "disk/two/sub", "disk/three/sub", "elsewhere/sub",
    "disk/code/app/scratch/r/.git", "disk/code/app/scratch/r/src",
]
FILES: List[str] = ["disk/locks/slot.lock", "disk/durable/note.txt", "disk/code/app/.git/HEAD"]
LINKS: List[Tuple[str, str]] = [
    ("disk/durable/link", "elsewhere"), ("alias", "disk/durable"), ("disk/scratch/out", "disk/durable"),
    ("byname", "disk/three"),
]

_MAIN = """"paths.durable_root" = '{w}/disk/durable'  # set 2026-12-24T00:00:00Z
"paths.build_root" = "{w}/disk/builds"
  "paths.scratch_root" = '{w}/disk/scratch'
"repos.app" = '{w}/disk/code/app'
"stores.bulk.path" = '{w}/disk/people/keep/bulk'
"stores.held.path" = '{w}/disk/scratch/held'
"stores.slot.path" = '{w}/disk/locks/slot.lock'
"stores.odd.path" = '{w}/disk/odd/no#1'  # a comment, 'quoted'
"stores.inside.path" = '${repos.app}/data'
"stores.relative.path" = 'disk/free'
"stores.bulk.owner" = '{w}/disk/named'
"likeness.some_root" = '{w}/disk/named/only'
# "stores.old.path" = '{w}/disk/free'
"repos.empty" = ""
"repos.scratch_root" = '{w}/disk/one'
"repos.x-durable_root" = '{w}/disk/two'
[regeneratability]
"repos.app" = "session-accumulated-must-survive-crash"
"""

_MAIN_ROWS: List[Row] = [
    # a root itself, and its contents
    ("rm -rf {w}/disk/durable", REFUSED),
    ("rm -rf {w}/disk/durable/", REFUSED),
    ("rm -rf {w}/disk/durable/*", REFUSED),
    ("rm -rf {w}/disk/builds", REFUSED),
    ("rm -rf {w}/disk/builds/*", REFUSED),
    ("rm -rf {w}/disk/scratch", REFUSED),
    ("rm -rf {w}/disk/people/keep/bulk", REFUSED),
    ("rm -rf {w}/disk/people/keep/bulk/*", REFUSED),
    ("rm -rf '{w}/disk/odd/no#1'", REFUSED),
    ("cd {w}/disk && rm -rf durable", REFUSED),
    ("cd {w}/disk/durable && rm -rf ../durable", REFUSED),
    ("bash -c 'rm -rf {w}/disk/durable'", REFUSED),
    # a folder that contains one
    ("rm -rf {w}/disk", REFUSED),
    ("rm -rf {w}/disk/*", REFUSED),
    ("rm -rf {w}/disk/people", REFUSED),
    ("rm -rf {w}/disk/people/keep", REFUSED),
    ("rm -rf {w}/disk/people/keep/*", REFUSED),
    ("rm -rf {w}/disk/code", REFUSED),
    ("rm -rf {w}/disk/odd", REFUSED),
    ("rm -rf {w}/disk/free {w}/disk/people", REFUSED),
    # first level of the durable root: refused when it holds something
    ("rm -rf {w}/disk/durable/kept", REFUSED),
    ("rm -rf {w}/disk/durable/kept/", REFUSED),
    ("rm -rf {w}/disk/durable/kept/*", REFUSED),
    ("rm -rf {w}/disk/durable/kept/deep", FREE),
    ("rm -rf {w}/disk/durable/empty", FREE),
    ("rm -rf {w}/disk/durable/not-there", FREE),
    ("rm -rf {w}/disk/durable/note.txt", FREE),
    # the default durable root does not count beside a set one
    ("rm -rf {w}/home/durable", FREE),
    # below another root, and beside one: as before
    ("rm -rf {w}/disk/builds/job", FREE),
    ("rm -rf {w}/disk/people/keep/bulk/sub", FREE),
    ("rm -rf {w}/disk/people/pictures", FREE),
    ("rm -rf {w}/disk/durable-old", FREE),
    # a repository whose name ends like a paths key is a repository
    ("rm -rf {w}/disk/one", REFUSED),
    ("rm -rf {w}/disk/two", REFUSED),
    ("rm -rf {w}/disk/two/sub", FREE),
    ("rm -rf {w}/disk/builds/job {w}/disk/two", REFUSED),
    # nothing below the scratch root, not even a store there
    ("rm -rf {w}/disk/scratch/job", FREE),
    ("rm -rf {w}/disk/scratch/held", FREE),
    ("rm -rf {w}/disk/scratch/held/*", FREE),
    # a store that is a file, other keys, comments, relative and unresolved values
    ("rm -rf {w}/disk/locks/slot.lock", FREE),
    ("rm -rf {w}/disk/locks", FREE),
    ("rm -rf {w}/disk/free", FREE),
    ("rm -rf {w}/disk/named", FREE),
    ("rm -rf {w}/disk/named/only", FREE),
    # no recursive delete at all
    ("echo 'rm -rf {w}/disk/durable'", FREE),
    ("ls {w}/disk/durable", FREE),
]

_DEFAULT_ROWS: List[Row] = [
    ("rm -rf {w}/home/durable", REFUSED),
    ("rm -rf ~/durable/*", REFUSED),
    ("rm -rf {w}/home/durable/mine", REFUSED),
    ("rm -rf {w}/home/durable/mine/deep", FREE),
    ("rm -rf {w}/home/durable/empty", FREE),
    ("rm -rf {w}/disk/durable", FREE),
]

#: Entries: disk/people with a trailing /*, disk/two without.
_LIST_ROWS: List[Row] = [
    ("rm -rf {w}/disk/people", REFUSED),
    ("rm -rf {w}/disk/people/*", REFUSED),
    ("rm -rf {w}/disk/people/pictures", REFUSED),
    ("rm -rf {w}/disk/people/pictures/*", REFUSED),
    ("rm -rf {w}/disk/people/pictures/2026", FREE),
    ("rm -rf {w}/disk/people/empty", FREE),
    ("rm -rf {w}/disk/two", REFUSED),
    ("rm -rf {w}/disk/two/*", REFUSED),
    ("rm -rf {w}/disk/two/sub", FREE),
    ("rm -rf {w}/disk", REFUSED),
    ("rm -rf {w}/disk/three", FREE),
]

CASES: List[Tuple[str, Dict[str, str], List[Row]]] = [
    ("all kinds of roots", {"registry.local.toml": _MAIN}, _MAIN_ROWS),
    ("no registry file", {}, _DEFAULT_ROWS),
    ("durable root set nowhere", {"registry.toml": '"paths.durable_root" = ""\n'}, _DEFAULT_ROWS),
    ("a list on one line", {
        "registry.local.toml": "\"paths.protected_roots\" = ['{w}/disk/people/*', \"{w}/disk/two\"]  # ['{w}/disk/three']\n",
    }, _LIST_ROWS),
    ("a list over several lines, with comments", {
        "registry.local.toml": "\"paths.protected_roots\" = [\n  '{w}/disk/people/*',  # it's ] here\n"
                               "  # '{w}/disk/three',\n  \"{w}/disk/two\",\n]\n\"x.y\" = '{w}/disk/three'\n",
    }, _LIST_ROWS),
    ("a list that never ends", {
        "registry.local.toml": "\"paths.protected_roots\" = [\n  '{w}/disk/people/*',\n  '{w}/disk/two',\n  '{w}/disk/three",
    }, _LIST_ROWS),
    ("names under a heading", {
        "registry.local.toml": "[paths]\nprotected_roots = [\n  '{w}/disk/people/*',\n]\nbuild_root = '{w}/disk/builds'\n"
                               "scratch_root = '{w}/disk/scratch'\ndurable_root = '{w}/disk/durable'\n[ repos ]  # all of them\n"
                               "app = '{w}/disk/code/app'\n\"scratch_root\" = '{w}/disk/one'\nx.y = '{w}/disk/two'\n"
                               "[stores.slot]\nowner = '{w}/disk/named'\npath = '{w}/disk/odd/no#1'\n[stores]\ny.path = '{w}/disk/three'\n"
                               "[engine]\npath = '{w}/disk/free'\napp = '{w}/disk/free'\n",
    }, [
        ("rm -rf {w}/disk/people", REFUSED),
        ("rm -rf {w}/disk/people/pictures", REFUSED),
        ("rm -rf {w}/disk/builds", REFUSED),
        ("rm -rf {w}/disk/scratch", REFUSED),
        ("rm -rf {w}/disk/scratch/job", FREE),
        ("rm -rf {w}/disk/durable/kept", REFUSED),
        ("rm -rf {w}/home/durable", FREE),
        ("rm -rf {w}/disk/code", REFUSED),
        ("rm -rf {w}/disk/one", REFUSED),
        ("rm -rf {w}/disk/two", REFUSED),
        ("rm -rf {w}/disk/odd", REFUSED),
        ("rm -rf {w}/disk/three", REFUSED),
        ("rm -rf {w}/disk/free", FREE),
        ("rm -rf {w}/disk/named", FREE),
    ]),
    ("odd headings, and lists that hold what looks like one", {
        "registry.local.toml": "[ \"stores\" . 'x-1' ]  # [engine]\npath = '{w}/disk/two'\n"
                               "[repos]\nnames = [\n  [\"engine\"]\n]\nseen = [ \"]\", # ]\n  'x' ]\napp = '{w}/disk/three'\n"
                               "[stores.fast]\npath = '{w}/disk/builds/fast'\nrebuildable = true\n"
                               "[paths]\nprotected_roots = [ '{w}/disk/one',\n  '{w}/disk/[x]' ]\nbuild_root = '{w}/disk/builds'\n",
    }, [
        ("rm -rf {w}/disk/two", REFUSED),
        ("rm -rf {w}/disk/free", FREE),
        ("rm -rf {w}/disk/three", REFUSED),
        ("rm -rf {w}/disk/one", REFUSED),
        ("rm -rf {w}/disk/builds", REFUSED),
        ("rm -rf {w}/disk/builds/job", FREE),
    ]),
    ("a registered repository in a scratch folder", {
        "registry.local.toml": "[repos]\napp = '{w}/disk/code/app'\nthrown = '{w}/disk/code/app/scratch/r'\n",
    }, [
        ("rm -rf {w}/disk/code/app/scratch", FREE),
        ("rm -rf {w}/disk/code/app/scratch/*", FREE),
        ("rm -rf {w}/disk/code/app/scratch/r", FREE),
        ("rm -rf {w}/disk/code/app/scratch/r/*", FREE),
        ("rm -rf {w}/disk/code/app", REFUSED),
        ("rm -rf {w}/disk/code/app/*", REFUSED),
        ("rm -rf {w}/disk/code", REFUSED),
    ]),
    ("a repository in a scratch folder on the protected list", {
        "registry.local.toml": "\"paths.protected_roots\" = ['{w}/disk/code/app/scratch/r']\n"
                               "[repos]\nthrown = '{w}/disk/code/app/scratch/r'\n",
    }, [
        ("rm -rf {w}/disk/code/app/scratch", REFUSED),
        ("rm -rf {w}/disk/code/app/scratch/*", REFUSED),
        ("rm -rf {w}/disk/code/app/scratch/r", REFUSED),
        ("rm -rf {w}/disk/code/app/scratch/r/*", REFUSED),
        ("rm -rf {w}/disk/code/app/scratch/r/src", FREE),
    ]),
    ("a full name under another heading names nothing", {
        "registry.local.toml": "\"paths.durable_root\" = '{w}/disk/durable'\n[machine]\n\"paths.build_root\" = '{w}/disk/builds'\n"
                               "\"repos.app\" = '{w}/disk/two'\n\"paths.protected_roots\" = ['{w}/disk/three']\n"
                               "[repos]\n\"repos.app\" = '{w}/disk/one'\nz . \"q\" = '{w}/disk/code/app'\n",
    }, [
        ("rm -rf {w}/disk/durable", REFUSED),
        ("rm -rf {w}/disk/builds", FREE),
        ("rm -rf {w}/disk/two", FREE),
        ("rm -rf {w}/disk/three", FREE),
        ("rm -rf {w}/disk/one", REFUSED),
        ("rm -rf {w}/disk/code", REFUSED),
    ]),
    ("the tools root is held like the durable root and does not replace it", {
        "registry.local.toml": "[paths]\ntools_root = '{w}/disk/people'\n",
    }, [
        ("rm -rf {w}/disk/people", REFUSED),
        ("rm -rf {w}/disk/people/*", REFUSED),
        ("rm -rf {w}/disk/people/pictures", REFUSED),
        ("rm -rf {w}/disk/people/pictures/2026", FREE),
        ("rm -rf {w}/disk/people/empty", FREE),
        ("rm -rf {w}/disk", REFUSED),
        ("rm -rf {w}/home/durable", REFUSED),
        ("rm -rf {w}/disk/durable", FREE),
    ]),
    ("a heading in double brackets names nothing", {
        "registry.local.toml": "[stores.held]\npath = '{w}/disk/two'\n[[repos]]\napp = '{w}/disk/free'\npath = '{w}/disk/three'\n",
    }, [("rm -rf {w}/disk/two", REFUSED), ("rm -rf {w}/disk/free", FREE), ("rm -rf {w}/disk/three", FREE)]),
    ("full names first, then repositories and other tables under headings", {
        "registry.local.toml": "\"paths.scratch_root\" = '{w}/disk/scratch'\n\"paths.protected_roots\" = [\n  '{w}/disk/people/*',\n]\n"
                               "\n[repos]\napp = '{w}/disk/code/app'  # set 2026-12-24T00:00:00Z\ntwo = \"{w}/disk/two\"\n"
                               "[engine]\ntarget = 'candidate'\nworking_repos.app = '{w}/disk/three'\npath = '{w}/disk/three'\n"
                               "[plugin.mirrors.x]\nsource_path = '{w}/disk/free'\nlive_path = '{w}/disk/named'\npath = '{w}/disk/one'\n",
    }, [
        ("rm -rf {w}/disk/people/pictures", REFUSED),
        ("rm -rf {w}/disk/code", REFUSED),
        ("rm -rf {w}/disk/two", REFUSED),
        ("rm -rf {w}/disk/scratch/job", FREE),
        ("rm -rf {w}/disk/three", FREE),
        ("rm -rf {w}/disk/free", FREE),
        ("rm -rf {w}/disk/named", FREE),
        ("rm -rf {w}/disk/one", FREE),
    ]),
    ("one protected root as a plain string", {
        "registry.local.toml": "\"paths.protected_roots\" = '{w}/disk/two'\n",
    }, [("rm -rf {w}/disk/two", REFUSED), ("rm -rf {w}/disk/two/sub", FREE), ("rm -rf {w}/disk/people", FREE)]),
    ("one protected root as a plain string with its first level", {
        "registry.local.toml": "\"paths.protected_roots\" = '{w}/disk/two\\*'\n",
    }, [("rm -rf {w}/disk/two", REFUSED), ("rm -rf {w}/disk/two/full", REFUSED), ("rm -rf {w}/disk/two/sub", FREE)]),
    ("other patterns add nothing, a bracket is no pattern", {
        "registry.local.toml": "\"paths.protected_roots\" = ['{w}/disk/fr*', '{w}/disk/*/two', '{w}/disk/tw?', "
                               "'{w}/disk/three/**', '{w}/disk/[x]', '/*']\n",
    }, [
        ("rm -rf {w}/disk/free", FREE),
        ("rm -rf {w}/disk/two", FREE),
        ("rm -rf {w}/disk/three", FREE),
        ("rm -rf {w}/disk", REFUSED),
    ]),
    ("an entry holds below every other root and wins over rebuildable", {
        "registry.local.toml": "\"paths.scratch_root\" = '{w}/disk/scratch'\n\"paths.build_root\" = '{w}/disk/builds'\n"
                               "\"stores.held.path\" = '{w}/disk/scratch/held'\n\"stores.held.rebuildable\" = true\n"
                               "\"stores.cache.path\" = '{w}/disk/again/cache'\n\"stores.cache.rebuildable\" = true\n"
                               "\"paths.protected_roots\" = ['{w}/disk/scratch/held', '{w}/disk/scratch/big/sealed/*',"
                               " '{w}/disk/builds/job', '{w}/disk/again/*']\n",
    }, [
        ("rm -rf {w}/disk/scratch/held", REFUSED),
        ("rm -rf {w}/disk/scratch/held/*", REFUSED),
        ("rm -rf {w}/disk/scratch/held/deep", FREE),
        ("rm -rf {w}/disk/scratch/big", REFUSED),
        ("rm -rf {w}/disk/scratch/big/sealed/one", REFUSED),
        ("rm -rf {w}/disk/scratch/big/sealed/one/deep", FREE),
        ("rm -rf {w}/disk/scratch/big/beside", FREE),
        ("rm -rf {w}/disk/scratch/job", FREE),
        ("rm -rf {w}/disk/builds/job", REFUSED),
        ("rm -rf {w}/disk/again", REFUSED),
        ("rm -rf {w}/disk/again/other", REFUSED),
        ("rm -rf {w}/disk/again/cache", FREE),
    ]),
    ("a rebuildable store on the first level of the durable root", {
        "registry.local.toml": "\"paths.durable_root\" = '{w}/disk/durable'\n"
                               "\"stores.kept.path\" = '{w}/disk/durable/kept'\n\"stores.kept.rebuildable\" = true\n"
                               "\"stores.more.path\" = '{w}/disk/durable/more'\n\"stores.more.rebuildable\" = true\n"
                               "\"stores.inner.path\" = '{w}/disk/durable/more/inner'\n",
    }, [("rm -rf {w}/disk/durable/kept", FREE), ("rm -rf {w}/disk/durable/more", REFUSED)]),
    ("links to the durable root and out of it", {
        "registry.local.toml": "\"paths.durable_root\" = '{w}/disk/durable'\n\"paths.scratch_root\" = '{w}/disk/scratch'\n",
    }, [
        ("rm -rf {w}/disk/durable/link", FREE),
        ("rm -rf {w}/disk/durable/link/", REFUSED),
        ("rm -rf {w}/alias", FREE),
        ("rm -rf {w}/alias/", REFUSED),
        ("rm -rf {w}/alias/*", REFUSED),
        ("rm -rf {w}/alias/kept", REFUSED),
        ("rm -rf {w}/alias/kept/deep", FREE),
        ("rm -rf {w}/disk/scratch/out", FREE),
        ("rm -rf {w}/disk/scratch/out/", REFUSED),
        ("rm -rf {w}/disk/scratch/out/kept/deep", FREE),
    ]),
    ("links: a root registered through one", {
        "registry.local.toml": "\"stores.linked.path\" = '{w}/byname'\n",
    }, [
        ("rm -rf {w}/disk/three", REFUSED),
        ("rm -rf {w}/disk/three/*", REFUSED),
        ("rm -rf {w}/disk/three/sub", FREE),
        ("rm -rf {w}/byname", FREE),
        ("rm -rf {w}/byname/", REFUSED),
        ("rm -rf {w}/disk/two", FREE),
    ]),
    ("a protected root that is not there", {
        "registry.local.toml": "\"paths.protected_roots\" = ['{w}/disk/free/gone', '{w}/disk/two']\n",
    }, [
        ("rm -rf {w}/disk/free", FREE),
        ("rm -rf {w}/disk/free/gone", FREE),
        ("rm -rf {w}/disk/two", REFUSED),
    ]),
    ("rebuildable on a later line", {
        "registry.local.toml": "\"stores.cache.path\" = '{w}/disk/again/cache'\n\"stores.kept.path\" = '{w}/disk/two'\n"
                               "\"stores.cache.rebuildable\" = true\n\"stores.kept.purpose\" = 'rebuildable = true'\n",
    }, [
        ("rm -rf {w}/disk/again/cache", FREE),
        ("rm -rf {w}/disk/again", FREE),
        ("rm -rf {w}/disk/two", REFUSED),
    ]),
    ("rebuildable in another file, as the registry writer spells it", {
        "registry.toml": "\"stores.cache.path\" = '{w}/disk/again/cache'\n",
        "registry.local.toml": "\"stores.cache.rebuildable\" = 'true'  # set 2026-12-24T00:00:00Z\n",
    }, [("rm -rf {w}/disk/again/cache", FREE)]),
    ("the later file takes rebuildable back", {
        "registry.toml": "\"stores.cache.path\" = '{w}/disk/again/cache'\n\"stores.cache.rebuildable\" = true\n",
        "registry.local.toml": "\"stores.cache.rebuildable\" = false\n",
    }, [("rm -rf {w}/disk/again/cache", REFUSED)]),
    ("a rebuildable store inside a kept one", {
        "registry.local.toml": "\"stores.all.path\" = '{w}/disk/again'\n\"stores.cache.path\" = '{w}/disk/again/cache'\n"
                               "\"stores.cache.rebuildable\" = true\n",
    }, [("rm -rf {w}/disk/again", REFUSED), ("rm -rf {w}/disk/again/cache", FREE)]),
]

#: A `find` that deletes, asked with the registry of the first case: what is in its start folder is judged like the
#: contents of a recursive delete; a test on the name lifts the refusal.
FIND_ROWS: List[Row] = [
    ("find {w}/disk/code/app -delete", REFUSED),
    ("find {w}/disk/code/app -name '*.pyc' -delete", FREE),
    ("cd {w}/disk/code/app && find . -name '*.pyc' -delete", FREE),
    ("cd {w}/disk/code/app && find . -delete", REFUSED),
    ("find {w}/disk/code/app/sub -delete", FREE),
    ("find {w}/disk/code/app/.git -delete", REFUSED),
    ("find {w}/disk/durable -delete", REFUSED),
    ("find {w}/disk/durable -name x -delete", FREE),
    ("find {w}/disk/durable/kept -delete", REFUSED),
    ("find {w}/disk/durable/kept -name x -delete", FREE),
    ("find {w}/disk/durable/kept/deep -delete", FREE),
    ("find {w}/disk/people -exec rm -rf {} +", REFUSED),
    ("find {w}/disk/people -type f", FREE),
]

#: Asked with `{w}/disk` mounted a second time at `{w}/second` and the registry of the first and fourth case (Linux).
MOUNT_ROWS: List[Tuple[str, Row]] = [
    ("all kinds of roots", ("rm -rf {w}/second/durable", REFUSED)),
    ("all kinds of roots", ("rm -rf {w}/second/durable/*", REFUSED)),
    ("all kinds of roots", ("rm -rf {w}/second/durable/kept", REFUSED)),
    ("all kinds of roots", ("rm -rf {w}/second/durable/kept/deep", FREE)),
    ("all kinds of roots", ("rm -rf {w}/second/people", REFUSED)),
    ("all kinds of roots", ("rm -rf {w}/second/people/pictures", FREE)),
    ("a list on one line", ("rm -rf {w}/second/people", REFUSED)),
    ("a list on one line", ("rm -rf {w}/second/people/pictures", REFUSED)),
    ("a list on one line", ("rm -rf {w}/second/people/pictures/2026", FREE)),
]
