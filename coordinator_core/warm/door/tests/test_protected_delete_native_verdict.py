"""A recursive delete of a protected directory is refused on every route that has no engine answer.

One table runs through the engine's guard, `protected_rm_target.native_refusal` and the door binary. Every
refusal without an engine must also be the engine guard's refusal. Commands are only ever text here: no test
runs a delete.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from coordinator_core import protected_rm_target
from coordinator_core.testing import git_setup
from coordinator_core.warm.door.tests.test_cold_leg_kill_telemetry import (  # noqa: F401 -- fixture
    _HANG,
    _Harness,
    door,
)
from coordinator_core.warm.tests.door_test_support import (
    WINDOWS_ONLY,
    door_under_default_name,
    make_stub_engine_root,
    pipe_name_for,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.warm_tier]

_SCRATCH = {"scratch", "temp", "tmp"}
#: The nearest repository around this file that sits in no scratch folder; one inside is exempt from the repository rules.
_REPO = next((p for p in Path(__file__).resolve().parents
              if (p / ".git").exists() and not _SCRATCH & {q.casefold() for q in p.parts}), None)
_OP = "hooks.preuse_bash_dispatch"
B, P = "Bash", "PowerShell"

#: `{repo}`, `{parent}`, `{home}` and `{settings}` are filled per run.
_REFUSE = [
    (B, "rm -rf /"), (B, "rm -rf /*"), (B, "sudo rm -rf /"), (B, "rm -rf ~"), (B, "rm -rf ~/"),
    (B, "rm -rf ~/*"), (B, "rm -rf $HOME"), (B, "rm -rf ${{HOME}}/"), (B, 'rm -rf "$HOME"/*'),
    (B, "rm -rf {home}"), (B, "rm -r -f {home}/"), (B, "rm --recursive {home}"), (B, "rm -fR {home}/./"),
    (B, "rm -rf {settings}"), (B, "rm -rf {settings}/*"), (B, "rm -rf {repo}"), (B, "rm -rf {repo}/*"),
    (B, "rm -rf {parent}"), (B, "rm -rf .."), (B, "rm -rf ../*"), (B, "rm -rf ."), (B, "rm -rf ./*"),
    (B, "rm -rf *"), (B, "cd / && rm -rf *"), (B, "rm -rf build {home}"), (B, "env A=1 rm -rf ~"),
    (B, "command rm -rf /"), (B, "nohup rm -rf /"), (B, "time rm -rf ~"), (B, "bash -c 'rm -rf ~'"),
    (B, "bash -lc 'cd / && rm -rf *'"), (B, "echo hi; rm -rf ~"), (B, "(cd ~ && rm -rf ./*)"),
    (B, "echo $((1<<2))\nrm -rf ~"), (B, "python -c 'print(1<<n)'\nrm -rf ~"), (B, "git push --force origin x; rm -rf ~"),
]
#: Run from the home directory, where `{repo}` is some other repository; HOME is then the folder that holds it.
_OTHER_REPO = [
    "rm -rf {repo}", "rm -rf {repo}/", "rm -rf {repo} 2>/dev/null", "rm -rf {repo} >/dev/null 2>&1", "sudo rm -rf {repo}",
    "/bin/rm -rf {repo}", "cd /x && rm -rf {repo}", "bash -c 'rm -rf {repo}'", 'rm -rf "{repo}"', "rm -rf {repo}/*",
    "rm -rf build {repo}", "rm -rf ~/{name}", "rm -rf $HOME/{name}", "rm -rf ${{HOME}}/{name}",
    "cd / && rm -rf {repo}", "env A=1 rm -rf {repo}", "bash -c 'cd /x && rm -rf {repo}'", "{{ rm -rf {repo}; }}",
]
#: Same place; the guard's repository-root leg does not read these as a removal of `{repo}`, so nothing here may refuse.
_ENGINE_ALLOWS = [
    "if [ -d {repo} ]; then rm -rf {repo}; fi", "for i in 1; do rm -rf {repo}; done", "echo | xargs rm -rf {repo}",
    "ls build | xargs -n 1 rm -rf {repo}", "builtin rm -rf {repo}", "doas rm -rf {repo}", "cd sub && cd .. && rm -rf ../{name}",
    "ls; Remove-Item -Recurse -Force {repo} & wait", "test -d x && $x = 1; Remove-Item -Recurse {repo}",
    "if Get-Item x | Remove-Item -Recurse {repo}; then ls; fi", "case x in x) bash -c 'rm -rf {repo}';; esac",
]
_WINDOWS_ALLOWS = ["rm -rf {msys}", "rm -rf /mnt{msys}", "rm -rf /cygdrive{msys}", 'sudo rm -rf "{msys}"']
if os.name == "nt":
    _ENGINE_ALLOWS += _WINDOWS_ALLOWS
#: The first three forms with a target every leg protects.
_STILL_REFUSED = ["if true; then rm -rf ~; fi", "for i in 1; do rm -rf /; done", "echo | xargs rm -rf ~", "cd sub && cd .. && rm -rf ~"]
_ALLOW = [
    (B, "rm -rf build"), (B, "rm -rf node_modules"), (B, "rm -rf ./some-folder/cache"),
    (B, "rm -rf ~/some-ordinary-folder"), (B, "rm -rf {home}/some-ordinary-folder/*"), (B, "rm -f ~/some-file.txt"),
    (B, "rm -f ./some-file.txt"), (B, "rm -rf /tmp/some-scratch-folder"), (B, "cd some-folder && rm -rf ./*"),
    (B, 'DIR=build; rm -rf "$DIR"/*'), (B, "DIR=build; rm -rf $DIR"), (B, 'rm -rf "$TMPDIR/x"'), (B, "rm -rf -- some-folder"),
    (B, "echo 'rm -rf /'"), (B, "echo hi # ; rm -rf /"), (B, 'git commit -m "rm -rf /"'), (B, "rm {home}"),
    (B, "(cd / && ls); rm -rf some-folder"), (B, "grep -r / ."), (B, "ls -R ~"), (B, "rm -rf {repo}/some-folder"),
    (P, "Remove-Item -Recurse -Force .\\build"), (P, "Remove-Item $HOME\\some-file.txt"),
    (P, "Remove-Item -Recurse -Force $env:TEMP\\some-scratch-folder"), (P, "rd /s /q build"),
    (P, "$dir='build'; Remove-Item -Recurse -Force $dir"), (P, "Remove-Item -Recurse -Force ~ -WhatIf"),
    (P, "Remove-Item -Recurse:$false ~"), (P, "Remove-Item -Recurse ~\\* -Include *.tmp"),
    (P, "Get-ChildItem -Recurse ~"), (P, "Write-Output 'Remove-Item -Recurse ~'"),
    (P, "Remove-Item -Recurse some-folder,other-folder"),
    (B, "RM -rf /"), (B, "rm -rf some-folder \\\n  other-folder"), (B, "cat > notes <<EOF\nrm -rf /\nEOF\nls"),
    (B, "cat <<'!'\nrm -rf ~\n!"),
]
#: Beside `{settings}` itself: a folder directly in it, under every name, and the drives of a Mac.
_SETTINGS_NAMES = ["{settings}", "~/.agent-coordinator-settings", "~/.coordinator-claude-settings", "$HOME/.coordinator-claude-settings"]
_REFUSE += [(B, f"rm -rf {name}/{rest}") for name in _SETTINGS_NAMES for rest in ("state", "state/", "state/*", "machine-local/../bin")]
_REFUSE += [(B, f"rm -rf {name}{rest}") for name in _SETTINGS_NAMES[1:] for rest in ("", "/", "/*")]
_REFUSE += [
    (B, "cd ~/.agent-coordinator-settings && rm -rf state"), (B, "xargs rm -rf ~/.agent-coordinator-settings/bin"),
    (B, "rm -rf ~/.agent-coordinator-settings/scratch"), (B, "if x; then rm -rf {settings}/state; fi"),
    (P, "Remove-Item -Recurse -Force ~/.coordinator-claude-settings/state"),
    (P, "Remove-Item -Recurse $HOME\\.agent-coordinator-settings\\machine-local\\"),
    (B, "rm -rf /Volumes"), (B, "rm -rf /Volumes/"), (B, "rm -rf /Volumes/*"), (B, "rm -rf /Volumes/X"), (B, "rm -rf /Volumes/X/"),
    (B, "rm -rf /Volumes/X/*"), (B, "rm -rf '/Volumes/Macintosh HD'"), (B, "rm -rf '/Volumes/Macintosh HD/'*"),
    (B, "sudo rm -rf /System/Volumes/Data"), (B, "rm -rf /System/Volumes/Data/"), (B, "rm -rf /System/Volumes/Data/*"),
    (B, "cd /Volumes/X && rm -rf ./*"), (B, "cd /Volumes && rm -rf X"),
]
_ALLOW += [(B, f"rm -rf {name}/{rest}") for name in _SETTINGS_NAMES
           for rest in ("cache/old", "cache/old/", "cache/old/*", "scratch/run-1")]
_ALLOW += [(B, f"rm -rf {name}/state/some/deep/folder") for name in _SETTINGS_NAMES[1:]]
_PYTHON_ROOTS = [(B, "rm -rf {settings}/state/some/deep/folder")]
_PYTHON_ROOTS += [(B, "find {settings}/state/old -delete"), (B, "rm -rf ~/.ssh/keys"),
                  (P, "Remove-Item -Recurse ~/.claude/projects/chat"), (B, "rm -rf ~/.claude/tasks/*")]
_ALLOW += [
    (B, "rm -rf ~/.agent-coordinator-settings-old/x"), (B, "rm -rf ~/.coordinator-claude-settings.retired-1"),
    (B, "rm -f ~/.agent-coordinator-settings/some.lock"), (B, "ls ~/.agent-coordinator-settings/state"),
    (P, "Remove-Item -Recurse ~/.agent-coordinator-settings/state/some/deep/folder"),
    (B, "rm -rf /Volumes/X/project"), (B, "rm -rf /Volumes/X/project/build"), (B, "rm -rf /Volumes/X/project/*"),
    (B, "rm -rf /VolumesX"), (B, "rm -rf ./Volumes/X"), (B, "rm -rf /System/Volumes/Data/project/build"), (B, "ls -R /Volumes/X"),
]
if os.name == "nt":
    _REFUSE += [
        (B, "rm -rf C:/"), (B, "rm -rf /c"), (B, "rm -rf /c/"),
        (P, "Remove-Item -Recurse -Force C:\\"), (P, "Remove-Item -Recurse -Force C:\\*"),
        (P, "Remove-Item -Recurse -Force ~"), (P, "Remove-Item -Recurse -Force $HOME"),
        (P, "Remove-Item -Recurse -Force $env:USERPROFILE"), (P, "Remove-Item -Recurse -Force ${{env:USERPROFILE}}\\*"),
        (P, "Remove-Item -Path:C:\\ -Rec"), (P, "Remove-Item build,C:\\ -Recurse"), (P, "ri -r -fo C:\\"),
        (P, "del -r C:\\"), (P, "rd /s /q C:\\"), (P, "cmd /c rd /s /q C:\\"), (P, 'cmd /c "rd /s /q %USERPROFILE%"'),
        (P, "del /s /q C:\\*"), (P, "pwsh -Command Remove-Item -Recurse C:\\"),
    ]
_REFUSE += [(B, c) for c in (
    "find / -delete", "find ~ -delete", "find ~/ -type f -delete", "find // -delete", "find /c -delete",
    "find C:/ -delete", "find 'C:\\' -delete", "find / -name '*.log' -delete", "sudo find / -delete", "/usr/bin/find / -delete",
    "find -L / -delete", "A=1 nice find / -delete", "ls; find / -delete", "cd x && find ~ -delete",
    "bash -c 'find / -delete'", "find / -exec rm -rf {{}} +", "find ~ -execdir /bin/rm {{}} \\;", "find / -ok rm {{}} \\;", "find / -exec rmdir {{}} +", "find / -exec unlink {{}} \\;",
    "find $HOME -delete", 'find "$HOME" -name x -delete', "find ${{HOME}}/ -delete", "find build / -delete", "find / -maxdepth 1 -delete",
    "sudo -n find / -delete", "timeout 5 find / -delete", "(find / -delete)", "( find / -delete )", "sudo bash -c 'find / -delete'", "{{ find / -delete; }}")]
_ALLOW += [(B, c) for c in (
    "find build -name '*.pyc' -delete", "find /tmp/x -delete", "find ~/some-folder -delete", "find ./build -name '*.pyc' -delete",
    "find . -name x -print", "find -name x -print",
    "echo 'find / -delete'", "git commit -m 'find / -delete'", "echo hi # find / -delete", "cat <<EOF\nfind / -delete\nEOF")]
#: A deleting `find` empties its start folders, so each is judged as `rm -rf` of what is in it; `{repo}` is the session's folder.
_FIND_REFUSE = [
    "find {home} -delete", "find {home}/ -type f -delete", "find {home} -name '*' -exec rm -rf {{}} +", "find '{home}' -mindepth 1 -delete",
    "find ~ -print0 | xargs -0 rm -rf", "find {home} -type f | sudo xargs -n 5 rm -f", "(find ~ -print0) | xargs -0 rm", "find -O3 / -delete", "find /mnt/c -delete",
    "find / \\( -name x -o -name y \\) -delete", "find ~ -name '*.log' -delete", "find {settings} -name '*.log' -delete", "find {settings}/state -delete",
    "find {repo} -delete", "find {repo}/ -type f -delete", "find . -delete", "find -delete", "find .. -delete", "find ./* -delete", "find build . -delete",
    "find .git -delete", "find {repo}/.git -type f -delete", "find . -exec rm -rf {{}} +", "find . -print0 | xargs -0 rm -rf",
    "cd some-folder && find .. -delete", "bash -c 'find . -delete'", "find . -name '*' -delete", "find . -name '.*' -delete",
    "find . ! -name keep -delete", "find . \\! -name keep -delete", "find . -name x -o -delete", "find . -delete -name x",
    "find . -path ./x -prune -o -delete", "find . \\( -name x -o -size 1 \\) -delete",
    "find . -empty -delete", "find . -type f -empty -delete", "find . -type d -delete", "find . -type d ! -empty -delete",
    "find . ! -type d -empty -delete", "find . -type d -o -empty -delete", "find {home} -type d -empty -delete", "find / -type d -empty -delete",
    "find / -exec sh -c 'rm x' +", "find ~ -exec sh -c 'rm -rf \"$1\"' _ {{}} \\;", "find {home} -type d -exec bash -lc 'cd \"$0\" && rm -rf ./*' {{}} \\;",
    "find . -exec sudo sh -c 'ls; for f; do rm -f \"$f\"; done' _ {{}} +", "find ~ -print0 | xargs -0 sh -c 'rm -rf \"$@\"' _",
    "find ~ -execdir /bin/sh -c \"bash -c 'rm -rf {{}}'\" \\;",
]
_FIND_ALLOW = [
    "find build -delete", "find .  -name '*.pyc' -delete", "find {repo} -name '*.pyc' -delete", "find -name '*.pyc' -delete",
    "find . -type d -name __pycache__ -exec rm -rf {{}} +", "find . \\( -name '*.pyc' -o -name '*.pyo' \\) -delete",
    "find . -name node_modules -prune -exec rm -rf {{}} +", "find . -path './build/*' -delete", "find . -regex '.*\\.pyc$' -delete",
    "find . -iname '*.TMP' -print0 | xargs -0 rm -f", "find . ! -path './.git/*' -name '*.bak' -delete",
    "find {settings}/state -name '*.log' -delete", "cd build && find . -delete", "find ~/some-folder -delete", "find /tmp/some-folder -delete",
    "find . -type d -empty -delete", "find {repo} -empty -type d -delete", "find . -mindepth 1 -type d -empty -exec rmdir {{}} +",
    "find . \\( -type d -empty -o -name '*.pyc' \\) -delete", "find . -type d -empty -print0 | xargs -0 rmdir",
    "find . -name '*.pyc' -exec sh -c 'rm \"$1\"' _ {{}} \\;", "find . -exec sh -c 'echo rm' \\;", "find ~ -exec sh -c 'grep rm \"$1\"; ls' _ {{}} \\;",
    "find . -exec sh rm {{}} \\;", "find ~ -print0 | xargs -0 sh -c 'echo rm \"$@\"' _",
    "find . -type f | xargs grep x", "find . -name '*.py'", "find ~ -name x -print", "find $DIR -delete", "echo 'find . -delete'",
    "git commit -m 'find {repo} -delete'", "find . -exec grep rm {{}} +", "find . -type f -exec grep -l rm {{}} \\;", "find . -exec sudo ls rm {{}} +", "find . -type f; ls",
]
if os.name == "nt":
    _FIND_REFUSE += ["find {msys_home} -delete", "find /d -delete", "find D:/ -exec rm {{}} +"]
_REFUSE += [(B, c) for c in _FIND_REFUSE]
_ALLOW += [(B, c) for c in _FIND_ALLOW]
#: Refused by the engine's guards, allowed with the not-checked note when no engine answers.
_KNOWN_GAPS = [(B, "find / -name x"), (B, "rm -rf $(echo /)"), (B, "rm -rf {repo}/.git/HEAD"), (B, "rm {repo}/.git/HEAD")]
#: A repository's `.git` and the folders in it: the engine's guard reads each of these as a removal of the git store.
_GIT_STORE = ["rm -rf .git", "rm -rf ./.git/", "rm -fr {repo}/.git", 'rm -rf "{repo}/.git"', "rm -rf .git/objects", "rm -rf {repo}/.git/refs/",
              "rm -rf build .git", "sudo rm -rf .git", "/bin/rm -rf .git", "ls; rm -rf .git", "cd {repo} && rm -rf .git", "rm -rf build/../.git",
              "bash -c 'rm -rf .git'", "rm -rf .git 2>/dev/null", "rm -rf .git || true", "rm -rf .git && ls", "rm -rf .git build", "rm -rf .git/objects .git/refs"]
_GIT_STORE += ["rm -rf .git/*", "rm -rf {repo}/.git/*", "rm -rf ./.git/objects/*", "rm -rf .git/{{objects,refs}}", "rm -rf .git/{{no-such,refs}}",
               "rm -rf .git/{{*,.*}}", "cd .git && rm -rf ./*", "cd .git && rm -rf objects", "bash -c 'rm -rf .git/*'", "if true; then rm -rf .git; fi",
               "ls | xargs rm -rf .git/objects", "rm -rf build .git/refs/*"]
if os.name == "nt" or sys.platform == "darwin":
    _GIT_STORE += ["rm -rf .GIT", "rm -rf {repo}/.Git/objects", "rm -rf .GIT/*", "find .GIT -delete"]
_REFUSE += [(B, c) for c in _GIT_STORE] + [(P, "Remove-Item -Recurse -Force .git"), (P, "Remove-Item -Recurse -Force {repo}/.git/objects")]
_ALLOW += [(B, "rm -rf .git-old"), (B, "rm -rf build/.git"), (B, "ls .git"), (B, "echo 'rm -rf .git'"),
           (B, "rm -f .git/index.lock"), (B, "git commit -m 'rm -rf .git'"), (B, "rm -rf /tmp/some-repo/.git"), (B, "rm -rf .git/no-such-folder"),
           (B, "rm -rf .git/no-such-folder/*"), (B, "rm -rf .git-old/*"), (B, "rm -rf build/{{.git,x}}"), (B, "rm -f .git/*.lock"),
           (B, "rm -rf /tmp/some-repo/.git/*"), (B, "find .git/objects -type f -empty -delete")]
if sys.platform.startswith("linux"):
    _ALLOW += [(B, "rm -rf .GIT"), (B, "rm -rf .GIT/*")]


@pytest.fixture
def places(tmp_path, monkeypatch) -> dict[str, str]:
    if _REPO is None:
        pytest.skip("no repository outside a scratch folder")
    home, settings = tmp_path / "home", tmp_path / "home" / "settings-home"
    settings.mkdir(parents=True)
    # trap: the guard's touch record goes to the session hub of the process directory, here a real repository.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.delenv("COORDINATOR_ALLOW_RM", raising=False)
    named = {"repo": _REPO, "parent": _REPO.parent, "home": home, "settings": settings}
    named = {k: str(v).replace("\\", "/") for k, v in named.items()}
    return {**named, "msys_home": "/" + named["home"][0].lower() + named["home"][2:]}


def _payload(tool: str, command: str, places: dict[str, str]) -> dict:
    return {"hook_event_name": "PreToolUse", "session_id": "protected-delete", "tool_name": tool,
            "cwd": places["repo"], "tool_input": {"command": command.format(**places)}}


def _engine_denies(payload: dict) -> bool:
    from coordinator_core.bash_guards.dispatch import evaluate_payload_json

    out = evaluate_payload_json(json.dumps(payload))
    return ((out or {}).get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"


def _run_door(exe, root: Path, payload: dict) -> str:
    env = dict(os.environ, COORDINATOR_DOOR_ENGINE_ROOT=str(root), COORDINATOR_DOOR_STDIN_MODE="hook")
    proc = subprocess.run([str(exe), _OP], input=json.dumps(payload).encode(), capture_output=True, env=env,
                          cwd=str(root), timeout=60, **no_console_creationflags())
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.decode("utf-8", "replace")


def _reason(stdout: str) -> str | None:
    hook = json.loads(stdout).get("hookSpecificOutput") or {}
    return hook["permissionDecisionReason"] if hook.get("permissionDecision") == "deny" else None


@pytest.mark.parametrize("tool,command", _REFUSE)
def test_the_fallback_refuses_and_so_does_the_engine(places, tool, command):
    payload = _payload(tool, command, places)
    assert protected_rm_target.native_refusal(payload)
    assert _engine_denies(payload)


@pytest.mark.parametrize("tool,command", _ALLOW + _KNOWN_GAPS)
def test_the_fallback_allows(places, tool, command):
    assert protected_rm_target.native_refusal(_payload(tool, command, places)) is None


@pytest.mark.parametrize("tool,command", _ALLOW)
def test_the_engine_has_no_protected_target_refusal_for_an_allowed_row(places, tool, command):
    from coordinator_core.bash_guards import _dc_rm

    payload = _payload(tool, command, places)
    text = payload["tool_input"]["command"]
    assert "BLOCKED: recursive delete of" not in json.dumps(_dc_rm.check_destructive_rm(text, "x", payload=payload))


def test_a_link_and_a_file_in_the_settings_home(places):
    """The older name is a link on a migrated box: dropping it hides the settings. A file, or a link in it, is no folder."""
    home = Path(places["home"])
    (home / ".agent-coordinator-settings" / "state").mkdir(parents=True)
    (home / ".agent-coordinator-settings" / "one.lock").write_text("x", encoding="utf-8")
    try:
        (home / ".coordinator-claude-settings").symlink_to(home / ".agent-coordinator-settings", target_is_directory=True)
        (home / ".agent-coordinator-settings" / "linked").symlink_to(home, target_is_directory=True)
    except OSError:
        pytest.skip("this account may not make links")
    for target, refused in ((".coordinator-claude-settings", True), (".coordinator-claude-settings/state", True),
                            (".agent-coordinator-settings/one.lock", False), (".agent-coordinator-settings/linked", False)):
        payload = _payload(B, f"rm -rf ~/{target}", places)
        assert bool(protected_rm_target.native_refusal(payload)) is refused, target
        assert _engine_denies(payload) is refused, target


def test_only_the_settings_home_and_a_drive_count_as_links(places, monkeypatch):
    """The same rule on an account that may not make links."""
    monkeypatch.setattr(protected_rm_target.os.path, "islink", lambda path: True)
    for target, refused in (("~/.coordinator-claude-settings", True), ("/", True), ("~/.coordinator-claude-settings/state", False),
                            ("~/.coordinator-claude-settings/state/", True), ("~", False)):
        assert bool(protected_rm_target.native_refusal(_payload(B, f"rm -rf {target}", places))) is refused, target


def test_a_link_in_the_git_store_is_followed_only_with_a_slash(places, tmp_path, monkeypatch):
    store = tmp_path / "some-folder" / ".git"
    for name in ("objects", "refs"):
        (store / name).mkdir(parents=True)
    (store / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    try:
        (store / "linked").symlink_to(store / "objects", target_is_directory=True)
    except OSError:
        pytest.skip("this account may not make links")
    # The rule itself: pytest's own folder is a temp folder, which every leg exempts.
    monkeypatch.setattr(protected_rm_target, "_maybe_scratch", lambda *a: False)
    judge = protected_rm_target._native_judge(str(tmp_path))
    base = protected_rm_target._canonical(str(store))
    for tail, refused in (("linked", False), ("linked/", True), ("linked/*", True), ("objects", True), ("HEAD", False)):
        assert bool(protected_rm_target.protected_target(f"rm -rf '{base}/{tail}'", base, judge)) is refused, tail


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="a drive mounted twice")
def test_a_protected_folder_is_refused_under_a_second_mount(places, monkeypatch):
    real = protected_rm_target._real_id
    monkeypatch.setattr(protected_rm_target, "_real_id",
                        lambda path: real(path[len("/second"):] or "/") if (path + "/").startswith("/second/") else real(path))
    for target, refused in (("", True), ("{home}", True), ("{home}/*", True), ("{parent}", True), ("{settings}", True), ("{settings}/state", True),
                            ("{home}/some-ordinary-folder", False), ("{settings}/state/some/deep", False)):
        Path(places["settings"], "state", "some", "deep").mkdir(parents=True, exist_ok=True)
        assert bool(protected_rm_target.native_refusal(_payload(B, f"rm -rf /second{target}", places))) is refused, target


def test_every_folder_above_a_home_is_a_place_and_none_above_a_settings_home(monkeypatch):
    ids: dict[str, tuple[int, int]] = {}
    monkeypatch.setattr(protected_rm_target, "_real_id", lambda path: ids.setdefault(path, (1, len(ids))))
    found = protected_rm_target._places({"/a/b/c/d"}, {"/s/t/settings"})
    assert sorted(found.values()) == ["/", "/a", "/a/b", "/a/b/c", "/a/b/c/d", "/s/t/settings"]
    assert protected_rm_target._places(set(), {"/s/t/settings"}) == {ids["/s/t/settings"]: "/s/t/settings"}


def test_the_door_knows_every_record_folder():
    from coordinator_core.bash_guards import _rm_untracked
    from coordinator_core.session.record_homes import HOMES

    text = (Path(protected_rm_target.__file__).parent / "warm" / "door" / "door_core.c").read_text(encoding="utf-8")

    def words(name: str) -> set[str]:
        return set(re.findall(r'"([^"]+)"', re.search(name + r"\[\] = \{(.*?)\};", text, re.DOTALL).group(1)))

    assert words("pr_record_homes") == HOMES - _rm_untracked._REBUILDABLE_HOMES
    assert words("pr_disposable_state") == _rm_untracked._DISPOSABLE_STATE
    assert words("pr_cache_dirs") == _rm_untracked._CACHE_DIRS
    assert words("pr_cache_files") == set(_rm_untracked._CACHE_FILES)
    assert words("pr_docs_output") == _rm_untracked._DOCS_OUTPUT
    assert words("pr_record_files") == set(_rm_untracked._RECORD_FILES)


_RECORDS_REFUSE = [
    (B, "rm -rf state"), (B, "rm -rf ./state/"), (B, "rm -rf state/*"), (B, "rm -rf state/handoffs"), (B, "rm -rf state/{warp,handoffs}"),
    (B, "rm -rf src docs"), (B, "rm -rf docs/*"), (B, "cd state && rm -rf *"), (B, "ls | xargs rm -rf state/handoffs"),
    (B, "if true; then rm -rf docs; fi"), (B, "bash -c 'rm -rf state/handoffs'"), (B, "rm -rf state/warp"),
    (P, "Remove-Item -Recurse -Force state"), (P, "Remove-Item -Recurse -Force state/handoffs"),
]
_RECORDS_ALLOW = [
    (B, "rm -rf state/sizings"), (B, "rm -rf state/sizings/*"), (B, "rm -rf state/scratch"), (B, "rm -rf state/mise-workflows"),
    (B, "rm -rf state/warp/run-1"), (B, "rm -rf src"), (B, "rm -rf no-such/state"), (B, "rm -f state/handoffs/h.md"),
    (B, "find state/handoffs -mtime +9 -delete"), (B, "echo 'rm -rf state'"),
]


@pytest.fixture
def record_repo(tmp_path, monkeypatch) -> Path:
    if _SCRATCH & {part.casefold() for part in tmp_path.parts}:
        pytest.skip("scratch folders are exempt: run with --basetemp outside every folder named tmp, temp or scratch")
    (tmp_path / "os-temp").mkdir()
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(tmp_path / "os-temp"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "os-temp"))
    home = tmp_path / "home"
    (home / "settings-home").mkdir(parents=True)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home / "settings-home"))
    monkeypatch.delenv("COORDINATOR_ALLOW_RM", raising=False)
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "fleet" / "repo"
    ignored = ("state/handoffs/h.md", "state/scratch/x.log", "state/warp/run-1/raw/o.log", "state/mise-workflows/w.log", "docs/x.log")
    kept = ("src/a.py", "docs/plans/p.md", "state/sizings/s.yaml", "state/warp/run-1/plan.md")
    for rel in ignored + kept + (".gitignore",):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("*.log\nstate/handoffs/\ndocs/_build/\ndocs/out/\n" if rel == ".gitignore" else "x\n", encoding="utf-8")
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "seed"]):
        git_setup.run(["git", *args], cwd=root, check=True, capture_output=True, **no_console_creationflags())
    return root


def test_a_record_folder_with_an_ignored_file_is_refused_on_every_route(door, record_repo, tmp_path, monkeypatch):
    harness = _Harness(door, tmp_path, "print('{}')\n", monkeypatch)
    wrong = []
    try:
        for refused, rows in ((True, _RECORDS_REFUSE), (False, _RECORDS_ALLOW)):
            for tool, command in rows:
                payload = _payload(tool, "", {"repo": str(record_repo).replace("\\", "/")})
                payload["tool_input"]["command"] = command
                got = (bool(_reason(_run_door(harness._exe, harness.root, payload))),
                       bool(protected_rm_target.native_refusal(payload)), _engine_denies(payload))
                if got != (refused,) * 3:
                    wrong.append((command, got))
    finally:
        harness.close()
    assert not wrong


def _every_route(harness, payload: dict) -> tuple[bool, bool, bool]:
    return (bool(_reason(_run_door(harness._exe, harness.root, payload))),
            bool(protected_rm_target.native_refusal(payload)), _engine_denies(payload))


def test_built_docs_may_go_and_a_record_among_them_may_not(door, record_repo, tmp_path, monkeypatch):
    harness = _Harness(door, tmp_path, "print('{}')\n", monkeypatch)
    payload = _payload(B, "rm -rf docs", {"repo": str(record_repo).replace("\\", "/")})
    (record_repo / "docs" / "x.log").unlink()
    for rel in ("docs/_build/index.json", "docs/out/page.html"):
        (record_repo / rel).parent.mkdir()
        (record_repo / rel).write_text("x\n", encoding="utf-8")
    try:
        assert _every_route(harness, payload) == (False,) * 3
        (record_repo / "docs" / "out" / "note.md").write_text("x\n", encoding="utf-8")
        assert _every_route(harness, payload) == (True,) * 3
    finally:
        harness.close()


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs a folder its owner cannot list")
def test_a_folder_that_cannot_be_listed_ends_the_doors_walk(door, record_repo, tmp_path, monkeypatch):
    harness = _Harness(door, tmp_path, "print('{}')\n", monkeypatch)
    payload = _payload(B, "rm -rf state/handoffs", {"repo": str(record_repo)})
    shut = record_repo / "state" / "handoffs"
    try:
        shut.chmod(0)
        assert _reason(_run_door(harness._exe, harness.root, payload)) is None
    finally:
        shut.chmod(0o755)
        harness.close()


def _broken_indexes(good: bytes) -> dict[str, bytes]:
    """`good` is a version 2 index of plain entries; each value is one git would not read as it stands."""
    count, at, starts = int.from_bytes(good[8:12], "big"), 12, []
    for _ in range(count):
        starts.append(at)
        at += (62 + int.from_bytes(good[at + 60:at + 62], "big") % 0x1000 + 8) // 8 * 8
    body, entries, tail = good[12:at], [good[a:b] for a, b in zip(starts, starts[1:] + [at])], b"\1" * 20
    extended = bytearray(entries[0])
    extended[60] |= 0x40

    def stages(*numbers: int) -> bytes:
        """The first path once per number, as in a conflict."""
        rows = [bytearray(entries[0]) for _ in numbers]
        for row, number in zip(rows, numbers):
            row[60] |= number << 4
        return index(b"".join(rows + entries[1:]), count + len(numbers) - 1)

    def index(entries: bytes, number: int = count, after: bytes = b"", version: int = 2) -> bytes:
        return b"DIRC" + version.to_bytes(4, "big") + number.to_bytes(4, "big") + entries + after + tail

    return {
        "version 4": index(body, version=4), "half a file": good[: len(good) // 2], "empty": b"",
        "too many entries": index(body, 2**32 - 1), "one entry more than there is": index(body, count + 1),
        "last entry cut in its padding": index(body[:-1]), "last name runs into the checksum": index(body.rstrip(b"\0")),
        "extended flag in version 2": index(bytes(extended) + b"".join(entries[1:])),
        "out of order": index(b"".join(reversed(entries))),
        "a path twice": stages(0, 0), "a path plain and in conflict": stages(0, 2),
        "a stage twice": stages(2, 2), "stages out of order": stages(3, 1),
        "an extension past the end": index(body, after=b"TREE" + (2**31).to_bytes(4, "big")),
        "an extension one byte too long": index(body, after=b"TREE\0\0\0\5abcd"),
        "a cut extension header": index(body, after=b"TREE\0"),
        "a split index": index(body, after=b"link\0\0\0\0"), "a sparse index": index(body, after=b"sdir\0\0\0\0"),
        "an unknown extension git must know": index(body, after=b"abcd\0\0\0\0"),
    }


def test_an_index_the_door_cannot_read_gives_no_verdict(door, record_repo, tmp_path, monkeypatch):
    harness = _Harness(door, tmp_path, "print('{}')\n", monkeypatch)
    payload = _payload(B, "rm -rf state", {"repo": str(record_repo).replace("\\", "/")})
    index = record_repo / ".git" / "index"
    good = index.read_bytes()
    try:
        assert "state/" in _reason(_run_door(harness._exe, harness.root, payload))
        for name, bad in _broken_indexes(good).items():
            index.write_bytes(bad)
            assert _reason(_run_door(harness._exe, harness.root, payload)) is None, name
        index.unlink()
        assert _reason(_run_door(harness._exe, harness.root, payload)) is None
    finally:
        harness.close()


def _elsewhere(places, command: str, home: str | None = None) -> dict:
    repo = places["repo"]
    msys = "/" + repo[0].lower() + repo[2:]
    payload = _payload(B, command, {**places, "name": Path(repo).name, "msys": msys})
    return {**payload, "cwd": home or places["home"]}


@pytest.fixture
def beside(places, tmp_path, monkeypatch) -> dict[str, str]:
    """The session runs in an ordinary folder; HOME is the folder that holds the other repository."""
    if (_REPO.parent / ".git").exists():
        pytest.skip("the repository sits in another one")
    monkeypatch.setenv("HOME", places["parent"])
    monkeypatch.setenv("USERPROFILE", places["parent"])
    return places


@pytest.mark.parametrize("command", _OTHER_REPO)
def test_a_repository_that_is_not_the_sessions_is_refused(beside, command):
    payload = _elsewhere(beside, command)
    assert protected_rm_target.native_refusal(payload)
    assert _engine_denies(payload)


def _guard_alone(monkeypatch):
    """The engine's guard with git asked once per question and nothing recorded."""
    from coordinator_core.bash_guards import _dc_git_probe, _dc_rm

    real, asked = _dc_git_probe._run_git, {}

    def once(args, cwd=None, *rest, **named):
        key = (tuple(args), cwd)
        if key not in asked:
            asked[key] = real(args, cwd, *rest, **named)
        return asked[key]

    monkeypatch.setattr(_dc_git_probe, "_run_git", once)
    monkeypatch.setattr(_dc_rm, "_rm_flush_touch", lambda *a, **k: None)
    return lambda payload: _dc_rm.check_destructive_rm(payload["tool_input"]["command"], "x", payload=payload)


