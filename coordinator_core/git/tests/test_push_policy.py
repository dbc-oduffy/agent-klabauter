"""coordinator_core.git.push_policy: error classification, git resolution, the
branch gate, branch-case resolution, the failure log, and the cold-commit
marker that consults the gate. Starts no process."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from coordinator_core.git import commit as gcommit
from coordinator_core.git import push_policy
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.ops.ceremony import push as ceremony_push

_REAL_GIT_COMMON_DIR = resolve_git_common_dir(Path(__file__).resolve().parents[3])


@pytest.fixture(autouse=True)
def _guard_real_push_failures_log():
    """No test here may write the real repo's push-failures.log or sidecars."""
    log_path = _REAL_GIT_COMMON_DIR / "push-failures.log"
    before_size = log_path.stat().st_size if log_path.exists() else None
    before_sidecars = set(_REAL_GIT_COMMON_DIR.glob("push-stderr-*.log"))

    yield

    after_size = log_path.stat().st_size if log_path.exists() else None
    assert after_size == before_size, f"test wrote to the real {log_path}"
    new_sidecars = set(_REAL_GIT_COMMON_DIR.glob("push-stderr-*.log")) - before_sidecars
    assert not new_sidecars, sorted(p.name for p in new_sidecars)


# ---------------------------------------------------------------------------
# mark_cold_commit -- swallows every exception, so only the marker shows that
# its import of the branch gate is right.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "branch,expect",
    [("work/a/b", True), ("main", False), ("feature/x", False)],
)
def test_mark_cold_commit_leaves_the_due_marker_only_on_a_work_branch(tmp_path, branch, expect):
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8", newline="\n")
    sha = "0" * 39 + "1"

    gcommit.mark_cold_commit(tmp_path, sha)

    marker = git_dir / gcommit.PUSH_DUE_MARKER
    assert marker.exists() is expect
    if expect:
        assert marker.read_text(encoding="utf-8") == sha


# ---------------------------------------------------------------------------
# classify_error
# ---------------------------------------------------------------------------

CLASSIFY_CASES = [
    (
        "gh-push-protection",
        "remote: error: GH013: Repository rule violations found\n"
        "remote: - Secret detected\n",
    ),
    (
        "gh-size-limit",
        "remote: error: File big.bin is 150.00 MB; this exceeds GitHub's file size limit of 100.00 MB\n",
    ),
    ("gh-lfs-quota", "batch response: This repository exceeded its data quota.\n"),
    ("ref-lock", "error: cannot lock ref 'refs/heads/work/x': reference already exists\n"),
    ("dead-ref", "error: src refspec work/gone does not match any\n"),
    ("dead-ref", "fatal: refs/heads/work/gone cannot be resolved to branch\n"),
    ("non-fast-forward", " ! [rejected] work/x -> work/x (non-fast-forward)\n"),
    ("gh-transient", "remote: fatal error in commit_refs\n"),
    (
        "network",
        "ssh: Could not resolve host github.com: Name or service not known\n"
        "fatal: Could not read from remote repository.\n",
    ),
    (
        "auth",
        "git@github.com: Permission denied (publickey).\n"
        "fatal: Could not read from remote repository.\n",
    ),
    ("gh-server-reject", "remote: error: Some org SSO policy rejected this push\n"),
    ("unknown", "some completely unrecognized gibberish output\n"),
    ("empty-stderr", ""),
    (
        "timeout",
        "fatal: push exceeded 120s and was killed "
        "(Could not read from remote repository: timed out)\n",
    ),
    (
        "spawn-error",
        "fatal: git push failed to spawn: FileNotFoundError: "
        "[WinError 2] The system cannot find the file specified\n",
    ),
]


@pytest.mark.parametrize("expected_class,stderr_text", CLASSIFY_CASES)
def test_classify_error_table(expected_class, stderr_text):
    assert push_policy.classify_error(stderr_text) == expected_class


