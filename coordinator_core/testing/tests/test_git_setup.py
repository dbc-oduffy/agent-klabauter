"""git_setup's in-process lane matches real git, spawns nothing, and refuses the engine checkout."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from coordinator_core.testing import git_setup, git_template

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_DATES = {
    "GIT_AUTHOR_NAME": "a",
    "GIT_AUTHOR_EMAIL": "a@x.test",
    "GIT_COMMITTER_NAME": "c",
    "GIT_COMMITTER_EMAIL": "c@x.test",
    "GIT_AUTHOR_DATE": "1700000000 +0100",
    "GIT_COMMITTER_DATE": "1700000001 -0230",
}

_SEQUENCES = {
    "init_add_commit": [
        ["init", "-q", "-b", "main"],
        ["config", "user.name", "t"],
        ["config", "commit.gpgsign", "false"],
        ["write", "a.txt", "one\n"],
        ["write", "d/b.txt", "two\n"],
        ["write", "d.txt", "sorts before d/\n"],
        ["add", "."],
        ["commit", "-q", "-m", "first  \n\n\nbody\n"],
    ],
    "history_and_refs": [
        ["init", "-q", "--initial-branch=trunk"],
        ["commit", "-q", "--allow-empty", "-m", "root"],
        ["write", "a.txt", "one\n"],
        ["write", "gone.txt", "x\n"],
        ["add", "a.txt", "gone.txt"],
        ["commit", "-m", "two"],
        ["remove", "gone.txt"],
        ["write", "a.txt", "changed\n"],
        ["commit", "-q", "-a", "-m", "three"],
        ["write", "new/n.txt", "n\n"],
        ["add", "-A"],
        ["commit", "-qm", "four"],
        ["branch", "side"],
        ["checkout", "-b", "topic"],
        ["remote", "add", "origin", "../elsewhere"],
        ["symbolic-ref", "HEAD", "refs/heads/side"],
    ],
}


def _play(root: Path, steps: list[list[str]], runner) -> None:
    root.mkdir()
    env = {**os.environ, **_DATES}
    for step in steps:
        if step[0] == "write":
            target = root / step[1]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(step[2].encode())
        elif step[0] == "remove":
            (root / step[1]).unlink()
        else:
            runner(["git", *step], cwd=root, env=env, capture_output=True, check=True)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


def _snapshot(root: Path) -> dict:
    refs = _git(root, "for-each-ref", "--format=%(refname) %(objectname)")
    head = _git(root, "symbolic-ref", "HEAD")
    reflog = root / ".git" / "logs" / "HEAD"
    messages = [line.partition("\t")[2] for line in reflog.read_text().splitlines()]
    return {
        "refs": refs,
        "head": head,
        "log": _git(root, "log", "--all", "--format=%H %T %P %B"),
        "index": _git(root, "ls-files", "--stage"),
        "status": _git(root, "status", "--porcelain"),
        "reflog": messages,
    }


@pytest.fixture
def modelled_only(monkeypatch):
    """Fail when the seam hands a command to real git; the template is built first."""
    git_template.template_for()
    monkeypatch.delenv("AGENT_KLABAUTER_GIT_SETUP_REAL", raising=False)

    def refuse(*args, **kwargs):
        raise AssertionError(f"spawned: {args}")

    class _Armed:
        def __enter__(self):
            monkeypatch.setattr(subprocess, "Popen", refuse)

        def __exit__(self, *exc):
            monkeypatch.undo()

    return _Armed()


@pytest.mark.parametrize("name", sorted(_SEQUENCES))
def test_seam_matches_real_git(tmp_path, modelled_only, name):
    real, seam = tmp_path / "real", tmp_path / "seam"
    _play(real, _SEQUENCES[name], subprocess.run)
    with modelled_only:
        _play(seam, _SEQUENCES[name], git_setup.run)
    ours, theirs = _snapshot(seam), _snapshot(real)
    assert ours == theirs
    if name == "init_add_commit":
        assert ours["status"] == ""
    _git(seam, "fsck", "--strict")
    loose = sorted((seam / ".git" / "objects").glob("??/*"))
    assert loose
    for path in loose:
        twin = real / path.relative_to(seam)
        assert path.stat().st_mode == twin.stat().st_mode


def test_init_config_add_commit_start_no_process(tmp_path, modelled_only):
    with modelled_only:
        _play(tmp_path / "r", _SEQUENCES["init_add_commit"], git_setup.run)
        top = git_setup.check_output(["git", "-C", str(tmp_path / "r"), "rev-parse", "--show-toplevel"], text=True)
        assert git_setup.check_call(["git", "config", "user.name", "z"], cwd=tmp_path / "r") == 0
    assert Path(top.strip()) == (tmp_path / "r").resolve()


@pytest.mark.parametrize(
    "setup, argv",
    [
        ((".gitignore", b"!x\n"), ["add", "."]),
        ((".gitattributes", b"* text\n"), ["add", "."]),
        ((".git/hooks/pre-commit", b"#!/bin/sh\n"), ["commit", "-m", "x"]),
        ((".git/MERGE_HEAD", b"0" * 40), ["commit", "-m", "x"]),
        (None, ["commit", "--amend", "-m", "x"]),
        (None, ["add", "*.txt"]),
        (None, ["commit", "-m", "nothing staged"]),
    ],
)
def test_unmodelled_shapes_reach_real_git_unchanged(tmp_path, monkeypatch, setup, argv):
    root = tmp_path / "r"
    git_setup.run(["git", "init", "-q", str(root)], check=True, env={**os.environ, **_DATES})
    (root / "f.txt").write_text("f\n")
    if setup:
        (root / setup[0]).write_bytes(setup[1])
    seen = []
    monkeypatch.delenv("AGENT_KLABAUTER_GIT_SETUP_REAL", raising=False)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: seen.append((a, k)) or "real")
    assert git_setup.run(["git", *argv], cwd=root) == "real"
    assert seen == [((["git", *argv],), {"cwd": root})]


def test_real_switch_sends_modelled_commands_to_git(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_KLABAUTER_GIT_SETUP_REAL", "1")
    seen = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: seen.append(a) or "real")
    assert git_setup.run(["git", "init", "-q", str(tmp_path / "r")]) == "real"
    assert seen and not (tmp_path / "r").exists()


def test_real_git_requires_a_reason_and_spawns(monkeypatch):
    with pytest.raises(ValueError):
        git_setup.real_git(["git", "init"], reason=" ")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: "real")
    assert git_setup.real_git(["git", "init"], reason="init is the subject") == "real"


@pytest.fixture
def fake_engine(tmp_path, monkeypatch):
    """A stand-in engine checkout, so a broken refusal cannot write to the real one."""
    engine = (tmp_path / "engine").resolve()
    (engine / "sub").mkdir(parents=True)
    (engine / "scratch" / "plain").mkdir(parents=True)
    git_template.init_repo_from_template(engine)
    monkeypatch.setattr(git_setup, "_ENGINE_CHECKOUT", engine)
    monkeypatch.setattr(git_setup, "_basetemps", lambda: {engine / "basetemp"})
    monkeypatch.delenv("AGENT_KLABAUTER_GIT_SETUP_REAL", raising=False)
    return engine


@pytest.mark.parametrize("where", [".", "sub", "scratch/plain"])
@pytest.mark.parametrize(
    "argv",
    [["commit", "--allow-empty", "-m", "x"], ["config", "user.name", "x"], ["add", "-f", "."]],
)
def test_engine_checkout_writes_are_refused(fake_engine, monkeypatch, where, argv):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("reached real git"))
    with pytest.raises(git_setup.EngineCheckoutWriteRefused):
        git_setup.run(["git", *argv], cwd=fake_engine / where)


def test_engine_checkout_is_refused_through_git_dir_and_init(fake_engine, tmp_path):
    env = {**os.environ, "GIT_DIR": str(fake_engine / ".git")}
    with pytest.raises(git_setup.EngineCheckoutWriteRefused):
        git_setup.run(["git", "config", "user.name", "x"], cwd=tmp_path, env=env)
    with pytest.raises(git_setup.EngineCheckoutWriteRefused):
        git_setup.run(["git", "init", str(fake_engine / "sub" / "new")], cwd=tmp_path)


@pytest.mark.parametrize("where", ["scratch/private", "basetemp/private"])
def test_private_repo_under_scratch_or_basetemp_is_allowed(fake_engine, where):
    root = fake_engine / where
    env = {**os.environ, **_DATES}
    git_setup.run(["git", "init", "-q", str(root)], env=env, check=True)
    git_setup.run(["git", "commit", "-q", "--allow-empty", "-m", "x"], cwd=root, env=env, check=True)
    assert (root / ".git" / "logs" / "HEAD").is_file()


def test_default_engine_checkout_is_this_repo():
    assert git_setup._ENGINE_CHECKOUT == Path(__file__).resolve().parents[3]


def _home(root: Path, config: str) -> dict[str, str]:
    root.mkdir(parents=True)
    (root / ".gitconfig").write_text(config, encoding="utf-8", newline="\n")
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_CONFIG_GLOBAL", "XDG_CONFIG_HOME")}
    return {**env, "HOME": str(root), "USERPROFILE": str(root)}


@pytest.fixture
def private_templates(tmp_path, monkeypatch) -> Path:
    parent = tmp_path / "templates"
    monkeypatch.setattr(git_template, "_parent", lambda: parent)
    monkeypatch.setattr(git_template, "_versions", {})
    return parent


@pytest.mark.parametrize(
    "config",
    ["[user]\n\tname = t\n", "[core]\n\thooksPath = /abs/hooks\n", "[include]\n\tpath = C:/abs/extra\n"],
)
def test_same_config_in_two_homes_shares_one_template(tmp_path, private_templates, config) -> None:
    first = git_template.template_for(_home(tmp_path / "one", config))
    assert git_template.template_for(_home(tmp_path / "two", config)) == first
    other = git_template.template_for(_home(tmp_path / "three", config + "[init]\n\tdefaultBranch = zz\n"))
    assert other != first
    assert (other / "work" / ".git" / "HEAD").read_text(encoding="utf-8") == "ref: refs/heads/zz\n"


@pytest.mark.parametrize(
    "config",
    [
        "[include]\n\tpath = extra\n",
        "[Include] Path = extra\n",
        "[include]\n\tpath = ~/extra\n",
        '[includeIf "gitdir:./x/"]\n\tpath = C:/abs/extra\n',
        "[core]\n\thooksPath = hooks\n",
        '[init]\n\ttemplateDir = "tpl"\n',
    ],
)
def test_config_that_depends_on_its_place_keeps_its_own_template(tmp_path, private_templates, config) -> None:
    git_exe = shutil.which("git")
    homes = [_home(tmp_path / name, config) for name in ("one", "two")]
    assert git_template._key(git_exe, homes[0]) != git_template._key(git_exe, homes[1])


def test_relative_include_reads_its_own_neighbour(tmp_path, private_templates) -> None:
    heads = []
    for name in ("one", "two"):
        env = _home(tmp_path / name, "[include]\n\tpath = extra\n")
        (tmp_path / name / "extra").write_text(f"[init]\n\tdefaultBranch = {name}\n", encoding="utf-8")
        heads.append((git_template.template_for(env) / "work" / ".git" / "HEAD").read_text(encoding="utf-8"))
    assert heads == ["ref: refs/heads/one\n", "ref: refs/heads/two\n"]


def test_a_new_template_version_is_a_new_template(tmp_path, private_templates, monkeypatch) -> None:
    env = _home(tmp_path / "one", "")
    before = git_template._key(shutil.which("git"), env)
    monkeypatch.setattr(git_template, "_TEMPLATE_VERSION", "next")
    assert git_template._key(shutil.which("git"), env) != before


def test_two_concurrent_builders_publish_one_complete_template(tmp_path, private_templates, monkeypatch) -> None:
    env = _home(tmp_path / "one", "")
    git_template._git_version(shutil.which("git"), env)
    both_built = threading.Barrier(2, timeout=60)
    real_build = git_template._build
    visible_while_building = []

    def build(git_exe, build_env, staging):
        real_build(git_exe, build_env, staging)
        visible_while_building.extend(
            p.name for p in private_templates.iterdir() if not p.name.startswith(("staging-", "git-version-"))
        )
        both_built.wait()

    monkeypatch.setattr(git_template, "_build", build)
    with ThreadPoolExecutor(2) as pool:
        got = [f.result() for f in [pool.submit(git_template.template_for, env) for _ in range(2)]]
    assert visible_while_building == []
    assert got[0] == got[1]
    assert [p.name for p in private_templates.iterdir() if not p.name.startswith("git-version-")] == [got[0].name]
    assert (got[0] / git_template._META).is_file() and (got[0] / "bare" / "HEAD").is_file()


def test_writing_a_repo_leaves_the_shared_template_alone(tmp_path, private_templates) -> None:
    template = git_template.template_for() / "work" / ".git"
    before = {p.relative_to(template): p.read_bytes() for p in template.rglob("*") if p.is_file()}
    seam, direct = tmp_path / "seam", git_template.init_repo_from_template(tmp_path / "direct")
    seam.mkdir()
    git_setup.run(["git", "init", "-q"], cwd=seam, check=True)
    for repo in (seam, direct):
        for name in before:
            copy = repo / ".git" / name
            assert not copy.samefile(template / name)
            with copy.open("ab") as handle:
                handle.write(b"# changed\n")
    assert {p.relative_to(template): p.read_bytes() for p in template.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize(
    "name, value", [("GIT_DEFAULT_HASH", "sha256"), ("GIT_TEMPLATE_DIR", None), ("GIT_DEFAULT_REF_FORMAT", "reftable")]
)
def test_one_callers_environment_does_not_shape_the_shared_template(tmp_path, private_templates, name, value) -> None:
    (tmp_path / "tpl" / "hooks").mkdir(parents=True)
    (tmp_path / "tpl" / "hooks" / "pre-commit").write_text("exit 1\n", encoding="utf-8")
    env = _home(tmp_path / "home", "")
    built = git_template.template_for({**env, name: value or str(tmp_path / "tpl")}) / "work" / ".git"
    assert git_template.template_for(env) / "work" / ".git" == built
    config = (built / "config").read_text(encoding="utf-8").lower()
    assert "objectformat" not in config and "refstorage" not in config
    assert (built / "refs" / "heads").is_dir() and not (built / "hooks" / "pre-commit").exists()


def test_an_edited_include_or_template_dir_is_a_new_template(tmp_path, private_templates) -> None:
    extra, hooks = tmp_path / "extra", tmp_path / "tpl" / "hooks"
    hooks.mkdir(parents=True)
    extra.write_text(f"[init]\n\ttemplateDir = {hooks.parent.as_posix()}\n\tdefaultBranch = one\n", encoding="utf-8")
    env = _home(tmp_path / "home", f"[include]\n\tpath = {extra.as_posix()}\n")
    first = git_template.template_for(env)
    extra.write_text(extra.read_text(encoding="utf-8").replace("one", "two"), encoding="utf-8")
    second = git_template.template_for(env)
    (hooks / "post-commit").write_text("exit 0\n", encoding="utf-8")
    third = git_template.template_for(env)
    assert [(t / "work/.git/HEAD").read_text(encoding="utf-8").strip()[-3:] for t in (first, second)] == ["one", "two"]
    assert third != second and (third / "work/.git/hooks/post-commit").is_file()


@pytest.mark.parametrize("lost", ["work/.git/HEAD", "work/.git/refs/heads", "bare/config", git_template._META])
def test_a_template_that_lost_a_file_is_built_again(tmp_path, private_templates, lost) -> None:
    env = _home(tmp_path / "home", "")
    template = git_template.template_for(env)
    victim = template / lost
    victim.rmdir() if victim.is_dir() else victim.unlink()
    assert git_template.template_for(env) == template
    assert victim.exists() and git_template._is_complete(template)


def test_a_patched_subprocess_does_not_see_the_template_build(tmp_path, private_templates, monkeypatch) -> None:
    def refuse(*args, **kwargs):
        raise AssertionError("the build reached the patched subprocess")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    assert (git_template.template_for(_home(tmp_path / "home", "")) / "work/.git/HEAD").is_file()


def _seam_repo(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {**os.environ, **_DATES}

    def git(*args: str) -> subprocess.CompletedProcess:
        return git_setup.run(["git", *args], cwd=repo, env=env, capture_output=True, text=True)

    git("init", "-q", "-b", "main")
    return repo, git


def _count_real_git(monkeypatch) -> list:
    calls: list = []
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: calls.append(argv) or real(argv, **kw))
    return calls


def test_a_commit_that_fails_after_moving_the_ref_is_not_run_again(tmp_path, monkeypatch) -> None:
    repo, git = _seam_repo(tmp_path)

    def full_disk(*args):
        raise OSError("disk full")

    monkeypatch.setattr(git_setup._Repo, "log_ref", full_disk)
    calls = _count_real_git(monkeypatch)
    with pytest.raises(git_setup.SetupWriteFailed):
        git("commit", "-q", "--allow-empty", "-m", "once")
    assert calls == []


def test_a_write_that_changed_nothing_falls_back_and_leaves_no_lock(tmp_path, monkeypatch) -> None:
    repo, git = _seam_repo(tmp_path)
    (repo / "a.txt").write_bytes(b"a\n")
    calls = _count_real_git(monkeypatch)
    with monkeypatch.context() as broken:

        def refuse(src, dst):
            raise PermissionError("held open")

        broken.setattr(git_setup.os, "replace", refuse)
        added = git("add", "a.txt")
    assert (added.returncode, len(calls)) == (0, 1)
    assert not (repo / ".git" / "index.lock").exists()
    assert _git(repo, "ls-files") == "a.txt\n"


@pytest.mark.parametrize("bare", [False, True])
def test_a_partial_init_copy_is_removed_before_real_git_runs(tmp_path, monkeypatch, bare) -> None:
    dest = tmp_path / "dest"

    def partial(source, target, **kwargs):
        (Path(target) / "refs").mkdir(parents=True)
        (Path(target) / "HEAD").write_text("half", encoding="utf-8")
        raise OSError("disk full")

    left = []
    real = subprocess.run
    monkeypatch.setattr(git_setup.shutil, "copytree", partial)
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: left.extend(dest.iterdir()) or real(argv, **kw))
    done = git_setup.run(["git", "init", *(["--bare"] if bare else []), str(dest)], capture_output=True, text=True)
    assert left == [] and done.stdout.startswith("Initialized empty")


def test_global_config_is_not_an_engine_checkout_write(tmp_path) -> None:
    env = _home(tmp_path / "home", "")
    git_setup.run(["git", "config", "--global", "user.name", "t"], cwd=git_setup._ENGINE_CHECKOUT, env=env, check=True)
    assert "name = t" in (tmp_path / "home" / ".gitconfig").read_text(encoding="utf-8")


# --- reads: the answer and real git, on one repository in one state ---------

_READS = [
    ["ls-files"], ["ls-files", "-z"], ["ls-files", "-s"], ["ls-files", "-s", "-z", "--", "dir"], ["ls-files", "--", "a.txt", "none"],
    ["ls-files", "-z", "--", "."], ["ls-files", "-s", "-z", "--", "none", "."], ["ls-tree", "-r", "HEAD", "."],
    ["status", "--porcelain"], ["status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all"],
    ["status", "--porcelain", "-uno"], ["diff", "--cached", "--quiet"], ["diff", "--cached", "--name-only"],
    ["diff", "--cached", "--name-status", "--no-renames", "-z"], ["rev-list", "--count", "HEAD"],
    ["cat-file", "-t", "HEAD"], ["cat-file", "-p", "HEAD"], ["cat-file", "-p", "HEAD:dir/b.txt"], ["cat-file", "-s", "HEAD:a.txt"],
    ["cat-file", "-e", "HEAD:a.txt"], ["cat-file", "blob", "HEAD:./dir/b.txt"],
    ["rev-parse", "HEAD"], ["rev-parse", "HEAD~1"], ["rev-parse", "HEAD^{tree}"],
    ["rev-parse", "HEAD:dir"], ["rev-parse", "--verify", "--quiet", "HEAD:none"], ["rev-parse", "--verify", "-q", "refs/heads/none"],
    ["rev-parse", "--verify", "--quiet", "HEAD~1^{commit}"], ["rev-parse", "--abbrev-ref", "HEAD"], ["rev-parse", "main"],
    ["rev-parse", "--show-toplevel", "--show-prefix"], ["rev-parse", "--is-inside-work-tree"], ["rev-parse", "--git-dir"],
    ["config", "--get", "user.name"], ["config", "--get", "no.such"],
    ["ls-tree", "-r", "HEAD"], ["ls-tree", "-r", "-z", "--name-only", "HEAD~1", "--", "dir"], ["show", "HEAD:dir/b.txt"],
    ["hash-object", "a.txt"], ["hash-object", "-w", "--", "a.txt"],
]


def _changed(root: Path) -> None:
    (root / "a.txt").write_bytes(b"changed\n")
    (root / "new dir" / "deep").mkdir(parents=True)
    (root / "new dir" / "deep" / "x").write_bytes(b"x\n")
    (root / "dir" / "untracked").write_bytes(b"u\n")


def _staged(root: Path) -> None:
    (root / "a.txt").write_bytes(b"staged\n")
    (root / "added.txt").write_bytes(b"new\n")
    _git(root, "add", "a.txt", "added.txt")
    (root / "added.txt").write_bytes(b"and changed\n")


def _removed(root: Path) -> None:
    (root / "dir" / "b.txt").unlink()


def _removed_and_staged(root: Path) -> None:
    _git(root, "rm", "-q", "dir/b.txt")


_STATES = {"clean": lambda root: None, "changed": _changed, "staged": _staged, "removed": _removed, "staged_removal": _removed_and_staged}


@pytest.mark.parametrize("state", list(_STATES))
def test_a_read_answers_as_real_git_does(tmp_path, state) -> None:
    root = tmp_path / "r"
    root.mkdir()
    env = {**os.environ, **_DATES}
    (root / "dir").mkdir()
    (root / "a.txt").write_bytes(b"a\n")
    (root / "dir" / "b.txt").write_bytes(b"b\n")
    for argv in (["init", "-q", "-b", "main"], ["config", "user.name", "t"], ["config", "gc.auto", "0"], ["add", "-A"],
                 ["commit", "-q", "-m", "one"], ["commit", "-q", "--allow-empty", "-m", "two\n\nbody"]):
        subprocess.run(["git", *argv], cwd=root, env=env, check=True)
    _STATES[state](root)
    unanswered = []
    for argv in _READS:
        ours = git_setup.answer(["git", *argv], cwd=root, env=env)
        real = subprocess.run(["git", *argv], cwd=root, env=env, capture_output=True)
        if ours is None:
            unanswered.append(argv)
        else:
            assert ours == (real.returncode, real.stdout, real.stderr), argv
    assert unanswered == ([["status", "--porcelain"]] if state == "changed" else [])


@pytest.mark.parametrize(
    "argv",
    [
        ["status"], ["status", "--porcelain=v2"], ["status", "--porcelain", "--", "a.txt"], ["ls-files", "--others"], ["ls-files", "*.txt"],
        ["diff"], ["diff", "--cached"], ["rev-list", "HEAD"], ["show", "HEAD"], ["show", "HEAD:none"], ["ls-tree", "HEAD"], ["hash-object", "--stdin"],
        ["cat-file", "-p", "HEAD:"], ["cat-file", "-p", "HEAD:none"],
        ["rev-parse", "none"], ["rev-parse", "HEAD@{0}"], ["rev-parse", "--verify", "--quiet", "abcdef1"],
    ],
)
def test_an_unmodelled_read_is_left_to_git(tmp_path, argv) -> None:
    root = tmp_path / "r"
    env = {**os.environ, **_DATES}
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "a.txt").write_bytes(b"a\n")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "one"], cwd=root, env=env, check=True)
    assert git_setup.answer(["git", *argv], cwd=root, env=env) is None


_IGNORE = "# notes\n*.log\n/top\nbuild/\nname\nq?.txt\n"


@pytest.mark.parametrize("setting", ["index.version=4", "core.splitIndex=true", "feature.manyFiles=true"])
def test_an_index_of_another_form_is_written_by_git(tmp_path, setting) -> None:
    git_setup.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "a").write_bytes(b"a")
    assert git_setup.answer(["git", "-c", setting, "add", "a"], cwd=tmp_path) is None


def test_ignore_rules_of_one_name_are_followed(tmp_path) -> None:
    """The same files are tracked, staged and shown by the answers and by real git."""
    trees = {}
    for how, git in (("ours", git_setup.answer), ("real", None)):
        root = tmp_path / how
        root.mkdir()
        env = {**os.environ, **_DATES}

        def run(*argv):
            if git is None:
                done = subprocess.run(["git", *argv], cwd=root, env=env, capture_output=True)
                return done.returncode, done.stdout, done.stderr
            return git(["git", *argv], cwd=root, env=env)

        run("init", "-q", "-b", "main")
        (root / "a.log").write_bytes(b"tracked before the rule\n")
        run("add", "a.log")
        (root / ".gitignore").write_text(_IGNORE, encoding="utf-8")
        for name in ("top", "sub/top", "b.log", "sub/c.log", "build/x", "sub/build/y", "sub/name/z", "sub/q1.txt", "kept/build.txt", "q.txt"):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(name.encode())
        (root / "sub" / ".gitignore").write_text("only-here\n", encoding="utf-8")
        (root / "only-here").write_bytes(b"x")
        (root / "sub" / "only-here").write_bytes(b"x")
        (root / "a.log").write_bytes(b"changed\n")
        trees[how] = [
            run("status", "--porcelain"), run("status", "--porcelain=v1", "-z", "--untracked-files=all", "--", "sub"),
            run("add", "sub/top"), run("add", "-A"), run("ls-files", "-s"), run("commit", "-qm", "one"), run("rev-parse", "HEAD"),
            run("status", "--porcelain"),
        ]
    assert trees["ours"] == trees["real"]


@pytest.mark.parametrize("line", ["!kept", "a/b", "**/x", "[ab]", "x\\ "])
def test_other_ignore_rules_are_left_to_git(tmp_path, line) -> None:
    git_setup.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text(line + "\n", encoding="utf-8")
    assert git_setup.answer(["git", "status", "--porcelain"], cwd=tmp_path) is None
    assert git_setup.answer(["git", "add", "-A"], cwd=tmp_path) is None


def test_adding_an_ignored_file_by_name_is_left_to_git(tmp_path) -> None:
    git_setup.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("build/\n", encoding="utf-8")
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "x").write_bytes(b"x")
    assert git_setup.answer(["git", "add", "build/x"], cwd=tmp_path) is None


@pytest.mark.parametrize("inside", ["", ".git"])
def test_outside_a_repository_the_answer_is_gits(tmp_path, inside) -> None:
    """Also below a folder named `.git` that holds nothing."""
    folder = tmp_path / "a" / "b"
    folder.mkdir(parents=True)
    if inside:
        (tmp_path / "a" / inside).mkdir()
    env = {**os.environ, "LC_ALL": "C"}
    for argv in (["rev-parse", "--show-toplevel"], ["rev-parse", "HEAD"], ["add", "x"], ["config", "--get", "user.name"], ["config", "--get", "no.such"],
                 ["ls-files", "-z", "--", "."], ["grep", "-n", "-F", "-e", "x", "--", "**/*.py"]):
        real = subprocess.run(["git", *argv], cwd=folder, env=env, capture_output=True)
        assert git_setup.answer(["git", *argv], cwd=folder, env=env) == (real.returncode, real.stdout, real.stderr), argv


@pytest.mark.parametrize("where, answered", [("global", True), ("local", False), ("command", False)])
def test_only_a_signature_the_test_asks_for_needs_git(tmp_path, where, answered) -> None:
    env = _home(tmp_path / "home", "[commit]\n\tgpgsign = true\n[user]\n\tname = t\n\temail = t@x.test\n" if where == "global" else "")
    env.update(_DATES)
    root = tmp_path / "r"
    git_setup.run(["git", "init", "-q", str(root)], env=env, check=True)
    if where == "local":
        git_setup.run(["git", "config", "commit.gpgsign", "true"], cwd=root, env=env, check=True)
    options = ["-c", "commit.gpgsign=true"] if where == "command" else []
    done = git_setup.answer(["git", *options, "commit", "-q", "--allow-empty", "-m", "x"], cwd=root, env=env)
    assert done == ((0, b"", b"") if answered else None)


def test_no_answer_writes_to_the_repository_whose_tests_run(tmp_path, monkeypatch) -> None:
    git_setup.run(["git", "init", "-q", str(tmp_path / "r")], check=True)
    monkeypatch.setattr(git_setup, "session_checkouts", {(tmp_path / "r").resolve()})
    monkeypatch.setattr(git_setup, "_basetemps", lambda: [])
    assert git_setup.answer(["git", "commit", "-q", "--allow-empty", "-m", "x"], cwd=tmp_path / "r") is None
