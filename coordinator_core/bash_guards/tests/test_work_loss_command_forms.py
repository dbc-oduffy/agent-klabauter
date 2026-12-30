"""Which git command forms the engine's guards refuse in a repository with a changed, load-bearing file.

`ROWS` is plain data, command text and expected answer, for a table shared with the launcher. Commands are question
text; nothing runs them."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Dict

import pytest

from coordinator_core import request_cwd
from coordinator_core.testing import git_setup
from coordinator_core.bash_guards import dispatch_checks as dc
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

REFUSED, ALLOWED = "refused", "allowed"

ROWS = [
    ("git switch -f main", REFUSED),
    ("git switch --force main", REFUSED),
    ("git switch --discard-changes main", REFUSED),
    ("git switch --discard main", REFUSED),
    ("git switch -q --discard-changes -", REFUSED),
    ("git switch main", ALLOWED),
    ("git switch --detach main", ALLOWED),
    ("git switch -c discard-changes", ALLOWED),
    ("git checkout -f main", REFUSED),
    ("git checkout -f -- notes.md", ALLOWED),
    ("git checkout .", REFUSED),
    ("git checkout -- .", REFUSED),
    ("git restore .", REFUSED),
    ("git restore --staged .", ALLOWED),
    ("git restore --staged --worktree .", REFUSED),
    ("git reset --hard", REFUSED),
    ("c=$(git reset --hard)", REFUSED),
    ("c=$(git reset --hard $(git rev-parse HEAD~1))", REFUSED),
    ("c=$(git reset HEAD~1); echo $c", REFUSED),
    ("c=$(/usr/lib/git-core/git-reset --hard $(git rev-parse HEAD~1))", REFUSED),
    ("git reset --hard $(git log -1 --format=%h -- git-reset-notes.md)", REFUSED),
    ("c=$(git log -1 -- '*git-reset-notes.md'); git show $c", ALLOWED),
    ("c=$(git log -1 --format=%h -- docs/git-reset.md); git show $c", ALLOWED),
    ("git log -1 -- docs/git-reset-notes.md", ALLOWED),
    ("echo \"$(git switch --discard-changes main)\"", REFUSED),
    ("echo `git reset --hard`", REFUSED),
    ("git log $(git reset --hard $(git rev-parse HEAD~1))", REFUSED),
    ("echo '$(git reset --hard)'", ALLOWED),
    ("echo 'never run `git checkout .` here'", ALLOWED),
    ("b=$(git rev-parse HEAD) && git show $b", ALLOWED),
    ("git commit -F - <<'EOF'\nnever run `git reset --hard` or $(git checkout .)\nEOF", ALLOWED),
    ("git commit -F - <<\\EOF\nnever run `git reset --hard`\nEOF", ALLOWED),
    ("echo \"never \\`git reset --hard\\` or \\$(git reset --hard)\"", ALLOWED),
    ("echo $((1 + 2)); n=$(( (3) * 2 ))", ALLOWED),
    ("echo $(git reset --hard", ALLOWED),
    ("echo \"now `git reset --hard`\"", REFUSED),
    ("cat <<EOF\nnow $(git reset --hard)\nEOF", REFUSED),
    ("cat <<EOF\nnow '`git reset --hard`'\nEOF", REFUSED),
    ("cat <<EOF\nnever \\$(git reset --hard) or \\`git reset --hard\\`\nEOF", ALLOWED),
    ("bash <<'EOF'\necho $(git reset --hard)\nEOF", REFUSED),
    ("cat <<'EOF' > n.md\nnever `git reset --hard`\nEOF\necho $(git reset --hard)", REFUSED),
    ("echo $(echo \"$(git reset --hard)\")", REFUSED),
]

#: (folder the session stands in, command, answer). Only `repo` holds a change; {other} is the folder not stood in.
FOLDER_ROWS = [
    ("clean", "git checkout -f main", ALLOWED),
    ("repo", "x=$(cd {other} && pwd); git checkout -f main", REFUSED),
    ("clean", "x=$(cd {other} && pwd); git checkout -f main", ALLOWED),
    ("clean", "x=$(cd {other} && git checkout -f main)", REFUSED),
    ("repo", "x=$(cd {other} && git checkout -f main)", ALLOWED),
    ("clean", "cd {other} && x=$(git checkout -f main)", REFUSED),
    ("repo", "cd {other} && x=$(git checkout -f main)", ALLOWED),
]


def _repository(root: Path) -> Path:
    note = root / "state" / "handoffs" / "h.md"
    note.parent.mkdir(parents=True)
    note.write_text("base\n", encoding="utf-8")
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "one"], ["add", "-A"], ["commit", "-qm", "two"]):
        git_setup.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
                       cwd=root, check=True, capture_output=True, **no_console_creationflags())
    return root


@pytest.fixture(scope="module")
def folders(tmp_path_factory: pytest.TempPathFactory) -> Dict[str, Path]:
    base = tmp_path_factory.mktemp("forms")
    made = {name: _repository(base / name) for name in ("repo", "clean")}
    (made["repo"] / "state" / "handoffs" / "h.md").write_text("changed\n", encoding="utf-8")
    return made


def _answer(command: str, cwd: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    for name in ("COORDINATOR_ALLOW_ORPHAN", "COORDINATOR_OVERRIDE_GIT_REVERT"):
        monkeypatch.delenv(name, raising=False)
    payload = {"cwd": str(cwd), "tool_name": "Bash"}
    with request_cwd.bind(str(cwd)):
        refused = dc.check_destructive_git_orphan(command, "asker", payload) or dc.check_destructive_git_revert(
            command, "asker", payload
        )
    return REFUSED if refused else ALLOWED


@pytest.mark.parametrize("command, expected", ROWS, ids=[command for command, _ in ROWS])
def test_the_form_gets_its_answer(
    folders: Dict[str, Path], monkeypatch: pytest.MonkeyPatch, command: str, expected: str
) -> None:
    assert _answer(command, folders["repo"], monkeypatch) == expected


@pytest.mark.parametrize("stands_in, command, expected", FOLDER_ROWS)
def test_a_cd_holds_only_where_the_shell_keeps_it(
    folders: Dict[str, Path], monkeypatch: pytest.MonkeyPatch, stands_in: str, command: str, expected: str
) -> None:
    other = folders["clean" if stands_in == "repo" else "repo"].as_posix()
    assert _answer(command.replace("{other}", other), folders[stands_in], monkeypatch) == expected
