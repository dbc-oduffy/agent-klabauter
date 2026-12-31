"""Recursive deletes aimed at, above or over the contents of a protected directory
are denied through `hooks.dispatch_event`; their neighbours are not.

Every command here is only asked about. Nothing is ever run.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile

import pytest

from coordinator_core import protected_rm_target
from coordinator_core.bash_guards import destructive_rm_support
from coordinator_core.hooks.event_dispatch import dispatch_event
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_MARKERS = (
    "filesystem or drive root",
    "the home directory",
    "the coordinator settings home",
    "contains a repository",
    "a repository root",
)


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """A home, a settings home, a session repository and a registered one, with the
    temp and scratch names moved out of the way (tmp_path is under the scratch root or the OS temp dir)."""
    monkeypatch.setattr(destructive_rm_support, "_SCRATCH_DIR_NAMES", frozenset())
    monkeypatch.delenv("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", raising=False)
    other_temp = tmp_path / "ostemp"
    other_temp.mkdir()
    base = tmp_path.resolve()
    home = base / "users" / "someone"
    settings = home / ".agent-coordinator-settings"
    repo = base / "work" / "session-repo"
    registered = base / "fleet" / "group" / "other-repo"
    for d in (
        settings / "machine-local",
        repo / "node_modules",
        repo / "build",
        repo / "__pycache__",
        repo / "scratch" / "clone" / ".git",
        repo / "docs",
        registered / ".git",
        home / "dev" / "old stuff",
        home / "dev" / "plain",
        base / "work" / "scratch" / "x",
    ):
        d.mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "a.md").write_text("a\n")
    (home / "note.txt").write_text("a\n")
    git_setup.run(
        ["git", "init", "-q"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull},
        **no_console_creationflags(),
    )
    (settings / "machine-local" / "registry.local.toml").write_text(
        "[repos]\n"
        "other = '%s'\n"
        "drive = 'Q:/dev/nested/thing'\n"
        "posix = '/srv-q/dev/thing'\n"
        "fleet_root = '%s'\n" % (registered.as_posix(), (base / "solo").as_posix()),
        encoding="utf-8",
    )
    monkeypatch.setattr(tempfile, "tempdir", str(other_temp))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(settings / "machine-local"))
    monkeypatch.delenv("COORDINATOR_ALLOW_RM", raising=False)
    values = {
        "home": home.as_posix(),
        "settings": settings.as_posix(),
        "repo": repo.as_posix(),
        "work": (base / "work").as_posix(),
        "fleet": (base / "fleet").as_posix(),
        "group": (base / "fleet" / "group").as_posix(),
        "users": (base / "users").as_posix(),
    }
    return values


def _ask(command, cwd, tool="Bash"):
    out = dispatch_event(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": tool,
            "tool_input": {"command": command},
            "cwd": cwd,
            "session_id": "00000000-0000-0000-0000-000000000001",
        }
    )
    specific = out.get("hookSpecificOutput") or {}
    return specific.get("permissionDecision"), specific.get("permissionDecisionReason") or ""


def _assert_denied(command, cwd, tool="Bash"):
    decision, reason = _ask(command, cwd, tool)
    assert decision == "deny", (command, reason)
    assert any(m in reason for m in _MARKERS), (command, reason)


_BASH_DENIED = [
    "rm -rf /",
    'D=/; rm -rf "$D"',
    "D=/ && rm -rf ${{D}}",
    'export D=/\nrm -rf "$D"',
    'D=; rm -rf "$D/"',
    'D=""; rm -rf "$D"/*',
    'A=/; B=$A; rm -rf "$B"',
    'D={home}; cd "$D" && rm -rf ./*',
    'D=/tmp/x; D=/; rm -rf "$D"',
    '(HOME=/tmp/x); rm -rf "$HOME"',
    "rm -rf /*",
    "rm -rf C:/",
    "rm -rf 'C:\\'",
    "rm -rf D:/",
    "rm -r -f D:/",
    "sudo rm -rf /",
    "sudo -u root rm -rf /",
    "rm -rf /c",
    "rm -rf /d/",
    "rm -rf /mnt/c",
    "rm -rf /c/*",
    "rm -rf ~",
    "rm -rf ~/",
    "rm -rf ~/*",
    "rm -rf ~/.*",
    "rm -rf $HOME",
    "rm -rf ${{HOME}}/",
    'rm -rf "$HOME"/*',
    "rm -fr -- {home}",
    'rm -rf "{home}"',
    "rm --recursive {users}",
    "rm -rf {settings}",
    "rm -rf ~/.agent-coordinator-settings",
    "rm -rf {settings}/*",
    "rm -rf {work}",
    "rm -rf {work}/*",
    "rm -rf {fleet}",
    "rm -rf {group}",
    "rm -rf {group}/*",
    "rm -rf Q:/dev",
    "rm -rf Q:\\dev\\*",
    "rm -rf /srv-q/dev",
    "rm -rf ..",
    "rm -rf ../*",
    "rm -rf ../..",
    "rm -rf ./*",
    "rm -rf *",
    "rm -rf ./.*",
    "rm -rf {repo}/*",
    "rm -rf {group}/other-repo/*",
    "cd / && rm -rf *",
    "cd {work}; rm -rf ./*",
    "cd ~ && rm -rf *",
    "rm -rf build ~",
    "rm -rf build && rm -rf /",
    "bash -c 'rm -rf ~'",
    "timeout 5s rm -rf ~",
    "pushd build; popd; rm -rf ./*",
    "cmd /c rd /s /q D:\\",
    'cmd //c "rd /s /q D:\\"',
    "cmd //c rd //s //q D:\\",
    'cmd /d /s /c "rd /s /q D:\\"',
    'powershell -NoProfile -Command "Remove-Item -Recurse -Force ~"',
    "pwsh -c 'rm -r -fo $HOME'",
    "echo x | xargs rm -rf ~",
    "xargs -0 -n 1 rm -rf /",
    "sudo -n rm -rf ~",
    "timeout -s KILL 10 rm -rf ~",
    "rm -rf ~/{{*,.[!.]*,..?*}}",
    "rm -rf ~/{{.,}}*",
    "rm -rf build/{{a,b}} {{~,x}}",
    "rm -rf ${{HOME:?}}/*",
    "cd ~ && bash -c 'rm -rf ./*'",
    "bash -c 'cd {work} && rm -rf *'",
    "bash -euo pipefail -c 'rm -rf ..'",
    "bash -O extglob -c 'rm -rf ./*'",
    "rm -r -fo build,~",
    "rm -Recurse -Force build,~",
    "env -C build rm -rf ~",
    "bash -lc \"sh -c 'rm -rf ..'\"",
]

_SHARE_ROOTS = [
    "rm -rf '\\\\server\\share'",
    "rm -rf //server/share",
]
if os.name == "nt":
    _BASH_DENIED.extend(_SHARE_ROOTS)


@pytest.mark.parametrize("template", _BASH_DENIED)
def test_bash_form_is_denied(world, template):
    command = template.format(**world)
    _assert_denied(command, world["repo"])


_POWERSHELL_DENIED = [
    "Remove-Item -Recurse -Force C:\\",
    "Remove-Item -Recurse -Force D:\\*",
    "Remove-Item -Recurse -Force ~",
    "Remove-Item -Recurse -Force $HOME",
    "$d = 'C:\\'; Remove-Item -Recurse -Force $d",
    "$env = 'x'; Remove-Item -Recurse -Force $env:USERPROFILE",
    "Remove-Item -Recurse -Force $env:USERPROFILE",
    "Remove-Item -Recurse -Force %USERPROFILE%",
    'Remove-Item -Recurse -Force "$env:USERPROFILE\\*"',
    "Remove-Item -LiteralPath '{home}' -Recurse",
    "Remove-Item -Recurse -Path build,{work}",
    "ri -r -fo {work}",
    "rd /s /q {work}",
    "rd /s/q Q:\\dev",
    "rmdir /s /q Q:\\dev",
    "cmd /c rd /s /q D:\\",
    "Set-Location C:\\; Remove-Item -Recurse -Force *",
    "Remove-Item -Recurse -Force -Path:$HOME",
]


@pytest.mark.parametrize("template", _POWERSHELL_DENIED)
@pytest.mark.parametrize("tool", ["PowerShell", "Bash"])
def test_powershell_form_is_denied(world, template, tool):
    _assert_denied(template.format(**world), world["repo"], tool=tool)


@pytest.mark.parametrize("command", ["rm -rf .", "rm -rf {repo}", "find / -delete"])
def test_already_denied_forms_stay_denied(world, command):
    decision, reason = _ask(command.format(**world), world["repo"])
    assert decision == "deny", (command, reason)


def test_drive_root_from_below_it_is_a_deny(world):
    _assert_denied("rm -rf D:/", "D:/some/where")


def test_home_under_a_tmp_name_is_still_denied(world, monkeypatch):
    monkeypatch.setattr(destructive_rm_support, "_SCRATCH_DIR_NAMES", frozenset({"users"}))
    _assert_denied("rm -rf ~", world["repo"])


def test_home_path_with_a_space_is_denied_quoted(world, monkeypatch):
    spaced = world["users"] + "/some one"
    monkeypatch.setenv("HOME", spaced)
    monkeypatch.setenv("USERPROFILE", spaced)
    _assert_denied('rm -rf "%s"' % spaced, world["repo"])


@pytest.mark.parametrize("content", [None, "[repos\nother = "])
def test_missing_or_malformed_registry_file_keeps_the_other_protections(world, content):
    registry = os.path.join(world["settings"], "machine-local", "registry.local.toml")
    if content is None:
        os.remove(registry)
    else:
        with open(registry, "w", encoding="utf-8") as fh:
            fh.write(content)
    for command in ("rm -rf /", "rm -rf ~", "rm -rf ..", "rm -rf ./*"):
        _assert_denied(command, world["repo"])
    assert _ask("rm -rf {group}".format(**world), world["repo"])[0] != "deny"


@pytest.mark.skipif(os.name == "nt", reason="`//a/b` is a network share on Windows")
def test_doubled_leading_slash_is_an_ordinary_posix_path(world):
    assert _ask("rm -rf //srv-q/other", world["repo"])[0] != "deny"
    _assert_denied("rm -rf /{home}".format(**world), world["repo"])


def test_unreadable_registry_keeps_the_other_protections(world, monkeypatch):
    def boom(*_a, **_k):
        raise OSError("unreadable")

    monkeypatch.setattr("coordinator_core.machine_resolver.load_flat_registry_file", boom)
    for command in ("rm -rf /", "rm -rf ~", "rm -rf .."):
        _assert_denied(command, world["repo"])
    # The storage rule reads the file itself.
    decision, reason = _ask("rm -rf {group}".format(**world), world["repo"])
    assert decision == "deny" and "contains a registered storage root" in reason


_ALLOWED = [
    "rm -rf ~/dev/plain",
    "rm -rf ~/dev",
    'rm -rf "~/dev/old stuff"',
    "rm -rf '{home}/dev/old stuff'",
    "rm -rf ~/dev/plain/*",
    "rm -rf {home}/dev/*.log",
    "rm -rf Q:/other",
    'rm -rf "Q:/dev stuff"',
    "rm -rf /srv-q/other",
    "rm -rf {repo}/node_modules",
    "rm -rf build",
    "rm -rf __pycache__",
    "rm -rf build/*",
    "cd {home}/dev/plain && rm -rf ./*",
    "cd {home}/dev/plain && bash -c 'rm -rf ./*'",
    "cd {home}/dev/plain && sh -c 'rm -rf *'",
    "cd $X && bash -c 'rm -rf *'",
    "bash -c 'rm -rf build'",
    "bash cleanup.sh -c ~",
    "bash -euo pipefail -c 'rm -rf build'",
    "env -C {home}/dev/plain rm -rf ./*",
    "rm -rf build,old",
    "ls build | xargs rm -rf",
    "rm -rf build/{{a,b}} dist",
    'powershell -Command "Remove-Item -Recurse -Force build"',
    "rm -rf scratch/clone",
    "rm -rf scratch/*",
    "rm -rf {work}/scratch",
    "rm -rf {work}/scratch/x",
    "rm docs/a.md",
    "rm -f {home}/note.txt",
    "rm -f ~/note.txt",
    'DIR=build; rm -rf "$DIR"/*',
    'D=build; rm -rf "$D"',
    'D=$(mktemp -d); rm -rf "$D"',
    'D=/; D=$(mktemp -d); rm -rf "$D"',
    'D=`mktemp -d`; rm -rf "$D"/*',
    'D=/; echo "$D"',
    "(cd / && ls); rm -rf build",
    "echo 'cleanup; rm -rf / is refused'",
    'git commit -m "guard: rm -rf ~ and rd /s /q C:\\ are denied"',
    "ls build # ; rm -rf /",
    "rm -rf build 2>/dev/null",
    "cd docs && pushd ~ && popd && rm -rf *",
]
if os.name != "nt":
    _ALLOWED.extend(_SHARE_ROOTS)


@pytest.mark.parametrize("template", _ALLOWED)
def test_neighbour_is_not_denied(world, template):
    command = template.format(**world)
    decision, reason = _ask(command, world["repo"])
    assert decision != "deny", (command, reason)


@pytest.mark.parametrize("command,tool", [
    ('D=/ make clean; rm -rf "$D"', "Bash"),
    ("$d = Join-Path $x 'y'; Remove-Item -Recurse -Force $d", "PowerShell"),
])
def test_a_target_the_line_does_not_spell_out_is_asked_for_and_not_called_protected(world, command, tool):
    decision, reason = _ask(command, world["repo"], tool=tool)
    assert decision == "deny" and "write the path out" in reason and "root" not in reason


@pytest.mark.parametrize(
    "template",
    [
        "Remove-Item -Recurse -Force {home}\\dev\\plain",
        "Remove-Item -Force {home}\\note.txt",
        "rd /s /q build",
        "ri -r -fo Q:\\other",
        "Remove-Item -Recurse -Force build -ErrorAction SilentlyContinue",
        "Remove-Item -Recurse -Force ~ -WhatIf",
        "$d = 'build'; Remove-Item -Recurse -Force $d",
        "Remove-Item -Recurse -Force .\\* -Include *.pyc",
    ],
)
def test_powershell_neighbour_is_not_denied(world, template):
    command = template.format(**world)
    decision, reason = _ask(command, world["repo"], tool="PowerShell")
    assert decision != "deny", (command, reason)


@pytest.mark.parametrize("root", ["temp", "scratch_root"])
def test_temp_and_scratch_roots_holding_a_repo_are_not_denied(world, monkeypatch, root):
    if root == "temp":
        monkeypatch.setattr(tempfile, "tempdir", world["fleet"])
    else:
        monkeypatch.setenv("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", world["fleet"])
    command = "rm -rf {fleet}".format(**world)
    decision, reason = _ask(command, world["repo"])
    assert decision != "deny", (command, reason)


def test_recursive_rmdir_of_a_repository_root_is_denied(world):
    decision, reason = _ask("rmdir /s /q {repo}".format(**world), world["repo"], tool="PowerShell")
    assert decision == "deny", reason


def test_override_releases_the_new_deny(world, monkeypatch):
    _assert_denied("rm -rf {work}".format(**world), world["repo"])
    monkeypatch.setenv("COORDINATOR_ALLOW_RM", "1")
    decision, reason = _ask("rm -rf {work}".format(**world), world["repo"])
    assert not any(m in reason for m in _MARKERS), (decision, reason)


def test_the_check_starts_no_process_and_lists_no_directory(world, monkeypatch):
    def forbidden(*_a, **_k):
        raise AssertionError("process start or directory listing")

    with monkeypatch.context() as patched:
        for name in ("listdir", "scandir", "walk"):
            patched.setattr(os, name, forbidden)
        patched.setattr("subprocess.Popen", forbidden)
        for command in ("rm -rf /", "rm -rf ~/*", "rm -rf ..", "rm -rf ./*"):
            assert destructive_rm_support._protected_rm_target(command, world["repo"]), command


def _mount_table(world, monkeypatch, tmp_path, second_root="/", hidden=False):
    """The world's folder mounted a second time at `second`; `os.stat` answers as the mount would."""
    base = os.path.dirname(world["work"])
    second = tmp_path.resolve() / "second mount"
    second.mkdir()
    rows = [("/", "/"), ("/", base), (second_root, str(second))]
    table = tmp_path / "mountinfo"
    table.write_text("".join(
        "%d 1 259:%d %s %s rw - ext4 /dev/x rw\n" % (i, 1 if i else 9, root, point.replace(" ", "\\040"))
        for i, (root, point) in enumerate(rows)
    ))
    real_stat = os.stat
    below = "%s%s" % (base, second_root.rstrip("/"))

    def behind(path):
        text = os.fspath(path) if not isinstance(path, int) else ""
        return below + text[len(str(second)):] if isinstance(text, str) and (text + "/").startswith(str(second) + "/") else path

    monkeypatch.setattr(protected_rm_target, "_MOUNTINFO", str(table))
    monkeypatch.setattr(os, "stat", lambda p, *a, **k: real_stat(p if hidden else behind(p), *a, **k))
    return str(second)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads the Linux mount table")