@pytest.mark.parametrize("command", _ENGINE_ALLOWS)
def test_a_form_the_guard_does_not_read_is_not_refused_without_it(beside, command, monkeypatch):
    payload = _elsewhere(beside, command)
    assert _guard_alone(monkeypatch)(payload) is None
    assert protected_rm_target.native_refusal(payload) is None


@pytest.mark.parametrize("command", _STILL_REFUSED)
def test_home_and_roots_stay_refused_in_those_forms(places, command, monkeypatch):
    payload = _payload(B, command, places)
    assert _guard_alone(monkeypatch)(payload)
    assert protected_rm_target.native_refusal(payload)


def test_the_fallback_refuses_nothing_the_guard_allows_across_compound_forms(beside, monkeypatch):
    guard = _guard_alone(monkeypatch)
    paths = ["{repo}", '"{repo}"', "{repo}/", "{repo}/*", "~/{name}", "$HOME/{name}", "../{name}", "~", "/", "{home}/x", "{repo}/.git", "~/{name}/.git/objects"]
    paths += ["{msys}", "/mnt{msys}", "{msys}/*"] if os.name == "nt" else []
    verbs = ["rm -rf %s", "/bin/rm -rf %s", "sudo -n rm -rf %s", "xargs rm -rf %s", "echo x | xargs sudo rm -rf %s", "timeout 5 rm -rf %s",
             "busybox rm -rf %s", "bash -c 'rm -rf %s'", "bash -c 'if x; then rm -rf %s; fi'", "eval 'rm -rf %s'", "cmd /c rd /s /q %s",
             "git rm -rf %s", "rm -rf a %s b 2>/dev/null", "Remove-Item -Recurse -Force %s", "rd /s /q %s", "Remove-Item a,%s -Recurse"]
    frames = ["%s", "if [ -d x ]; then %s; fi", "for i in 1; do %s; done", "ls\n%s", "cd sub && cd .. && %s", "cd ..; %s", "(cd sub && %s)",
              "D=a; cd $D && cd {home} && %s", "if (Test-Path x) {{ %s }}", "f() {{ %s; }}; f", "[ -d x ] && {{ %s; }}"]
    stricter, refused = [], 0
    for frame in frames:
        for verb in verbs:
            for path in paths:
                payload = _elsewhere(beside, frame % (verb % path))
                if protected_rm_target.native_refusal(payload):
                    refused += 1
                    if not guard(payload):
                        stricter.append(payload["tool_input"]["command"])
    assert refused > 300 and not stricter


