"""`git pull --ff-only` in another repo's checkout passes `bump-foreign-repo-write` only on the
terms of DR-608's fast-forward exception. Commands are question text; none is run.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core import machine_profile
from coordinator_core.bash_guards import bump_foreign_repo_write as bump
from coordinator_core.bash_guards.tests.test_bump_foreign_repo_write import (
    _git,
    _posix,
    _repo_template,  # noqa: F401 -- module-scoped autouse fixture `repos` copies from
    _reset_git_root_cache,  # noqa: F401 -- autouse fixture reused
    _set_anchor,
    repos,  # noqa: F401 -- reused fixture
)
from coordinator_core.bash_guards.tests.test_bump_outside_repo_write import (
    _clean_bump_env,  # noqa: F401 -- reused fixture
)
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.testing.home_sandbox import sandbox_home

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SID = "sess-ff-pull"

UPSTREAM = (
    '[remote "origin"]\n\turl = https://example.invalid/r.git\n'
    '[branch "candidate"]\n\tremote = origin\n\tmerge = refs/heads/candidate\n'
)


@pytest.fixture(autouse=True)
def _resolvable_home(_clean_bump_env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sandbox_home(monkeypatch, tmp_path / "sandbox-home")


@pytest.fixture()
def checkout(repos, monkeypatch: pytest.MonkeyPatch) -> dict:  # noqa: F811
    _set_anchor(monkeypatch, repos, SID)
    monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_FEATURE_OUT_OF_REPO_WRITE_BLOCK", "on")
    machine_profile.reset_cache()
    monkeypatch.setattr(bump, "target_is_publish_destination", lambda *_a, **_k: False)
    git_dir = repos["foreign"] / ".git"
    (git_dir / "HEAD").write_text("ref: refs/heads/candidate\n", encoding="utf-8")
    _append(git_dir / "config", UPSTREAM)
    return repos


def _append(path: Path, text: str) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _ask(repos, template: str) -> "dict | None":  # noqa: F811
    cmd = template.format(m=_posix(repos["foreign"]))
    return envelope_of(bump.check_bump_foreign_repo_write(cmd, SID, str(repos["anchor"]), {}))


def _reason(result) -> str:
    assert result is not None
    out = result["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    return out["permissionDecisionReason"]


@pytest.mark.parametrize(
    "template",
    [
        "git -C {m} pull --ff-only",
        "git -C {m} pull --ff-only origin",
        "git -C {m} pull --ff-only origin candidate",
        "git -C {m} pull -q --ff-only --progress 2>&1 | tail -2",
        "git -C {m} pull -v --ff-only >/dev/null",
        "git -C '{m}' pull --ff-only 2>&1 | head -n 3",
        'cd "{m}" && git pull --ff-only origin candidate',
        "cd {m} && git pull --ff-only",
    ],
)
def test_ff_only_pull_of_the_configured_upstream_is_allowed(checkout, template) -> None:
    assert _ask(checkout, template) is None


@pytest.mark.parametrize("staged", [False, True])
def test_dirty_or_staged_checkout_is_allowed(checkout, staged) -> None:
    (checkout["foreign"] / "README.md").write_text("changed\n", encoding="utf-8")
    if staged:
        _git(str(checkout["foreign"]), "add", "README.md")

    assert _ask(checkout, "git -C {m} pull --ff-only") is None


@pytest.mark.parametrize(
    "template, phrase",
    [
        ("git -C {m} pull --ff-only upstream", "remote other than"),
        ("git -C {m} pull --ff-only origin main", "branch other than"),
        ("git -C {m} pull --ff-only origin candidate main", "branch other than"),
        ("git -C {m} pull --ff-only --no-edit", "option other than"),
        ("git -C {m} pull --ff-only --recurse-submodules", "option other than"),
        ("git -C {m} pull --ff-only > out.txt", "more than one plain"),
        ("git -c merge.autoStash=true -C {m} pull --ff-only", "other than -C"),
        ("GIT_SSH_COMMAND=x git -C {m} pull --ff-only", "more than one plain"),
        ("export GIT_CONFIG_COUNT=1 && git -C {m} pull --ff-only", "more than one plain"),
        ("git -C {m} pull --ff-only origin $(echo main)", "more than one plain"),
        ("git -C {m} pull --ff-only $(echo --autostash)", "more than one plain"),
        ("git -C {m} pull --ff-only origin `echo main`", "more than one plain"),
        ('git -C {m} pull --ff-only origin "$BRANCH"', "more than one plain"),
        ("git config --file {m}/.git/config remote.origin.url x && git -C {m} pull --ff-only", "more than one plain"),
        ("git -C {m} pull --ff-only # x\ngit -C {m} reset --hard HEAD", "more than one plain"),
        ("git -C {m} pull --ff-only # x", "more than one plain"),
        ("git -C {m} pull --ff-only; echo done", "more than one plain"),
        ("git -C {m} pull --ff-only | tee out.txt", "more than one plain"),
        ("git --git-dir={m}/.git pull --ff-only", "other than -C"),
        ("env GIT_TRACE=1 git -C {m} pull --ff-only", "more than one plain"),
    ],
)
def test_command_conditions_keep_the_refusal_and_name_the_failure(checkout, template, phrase) -> None:
    assert phrase in _reason(_ask(checkout, template))


@pytest.mark.parametrize(
    "template",
    [
        "git -C {m} pull",
        "git -C {m} pull origin candidate",
        "git -C {m} pull --rebase",
        "git -C {m} pull --ff-only https://example.invalid/r.git",
        "git -C {m} reset --hard HEAD",
        "git -C {m} checkout other",
        "git -C {m} push origin candidate",
        "git -C {m} merge --ff-only origin/candidate",
    ],
)
def test_other_writes_stay_refused_without_the_phrase(checkout, template) -> None:
    assert "exempt fast-forward" not in _reason(_ask(checkout, template))


@pytest.mark.parametrize(
    "later", ["git -C {m} reset --hard HEAD", "git -C {m} push origin candidate", "git -C {m} pull --rebase"]
)
def test_a_write_after_an_allowed_pull_stays_refused(checkout, later) -> None:
    assert _reason(_ask(checkout, "git -C {m} pull --ff-only && " + later))


def test_a_worktree_config_keeps_the_refusal(checkout) -> None:
    (checkout["foreign"] / ".git" / "config.worktree").write_text("[merge]\n\tautoStash = true\n", encoding="utf-8")

    assert "merge.autoStash" in _reason(_ask(checkout, "git -C {m} pull --ff-only"))


@pytest.mark.parametrize(
    "extra, phrase",
    [
        ("[submodule]\n\trecurse = true\n", "submodule.recurse"),
        ("[submodule]\n\trecurse\n", "submodule.recurse"),
        ("[merge]\n\tautoStash = true\n", "merge.autoStash"),
        ("[include]\n\tpath = other\n", "could not be read"),
        ("[merge] autostash = true\n", "could not be read"),
        ('[branch "candidate"]\n\tmerge = refs/heads/other\n', "no configured remote"),
        ('[branch "candidate"]\n\tremote = .\n', "no configured remote"),
    ],
)
def test_checkout_config_keeps_the_refusal(checkout, extra, phrase) -> None:
    _append(checkout["foreign"] / ".git" / "config", extra)

    assert phrase in _reason(_ask(checkout, "git -C {m} pull --ff-only"))


@pytest.mark.parametrize(
    "head, phrase",
    [
        ("0" * 40 + "\n", "not on a branch"),
        ("ref: refs/heads/untracked\n", "no configured remote"),
        ("", "could not be read"),
    ],
)
def test_head_without_a_configured_upstream_keeps_the_refusal(checkout, head, phrase) -> None:
    (checkout["foreign"] / ".git" / "HEAD").write_text(head, encoding="utf-8")

    assert phrase in _reason(_ask(checkout, "git -C {m} pull --ff-only"))


def test_linked_worktree_reads_its_own_head_and_the_shared_config(checkout, tmp_path: Path) -> None:
    foreign = checkout["foreign"]
    tree = tmp_path / "linked"
    private = foreign / ".git" / "worktrees" / "linked"
    private.mkdir(parents=True)
    tree.mkdir()
    (tree / ".git").write_text(f"gitdir: {_posix(private)}\n", encoding="utf-8")
    (private / "commondir").write_text("../..\n", encoding="utf-8")
    (private / "gitdir").write_text(f"{_posix(tree / '.git')}\n", encoding="utf-8")
    (private / "HEAD").write_text("ref: refs/heads/candidate\n", encoding="utf-8")
    (foreign / ".git" / "HEAD").write_text("ref: refs/heads/untracked\n", encoding="utf-8")

    assert _ask(checkout, f"git -C {_posix(tree)} pull --ff-only") is None