class TestSecondMount:
    def _reason(self, world, path, contents=False):
        return destructive_rm_support._protected_reason(path, contents, world["repo"], {})

    @pytest.mark.parametrize("contents", [False, True])
    @pytest.mark.parametrize("inside", ["users/someone", "users", "work", "fleet", "users/someone/.agent-coordinator-settings"])
    def test_a_protected_directory_is_refused_under_its_other_name(self, world, monkeypatch, tmp_path, inside, contents):
        second = _mount_table(world, monkeypatch, tmp_path)
        first = "%s/%s" % (os.path.dirname(world["work"]), inside)
        assert self._reason(world, first, contents)
        assert self._reason(world, "%s/%s" % (second, inside), contents) == self._reason(world, first, contents)

    @pytest.mark.parametrize("inside", ["users/someone/dev/plain", "work/session-repo/docs", "work/scratch/x"])
    def test_an_ordinary_directory_stays_allowed(self, world, monkeypatch, tmp_path, inside):
        assert self._reason(world, "%s/%s" % (_mount_table(world, monkeypatch, tmp_path), inside)) is None

    def test_a_mount_of_a_subfolder_is_followed(self, world, monkeypatch, tmp_path):
        second = _mount_table(world, monkeypatch, tmp_path, second_root="/users")
        assert self._reason(world, second + "/someone") == "is the home directory"

    def test_another_directory_at_the_translated_name_does_not_count(self, world, monkeypatch, tmp_path):
        second = _mount_table(world, monkeypatch, tmp_path, hidden=True)
        os.makedirs(second + "/users/someone")
        assert self._reason(world, second + "/users/someone") is None

    def test_a_link_to_a_protected_directory_may_be_removed(self, world, monkeypatch, tmp_path):
        second = _mount_table(world, monkeypatch, tmp_path)
        link = tmp_path / "link"
        link.symlink_to(second)
        assert self._reason(world, str(link)) is None

    def test_an_unreadable_mount_table_changes_nothing(self, world, monkeypatch):
        monkeypatch.setattr(protected_rm_target, "_MOUNTINFO", "/nonexistent")
        assert self._reason(world, world["home"]) == "is the home directory"
        assert self._reason(world, world["home"] + "/dev/plain") is None