def test_classify_error_non_fast_forward_wins_over_a_disconnect():
    stderr_text = (
        "! [rejected]        work/foo -> work/foo (fetch first)\n"
        "error: failed to push some refs to 'origin'\n"
        "hint: tip of your current branch is behind its remote counterpart\n"
        "fatal: the remote end hung up unexpectedly\n"
    )
    assert push_policy.classify_error(stderr_text) == "non-fast-forward"


def test_classify_error_push_protection_wins_over_auth():
    stderr_text = (
        "remote: error: GH013: Repository rule violations found\n"
        "remote: - Secret detected\n"
        "remote: access denied to push\n"
    )
    assert push_policy.classify_error(stderr_text) == "gh-push-protection"


@pytest.mark.parametrize(
    "stderr_text",
    [
        "Writing objects: 10%\n",
        "fatal: push exceeded 120s and was killed "
        "(Could not read from remote repository: timed out)\n",
        "git@github.com: Permission denied (publickey).\n"
        "fatal: Could not read from remote repository.\n",
        "ssh: Could not resolve hostname github.com: Name or service not known\n",
    ],
)
def test_classify_error_stall_marker_wins_over_every_other_arm(stderr_text):
    from coordinator_core.ops.ceremony.git_native import PUSH_STALL_MARKER

    marked = stderr_text + PUSH_STALL_MARKER.format(secs=14.036)
    assert push_policy.classify_error(marked) == "push-stalled"


def test_classify_error_capitalized_ssh_failure_is_auth():
    stderr_text = (
        "fatal: Could not read from remote repository.\n"
        "\n"
        "Please make sure you have the correct access rights\n"
        "and the repository exists.\n"
    )
    assert push_policy.classify_error(stderr_text) == "auth"


def test_classify_error_timeout_beats_case_insensitive_auth():
    stderr_text = (
        "fatal: push exceeded 120s and was killed\n"
        "fatal: Could not read from remote repository.\n"
    )
    assert push_policy.classify_error(stderr_text) == "timeout"


def test_classify_error_vanished_temp_pack_is_transient_contention():
    stderr_text = (  # abs-path-ok: fixture stderr text, not a real path
        "fatal: git push failed to spawn: FileNotFoundError: [Errno 2] "
        "No such file or directory: "
        "'C:\\agent-klabauter\\.git\\objects\\pack\\.tmp-35812-pack-37ef5fe6abc.pack'\n"
    )
    assert push_policy.classify_error(stderr_text) == "transient-contention"


@pytest.mark.parametrize(
    "err_class", ["push-stalled", "dead-ref", "timeout", "spawn-error", "auth", "unknown"]
)
def test_the_ceremony_ladder_never_retries_these_classes(err_class):
    assert err_class not in ceremony_push._PUSH_RETRY_CLASSES


# ---------------------------------------------------------------------------
# git_exe
# ---------------------------------------------------------------------------


def test_git_exe_resolves_once_per_process(monkeypatch):
    import shutil

    calls = []

    def _counting_which(name, *args, **kwargs):
        calls.append(name)
        return "/usr/bin/git"

    monkeypatch.setattr(shutil, "which", _counting_which)
    monkeypatch.setattr(push_policy, "_GIT_EXE_CACHE", push_policy._GIT_EXE_UNRESOLVED)

    assert push_policy.git_exe() == "/usr/bin/git"
    assert push_policy.git_exe() == "/usr/bin/git"
    assert calls == ["git"]