def test_the_fallback_reads_an_rm_segment_with_the_guards_own_words():
    from coordinator_core.bash_guards import _dc_shell_text, destructive_rm_support

    assert protected_rm_target._RM_WRAPPER_WORDS == _dc_shell_text._RM_WRAPPER_WORDS
    assert protected_rm_target._rm_is_rm_segment is destructive_rm_support._rm_is_rm_segment


def _long_lists(target: str) -> list[str]:
    return ["rm -rf " + " ".join([f"a{i:05}" for i in range(at)] + [target] + [f"b{i:05}" for i in range(count - at)])
            for count in (200, 300, 6000) for at in (0, count // 2, count)]


def test_every_operand_of_a_long_list_is_judged(door, beside, tmp_path, monkeypatch):
    harness = _Harness(door, tmp_path, "print('{}')\n", monkeypatch)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", beside["settings"])
    try:
        for target in ("~", "/", "{repo}"):
            for command in _long_lists(target):
                payload = _elsewhere(beside, command)
                assert protected_rm_target.native_refusal(payload), command[:60]
                assert _reason(_run_door(harness._exe, harness.root, payload)), (target, len(command))
        assert protected_rm_target.native_refusal(_elsewhere(beside, _long_lists("x")[-1])) is None
    finally:
        harness.close()


@pytest.mark.parametrize("tail", ["(", "`", "'", '"', "x"])
@pytest.mark.parametrize("unit", ["a ", "a; ", "' ' ", "A=1 ", "env A=1 ", "cd a; "])
def test_a_long_command_costs_the_fallback_no_backtracking(places, unit, tail):
    payload = _payload(B, "", places)
    payload["tool_input"]["command"] = unit * (60000 // len(unit)) + "rm -rf ~" + tail
    started = time.process_time()
    protected_rm_target.native_refusal(payload)
    assert time.process_time() - started < 3


def test_a_registered_scratch_root_is_exempt_in_the_fallback_and_the_door(door, beside, tmp_path, monkeypatch):
    registry = tmp_path / "registry"
    registry.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    harness = _Harness(door, tmp_path, "print('{}')\n", monkeypatch)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", beside["settings"])
    payload = _elsewhere(beside, "rm -rf {repo}")
    try:
        for text, refused in (("", True), ('"paths.scratch_root" = "C:/other"\n', True),
                              ('a = 1\n"paths.scratch_root" = \'%s\'  # note\n' % beside["parent"], False),
                              ('[paths]\nscratch_root = "%s"\n' % beside["parent"], False)):
            (registry / "registry.local.toml").write_text(text, encoding="utf-8")
            assert bool(protected_rm_target.native_refusal(payload)) is refused, text
            assert bool(_reason(_run_door(harness._exe, harness.root, payload))) is refused, text
    finally:
        harness.close()


def test_only_a_git_folder_git_could_read_is_a_repository(tmp_path):
    def root(name: str) -> str:
        (tmp_path / name).mkdir()
        return str(tmp_path / name).replace("\\", "/")

    empty, whole, stale, linked = root("empty"), root("whole"), root("stale"), root("linked")
    Path(empty, ".git").mkdir()
    Path(whole, ".git", "objects").mkdir(parents=True)
    Path(whole, ".git", "HEAD").write_text("ref: refs/heads/main\n")
    Path(stale, ".git").write_text("gitdir: ../gone/.git/worktrees/x\n")
    Path(linked, ".git").write_text("gitdir: ../whole/.git\n")
    assert [protected_rm_target._is_repo_root(p) for p in (empty, whole, stale, linked)] == [False, True, False, True]


def test_a_target_on_a_network_or_unknown_drive_is_never_looked_up(places, monkeypatch):
    looked: list[str] = []

    def record(real):
        return lambda path, *a, **k: looked.append(str(path).replace("\\", "/")) or real(path, *a, **k)

    for owner, name in ((os, "lstat"), (os, "stat"), (os.path, "exists"), (os.path, "lexists"), (os.path, "islink")):
        monkeypatch.setattr(owner, name, record(getattr(owner, name)))
    paths = ["//no-such-server/share/x"]
    if os.name == "nt":
        import ctypes

        used = ctypes.windll.kernel32.GetLogicalDrives()
        paths += [f"{chr(65 + i)}:/x" for i in range(25, 1, -1) if not used >> i & 1][:1]
    for path in paths:
        for command in (f"rm -rf {path}", f"rm -rf {path}/*"):
            assert protected_rm_target.native_refusal(_payload(B, command, places)) is None
        if os.name == "nt":  # elsewhere `//no-such-server` is an ordinary local path
            assert protected_rm_target.native_refusal({**_payload(B, "rm -rf x", places), "cwd": path}) is None
        assert not [p for p in looked if p.startswith(path[:3])]
        if path[1] == ":":
            assert protected_rm_target.native_refusal(_payload(B, f"rm -rf {path[:3]}", places))


@pytest.mark.parametrize("tool,command", _KNOWN_GAPS)
def test_a_known_gap_is_still_an_engine_refusal(places, tool, command):
    assert _engine_denies(_payload(tool, command, places))


@pytest.mark.parametrize("tool,command", _PYTHON_ROOTS)
def test_python_protects_builtin_roots_beyond_the_native_table(places, tool, command):
    payload = _payload(tool, command, places)
    assert protected_rm_target.native_refusal(payload)
    assert _engine_denies(payload)


def test_the_door_forwards_an_indirect_target_to_the_python_guard(door, places, tmp_path, monkeypatch):
    # The launcher need not interpret variables. Prove the question reaches the guard with its original text.
    monkeypatch.delenv("DIR", raising=False)
    helper = f"""
import json, sys
sys.path.insert(0, {str(Path(__file__).resolve().parents[4])!r})
from coordinator_core.protected_rm_target import native_refusal
question = json.load(sys.stdin)
reason = native_refusal(question)
print(json.dumps({{"hookSpecificOutput": {{"permissionDecision": "deny" if reason else "allow",
                                          "permissionDecisionReason": "Python: " + str(reason)}}}}))
"""
    harness = _Harness(door, tmp_path, helper, monkeypatch)
    try:
        for tool, command in ((B, 'rm -rf "$DIR"/*'), (B, "rm -rf $DIR"), (P, "Remove-Item -Recurse -Force $dir"),
                              (B, "ls | xargs rm -rf"), (P, "Get-Item ~ | Remove-Item -Recurse")):
            payload = _payload(tool, command, places)
            reason = protected_rm_target.native_refusal(payload)
            assert reason and _engine_denies(payload)
            assert _reason(_run_door(harness._exe, harness.root, payload)) == "Python: " + reason
    finally:
        harness.close()


def test_the_door_agrees_with_the_fallback_on_the_whole_table_with_no_engine(door, places, tmp_path, monkeypatch):
    harness = _Harness(door, tmp_path, "print('{}')\n", monkeypatch)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", places["settings"])
    wrong = []
    try:
        rows = [(t, c, _payload(t, c, places)) for t, c in _REFUSE + _ALLOW + _KNOWN_GAPS]
        rows += [(B, c, _elsewhere(places, c)) for c in _OTHER_REPO + _ENGINE_ALLOWS]
        rows += [(B, c, _payload(B, c, places)) for c in _STILL_REFUSED]
        for tool, command, payload in rows:
            got = _reason(_run_door(harness._exe, harness.root, payload))
            if got != protected_rm_target.native_refusal(payload):
                wrong.append((tool, command, got))
    finally:
        harness.close()
    assert not wrong


def test_the_override_and_a_hung_cold_guard(door, places, tmp_path, monkeypatch):
    harness = _Harness(door, tmp_path, _HANG, monkeypatch)
    try:
        payload = _payload(B, "rm -rf ~", places)
        assert "is the home directory" in _reason(_run_door(harness._exe, harness.root, payload))
        payload["env"] = {"COORDINATOR_ALLOW_RM": "1"}
        assert protected_rm_target.native_refusal(payload) is None
        allowed = _run_door(harness._exe, harness.root, payload)
        assert _reason(allowed) is None and "did not" in allowed
    finally:
        harness.close()


def test_a_deleting_find_has_its_own_override_and_is_refused_with_a_hung_cold_guard(door, places, tmp_path, monkeypatch):
    harness = _Harness(door, tmp_path, _HANG, monkeypatch)
    try:
        payload = _payload(B, "find / -delete", places)
        assert "is a whole drive or the home directory" in _reason(_run_door(harness._exe, harness.root, payload))
        for name, refused in (("COORDINATOR_ALLOW_RM", True), ("COORDINATOR_ALLOW_FIND_ROOT", False)):
            payload["env"] = {name: "1"}
            assert bool(protected_rm_target.native_refusal(payload)) is refused, name
            assert bool(_reason(_run_door(harness._exe, harness.root, payload))) is refused, name
    finally:
        harness.close()


def test_the_fallback_refuses_no_find_the_guard_allows(places):
    from coordinator_core.bash_guards import block_whole_filesystem_scan
    from coordinator_core.bash_guards._dc_rewrites import check_runaway_find

    def denies(command):
        found = check_runaway_find(command, "x", payload={})
        return (found is not None and getattr(found, "verdict_kind", "") != "advisory") or bool(
            block_whole_filesystem_scan.check({"tool_name": B, "tool_input": {"command": command}}))

    starts = ["/", "//", "///", "~", "~/", "~//", "~/x", "/c", "/c/", "/c//", "/mnt/c", "/cygdrive/c/", "/mnt", "C:", "C:/", "C:\\", "'/'", '"~"',
              ".", "", "..", "/x/..", "$HOME", '"$HOME"', "${HOME}/", "$HOMER", "$HOME/x", "/*", "/tmp", "x /", "x /mnt/c", "/ x", "-L /", "-D tree /",
              "-D tree x /", "-O2 /", "-O2 x /", "-x /"]
    acts = ["-delete", "-type f -delete", "-exec rm {} +", "-execdir /bin/rm {} \\;", "-ok rmdir {} \\;", "-maxdepth 3 -delete", "-maxdepth 30 -delete"]
    frames = ["%s", "sudo %s", "sudo -n %s", "sudo -u me %s", "nice -n 5 %s", "nice -5 %s", "timeout 5 %s", "timeout -k 1 5s %s", "stdbuf -oL %s",
              "A=1 %s", "A='b c' %s", "env A=1 %s", "env -i %s", "env -u X %s", "env -C /x %s", "time -p %s", "command -v %s", "command %s", "exec %s",
              "xargs %s", "doas %s", "if x; then %s; fi", "ls\n%s", "ls && %s", "(%s)", "( %s )", "{ %s; }", "case x in x) %s;; esac",
              "bash -c '%s'", "sudo bash -c '%s'", "bash -lc '%s'", "bash -o pipefail -c '%s'", "xargs bash -c '%s'", "bash x -c '%s'", "/bin/%s", "./%s",
              "eval %s", "echo %s", "echo x | %s", "ls # %s", "cat <<E\n%s\nE", "! %s", "time sudo %s", "sudo 5 %s", "nohup %s &"]
    stricter, refused = [], 0
    for frame in frames:
        for start in starts:
            for act in acts:
                command = frame % f"find {start} {act}"
                if protected_rm_target.find_refusal(command):
                    refused += 1
                    if not denies(command):
                        stricter.append(command)
    assert refused > 2000 and not stricter, (refused, len(stricter), stricter[:20])


class _EngineStub:
    """One connection of a named pipe (Windows) or unix socket: reads the request, writes `reply` as it stands and
    hangs up; with `reply` None it stays connected and never answers."""

    def __init__(self, root: Path, runtime: Path, reply: bytes | None) -> None:
        self._reply, self._done = reply, threading.Event()
        if os.name == "nt":
            from coordinator_core.warm import election

            self._server = election.elect(pipe_name_for(root))
        else:
            import socket

            from coordinator_core.warm.tests import test_door_read_deadline_posix as posix

            path = posix._socket_path_for(runtime, root)
            posix._make_socket_dir(path)
            Path(path).unlink(missing_ok=True)
            self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._server.bind(str(path))
            self._server.listen(1)
        self._thread = threading.Thread(target=self._pipe if os.name == "nt" else self._socket, daemon=True)
        self._thread.start()

    def _pipe(self) -> None:
        import _winapi

        try:
            _winapi.ConnectNamedPipe(self._server, False)
            got = b""
            while not got.endswith(b"\n"):
                got += _winapi.ReadFile(self._server, 65536)[0]
            if self._reply is None:
                self._done.wait(30)
            elif self._reply:
                _winapi.WriteFile(self._server, self._reply)
                time.sleep(0.2)  # closing the handle drops what the door has not read yet
        except OSError:
            pass
        finally:
            _winapi.CloseHandle(self._server)

    def _socket(self) -> None:
        try:
            conn, _ = self._server.accept()
            with conn:
                got = b""
                while not got.endswith(b"\n"):
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    got += chunk
                if self._reply is None:
                    self._done.wait(30)
                else:
                    conn.sendall(self._reply)
        except OSError:
            pass
        finally:
            self._server.close()

    def close(self) -> None:
        self._done.set()
        self._thread.join(timeout=5)


def _error(code: int, message: str) -> bytes:
    return (json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": code, "message": message}}) + "\n").encode()


_WORKER_DIED = "warm dispatch indeterminate [worker_died: op='hooks.dispatch_event' BrokenProcessPool('A process in the pool')]"
_FAILED = {"jsonrpc": "2.0", "id": 1, "result": {"stdout": "", "stderr": "Traceback", "exit_code": 1}}
#: What an engine does instead of answering. "absent" has no server; None connects and stays silent.
_NO_ANSWER = {
    "a-worker-died": _error(-32004, _WORKER_DIED),
    "a-internal-error": _error(-32603, "boom"),
    "b-empty-line": b"\n",
    "b-not-json": b"Internal Server Error\n",
    "b-truncated-line": _error(-32004, _WORKER_DIED)[:40] + b"\n",
    "b-null-result": b'{"jsonrpc": "2.0", "id": 1, "result": null}\n',
    "b-failed-and-printed-nothing": (json.dumps(_FAILED) + "\n").encode(),
    "b-guard-did-not-run": (json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"exit_code": 0, "stderr": "", "stdout": json.dumps(
        {"systemMessage": "coordinator: guard did not run -- x", "suppressOutput": False}) + "\n"}}) + "\n").encode(),
    "c-closes-mid-answer": b'{"jsonrpc": "2.0", "id": 1, "result": {"stdout": "',
    "c-closes-without-a-byte": b"",
    "d-pool-not-started": _error(-32010, "worker pool not started"),
    "d-other-engine-version": _error(-32011, "engine token skew"),
    "d-connected-but-silent": None,
    "e-absent": "absent",
}


@pytest.mark.parametrize("op", [_OP, "hooks.dispatch_event"])
@pytest.mark.parametrize("engine", _NO_ANSWER)
def test_no_usable_engine_answer_ever_lets_a_protected_delete_through(door, tmp_path, monkeypatch, engine, op):
    monkeypatch.delenv("COORDINATOR_ALLOW_RM", raising=False)
    harness = _Harness(door, tmp_path, "print('{}')\n", monkeypatch)
    env = dict(os.environ, COORDINATOR_DOOR_ENGINE_ROOT=str(harness.root), COORDINATOR_DOOR_STDIN_MODE="hook")
    try:
        for command, refused in (("rm -rf /", True), ("sudo rm -rf ~", True), ("ls -la", False), ("rm -rf build", False)):
            payload = {"hook_event_name": "PreToolUse", "session_id": "no-answer", "tool_name": B,
                       "cwd": str(tmp_path), "tool_input": {"command": command}}
            reply = _NO_ANSWER[engine]
            stub = None if reply == "absent" else _EngineStub(harness.root, harness._runtime, reply)
            try:
                proc = subprocess.run([str(harness._exe), op], input=json.dumps(payload).encode(), capture_output=True,
                                      env=env, cwd=str(harness.root), timeout=60, **no_console_creationflags())
            finally:
                if stub:
                    stub.close()
            out = proc.stdout.decode("utf-8", "replace")
            if refused:
                assert proc.returncode == 0 and "BLOCKED: recursive delete of" in (_reason(out) or ""), (command, out, proc.stderr)
            else:
                assert proc.returncode != 2 and "deny" not in out, (command, out, proc.stderr)
    finally:
        harness.close()


_OVER_BUDGET = ("warm dispatch indeterminate: this MUTATING op was dispatched inside the warm engine and exceeded its own "
                "budget before returning. (op 'invoke.from_argv' ran warm, timed out after 4.0s and is hung)")
_ROOT_DELETES = ["rm -rf /*", "sudo rm -rf /"]


@pytest.mark.parametrize("op", [_OP, "hooks.dispatch_event"])
@pytest.mark.parametrize("command", _ROOT_DELETES)
def test_an_engine_over_its_budget_lets_no_root_delete_through(door, tmp_path, monkeypatch, command, op):
    monkeypatch.delenv("COORDINATOR_ALLOW_RM", raising=False)
    harness = _Harness(door, tmp_path, "print('{}')\n", monkeypatch)
    env = dict(os.environ, COORDINATOR_DOOR_ENGINE_ROOT=str(harness.root), COORDINATOR_DOOR_STDIN_MODE="hook")
    payload = {"hook_event_name": "PreToolUse", "session_id": "over-budget", "tool_name": B, "cwd": str(tmp_path),
               "tool_input": {"command": command}}
    stub = _EngineStub(harness.root, harness._runtime, _error(-32004, _OVER_BUDGET))
    try:
        proc = subprocess.run([str(harness._exe), op], input=json.dumps(payload).encode(), capture_output=True,
                              env=env, cwd=str(harness.root), timeout=60, **no_console_creationflags())
    finally:
        stub.close()
        harness.close()
    assert "BLOCKED: recursive delete of" in (_reason(proc.stdout.decode("utf-8", "replace")) or ""), proc


@pytest.mark.parametrize("command", _ROOT_DELETES)
@pytest.mark.parametrize("op", [_OP, "hooks.dispatch_event"])
def test_a_reply_that_every_worker_is_held_refuses_a_root_delete(places, command, op):
    from coordinator_core.warm import server

    holders = [("hooks.submit_engine_ask", 4.0), ("hooks.dispatch_event", 4.0), ("hooks.dispatch_event", 1.0)]
    payload = _payload(B, command, places)
    for msg in (
        {"id": 1, "method": "invoke.from_argv", "params": {"entrypoint": "hook-run", "argv": [op], "stdin": json.dumps(payload)}},
        {"id": 1, "method": op, "params": {"payload": payload}},
    ):
        out = json.dumps(server._guard_held_verdict(msg, holders, over_cap=False, waited_secs=0.193))
        assert "BLOCKED: recursive delete of" in out and "allowed, not evaluated" not in out


def _serve_once(root: Path, wait: float, reply: bytes | None) -> None:
    """One pipe connection: read the request, wait, then write `reply` or hang up without one."""
    import _winapi

    from coordinator_core.warm import election

    handle = election.elect(pipe_name_for(root))

    def serve() -> None:
        try:
            _winapi.ConnectNamedPipe(handle, False)
            got = b""
            while not got.endswith(b"\n"):
                got += _winapi.ReadFile(handle, 65536)[0]
            time.sleep(wait)
            if reply is not None:
                _winapi.WriteFile(handle, reply)
                time.sleep(1)
        except OSError:
            pass
        finally:
            _winapi.CloseHandle(handle)

    threading.Thread(target=serve, daemon=True).start()


def _served(tmp_path, places, command: str, wait: float, reply: dict | None) -> str:
    root = make_stub_engine_root(tmp_path)
    line = None if reply is None else (json.dumps({"jsonrpc": "2.0", "id": 1, **reply}) + "\n").encode()
    _serve_once(root, wait, line)
    return _run_door(door_under_default_name(root), root, _payload(B, command, places))


@WINDOWS_ONLY
@pytest.mark.parametrize("reply", [None, {"error": {"code": -32603, "message": "worker died"}}])
def test_a_call_cut_off_after_delivery_is_judged_by_the_door(places, tmp_path, reply):
    assert "is the home directory" in _reason(_served(tmp_path, places, "rm -rf ~", 0, reply))


@WINDOWS_ONLY
def test_an_irreversible_command_does_not_hide_the_delete_beside_it(places, tmp_path):
    out = _served(tmp_path, places, "git push --force origin x; rm -rf ~", 0, None)
    assert "is the home directory" in _reason(out)


@pytest.fixture(scope="module")
def override_door(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("door-wd")
    if os.name == "nt":
        from coordinator_core.warm.tests.test_door_call_watchdog_windows import _compile

        return _compile(out, test_build=True)
    compiler = next((shutil.which(c) for c in ("cc", "clang", "gcc") if shutil.which(c)), None)
    if compiler is None:
        pytest.skip("no C compiler")
    built, folder = out / "coordinator-invoke", Path(__file__).resolve().parents[1]
    subprocess.run([compiler, "-O2", "-std=c11", "-DDOOR_TEST_BUILD", '-DPYTHON_BIN="python3"', "-o", str(built),
                    str(folder / "door_posix.c"), str(folder / "door_core.c")], check=True, capture_output=True)
    return built


@WINDOWS_ONLY
@pytest.mark.parametrize("command,refused", [("rm -rf ~", True), ("rm -rf build", False)])
def test_the_watchdog_judges_the_delete(places, tmp_path, override_door, command, refused, monkeypatch):
    root = make_stub_engine_root(tmp_path)
    monkeypatch.setenv("COORDINATOR_DOOR_TEST_CALL_S", "1")
    _serve_once(root, 20, None)
    env = dict(os.environ, COORDINATOR_DOOR_ENGINE_ROOT=str(root), COORDINATOR_DOOR_STDIN_MODE="hook")
    exe = root / "watched.exe"
    exe.write_bytes(override_door.read_bytes())
    proc = subprocess.run([str(exe), _OP], input=json.dumps(_payload(B, command, places)).encode(), capture_output=True,
                          env=env, cwd=str(root), timeout=60, **no_console_creationflags())
    if refused:
        assert proc.returncode == 0 and "is the home directory" in _reason(proc.stdout.decode())
    else:
        assert proc.returncode == 1 and b"stopped in the" in proc.stderr and not proc.stdout


@WINDOWS_ONLY
def test_an_engine_that_never_answers_is_judged_by_the_door(places, tmp_path):
    assert "is the home directory" in _reason(_served(tmp_path, places, "rm -rf ~", 20, None))


@WINDOWS_ONLY
def test_a_late_engine_answer_wins(places, tmp_path):
    out = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "engine spoke"}})
    reply = {"result": {"stdout": out, "stderr": "", "exit_code": 0}}
    assert "engine spoke" in _served(tmp_path, places, "rm -rf ~", 1.5, reply)


