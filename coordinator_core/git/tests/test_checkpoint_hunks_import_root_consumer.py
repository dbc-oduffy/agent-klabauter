"""The withheld-consumer closure holds a consumer that imports a withheld producer under a sub-root of its repo path (the 7eea5e891a shape)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import checkpoint_hunks
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

PRODUCER = "coordinator/bin/lib/claude_author_control/relay_windows.py"
CONSUMER = "coordinator/bin/_unimatrix/conpty_bar.py"
TEST = "coordinator/bin/_unimatrix/tests/test_conpty_bar.py"

PRODUCER_HEAD = "class ConPtyRelay:\n    def __init__(self, cmd):\n        self.cmd = cmd\n"
PRODUCER_LIVE = (
    "class ConPtyRelay:\n    def __init__(self, cmd, reserve_rows=0):\n        self.cmd = cmd\n"
)
CONSUMER_SRC = (
    "def launch(cmd):\n"
    "    from claude_author_control import relay_windows as rw\n"
    "    return rw.ConPtyRelay(cmd, reserve_rows=1)\n"
)
TEST_SRC = "from claude_author_control import relay_windows\n\n\ndef test_x():\n    assert relay_windows\n"


def _git(args, cwd: Path) -> None:
    git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    )


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    for rel, body in ((PRODUCER, PRODUCER_HEAD), (CONSUMER, "def launch(cmd):\n    return cmd\n")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(body, encoding="utf-8")
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    (root / PRODUCER).write_text(PRODUCER_LIVE, encoding="utf-8")
    (root / CONSUMER).write_text(CONSUMER_SRC, encoding="utf-8")
    (root / TEST).parent.mkdir(parents=True, exist_ok=True)
    (root / TEST).write_text(TEST_SRC, encoding="utf-8")
    return root


def test_consumer_under_sub_root_import_is_held_for_new_constructor_keyword(repo):
    got = checkpoint_hunks.consumers_of_withheld_definitions(repo, [CONSUMER], [PRODUCER])
    assert CONSUMER in got
    assert "reserve_rows" in got[CONSUMER]
    assert PRODUCER in got[CONSUMER]


def test_consumer_not_using_the_new_keyword_is_not_held(repo):
    (repo / CONSUMER).write_text(
        "def launch(cmd):\n    from claude_author_control import relay_windows as rw\n"
        "    return rw.ConPtyRelay(cmd)\n",
        encoding="utf-8",
    )
    assert checkpoint_hunks.consumers_of_withheld_definitions(repo, [CONSUMER], [PRODUCER]) == {}


def test_consumer_of_an_unrelated_module_is_not_held(repo):
    (repo / CONSUMER).write_text(
        "def launch(cmd):\n    from other_pkg import relay as rw\n    return rw.ConPtyRelay(cmd, reserve_rows=1)\n",
        encoding="utf-8",
    )
    assert checkpoint_hunks.consumers_of_withheld_definitions(repo, [CONSUMER], [PRODUCER]) == {}


def test_test_importing_producer_under_sub_root_is_withheld(repo):
    got = checkpoint_hunks.tests_exercising_withheld_code(repo, [TEST], [PRODUCER])
    assert TEST in got
    assert PRODUCER in got[TEST]


def test_module_candidates_are_every_suffix_of_two_or_more_parts():
    assert checkpoint_hunks._module_candidates("a/b/c/d.py") == ["a.b.c.d", "b.c.d", "c.d"]
    assert checkpoint_hunks._module_candidates("a/b/__init__.py") == ["a.b"]
    assert checkpoint_hunks._module_candidates("solo.py") == ["solo"]


def _blob(repo: Path, body: str) -> str:
    return subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=str(repo), input=body, capture_output=True, text=True,
        check=True, **no_console_creationflags(),
    ).stdout.strip()


def test_test_naming_a_definition_only_the_withheld_hunk_of_a_landing_path_carries_is_withheld(repo):
    landed = _blob(repo, PRODUCER_HEAD + "\n\ndef own_fn():\n    return 1\n")
    (repo / PRODUCER).write_text(PRODUCER_HEAD + "\n\ndef own_fn():\n    return 1\n\n\nclass Foreign:\n    pass\n", encoding="utf-8")
    (repo / TEST).write_text(
        "from claude_author_control.relay_windows import Foreign\n\n\ndef test_x():\n    assert Foreign\n",
        encoding="utf-8",
    )
    got = checkpoint_hunks.tests_exercising_withheld_code(repo, [PRODUCER, TEST], [], {PRODUCER: landed})
    assert TEST in got
    assert "Foreign" in got[TEST]


def test_test_naming_only_the_landing_hunks_definition_is_not_withheld(repo):
    landed = _blob(repo, PRODUCER_HEAD + "\n\ndef own_fn():\n    return 1\n")
    (repo / PRODUCER).write_text(PRODUCER_HEAD + "\n\ndef own_fn():\n    return 1\n\n\nclass Foreign:\n    pass\n", encoding="utf-8")
    (repo / TEST).write_text(
        "from claude_author_control.relay_windows import own_fn\n\n\ndef test_x():\n    assert own_fn()\n",
        encoding="utf-8",
    )
    assert checkpoint_hunks.tests_exercising_withheld_code(repo, [PRODUCER, TEST], [], {PRODUCER: landed}) == {}


def test_consumer_of_a_different_package_sharing_only_the_bare_module_name_is_not_held(repo):
    (repo / CONSUMER).write_text(
        "def launch(cmd):\n    from other_root.relay_windows import ConPtyRelay\n"
        "    return ConPtyRelay(cmd, reserve_rows=1)\n",
        encoding="utf-8",
    )
    # A one-part tail is never a candidate; only a 2+ part dotted suffix of the repo path holds.
    assert checkpoint_hunks.consumers_of_withheld_definitions(repo, [CONSUMER], [PRODUCER]) == {}


def test_consumer_of_an_unparsed_withheld_producer_is_held_naming_it(repo):
    (repo / PRODUCER).write_text("class ConPtyRelay(:\n", encoding="utf-8")
    got = checkpoint_hunks.consumers_of_withheld_definitions(repo, [CONSUMER], [PRODUCER])
    assert CONSUMER in got
    assert "does not parse" in got[CONSUMER]
    assert PRODUCER in got[CONSUMER]


def test_non_importing_path_is_not_held_by_an_unparsed_withheld_producer(repo):
    (repo / PRODUCER).write_text("class ConPtyRelay(:\n", encoding="utf-8")
    (repo / CONSUMER).write_text("def launch(cmd):\n    return cmd\n", encoding="utf-8")
    assert checkpoint_hunks.consumers_of_withheld_definitions(repo, [CONSUMER], [PRODUCER]) == {}
