"""bump_foreign_repo_write lets the publishing session run `merge --ff-only` on the
registry checkout its `publish-mirror:` row publishes into; every other git write
there, every other repo and every non-publisher session stays refused. Everything lives under tmp_path.
"""

from __future__ import annotations

import pytest

from coordinator_core.bash_guards.tests.test_bump_foreign_repo_write import (
    _init_repo,
    _posix,
    _commit_advisory_off,  # noqa: F401 -- autouse fixture reused
    _repo_template,  # noqa: F401 -- module-scoped autouse fixture reused
    _reset_git_root_cache,  # noqa: F401 -- autouse fixture reused
    repos,  # noqa: F401 -- reused fixture
)
from coordinator_core.bash_guards.tests.test_bump_foreign_repo_write_publisher_own_tree import (
    _row,
    _run,
    _setup,
)
from coordinator_core.bash_guards.tests.test_bump_outside_repo_write import (
    _clean_bump_env,  # noqa: F401 -- reused fixture
)
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

MIRROR_ROW = [_row("klabauter-top", "publish-mirror:agent_klabauter")]

UPDATE_COMMANDS = [
    "git -C {m} merge --ff-only origin/candidate",
]

OTHER_WRITES = [
    "git -C {m} restore .",
    "git -C {m} rm stray_engine_file.py",
    "git -C {m} clean -fd",
    "git -C {m} commit --allow-empty -m x",
    "git -C {m} reset --hard HEAD",
    "git -C {m} checkout other-branch",
    "git -C {m} merge origin/candidate",
    "echo x > {m}/foo.py",
]


def _denied(result) -> bool:
    return result is not None and result["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("template", UPDATE_COMMANDS)
def test_publisher_update_verb_on_registered_live_checkout_is_allowed(
    repos, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, template  # noqa: F811
) -> None:
    _setup(monkeypatch, tmp_path, repos, rows=MIRROR_ROW)

    assert _run(repos, template.format(m=_posix(repos["foreign"]))) is None


@pytest.mark.parametrize("template", OTHER_WRITES)
def test_publisher_other_writes_on_live_checkout_stay_denied(
    repos, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, template  # noqa: F811
) -> None:
    _setup(monkeypatch, tmp_path, repos, rows=MIRROR_ROW)

    assert _denied(_run(repos, template.format(m=_posix(repos["foreign"]))))


@pytest.mark.parametrize("template", UPDATE_COMMANDS)
def test_non_publisher_session_update_verb_is_denied(
    repos, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, template  # noqa: F811
) -> None:
    _setup(monkeypatch, tmp_path, repos, rows=MIRROR_ROW, portable=False)

    assert _denied(_run(repos, template.format(m=_posix(repos["foreign"]))))


@pytest.mark.parametrize("template", UPDATE_COMMANDS)
def test_update_verb_on_a_repo_that_is_no_rows_destination_is_denied(
    repos, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, template  # noqa: F811
) -> None:
    other = _init_repo(tmp_path, "elsewhere")
    _setup(monkeypatch, tmp_path, repos, rows=MIRROR_ROW, mirror_root=other)

    assert _denied(_run(repos, template.format(m=_posix(repos["foreign"]))))


def test_row_whose_source_is_another_repo_does_not_admit_the_update(
    repos, monkeypatch: pytest.MonkeyPatch, tmp_path: Path  # noqa: F811
) -> None:
    rows = [_row("klabauter-top", "publish-mirror:agent_klabauter", source="plugin-source:other/bin")]
    _setup(monkeypatch, tmp_path, repos, rows=rows)

    assert _denied(_run(repos, f"git -C {_posix(repos['foreign'])} merge --ff-only origin/candidate"))


def test_live_checkout_update_does_not_widen_apply_carve_out_scope(
    repos, monkeypatch: pytest.MonkeyPatch, tmp_path: Path  # noqa: F811
) -> None:
    """`git apply` into the live checkout is still the existing publisher carve-out only:
    a mirror row alone (no repo: row) does not make the live checkout an apply destination."""
    _setup(monkeypatch, tmp_path, repos, rows=MIRROR_ROW)

    assert _denied(_run(repos, f"git -C {_posix(repos['foreign'])} apply patch.diff"))
