"""general-work-root CLI: import-inert, same verbs and exit codes, resolves `_general_work` from the mirror sibling."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_BIN = Path(__file__).resolve().parent.parent
_SCRIPT = _BIN / "general-work-root.py"

_STUB = '''\
from pathlib import Path

KEY = "coordinator.general_work_root"


class RootRefused(Exception):
    def __init__(self, root, conflict):
        self.root = root
        self.conflict = conflict


ROOT = Path(r"__ROOT__")
MODE = "__MODE__"


def resolve_root():
    if MODE == "refused":
        raise RootRefused("/r", "/c")
    return ROOT


def ensure_root():
    ROOT.mkdir(parents=True, exist_ok=True)
    return resolve_root()
'''


def _mirror(tmp_path: Path, monkeypatch, mode: str = "ok", with_seam: bool = True):
    bin_dir = tmp_path / "coordinator" / "bin"
    bin_dir.mkdir(parents=True)
    shutil.copy(_SCRIPT, bin_dir / "general-work-root.py")
    if with_seam:
        scripts = tmp_path / "coordinator" / "hooks" / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "_general_work.py").write_text(
            _STUB.replace("__ROOT__", str(tmp_path / "gw")).replace("__MODE__", mode), encoding="utf-8"
        )
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delitem(sys.modules, "_general_work", raising=False)
    spec = importlib.util.spec_from_file_location("gwr_mirror", bin_dir / "general-work-root.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_import_does_not_touch_sys_path_or_load_the_implementation(tmp_path, monkeypatch):
    before = list(sys.path)
    monkeypatch.delitem(sys.modules, "_general_work", raising=False)
    spec = importlib.util.spec_from_file_location("gwr_inert", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert sys.path == before and "_general_work" not in sys.modules


def test_path_verb_prints_root_without_creating_it(tmp_path, monkeypatch, capsys):
    mod = _mirror(tmp_path, monkeypatch)
    assert mod.main(["path"]) == 0
    assert capsys.readouterr().out.strip() == str(tmp_path / "gw")
    assert not (tmp_path / "gw").exists()


_ENSURE_STUB = '''\
import os
import tomllib
from pathlib import Path

KEY = "coordinator.general_work_root"


class RootRefused(Exception):
    def __init__(self, root, conflict):
        self.root = root
        self.conflict = conflict


__ABSENT__
CALLS = []


def resolve_root():
    reg = Path(os.environ["COORDINATOR_SETTINGS_HOME"]) / "machine-local"
    for name in ("registry.local.toml", "registry.toml"):
        try:
            data = tomllib.loads((reg / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        value = data.get(KEY) or data.get("coordinator", {}).get("general_work_root")
        if value:
            return Path(value)
    return Path(r"__DEFAULT__")


__ENSURE__
'''

_OLD_ENSURE = '''\
def ensure_root(template=None):
    root = resolve_root()
    CALLS.append("ensure")
    (root / ".git").mkdir(parents=True, exist_ok=True)
    return root
'''

_NEW_ENSURE = '''\
def ensure_root(template=None, *, create=False):
    root = resolve_root()
    CALLS.append(("ensure", create))
    if not create and not (root / ".git").exists():
        raise RootAbsent(str(root), "a missing folder")
    (root / ".git").mkdir(parents=True, exist_ok=True)
    return root
'''

_ABSENT = '''\
class RootAbsent(RootRefused):
    pass
'''


class _Box:
    """A tmp HOME, settings home and workspace driving a mirrored CLI."""

    def __init__(self, tmp_path: Path, monkeypatch, flavour: str):
        self.tmp = tmp_path
        self.home = tmp_path / "home"
        self.work = tmp_path / "work"
        self.reg = tmp_path / "settings" / "machine-local"
        for d in (self.home, self.work, self.reg):
            d.mkdir(parents=True)
        for name, value in (("HOME", self.home), ("USERPROFILE", self.home),
                            ("COORDINATOR_SETTINGS_HOME", tmp_path / "settings")):
            monkeypatch.setenv(name, str(value))
        for name in list(os.environ):
            if name.startswith("MACHINE_LOCAL_"):
                monkeypatch.delenv(name)
        from coordinator_core.install import repo_discovery

        monkeypatch.setattr(repo_discovery, "engine_checkout", lambda: self.work / "engine")
        self.default = self.work / "_general-work"
        self.mod = _mirror(tmp_path / "mirror", monkeypatch, with_seam=False)
        scripts = tmp_path / "mirror" / "coordinator" / "hooks" / "scripts"
        scripts.mkdir(parents=True)
        new = flavour == "new"
        (scripts / "_general_work.py").write_text(
            _ENSURE_STUB.replace("__ABSENT__", _ABSENT if new else "")
            .replace("__ENSURE__", _NEW_ENSURE if new else _OLD_ENSURE)
            .replace("__DEFAULT__", str(self.default)),
            encoding="utf-8",
        )

    def registry(self, **values: str) -> None:
        lines = [f'"{k.replace("__", ".")}" = \'{v}\'' for k, v in values.items()]
        (self.reg / "registry.local.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def read(self, key: str) -> str | None:
        from coordinator_core import machine_resolver

        return machine_resolver.registry_get(key)

    def clone(self, parent: Path, name: str = "_general-work", url: str | None = None) -> Path:
        git = parent / name / ".git"
        git.mkdir(parents=True)
        (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (git / "refs" / "heads").mkdir(parents=True)
        (git / "refs" / "heads" / "main").write_text("0" * 40, encoding="utf-8")
        (git / "index").write_bytes(b"")
        body = f'[remote "origin"]\n\turl = {url}\n' if url else "[core]\n"
        (git / "config").write_text(body, encoding="utf-8")
        return parent / name

    def checkouts(self) -> list[Path]:
        return sorted(p.parent for p in self.tmp.rglob(".git"))


@pytest.fixture(params=["old", "new"])
def box(request, tmp_path, monkeypatch):
    real = subprocess.Popen

    def no_git(args, *a, **k):
        words = args if isinstance(args, str) else " ".join(str(x) for x in args)
        assert not any(Path(w).stem in ("git", "gh") for w in words.split()), f"git or gh started: {words}"
        return real(args, *a, **k)

    monkeypatch.setattr(subprocess, "Popen", no_git)
    return _Box(tmp_path, monkeypatch, request.param)


def _one_line(err: str) -> str:
    lines = [line for line in err.splitlines() if line.startswith("general-work-root:")]
    assert len(lines) == 1, err
    return lines[0]


@pytest.mark.parametrize("state", ["unset", "absent", "not_checkout"])
def test_plain_ensure_creates_nothing_without_a_registered_checkout(box, capsys, state):
    target = box.work / "gw"
    if state == "not_checkout":
        target.mkdir()
    box.registry(**({} if state == "unset" else {"coordinator__general_work_root": str(target)}))
    assert box.mod.main(["ensure", "--json"]) == 3
    cap = capsys.readouterr()
    line = _one_line(cap.err)
    assert "general-work-root ensure --create" in line and "conflicts with" not in line
    assert {"unset": "is unset", "absent": "folder absent", "not_checkout": "not a checkout"}[state] in line
    assert cap.out == "" and box.checkouts() == []
    assert not box.default.exists() and target.exists() == (state == "not_checkout")


@pytest.mark.parametrize("broken", ["missing", "unparseable"])
@pytest.mark.parametrize("flags", [[], ["--create"]])
def test_unreadable_registry_creates_nothing(box, capsys, broken, flags):
    if broken == "unparseable":
        (box.reg / "registry.local.toml").write_text("[[[", encoding="utf-8")
    assert box.mod.main(["ensure", *flags]) == 3
    assert "registry cannot be read" in _one_line(capsys.readouterr().err)
    assert box.checkouts() == [] and not box.default.exists()


def test_create_makes_the_root_with_an_unset_key(box, capsys):
    box.registry()
    assert box.mod.main(["ensure", "--create", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"root": str(box.default), "exists": True, "git": True}


def test_registered_checkout_is_converged_and_fills_the_other_key(box, capsys):
    gw = box.clone(box.work, "gw")
    box.registry(coordinator__general_work_root=str(gw))
    assert box.mod.main(["ensure", "--json"]) == 0
    cap = capsys.readouterr()
    assert json.loads(cap.out)["root"] == str(gw) and "adopted" not in cap.err
    assert box.read("repos.general_work") == str(gw)


def test_implementation_acting_elsewhere_creates_nothing(box, capsys, monkeypatch):
    gw = box.clone(box.work, "gw")
    box.registry()
    monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_GENERAL_WORK_ROOT", str(gw))
    assert box.mod.main(["ensure"]) == 3
    assert "not the registered checkout" in _one_line(capsys.readouterr().err)
    assert not box.default.exists()


@pytest.mark.parametrize("flags", [[], ["--create"]])
def test_reinstall_with_empty_registry_adopts_the_one_checkout(box, capsys, flags):
    gw = box.clone(box.home, url="git@github.com:me/general-work.git")
    box.registry()
    assert box.mod.main(["ensure", *flags]) == 0
    assert f"adopted the general-work checkout already on this box: {gw}" in capsys.readouterr().err
    assert box.read("repos.general_work") == box.read("coordinator.general_work_root") == str(gw)
    assert box.checkouts() == [gw]


def test_stale_key_is_replaced_but_a_missing_parent_is_not(box, capsys):
    gw = box.clone(box.home)
    box.registry(coordinator__general_work_root=str(box.work / "gone"))
    assert box.mod.main(["ensure"]) == 0
    assert box.read("coordinator.general_work_root") == str(gw)

    unmounted = str(box.tmp / "no-drive" / "gw")
    box.registry(coordinator__general_work_root=unmounted)
    capsys.readouterr()
    assert box.mod.main(["ensure"]) == 3
    assert box.read("coordinator.general_work_root") == unmounted and box.checkouts() == [gw]


@pytest.mark.parametrize("flags", [[], ["--create"]])
@pytest.mark.parametrize("as_json", [True, False])
def test_two_copies_exit_4_and_change_nothing(box, capsys, flags, as_json):
    copies = [box.clone(box.home), box.clone(box.work)]
    box.registry(coordinator__repo_home=str(box.work))
    assert box.mod.main(["ensure", *flags, *(["--json"] if as_json else [])]) == 4
    cap = capsys.readouterr()
    assert "several general-work checkouts" in _one_line(cap.err) and "machine-local set" in cap.err
    listed = json.loads(cap.out)["matches"] if as_json else cap.out.splitlines()
    assert sorted(listed) == sorted(map(str, copies))
    assert box.read("coordinator.general_work_root") is None and box.checkouts() == sorted(copies)


def test_two_copies_beside_an_unreplaceable_key_are_both_listed(box, capsys):
    copies = [box.clone(box.home), box.clone(box.work)]
    box.registry(coordinator__repo_home=str(box.work), coordinator__general_work_root=str(box.tmp / "no-drive" / "gw"))
    assert box.mod.main(["ensure"]) == 3
    line = _one_line(capsys.readouterr().err)
    assert all(str(c) in line for c in copies) and box.checkouts() == sorted(copies)


def test_registered_checkout_wins_over_an_extra_copy(box):
    extra = box.clone(box.home)
    gw = box.clone(box.work, "gw")
    box.registry(coordinator__general_work_root=str(gw))
    assert box.mod.main(["ensure"]) == 0
    assert box.read("coordinator.general_work_root") == str(gw) and box.checkouts() == sorted([extra, gw])


def test_unrelated_clone_is_not_adopted_and_ssh_matches_an_https_remote(box, capsys):
    box.clone(box.home, "other", url="https://github.com/me/unrelated.git")
    box.registry(coordinator__general_work_remote="https://GitHub.com/me/notes.git/")
    assert box.mod.main(["ensure"]) == 3
    line = _one_line(capsys.readouterr().err)
    assert "by repo name" not in line and box.read("repos.general_work") is None

    notes = box.clone(box.home, "notes", url="git@github.com:me/notes")
    assert box.mod.main(["ensure"]) == 0
    assert box.read("repos.general_work") == str(notes)


def test_a_key_naming_an_existing_folder_is_never_replaced(box, capsys):
    gw = box.clone(box.home)
    folder = box.work / "plain"
    folder.mkdir()
    box.registry(coordinator__general_work_root=str(folder))
    assert box.mod.main(["ensure"]) == 3
    assert str(gw) in _one_line(capsys.readouterr().err)
    assert box.read("coordinator.general_work_root") == str(folder)
    assert box.read("repos.general_work") is None and box.checkouts() == [gw]


def test_mid_clone_and_worktree_are_not_adopted(box, capsys):
    url = "https://github.com/me/general-work.git"
    mid = box.clone(box.home, "mid", url=url)
    (mid / ".git" / "refs" / "heads" / "main").unlink()
    worktree = box.home / "_general-work"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    box.registry()
    assert box.mod.main(["ensure"]) == 3
    assert "to create one run" in _one_line(capsys.readouterr().err)
    assert box.read("repos.general_work") is None and not box.default.exists()


@pytest.mark.parametrize("place", ["repo_home", "repos_sibling", "engine_parent", "user_home"])
def test_a_checkout_is_found_under_each_searched_folder(box, place):
    parent = {
        "repo_home": box.tmp / "repo-home",
        "repos_sibling": box.tmp / "fleet",
        "engine_parent": box.work,
        "user_home": box.home,
    }[place]
    gw = box.clone(parent)
    values = {}
    if place == "repo_home":
        values["coordinator__repo_home"] = str(parent)
    if place == "repos_sibling":
        values["repos__other"] = str(parent / "other")
    box.registry(**values)
    assert box.mod.main(["ensure"]) == 0
    assert box.read("coordinator.general_work_root") == str(gw) and box.checkouts() == [gw]


def test_unset_remote_says_the_search_was_by_name(box, capsys):
    box.registry()
    assert box.mod.main(["ensure"]) == 3
    assert "by repo name" in _one_line(capsys.readouterr().err)


def test_the_install_step_never_creates(box):
    from coordinator_core.install.general_work_ensure import ensure_general_work_root

    box.registry()
    outcome = ensure_general_work_root(box.tmp / "mirror")
    assert outcome.status == "refused" and "general-work-root ensure --create" in outcome.detail
    assert box.checkouts() == [] and not box.default.exists()


def test_create_is_rejected_on_path(tmp_path, monkeypatch):
    mod = _mirror(tmp_path, monkeypatch)
    with pytest.raises(SystemExit):
        mod.main(["path", "--create"])


def test_refused_root_exits_3_naming_key_and_conflict(tmp_path, monkeypatch, capsys):
    mod = _mirror(tmp_path, monkeypatch, mode="refused")
    assert mod.main(["path"]) == 3
    cap = capsys.readouterr()
    assert "coordinator.general_work_root" in cap.err and cap.out.strip() == "/c"


def test_unresolvable_implementation_exits_2(tmp_path, monkeypatch, capsys):
    mod = _mirror(tmp_path, monkeypatch, with_seam=False)
    from coordinator_core import machine_resolver

    monkeypatch.setattr(machine_resolver, "registry_get", lambda key: None)
    assert mod.main(["path"]) == 2
    err = capsys.readouterr().err
    assert "unresolvable" in err and "repos.agent_coordinator" in err and "agent-coordinator checkout" in err


@pytest.mark.parametrize("key", ["repos.agent_coordinator", "repos.coordinator_claude"])
def test_current_and_legacy_keys_both_supply_the_implementation(tmp_path, monkeypatch, capsys, key):
    mod = _mirror(tmp_path / "mirror", monkeypatch, with_seam=False)
    coord = tmp_path / "coord"
    (coord / "hooks" / "scripts").mkdir(parents=True)
    (coord / "hooks" / "scripts" / "_general_work.py").write_text(
        _STUB.replace("__ROOT__", str(tmp_path / "gw3")).replace("__MODE__", "ok"), encoding="utf-8"
    )
    from coordinator_core import machine_resolver

    monkeypatch.setattr(machine_resolver, "registry_get", lambda k: str(coord) if k == key else None)
    assert mod.main(["path"]) == 0
    assert capsys.readouterr().out.strip() == str(tmp_path / "gw3")


def test_registered_coordinator_claude_root_supplies_the_implementation(tmp_path, monkeypatch, capsys):
    mod = _mirror(tmp_path / "mirror", monkeypatch, with_seam=False)
    coord = tmp_path / "coord"
    scripts = coord / "hooks" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "_general_work.py").write_text(
        _STUB.replace("__ROOT__", str(tmp_path / "gw2")).replace("__MODE__", "ok"), encoding="utf-8"
    )
    from coordinator_core import machine_resolver

    monkeypatch.setattr(machine_resolver, "registry_get", lambda key: str(coord) if key == "repos.coordinator_claude" else None)
    assert mod.main(["path"]) == 0
    assert capsys.readouterr().out.strip() == str(tmp_path / "gw2")


def test_general_work_ensure_drives_the_cli(box):
    from coordinator_core.install.general_work_ensure import ensure_general_work_root

    gw = box.clone(box.work, "gw")
    box.registry(coordinator__general_work_root=str(gw))
    outcome = ensure_general_work_root(box.tmp / "mirror")
    assert outcome.status == "ensured" and outcome.root == str(gw)


@pytest.mark.parametrize("name", ["general-work-root.py", "general-work-root.cmd"])
def test_entrypoint_files_ship_in_bin(name):
    assert (_BIN / name).is_file()