def test_git_exe_falls_back_when_path_cannot_resolve_git(monkeypatch, tmp_path):
    import builtins
    import shutil

    fake_git = tmp_path / "Git" / "cmd" / "git.exe"
    fake_git.parent.mkdir(parents=True)
    fake_git.write_text("", encoding="utf-8")

    monkeypatch.setattr(shutil, "which", lambda *a, **k: None)
    monkeypatch.setattr(push_policy.os, "name", "nt")
    monkeypatch.setenv("GIT_EXEC_PATH", "")
    monkeypatch.setenv("ProgramW6432", str(tmp_path))
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.setattr(push_policy, "_GIT_EXE_CACHE", push_policy._GIT_EXE_UNRESOLVED)

    real_import = builtins.__import__

    def _no_winreg(name, *args, **kwargs):
        if name == "winreg":
            raise ImportError("no registry in this test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_winreg)

    assert push_policy.git_exe() == str(fake_git)


def test_git_exe_prefers_git_exec_path_when_git_itself_supplied_it(monkeypatch, tmp_path):
    import shutil

    exec_dir = tmp_path / "libexec" / "git-core"
    exec_dir.mkdir(parents=True)
    (exec_dir / "git.exe").write_text("", encoding="utf-8")

    monkeypatch.setattr(shutil, "which", lambda *a, **k: None)
    monkeypatch.setattr(push_policy.os, "name", "nt")
    # git reports GIT_EXEC_PATH with forward slashes even on Windows.
    monkeypatch.setenv("GIT_EXEC_PATH", str(exec_dir).replace("\\", "/"))
    monkeypatch.setattr(push_policy, "_GIT_EXE_CACHE", push_policy._GIT_EXE_UNRESOLVED)

    assert push_policy.git_exe() == str(exec_dir / "git.exe")


def test_git_exe_off_path_is_a_noop_off_windows(monkeypatch):
    monkeypatch.setattr(push_policy.os, "name", "posix")
    assert push_policy._git_exe_off_path() is None


def test_resolved_git_rides_executable_and_never_argv0(tmp_path, monkeypatch):
    """`executable=` carries the resolved binary; the literal "git" argv head is
    what keeps the module visible to the shared-git-runner gate."""
    resolved = "/nowhere/bin/git-resolved"
    monkeypatch.setattr(push_policy, "git_exe", lambda: resolved)
    captured = {}

    def _fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["executable"] = kwargs.get("executable")

        class _Result:
            returncode = 0
            stdout = ""
            stderr = ""

        return _Result()

    monkeypatch.setattr(push_policy.subprocess, "run", _fake_run)

    push_policy._run_git(str(tmp_path), ["rev-parse", "HEAD"])

    assert captured["cmd"][0] == "git"
    assert captured["executable"] == resolved


def test_run_git_with_unresolvable_git_never_spawns(tmp_path, monkeypatch):
    monkeypatch.setattr(push_policy, "git_exe", lambda: None)

    def _must_not_run(cmd, **kwargs):
        raise AssertionError(f"spawned despite unresolvable git: {cmd!r}")

    monkeypatch.setattr(push_policy.subprocess, "run", _must_not_run)

    assert push_policy._run_git(str(tmp_path), ["rev-parse", "HEAD"]) is None


# ---------------------------------------------------------------------------
# branch_gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "branch,expect_push,expect_message",
    [
        ("work/machine-a/2026-07-15", True, False),
        ("work/x", True, False),
        ("origin/work/m/2026-09-22", True, True),
        ("origin/origin/work/x", False, True),
        ("migration/legacy", False, True),
        ("release/1.0", False, True),
        ("feature/x", False, True),
        ("main", False, True),
        ("some-topic", False, True),
    ],
)
def test_branch_gate(branch, expect_push, expect_message):
    should_push, message = push_policy.branch_gate(branch)
    assert should_push == expect_push
    if expect_message:
        assert message is not None
        assert branch in message
    else:
        assert message is None


def _repo_with_user(tmp_path, monkeypatch, name):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-such-global"))
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    body = f'[user]\n\tname = {name}\n' if name else "[core]\n\tbare = false\n"
    (git_dir / "config").write_text(body, encoding="utf-8", newline="\n")
    return str(tmp_path)


