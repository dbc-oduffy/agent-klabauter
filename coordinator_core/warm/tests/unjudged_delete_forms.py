"""What the engine and the launcher both answer about a recursive delete that got no verdict in time.

`{repo}` is a repository in no scratch or temp folder, `{out}` a folder in the temp folder. The second value is the target
the refusal names, as typed, or None. Question text; nothing runs it."""

from __future__ import annotations

from typing import List, Optional, Tuple

#: Made below `{out}`.
FOLDERS: List[str] = ["one/deep", "two", "clone/.git/objects", "clone/src"]

ROWS: List[Tuple[str, str, Optional[str]]] = [
    ("Bash", "rm -rf {repo}/coordinator_core/warm", "{repo}/coordinator_core/warm"),
    ("Bash", "rm -r {repo}/coordinator_core/warm/", "{repo}/coordinator_core/warm/"),
    ("Bash", "rm -rf {repo}/coordinator_core/warm/*", "{repo}/coordinator_core/warm/*"),
    ("Bash", "rm -rf {repo}/pyproject.toml", "{repo}/pyproject.toml"),
    ("Bash", "cd {repo} && rm -rf coordinator_core/warm", "coordinator_core/warm"),
    ("Bash", "ls; bash -c 'rm -rf {repo}/coordinator_core/warm'", "{repo}/coordinator_core/warm"),
    ("Bash", "rm -rf {out}/one {repo}/not-there {repo}/coordinator_core/warm", "{repo}/coordinator_core/warm"),
    ("Bash", "rm -rf $DIR {repo}/coordinator_core/warm", "{repo}/coordinator_core/warm"),
    ("PowerShell", "Remove-Item -Recurse -Force {repo}/coordinator_core/warm", "{repo}/coordinator_core/warm"),
    ("PowerShell", "rd /s /q {repo}/coordinator_core/warm", "{repo}/coordinator_core/warm"),
    ("Bash", "rm -rf {out}/one {out}/two", None),
    ("Bash", "rm -rf {out}/clone/src", None),
    ("Bash", "rm -rf {repo}/not-there", None),
    ("Bash", "rm -rf {repo}/scratch/x", None),
    ("Bash", "rm -rf {repo}/tmp", None),
    ("Bash", "rm -f {repo}/pyproject.toml", None),
    ("Bash", "rm {repo}/pyproject.toml", None),
    ("Bash", "rm -rf $DIR", None),
    ("Bash", 'rm -rf "$DIR"/coordinator_core', None),
    ("Bash", "rm -rf {repo}/coordinator_*", None),
    ("Bash", "echo 'rm -rf {repo}/coordinator_core/warm'", None),
    ("Bash", "git commit -F - <<'EOF'\nrm -rf {repo}/coordinator_core/warm\nEOF", None),
    ("PowerShell", "Remove-Item {repo}/pyproject.toml", None),
]

#: A world of its own below `{w}`, outside every scratch and temp folder. `wt/.git` is a file, as in a linked worktree.
WORLD_FOLDERS: List[str] = [
    "repo/.git", "repo/src/sub", "repo/node_modules/a", "repo/build", "repo/dist", "repo/.venv", "repo/__pycache__",
    "repo/scratch/x", "repo/tmp/x", "wt/src", "bare.git/objects", "bare.git/refs", "holder/inner/.git", "holder/inner/src",
    "hollow/inner/.git", "builds/job/inner/.git", "builds/job/inner/src",
    "plain/a",
]
WORLD_FILES: List[str] = ["repo/f", "wt/.git", "holder/inner/.git/HEAD", "builds/job/inner/.git/HEAD", "bare.git/HEAD", "bare.git/config", "plain/a/f"]
WORLD_LINKS: List[Tuple[str, str]] = [("plain/torepo", "repo"), ("plain/tosrc", "repo/src"), ("repo/outlink", "plain/a")]

#: `{w}/builds` is the registered build root: a folder in it that holds a repository is free, as when the guard answers.
WORLD_ROWS: List[Tuple[str, str, bool]] = [
    ("rm -rf {w}/repo", "plain", True),
    ("rm -rf {w}/repo/src", "plain", True),
    ("rm -rf {w}/repo/node_modules", "plain", True),
    ("rm -rf {w}/repo/.venv", "plain", True),
    ("rm -rf build dist node_modules", "repo", True),
    ("rm -rf ./build/*", "repo", True),
    ("rm -r src/sub", "repo", True),
    ("npm run clean && rm -rf dist", "repo", True),
    ("rm -rf {w}/wt", "plain", True),
    ("rm -rf {w}/wt/src", "plain", True),
    ("rm -rf {w}/holder/inner/src", "plain", True),
    ("rm -rf {w}/holder", "plain", True),
    ("rm -rf {w}/holder/", "plain", True),
    ("rm -rf {w}/holder/*", "plain", True),
    ("rm -rf {w}/bare.git", "plain", True),
    ("rm -rf {w}/bare.git/objects", "plain", True),
    ("rm -rf {w}/bare.git/*", "plain", True),
    ("rm -rf {w}/hollow", "plain", False),
    ("rm -rf {w}/builds/job", "plain", False),
    ("rm -rf {w}/builds/job/inner/src", "plain", True),
    ("rm -rf {w}/builds/job/inner", "plain", True),
    ("rm -rf {w}/repo/__pycache__", "plain", False),
    ("rm -rf {w}/repo/scratch/x", "plain", False),
    ("rm -rf {w}/repo/tmp/x", "plain", False),
    ("rm -rf {w}/plain/a", "plain", False),
    ("rm -rf ../plain/a", "repo", False),
    ("find . -name '*.pyc' -delete", "repo", False),
]
WORLD_LINK_ROWS: List[Tuple[str, str, bool]] = [
    ("rm -rf {w}/plain/torepo", "plain", False),
    ("rm -rf {w}/plain/torepo/", "plain", True),
    ("rm -rf {w}/plain/torepo/*", "plain", True),
    ("rm -rf {w}/plain/torepo/src", "plain", True),
    ("rm -rf {w}/plain/tosrc", "plain", False),
    ("rm -rf {w}/plain/tosrc/sub", "plain", True),
    ("rm -rf {w}/repo/outlink", "plain", False),
    ("rm -rf {w}/repo/outlink/", "plain", False),
    ("rm -rf {w}/repo/outlink/*", "plain", False),
]