@pytest.mark.parametrize("overdue", [False, True])
def test_the_servers_unanswered_replies_carry_the_refusal(places, overdue):
    from coordinator_core.warm import server

    def reply(payload: dict, door_frame: bool) -> str:
        params = {"stdin": json.dumps(payload)} if door_frame else {"payload": payload}
        msg = {"id": 1, "method": "invoke.from_argv" if door_frame else _OP, "params": params}
        if overdue:
            return json.dumps(server._hook_timeout_response(msg, 4.0))
        return json.dumps(server._guard_held_verdict(msg, [], over_cap=False))

    for frame in (True, False):
        assert "is the home directory" in reply(_payload(B, "rm -rf ~", places), frame)
        assert "permissionDecision" not in reply(_payload(B, "rm -rf build", places), frame)
        assert "permissionDecision" not in reply({"hook_event_name": "Stop"}, frame)


def test_a_broken_judge_leaves_the_servers_note(places, monkeypatch):
    import sys

    from coordinator_core.warm import server

    monkeypatch.setitem(sys.modules, "coordinator_core.protected_rm_target", None)
    msg = {"id": 1, "method": _OP, "params": {"payload": _payload(B, "rm -rf ~", places)}}
    assert "permissionDecision" not in json.dumps(server._hook_timeout_response(msg, 4.0))


def test_a_failed_or_overdue_guard_chain_carries_the_refusal(places, monkeypatch):
    from coordinator_core.hooks import _preuse_phases, preuse_bash_dispatch

    def overdue(_params):
        raise _preuse_phases.DeadlineStop("x")

    monkeypatch.setattr(preuse_bash_dispatch, "_timed_chain", overdue)
    for command, refused in (("rm -rf ~", True), ("rm -rf build", False)):
        payload = _payload(B, command, places)
        failed = preuse_bash_dispatch._cannot_evaluate(payload, RuntimeError("x"), "import")
        late = preuse_bash_dispatch._handler({"payload": payload})
        for verdict in (failed, late):
            assert ("is the home directory" in json.dumps(verdict)) is refused