@pytest.mark.parametrize(
    "branch,expect_push",
    [
        ("example-operator/machine-a/codex-discoverability", True),
        ("example-operator/mac-mini/2026-11-24", True),
        ("otheruser/machine-a/x", False),
        ("main", False),
        ("release/1.0", False),
        ("migration/legacy", False),
        ("example-operator", False),
        ("example-operator/", False),
    ],
)
def test_branch_gate_admits_the_configured_users_prefix(tmp_path, monkeypatch, branch, expect_push):
    root = _repo_with_user(tmp_path, monkeypatch, "example-operator")
    assert push_policy.branch_gate(branch, root)[0] is expect_push


def test_branch_gate_user_prefix_needs_repo_root_and_a_configured_name(tmp_path, monkeypatch):
    root = _repo_with_user(tmp_path, monkeypatch, None)
    assert push_policy.branch_gate("example-operator/machine-a/x", root)[0] is False
    assert push_policy.branch_gate("example-operator/machine-a/x")[0] is False


def test_branch_gate_user_named_main_still_refuses_main(tmp_path, monkeypatch):
    root = _repo_with_user(tmp_path, monkeypatch, "main")
    assert push_policy.branch_gate("main/machine-a/x", root)[0] is False


@pytest.mark.parametrize("name", ["release", "migration", "feature"])
def test_branch_gate_user_named_like_a_protected_prefix_admits_nothing(tmp_path, monkeypatch, name):
    root = _repo_with_user(tmp_path, monkeypatch, name)
    assert push_policy.branch_gate(f"{name}/machine-a/x", root)[0] is False


def test_branch_gate_reads_global_name_when_repo_has_none(tmp_path, monkeypatch):
    root = _repo_with_user(tmp_path, monkeypatch, None)
    glob = tmp_path / "gitconfig"
    glob.write_text('[user]\n\tname = "example-operator" # me\n\temail = a@b\n', encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(glob))
    assert push_policy.branch_gate("example-operator/machine-a/x", root)[0] is True
    assert push_policy.branch_gate("otheruser/machine-a/x", root)[0] is False


# ---------------------------------------------------------------------------
# resolve_branch -- case canonicalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,refs,expected",
    [
        (
            "work/MACHINE-A/2026-07-15",
            "main\nwork/machine-a/2026-07-15\nother/branch",
            "work/machine-a/2026-07-15",
        ),
        ("work/foo", "main\nother/branch", "work/foo"),
        ("work/foo", None, "work/foo"),
    ],
)
def test_resolve_branch_prefers_the_canonical_ref_case(monkeypatch, raw, refs, expected):
    monkeypatch.setattr(push_policy, "_run_git", lambda root, args: {
        ("branch", "--show-current"): raw,
        ("for-each-ref", "--format=%(refname:short)", "refs/heads/"): refs,
    }.get(tuple(args)))

    assert push_policy.resolve_branch("/repo") == expected


# ---------------------------------------------------------------------------
# _module_provenance
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.name != "nt", reason="pins backslash normalization, which only WindowsPath does")
def test_module_provenance_prefers_host_python_env_when_set(monkeypatch):
    monkeypatch.setenv(push_policy._ENV_HOST_PYTHON, r"C:\host\python.exe")
    assert "interp=C:/host/python.exe" in push_policy._module_provenance()


