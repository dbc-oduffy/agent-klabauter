"""A subagent may not `git clone` a local repository (a scratch clone); a network clone is admitted, and hook, gitdir and program-running options stay refused."""

from __future__ import annotations


import pytest

pytestmark = pytest.mark.complete

from coordinator_core.bash_guards import block_subagent_destructive_action as guard


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "scratch").mkdir()
    (root / "sub" / "deep").mkdir(parents=True)
    (tmp_path / "other" / ".git").mkdir(parents=True)
    return root


def _run(command, cwd):
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": "sess-clone",
        "agent_id": "deadbeef0123",
        "agent_type": "coordinator:executor",
    }
    if cwd is not None:
        payload["cwd"] = str(cwd)
    return guard.check(payload)


def _p(path):
    return str(path).replace("\\", "/")


CLONE = "git clone --shared -n . scratch/c0-base/c"
URL = "https://example.invalid/x/y.git"


@pytest.mark.parametrize(
    "command",
    [
        CLONE,
        "git clone --local . scratch/new",
        "git clone . scratch/new",
        "git clone ../other scratch/new",
        "git clone -b main /abs/path/repo scratch/new",
        "git clone file:///abs/path/repo scratch/new",
        "git clone --depth 1 F:/dev/repo scratch/new",
        "git clone --no-checkout . F:/scratch/x",
    ],
)
def test_clone_of_a_local_repository_is_denied(repo, command):
    result = _run(command, repo)
    assert result is not None
    assert "git clone (of a local repository)" in result.summary


def test_local_clone_denial_names_the_supported_path(repo):
    result = _run(CLONE, repo)
    assert result is not None
    assert "current directory on the current branch" in result.summary
    assert "git merge-tree --write-tree" in result.summary


def test_local_clone_is_denied_from_every_cwd_and_chain(repo):
    assert _run(f"cd {_p(repo)} && {CLONE}", repo / "sub") is not None
    assert _run(f"git -C {_p(repo)} clone --shared -n . scratch/c0-base/c", repo) is not None
    assert _run(f"{CLONE}; echo ok", repo) is not None
    assert _run(f"{CLONE} 2>&1 | tail -3", repo) is not None


@pytest.mark.parametrize(
    "tail", ["", "; echo ok", " && ls", " | tail -3", " 2>&1 | tail -3", " > /dev/null 2>&1; echo ok", " >out.log; echo ok"]
)
def test_network_clone_is_admitted_through_compound_chains(repo, tmp_path, tail):
    dest = tmp_path / "ref-root" / "absent"
    assert _run(f"git clone {URL} {_p(dest)}{tail}", repo) is None
    assert _run(f"git clone --depth 1 -b main {URL} {_p(dest)}{tail}", repo) is None
    assert _run(f"git clone git@example.invalid:x/y.git {_p(dest)}{tail}", repo) is None
    assert _run(f"git clone ssh://git@example.invalid/x/y.git {_p(dest)}{tail}", repo) is None


@pytest.mark.parametrize("tail", ["", "; echo ok", " && ls", " 2>&1 | tail"])
def test_refused_clone_options_stay_denied(repo, tmp_path, tail):
    new = _p(tmp_path / "ref-root" / "new")
    assert _run(f"git clone --template=/x {URL} {new}{tail}", repo) is not None
    assert _run(f"git clone -c core.hooksPath=/x {URL} {new}{tail}", repo) is not None
    assert _run("git clone --template=/x . scratch/c0-base/c", repo) is not None
    assert _run("git clone -c core.hooksPath=/x . scratch/c0-base/c", repo) is not None
    assert _run("git clone --local --separate-git-dir=/g . scratch/new", repo) is not None


def test_msys_drive_destination_is_translated_on_windows():
    assert guard._msys_to_drive("/f/dev/x", True) == "F:/dev/x"
    assert guard._msys_to_drive("/f", True) == "F:/"
    assert guard._msys_to_drive("/f/dev/x", False) == "/f/dev/x"
    assert guard._msys_to_drive("/usr/local/x", True) == "/usr/local/x"
    assert guard._msys_to_drive("rel/x", True) == "rel/x"


def test_denial_for_a_refused_option_names_the_option(repo, tmp_path):
    result = _run(f"git clone --template=/x {URL} {_p(tmp_path / 'a')}", repo)
    assert result is not None
    assert "are refused" in result.summary


def test_drive_letter_classifier_is_host_independent():
    assert guard._DRIVE_ABS_RE.match("F:/dev/x") and guard._DRIVE_ABS_RE.match("f:\\dev")
    assert not guard._DRIVE_ABS_RE.match("dev/F:/x")


@pytest.mark.parametrize(
    ("argv", "local"),
    [
        ([".", "dest"], True),
        (["--shared", "-n", ".", "dest"], True),
        (["-b", "main", URL, "dest"], False),
        (["file:///x/y", "dest"], True),
        (["git@example.invalid:x/y.git"], False),
        (["F:/x/y", "dest"], True),
        ([], False),
    ],
)
def test_clone_source_locality(argv, local):
    assert guard._clone_source_is_local(argv) is local