@pytest.mark.parametrize("value", [None, "   "])
def test_module_provenance_falls_back_to_sys_executable(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(push_policy._ENV_HOST_PYTHON, raising=False)
    else:
        monkeypatch.setenv(push_policy._ENV_HOST_PYTHON, value)
    expected = Path(sys.executable).as_posix() if sys.executable else "<unknown>"
    provenance = push_policy._module_provenance()
    assert f"interp={expected}" in provenance
    assert "push_policy.py" in provenance


# ---------------------------------------------------------------------------
# log_failure
# ---------------------------------------------------------------------------


def _log(repo_root, **overrides):
    args = dict(
        branch="work/foo",
        route="direct push",
        err_class="auth",
        attempts=1,
        first_err="denied",
        stderr_text="stderr text",
    )
    args.update(overrides)
    push_policy.log_failure(str(repo_root), **args)


def test_log_failure_plain_clone_writes_under_dot_git(tmp_path):
    (tmp_path / ".git").mkdir()
    _log(tmp_path)
    assert "work/foo" in (tmp_path / ".git" / "push-failures.log").read_text(encoding="utf-8")


def test_log_failure_linked_worktree_writes_to_common_dir_not_private(tmp_path):
    repo_root = tmp_path / "worktree"
    repo_root.mkdir()
    common_dir = tmp_path / "main" / ".git"
    common_dir.mkdir(parents=True)
    private_gitdir = common_dir / "worktrees" / "worktree"
    private_gitdir.mkdir(parents=True)
    (private_gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    (repo_root / ".git").write_text(f"gitdir: {private_gitdir}\n", encoding="utf-8")

    _log(repo_root)

    assert (common_dir / "push-failures.log").exists()
    assert not (private_gitdir / "push-failures.log").exists()


def test_log_failure_separate_git_dir_writes_log_and_sidecar_there(tmp_path):
    repo_root = tmp_path / "worktree"
    repo_root.mkdir()
    gitdir = tmp_path / "elsewhere" / "repo.git"
    gitdir.mkdir(parents=True)
    (repo_root / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")

    _log(repo_root)

    sidecars = list(gitdir.glob("push-stderr-*.log"))
    assert len(sidecars) == 1
    assert sidecars[0].read_text(encoding="utf-8") == "stderr text"
    assert sidecars[0].as_posix() in (gitdir / "push-failures.log").read_text(encoding="utf-8")


def test_log_failure_submodule_relative_gitdir_resolves_against_repo_root(tmp_path):
    superproject = tmp_path / "super"
    modules_dir = superproject / ".git" / "modules" / "sub"
    modules_dir.mkdir(parents=True)
    repo_root = superproject / "sub"
    repo_root.mkdir()
    (repo_root / ".git").write_text("gitdir: ../.git/modules/sub\n", encoding="utf-8")

    _log(repo_root)

    assert (modules_dir / "push-failures.log").exists()


def test_log_failure_does_not_raise_on_a_garbage_dot_git_file(tmp_path):
    (tmp_path / ".git").write_text("not a gitdir pointer at all\n", encoding="utf-8")
    _log(tmp_path)


def test_log_failure_none_attempts_renders_explicit_unknown(tmp_path):
    (tmp_path / ".git").mkdir()
    _log(tmp_path, route="cadence-sweep", err_class="sweep-unconfirmed", attempts=None, stderr_text="")
    line = (tmp_path / ".git" / "push-failures.log").read_text(encoding="utf-8")
    assert "(cadence-sweep/sweep-unconfirmed after ?)" in line


def test_log_failure_headline_tells_unconfirmed_from_failed(tmp_path):
    """Only a `PUSH FAILED` row trips the Stop-time push-failure tripwire."""
    from coordinator_core.hooks.runtime_tripwire_em_check import _PUSH_FAILED_LINE_RE

    (tmp_path / ".git").mkdir()
    log_path = tmp_path / ".git" / "push-failures.log"

    _log(tmp_path, route="cadence-sweep", err_class="sweep-unconfirmed",
         attempts=None, first_err="timed out", stderr_text="", unconfirmed=True)
    line = log_path.read_text(encoding="utf-8")
    assert "PUSH UNCONFIRMED on work/foo" in line
    assert "PUSH FAILED" not in line
    assert _PUSH_FAILED_LINE_RE.search(line) is None

    _log(tmp_path, attempts=3, stderr_text="")
    both = log_path.read_text(encoding="utf-8")
    assert "PUSH FAILED on work/foo" in both
    assert _PUSH_FAILED_LINE_RE.search(both) is not None
