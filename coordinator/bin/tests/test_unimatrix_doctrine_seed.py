"""Behavior pins for the doctrine and skills seeder: managed blocks, host caps, agy skills.json, Codex skills."""
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
from typing import TYPE_CHECKING
from coordinator_core.testing import git_setup

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import ModuleType

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
REPO = BIN.parents[1]


def load() -> "ModuleType":
    spec = importlib.util.spec_from_file_location("unimatrix_doctrine_seed", BIN / "unimatrix-doctrine-seed.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ds = load()
B, E = ds.DOCTRINE_BEGIN, ds.DOCTRINE_END
OTHER_B, OTHER_E = "<!-- BEGIN other -->", "<!-- END other -->"


def test_real_doctrine_fits_agy_cap(tmp_path: Path) -> None:
    # agent-klabauter carries no global-doctrine/ tree: its own AGENTS.md stands in as the real doctrine text.
    (tmp_path / "global-doctrine" / "rules").mkdir(parents=True)
    doctrine = (REPO / "AGENTS.md").read_text(encoding="utf-8")
    rules = "- Context7 only when needed."
    (tmp_path / "global-doctrine" / "AGENTS.md").write_text(doctrine, encoding="utf-8")
    (tmp_path / "global-doctrine" / "rules" / "rules.md").write_text(rules + "\n", encoding="utf-8")
    block = ds.render_coordinator_doctrine(tmp_path, ds.AGY_CAP_BYTES)
    body = "\n\n".join((doctrine.strip("\n"), rules))
    assert block.startswith(f"{B}\n{body}\n\n")
    assert block.endswith(E + "\n")
    assert len(block.encode("utf-8")) < 24000


def test_render_prefers_agents_and_falls_back_to_legacy_claude(tmp_path: Path) -> None:
    base = tmp_path / "global-doctrine"
    (base / "rules").mkdir(parents=True)
    (base / "rules" / "rules.md").write_text("rules\n")
    (base / "CLAUDE.md").write_text("legacy\n")
    assert "legacy" in ds.render_coordinator_doctrine(tmp_path, 10000)
    (base / "AGENTS.md").write_text("shared\n")
    block = ds.render_coordinator_doctrine(tmp_path, 10000)
    assert "shared" in block and "legacy" not in block


def test_source_names_equal_the_slot_module_tuple() -> None:
    from coordinator_core.install import host_doctrine_slots as hds

    assert ds.SOURCE_NAMES == hds.SOURCE_NAMES


def test_over_cap_raises(tmp_path: Path) -> None:
    (tmp_path / "global-doctrine" / "rules").mkdir(parents=True)
    (tmp_path / "global-doctrine" / "CLAUDE.md").write_text("x" * 100)
    (tmp_path / "global-doctrine" / "rules" / "rules.md").write_text("y")
    assert ds.render_coordinator_doctrine(tmp_path, 1000)
    with pytest.raises(ValueError):
        ds.render_coordinator_doctrine(tmp_path, 100)


def test_two_marker_pairs_coexist_and_unseed_independently(tmp_path: Path) -> None:
    f = tmp_path / "AGENTS.md"
    f.write_text("user text\n")
    assert ds.seed_block(f, f"{B}\nA\n{E}\n", B, E) == "added"
    assert ds.seed_block(f, f"{OTHER_B}\nO\n{OTHER_E}\n", OTHER_B, OTHER_E) == "added"
    assert ds.seed_block(f, f"{B}\nA\n{E}\n", B, E) == "present"
    assert ds.seed_block(f, f"{B}\nA2\n{E}\n", B, E) == "updated"
    assert ds.unseed_block(f, B, E) == "removed"
    text = f.read_text()
    assert "A2" not in text and "O" in text and "user text" in text
    assert ds.unseed_block(f, OTHER_B, OTHER_E) == "removed"
    assert f.read_text().strip() == "user text"
    assert ds.unseed_block(f, B, E) == "absent"


def test_seed_block_creates_and_unseed_deletes_empty_file(tmp_path: Path) -> None:
    f = tmp_path / "sub" / "GEMINI.md"
    assert ds.seed_block(f, f"{B}\nA\n{E}\n", B, E) == "created"
    assert ds.unseed_block(f, B, E) == "removed"
    assert not f.exists()


_REAL_IS_SCRATCH_ROOT = ds.is_scratch_root


@pytest.fixture(autouse=True)
def _pytest_tmp_roots_are_not_scratch(monkeypatch: pytest.MonkeyPatch) -> None:
    # pytest's tmp_path sits under the system temp dir, which the scratch predicate refuses.
    monkeypatch.setattr(ds, "is_scratch_root", lambda path: False)


@pytest.mark.parametrize("path", [
    "/private/tmp/claude-501/scratchpad/skills",
    "/tmp/x/skills",
    "/var/folders/ab/cd/T/skills",
    "C:\\Users\\u\\AppData\\Local\\Temp\\p\\skills",  # abs-path-ok: fixture string, never touched
    "/repo/scratch/skills",
])
def test_scratch_predicate_flags_tmp_and_scratch_shapes(path: str) -> None:
    # Source: observed ~/.gemini/config/skills.json holding a /private/tmp scratchpad root (run ask-cb5854 R1 item 5).
    assert _REAL_IS_SCRATCH_ROOT(path)


@pytest.mark.parametrize("path", ["/home/u/tmp/proj/skills", "/Users/u/tmp/skills", "/Users/u/.claude/plugins/coordinator/skills", "C:\\Users\\u\\.claude\\skills", "/p/skills", "/Users/u/scratchpad/proj/skills", "/Users/u/scratch", "/Users/u/proj/scratchpad"])  # abs-path-ok: fixture string; scratchpad outside a temp root and a bare trailing scratch are sanctioned, not scratch
def test_scratch_predicate_passes_sanctioned_roots(path: str) -> None:
    assert not _REAL_IS_SCRATCH_ROOT(path)


def test_agy_skills_never_creates_the_file_and_prunes_scratch_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ds, "is_scratch_root", lambda p: str(p).startswith("/private/tmp"))
    sj = tmp_path / "skills.json"
    keep = tmp_path / "keep"
    keep.mkdir()
    assert ds.seed_agy_skills(sj, "/tmp/x/skills") == "present"
    assert not sj.exists()
    sj.write_text(json.dumps({"entries": [{"path": "/private/tmp/s/skills"}, {"path": str(keep)}]}))
    assert ds.seed_agy_skills(sj, "/tmp/x/skills") == "pruned"
    assert json.loads(sj.read_text())["entries"] == [{"path": str(keep)}]
    assert ds.seed_agy_skills(sj, "/tmp/x/skills") == "present"


def test_agy_skills_drops_every_coordinator_skills_source_and_keeps_foreign_live_entries(tmp_path: Path) -> None:
    root = tmp_path / "plugin" / "skills"
    cache = tmp_path / "cache" / "coordinator" / "4.6.21" / "skills"
    klab = tmp_path / "klab" / "coordinator" / "skills"
    foreign = tmp_path / "foreign" / "skills"
    for d in (root, cache, klab, foreign):
        d.mkdir(parents=True)
    sj = tmp_path / "skills.json"
    sj.write_text(json.dumps({"entries": [{"path": str(p)} for p in (root, cache, klab, foreign)]}))
    assert ds.seed_agy_skills(sj, root) == "pruned"
    assert json.loads(sj.read_text())["entries"] == [{"path": str(foreign)}]
    assert ds.seed_agy_skills(sj, root) == "present"


def test_agy_skills_drops_absent_and_other_profile_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    users = tmp_path / "Users"
    home, other = users / "me", users / "me_old"
    (home / "skills").mkdir(parents=True)
    (other / "skills").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    sj = tmp_path / "skills.json"
    sj.write_text(json.dumps({"entries": [
        {"path": str(other / "skills")}, {"path": str(tmp_path / "gone")}, {"path": str(home / "skills")}]}))
    assert ds.seed_agy_skills(sj, "/p/skills") == "pruned"
    assert json.loads(sj.read_text())["entries"] == [{"path": str(home / "skills")}]


def test_other_profile_needs_a_shared_profiles_root(tmp_path: Path) -> None:
    home = tmp_path / "Users" / "me"
    assert ds.is_other_profile_path(tmp_path / "Users" / "me_old" / "x", home)
    assert not ds.is_other_profile_path(home / "x", home)
    assert not ds.is_other_profile_path(tmp_path / "elsewhere" / "x", home)
    assert not ds.is_other_profile_path(tmp_path / "sib" / "x", tmp_path / "proj" / "me")


@pytest.mark.skipif(os.name != "nt", reason="drive-letter paths are win32-shaped")
def test_other_profile_detects_win32_drive_paths() -> None:
    home = Path("C:/Users/me")
    assert ds.is_other_profile_path(r"C:\Users\other\.agy\skills", home)
    assert ds.is_other_profile_path("c:/users/Other/x", home)
    assert not ds.is_other_profile_path(r"C:\Users\me\.agy\skills", home)
    assert not ds.is_other_profile_path(r"C:\Program Files\x", home)


def test_unseed_agy_skills_removes_only_the_legacy_root_entry(tmp_path: Path) -> None:
    sj = tmp_path / "skills.json"
    root = tmp_path / "plugin" / "skills"
    sj.write_text(json.dumps({"entries": [{"path": "/foreign"}, {"path": str(root)}]}))
    assert ds.unseed_agy_skills(sj, root) == "removed"
    assert json.loads(sj.read_text())["entries"] == [{"path": "/foreign"}]
    assert ds.unseed_agy_skills(sj, root) == "absent"
    sj.write_text(json.dumps({"entries": [{"path": str(root)}]}))
    assert ds.unseed_agy_skills(sj, root) == "removed"
    assert not sj.exists()


@pytest.fixture
def skills_root(tmp_path: Path) -> Path:
    root = tmp_path / "plugin" / "skills"
    for name in ("alpha", "beta"):
        (root / name).mkdir(parents=True)
        (root / name / "SKILL.md").write_text(f"# {name}\n")
    (root / "gamma").mkdir()
    (root / "gamma" / "SKILL.md").write_text("# gamma\n")
    (root / "codex-core-skills.txt").write_text("# core\nalpha\n\nbeta  # resident\n", encoding="utf-8")
    (root / "notaskill").mkdir()
    (root / "notaskill" / "README.md").write_text("x")
    (root / "loose.md").write_text("x")
    return root


def test_codex_skills_one_entry_per_skill_dir(tmp_path: Path, skills_root) -> None:
    dest = tmp_path / "home" / ".agents" / "skills"
    assert ds.seed_codex_skills(dest, skills_root) == ["alpha", "beta"]
    assert (dest / "alpha" / "SKILL.md").read_text() == "# alpha\n"
    assert (dest / "beta" / "SKILL.md").is_file()
    assert not (dest / "notaskill").exists()
    assert not (dest / "gamma").exists()
    assert ds.seed_codex_skills(dest, skills_root) == ["alpha", "beta"]


def test_codex_core_list_change_prunes_managed_non_core_and_keeps_foreign(tmp_path: Path, skills_root) -> None:
    dest = tmp_path / "skills"
    (dest / "mine").mkdir(parents=True)
    (dest / "mine" / "SKILL.md").write_text("user skill")
    (skills_root / "codex-core-skills.txt").write_text("alpha\nbeta\ngamma\n")
    assert ds.seed_codex_skills(dest, skills_root) == ["alpha", "beta", "gamma"]
    (skills_root / "codex-core-skills.txt").write_text("alpha\n")
    assert ds.seed_codex_skills(dest, skills_root) == ["alpha"]
    assert not (dest / "beta").exists() and not (dest / "gamma.coordinator-managed").exists()
    assert (dest / "mine" / "SKILL.md").read_text() == "user skill"
    assert ds.seed_codex_skills(dest, skills_root) == ["alpha"]


def test_codex_listed_name_without_skill_dir_is_ignored_but_broken_dir_raises(tmp_path: Path, skills_root) -> None:
    dest = tmp_path / "skills"
    (skills_root / "codex-core-skills.txt").write_text("alpha\nnoskilldir\n")
    assert ds.seed_codex_skills(dest, skills_root) == ["alpha"]
    (skills_root / "codex-core-skills.txt").write_text("alpha\nnotaskill\n")
    with pytest.raises(ValueError, match="notaskill"):
        ds.seed_codex_skills(dest, skills_root)
    assert (dest / "alpha" / "SKILL.md").is_file()


def test_codex_without_core_list_seeds_every_skill(tmp_path: Path, skills_root) -> None:
    dest = tmp_path / "skills"
    (skills_root / "codex-core-skills.txt").unlink()
    assert ds.seed_codex_skills(dest, skills_root) == ["alpha", "beta", "gamma"]


@pytest.mark.parametrize("bad", ["..", "../x", "a/b", "a\\b"])
def test_codex_core_list_rejects_path_like_names(tmp_path: Path, skills_root, bad) -> None:
    (skills_root / "codex-core-skills.txt").write_text(f"alpha\n{bad}\n")
    with pytest.raises(ValueError, match="bare skill dir names"):
        ds.seed_codex_skills(tmp_path / "skills", skills_root)
    assert not (tmp_path / "skills" / "alpha").exists()


def test_codex_refresh_keeps_current_links_and_repairs_drift(tmp_path, skills_root, monkeypatch):
    dest = tmp_path / "skills"
    names = ds.seed_codex_skills(dest, skills_root)
    alpha, beta = (dest / name for name in names)
    if not alpha.is_symlink() or not beta.is_symlink():
        pytest.skip("symlink creation unavailable")
    beta.unlink()
    beta.symlink_to(skills_root / "alpha", target_is_directory=True)
    ds._marker(beta).write_bytes(b"stale")
    original_remove, original_write = ds._remove_entry, Path.write_text

    def remove(path):
        assert path != alpha
        return original_remove(path)

    def write(path, *args, **kwargs):
        assert path != ds._marker(alpha)
        return original_write(path, *args, **kwargs)

    monkeypatch.setattr(ds, "_remove_entry", remove)
    monkeypatch.setattr(Path, "write_text", write)
    assert ds.seed_codex_skills(dest, skills_root) == names
    assert beta.samefile(skills_root / "beta")
    assert ds._marker(beta).read_text() == "managed by unimatrix-install\n"


def test_codex_skills_copy_when_symlink_refused(tmp_path: Path, skills_root, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*a, **k):
        raise OSError("symlink refused")

    monkeypatch.setattr(ds, "_prefers_junction", lambda: False)
    monkeypatch.setattr(os, "symlink", refuse)
    dest = tmp_path / "skills"
    assert ds.seed_codex_skills(dest, skills_root) == ["alpha", "beta"]
    assert not ds._is_link(dest / "alpha")
    assert (dest / "alpha" / "SKILL.md").read_text() == "# alpha\n"



@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("phase", ["copy", "rewrite", "promote", "marker"])
def test_codex_copy_refresh_rolls_back_and_retries(tmp_path, monkeypatch, existing, phase):
    source = tmp_path / "plugin" / "skills"
    (source / "one").mkdir(parents=True)
    (source / "one" / "SKILL.md").write_bytes(b"old")
    dest = tmp_path / "skills"
    target = dest / "one"
    marker = ds._marker(target)
    monkeypatch.setattr(ds, "_link_dir", lambda src, target: False)
    monkeypatch.setattr(ds, "_prefers_junction", lambda: False)
    if existing:
        ds.seed_codex_skills(dest, source)
        marker.write_bytes(b"previous")
    (source / "one" / "SKILL.md").write_bytes(b"new")

    replace = os.replace

    def interrupted_copy(src, dest):
        dest.mkdir()
        (dest / "partial").write_bytes(b"incomplete")
        raise OSError("injected copy failure")

    def interrupted_rewrite(*args):
        raise OSError("injected rewrite failure")

    def interrupted_replace(src, dest):
        if Path(src).name == ("prepared" if phase == "promote" else "marker"):
            raise OSError(f"injected {phase} failure")
        return replace(src, dest)

    with monkeypatch.context() as faults:
        if phase == "copy":
            faults.setattr(ds.shutil, "copytree", interrupted_copy)
        elif phase == "rewrite":
            faults.setattr(ds, "_rewrite_copy", interrupted_rewrite)
        else:
            faults.setattr(os, "replace", interrupted_replace)
        with pytest.raises(OSError, match=f"injected {phase} failure"):
            ds.seed_codex_skills(dest, source)

    if existing:
        assert (target / "SKILL.md").read_bytes() == b"old"
        assert marker.read_bytes() == b"previous"
    else:
        assert not os.path.lexists(target)
        assert not marker.exists()
    assert not list(dest.glob(".unimatrix-skill-*"))

    assert ds.seed_codex_skills(dest, source) == ["one"]
    assert (target / "SKILL.md").read_bytes() == b"new"
    assert marker.read_text(encoding="utf-8") == ds._MARKER_TEXT
    assert not list(dest.glob(".unimatrix-skill-*"))


_SKILL_REFRESH_CHILD = """
import importlib.util
import os
import sys
from pathlib import Path

spec = importlib.util.spec_from_file_location("test_seed_child", sys.argv[1])
ds = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ds)
dest, source, cut = Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
ds._link_dir = lambda *args: False
ds._prefers_junction = lambda: sys.argv[5] == "physical"
replace = os.replace

def interrupt(src, target):
    replace(src, target)
    if (Path(target).name == "previous" and cut == "backup"
            or Path(src).name == "prepared" and cut == "promote"
            or Path(src).name == "marker" and cut == "commit"):
        os._exit(79)

def wait_for_parent(src, target):
    (dest.parent / "copy-started").touch()
    sys.stdin.readline()
    return copytree(src, target)

def interrupt_copy(src, target):
    target.mkdir()
    (target / "partial").write_text("interrupted copy")
    os._exit(79)

if cut == "concurrent":
    copytree = ds.shutil.copytree
    ds.shutil.copytree = wait_for_parent
elif cut == "copy":
    ds.shutil.copytree = interrupt_copy
else:
    os.replace = interrupt
ds.seed_codex_skills(dest, source)
"""


def skill_child(dest, source, cut, branch="copy"):
    return [sys.executable, "-c", _SKILL_REFRESH_CHILD, str(BIN / "unimatrix-doctrine-seed.py"),
            str(dest), str(source), cut, branch]


def skill_replacement(tmp_path, monkeypatch, existing=False):
    source = tmp_path / "plugin" / "skills"
    (source / "one").mkdir(parents=True)
    skill = source / "one" / "SKILL.md"
    dest = tmp_path / "dest"
    monkeypatch.setattr(ds, "_link_dir", lambda *args: False)
    monkeypatch.setattr(ds, "_prefers_junction", lambda: False)
    if existing:
        skill.write_text("old", encoding="utf-8")
        ds.seed_codex_skills(dest, source)
    skill.write_text("new", encoding="utf-8")
    return dest, source


@pytest.mark.spawns_process
@pytest.mark.parametrize("existing,cut", [(False, "copy"), (False, "promote"), (False, "commit"),
                                         (True, "copy"), (True, "backup"), (True, "promote"), (True, "commit")])
def test_codex_copy_refresh_recovers_after_process_death(tmp_path, monkeypatch, existing, cut):
    dest, source = skill_replacement(tmp_path, monkeypatch, existing)
    result = subprocess.run(skill_child(dest, source, cut), capture_output=True, timeout=5)
    assert result.returncode == 79, result.stderr
    if cut != "commit":
        def fail_prepare(*args):
            raise OSError("retry preparation interrupted")

        with monkeypatch.context() as retry:
            retry.setattr(ds.shutil, "copytree", fail_prepare)
            with pytest.raises(OSError, match="retry preparation interrupted"):
                ds.seed_codex_skills(dest, source)
        target = dest / "one"
        if existing:
            assert (target / "SKILL.md").read_text(encoding="utf-8") == "old"
            assert ds._marker(target).read_text(encoding="utf-8") == ds._MARKER_TEXT
        else:
            assert not target.exists()
            assert not ds._marker(target).exists()

    assert ds.seed_codex_skills(dest, source) == ["one"]
    assert (dest / "one" / "SKILL.md").read_text(encoding="utf-8") == "new"
    assert ds._marker(dest / "one").read_text(encoding="utf-8") == ds._MARKER_TEXT
    assert not list(dest.glob(".unimatrix-skill-*"))


@pytest.mark.spawns_process
@pytest.mark.parametrize("existing,cut", [(False, "promote"), (False, "commit"),
                                         (True, "backup"), (True, "promote"), (True, "commit")])
def test_windows_codex_physical_refresh_recovers_after_process_death(tmp_path, monkeypatch, existing, cut):
    dest, source = skill_replacement(tmp_path, monkeypatch, existing)
    monkeypatch.setattr(ds, "_prefers_junction", lambda: True)
    result = subprocess.run(skill_child(dest, source, cut, "physical"), capture_output=True, timeout=5)
    assert result.returncode == 79, result.stderr
    assert ds.seed_codex_skills(dest, source) == ["one"]
    assert (dest / "one" / "SKILL.md").read_text(encoding="utf-8") == "new"
    assert ds._marker(dest / "one").read_text(encoding="utf-8") == ds._MARKER_TEXT
    assert not list(dest.glob(".unimatrix-skill-*"))


@pytest.mark.spawns_process
def test_codex_copy_refresh_recovery_leaves_a_foreign_replacement_untouched(tmp_path, monkeypatch):
    dest, source = skill_replacement(tmp_path, monkeypatch, existing=True)
    result = subprocess.run(skill_child(dest, source, "backup"), capture_output=True, timeout=5)
    assert result.returncode == 79, result.stderr
    target = dest / "one"
    target.mkdir()
    (target / "SKILL.md").write_text("foreign", encoding="utf-8")

    with pytest.raises(OSError, match="recovery found different entries"):
        ds.seed_codex_skills(dest, source)
    assert (target / "SKILL.md").read_text(encoding="utf-8") == "foreign"
    backup, = dest.glob(".unimatrix-skill-*/previous/SKILL.md")
    assert backup.read_text(encoding="utf-8") == "old"


@pytest.mark.spawns_process
def test_skill_retry_reaps_owned_stage_and_preserves_a_legacy_stage_without_intent(tmp_path, monkeypatch):
    dest, source = skill_replacement(tmp_path, monkeypatch, existing=True)
    legacy = dest / ".unimatrix-skill-legacy"
    (legacy / "prepared").mkdir(parents=True)
    unowned = legacy / "prepared" / "SKILL.md"
    unowned.write_text("unowned", encoding="utf-8")

    result = subprocess.run(skill_child(dest, source, "copy"), capture_output=True, timeout=5)
    assert result.returncode == 79, result.stderr
    owned, = dest.glob(".unimatrix-skill-*/intent.json")
    assert json.loads(owned.read_bytes())["phase"] == "preparing"

    assert ds.seed_codex_skills(dest, source) == ["one"]
    assert list(dest.glob(".unimatrix-skill-*")) == [legacy]
    assert unowned.read_text(encoding="utf-8") == "unowned"
    assert (dest / "one" / "SKILL.md").read_text(encoding="utf-8") == "new"


@pytest.mark.spawns_process
def test_seed_and_unseed_refuse_a_competing_skill_writer(tmp_path, monkeypatch):
    dest, source = skill_replacement(tmp_path, monkeypatch, existing=True)
    with subprocess.Popen(skill_child(dest, source, "concurrent"), stdin=subprocess.PIPE, stderr=subprocess.PIPE) as worker:
        try:
            started = dest.parent / "copy-started"
            deadline = time.monotonic() + 5
            while not started.is_file() and worker.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert started.is_file()
            live_intent, = dest.glob(".unimatrix-skill-*/intent.json")
            live_witness = live_intent.read_bytes()
            with pytest.raises(OSError, match="managed skill refresh in progress"):
                ds.seed_codex_skills(dest, source)
            with pytest.raises(OSError, match="managed skill refresh in progress"):
                ds.unseed_codex_skills(dest)
            assert list(dest.glob(".unimatrix-skill-*/intent.json")) == [live_intent]
            assert live_intent.read_bytes() == live_witness
            assert (dest / "one" / "SKILL.md").read_text(encoding="utf-8") == "old"
            _, error = worker.communicate(input=b"continue\n", timeout=5)
            assert worker.returncode == 0, error
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.wait()
    assert (dest / "one" / "SKILL.md").read_text(encoding="utf-8") == "new"
    assert ds.seed_codex_skills(dest, source) == ["one"]

@pytest.mark.skipif(os.name != "nt", reason="native Windows junctions")
def test_skill_refresh_promotes_a_native_junction(tmp_path):
    first, replacement = (tmp_path / name / "skills" for name in ("first", "next"))
    for root in (first, replacement):
        (root / "one").mkdir(parents=True)
        (root / "one" / "SKILL.md").write_text(root.parent.name, encoding="utf-8")
    dest = tmp_path / "dest"
    assert ds.seed_host_skills(dest, first, "mistral") == ["one"]
    target = dest / "one"
    assert os.path.isjunction(target) and target.samefile(first / "one")
    assert ds.seed_host_skills(dest, replacement, "mistral") == ["one"]
    assert os.path.isjunction(target) and target.samefile(replacement / "one")
    assert ds._marker(target).read_text(encoding="utf-8") == ds._MARKER_TEXT
    assert not list(dest.glob(".unimatrix-skill-*"))


def test_codex_unseed_removes_only_marker_carrying_entries(tmp_path: Path, skills_root) -> None:
    dest = tmp_path / "skills"
    (dest / "mine").mkdir(parents=True)
    (dest / "mine" / "SKILL.md").write_text("user skill")
    (dest / "alpha").mkdir()
    (dest / "alpha" / "SKILL.md").write_text("foreign alpha")
    with pytest.raises(ValueError, match="alpha"):
        ds.seed_codex_skills(dest, skills_root)
    assert (dest / "alpha" / "SKILL.md").read_text() == "foreign alpha"
    assert ds.unseed_codex_skills(dest) == []
    assert not (dest / "beta").exists() and not (dest / "beta.coordinator-managed").exists()
    assert (dest / "mine" / "SKILL.md").read_text() == "user skill"
    assert (dest / "alpha" / "SKILL.md").read_text() == "foreign alpha"
    assert (skills_root / "beta" / "SKILL.md").is_file()


def test_codex_unseed_of_symlink_leaves_source(tmp_path: Path, skills_root) -> None:
    dest = tmp_path / "skills"
    ds.seed_codex_skills(dest, skills_root)
    assert sorted(ds.unseed_codex_skills(dest)) == ["alpha", "beta"]
    assert (skills_root / "alpha" / "SKILL.md").is_file()
    assert list(dest.iterdir()) == []


@pytest.mark.parametrize("invalid", ["missing", "empty", "unreadable", "broken", "missing-entry"])
def test_invalid_skill_inventory_preserves_managed_entries(tmp_path, skills_root, monkeypatch, invalid):
    dest = tmp_path / "dest"
    ds.seed_codex_skills(dest, skills_root)
    before = {p.name: p.read_bytes() for p in dest.glob("*coordinator-managed")}
    source = tmp_path / invalid
    if invalid == "empty":
        source.mkdir()
    elif invalid in ("unreadable", "broken", "missing-entry"):
        source = skills_root
        (source / "alpha" / "SKILL.md").unlink()
        if invalid == "broken":
            try:
                (source / "alpha" / "SKILL.md").symlink_to(source / "absent")
            except OSError:  # Windows without SeCreateSymbolicLinkPrivilege (WinError 1314)
                pytest.skip("symlink creation unavailable")
        elif invalid == "unreadable":
            (source / "alpha" / "SKILL.md").write_text("# alpha")
            original = Path.read_bytes

            def read(path):
                if path == source / "alpha" / "SKILL.md":
                    raise PermissionError("unreadable required source")
                return original(path)

            monkeypatch.setattr(Path, "read_bytes", read)
    with pytest.raises((OSError, ValueError)):
        ds.seed_codex_skills(dest, source)
    assert {p.name: p.read_bytes() for p in dest.glob("*coordinator-managed")} == before
    assert (dest / "alpha").is_symlink() or (dest / "alpha").is_dir()
    assert (dest / "beta" / "SKILL.md").read_text() == "# beta\n"


def test_conflicting_skill_can_be_retried_without_deleting_foreign_content(tmp_path, skills_root):
    dest = tmp_path / "dest"
    (dest / "alpha").mkdir(parents=True)
    (dest / "alpha" / "SKILL.md").write_text("foreign")
    with pytest.raises(ValueError, match="alpha"):
        ds.seed_codex_skills(dest, skills_root)
    assert (dest / "alpha" / "SKILL.md").read_text() == "foreign"
    assert not (dest / "beta").exists()
    (dest / "alpha").rename(dest / "operator-alpha")
    assert ds.seed_codex_skills(dest, skills_root) == ["alpha", "beta"]
    assert ds.seed_codex_skills(dest, skills_root) == ["alpha", "beta"]
    assert (dest / "operator-alpha" / "SKILL.md").read_text() == "foreign"


def test_partial_skill_copy_failure_is_reported_and_retryable(tmp_path, skills_root, monkeypatch):
    dest = tmp_path / "dest"
    original = ds.shutil.copytree

    def refuse_symlink(*args, **kwargs):
        raise OSError("symlink unavailable")

    def copy(source, target, *args, **kwargs):
        if source.name == "beta":
            raise OSError("destination unavailable")
        return original(source, target, *args, **kwargs)

    monkeypatch.setattr(ds, "_prefers_junction", lambda: False)
    monkeypatch.setattr(ds.os, "symlink", refuse_symlink)
    monkeypatch.setattr(ds.shutil, "copytree", copy)
    with pytest.raises(OSError, match="destination unavailable"):
        ds.seed_codex_skills(dest, skills_root)
    assert (dest / "alpha" / "SKILL.md").read_text() == "# alpha\n"
    monkeypatch.setattr(ds.shutil, "copytree", original)
    assert ds.seed_codex_skills(dest, skills_root) == ["alpha", "beta"]


def test_foreign_skill_arriving_during_seed_is_incomplete(tmp_path, skills_root, monkeypatch):
    dest = tmp_path / "dest"

    def link(source, target, **kwargs):
        if source.name == "alpha":
            (dest / "beta").mkdir()
            (dest / "beta" / "SKILL.md").write_text("concurrent foreign skill")
        raise OSError("symlink unavailable")

    monkeypatch.setattr(ds, "_prefers_junction", lambda: False)
    monkeypatch.setattr(ds.os, "symlink", link)
    with pytest.raises(ValueError, match="drift.*beta"):
        ds.seed_codex_skills(dest, skills_root)
    assert (dest / "beta" / "SKILL.md").read_text() == "concurrent foreign skill"
    assert not (dest / "beta.coordinator-managed").exists()


def test_codex_reseed_prunes_removed_skill_but_keeps_foreign(tmp_path: Path, skills_root) -> None:
    dest = tmp_path / "skills"
    (dest / "mine").mkdir(parents=True)
    (dest / "mine" / "SKILL.md").write_text("user skill")
    ds.seed_codex_skills(dest, skills_root)
    (skills_root / "codex-core-skills.txt").write_text("alpha\n")
    assert ds.seed_codex_skills(dest, skills_root) == ["alpha"]
    assert not (dest / "beta").exists() and not (dest / "beta.coordinator-managed").exists()
    assert (dest / "alpha" / "SKILL.md").is_file()
    assert (dest / "mine" / "SKILL.md").read_text() == "user skill"


MANAGED = "managed by unimatrix-install\n"
OTHER_HOSTS = ("mistral", "grok")
ALL_INVOCABLE = ["alpha", "beta", "delta", "research", "sub-deep"]


@pytest.fixture
def plugin(skills_root: Path) -> Path:
    """The skills_root fixture grown into a plugin tree: a non-invocable skill, a skill and commands carrying references."""
    root = skills_root.parent
    (skills_root / "gamma" / "SKILL.md").write_text("---\nname: gamma\nuser-invocable: false\n---\n# gamma\n")
    (skills_root / "delta").mkdir()
    (skills_root / "delta" / "SKILL.md").write_text(
        "---\nname: delta\n---\nSee ../alpha/SKILL.md and ${CLAUDE_PLUGIN_ROOT}/snippets/s.md.\n")
    (skills_root / "delta" / "extra.md").write_text("more: ../beta/SKILL.md\n")
    (root / "snippets").mkdir()
    (root / "snippets" / "s.md").write_text("snippet\n")
    (root / "docs").mkdir()
    (root / "docs" / "note.md").write_text("note\n")
    (root / "commands" / "sub").mkdir(parents=True)
    (root / "commands" / "research.md").write_text(
        "---\ndescription: Research a topic\n---\nRead ../docs/note.md and ${CLAUDE_PLUGIN_ROOT}/snippets/s.md.\n")
    (root / "commands" / "sub" / "deep.md").write_text("Deep dive into ../docs/note.md.\n")
    (root / "commands" / "hidden.md").write_text("---\ndescription: x\nuser-invocable: false\n---\nhidden\n")
    (root / "commands" / "notes.txt").write_text("not a command\n")
    return root


def _local_refs(dest: Path, names) -> "list[tuple[Path, str]]":
    """Every `../` reference and plugin-root token found in the seeded files, with the file holding it."""
    found = []
    for name in names:
        for path in sorted(p for p in (dest / name).rglob("*") if p.is_file()):
            text = path.read_text(encoding="utf-8")
            found += [(path, m.group(1).rstrip(".")) for m in ds._REL_REF_RE.finditer(text)]
            found += [(path, "${CLAUDE_PLUGIN_ROOT}") for _ in ds._TOKEN_RE.finditer(text)]
    return found


def test_codex_list_is_unchanged_by_commands_and_non_invocable_skills(tmp_path: Path, plugin: Path) -> None:
    dest = tmp_path / "skills"
    assert ds.host_skill_names(plugin / "skills", "codex") == ["alpha", "beta"]
    assert ds.seed_host_skills(dest, plugin / "skills", "codex") == ["alpha", "beta"]
    assert not (dest / "research").exists() and not (dest / "delta").exists()
    (plugin / "skills" / ds.CORE_SKILLS_LIST).unlink()
    assert ds.host_skill_names(plugin / "skills", "codex") is None


@pytest.mark.parametrize("host", OTHER_HOSTS)
def test_every_other_host_gets_each_user_invocable_skill_and_command(tmp_path: Path, plugin: Path, host: str) -> None:
    dest = tmp_path / "skills"
    assert ds.host_skill_names(plugin / "skills", host) == ALL_INVOCABLE
    assert ds.seed_host_skills(dest, plugin / "skills", host) == ALL_INVOCABLE
    for name in ALL_INVOCABLE:
        assert (dest / name / "SKILL.md").is_file()
        assert (dest / (name + ds.MANAGED_SUFFIX)).read_text() == MANAGED
    for absent in ("gamma", "hidden", "notaskill", "notes"):
        assert not (dest / absent).exists()


def test_commands_convert_to_named_skills_with_absolute_references(tmp_path: Path, plugin: Path) -> None:
    dest = tmp_path / "skills"
    (plugin / "skills" / ds.CORE_SKILLS_LIST).write_text("research\nsub-deep\n")
    ds.seed_host_skills(dest, plugin / "skills", "muse")
    research = (dest / "research" / "SKILL.md").read_text()
    assert research.startswith("---\n") and "name: research\n" in research and "description: Research a topic" in research
    assert (dest / "research").is_dir() and not (dest / "research").is_symlink()
    root = plugin.resolve().as_posix()
    assert f"{root}/docs/note.md" in research or f"{plugin.as_posix()}/docs/note.md" in research
    assert "CLAUDE_PLUGIN_ROOT" not in research
    deep = (dest / "sub-deep" / "SKILL.md").read_text()
    assert "name: sub-deep\n" in deep and "description:" in deep


@pytest.mark.parametrize("host", ["muse", "agy"])
def test_skill_wins_a_name_clash_with_a_command(tmp_path: Path, plugin: Path, host: str) -> None:
    (plugin / "commands" / "alpha.md").write_text("command alpha\n")
    dest = tmp_path / "skills"
    assert ds.host_skill_names(plugin / "skills", host) == ["alpha", "beta"]
    assert ds.seed_host_skills(dest, plugin / "skills", host) == ["alpha", "beta"]
    assert (dest / "alpha" / "SKILL.md").read_text() == "# alpha\n"


def test_non_codex_host_without_commands_dir_seeds_skills_only(tmp_path: Path, skills_root: Path) -> None:
    assert ds.seed_host_skills(tmp_path / "skills", skills_root, "mistral") == ["alpha", "beta", "gamma"]
    empty = tmp_path / "empty" / "skills"
    empty.mkdir(parents=True)
    with pytest.raises(ValueError, match="inventory is empty"):
        ds.seed_host_skills(tmp_path / "out", empty, "mistral")


def _hand_link(dest: Path, name: str, target: Path, marker: bool) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    try:
        (dest / name).symlink_to(target, target_is_directory=True)
    except OSError:  # external-constraint: Windows without SeCreateSymbolicLinkPrivilege (WinError 1314)
        pytest.skip("symlink creation unavailable")
    if marker:
        ds._marker(dest / name).write_text(MANAGED)


def test_hand_made_managed_symlinks_are_adopted_not_refused(tmp_path: Path, plugin: Path) -> None:
    dest = tmp_path / "skills"
    root = plugin / "skills"
    _hand_link(dest, "alpha", root / "alpha", marker=True)
    _hand_link(dest, "beta", root / "alpha", marker=True)
    _hand_link(dest, "delta", root / "delta", marker=False)
    assert ds.seed_host_skills(dest, root, "mistral") == ALL_INVOCABLE
    for name in ("alpha", "beta", "delta"):
        assert (dest / name).is_symlink() and (dest / name).samefile(root / name)
        assert ds._marker(dest / name).read_text() == MANAGED


def test_foreign_destination_is_still_refused_for_a_non_codex_host(tmp_path: Path, plugin: Path) -> None:
    dest = tmp_path / "skills"
    (plugin / "skills" / ds.CORE_SKILLS_LIST).write_text("alpha\nresearch\ndelta\n")
    (dest / "research").mkdir(parents=True)
    (dest / "research" / "SKILL.md").write_text("operator skill")
    _hand_link(dest, "delta", tmp_path, marker=False)
    with pytest.raises(ValueError, match="foreign destinations.*research|foreign destinations.*delta"):
        ds.seed_host_skills(dest, plugin / "skills", "muse")
    assert (dest / "research" / "SKILL.md").read_text() == "operator skill"
    assert not (dest / "alpha").exists()


def test_reseed_rewrites_changed_commands_only_and_prunes_dropped_entries(tmp_path: Path, plugin: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dest = tmp_path / "skills"
    (dest / "mine").mkdir(parents=True)
    (dest / "mine" / "SKILL.md").write_text("operator skill")
    ds.seed_host_skills(dest, plugin / "skills", "mistral")
    (plugin / "skills" / ds.CORE_SKILLS_LIST).write_text("alpha\ndelta\nresearch\n")
    assert ds.seed_host_skills(dest, plugin / "skills", "muse") == ["alpha", "delta", "research"]
    writes = []
    original = Path.write_bytes
    monkeypatch.setattr(Path, "write_bytes", lambda p, data: writes.append(p) or original(p, data))
    assert ds.seed_host_skills(dest, plugin / "skills", "muse") == ["alpha", "delta", "research"]
    assert writes == []
    (plugin / "commands" / "research.md").write_text("changed body\n")
    ds.seed_host_skills(dest, plugin / "skills", "muse")
    assert "changed body" in (dest / "research" / "SKILL.md").read_text()
    (plugin / "commands" / "sub" / "deep.md").unlink()
    (plugin / "skills" / "beta" / "SKILL.md").write_text("---\nuser-invocable: false\n---\n")
    assert ds.seed_host_skills(dest, plugin / "skills", "muse") == ["alpha", "delta", "research"]
    for gone in ("sub-deep", "beta"):
        assert not (dest / gone).exists() and not ds._marker(dest / gone).exists()
    assert (dest / "mine" / "SKILL.md").read_text() == "operator skill"


@pytest.mark.parametrize("host", ["muse", "agy"])
def test_core_selection_handles_command_alias_and_rejects_invalid_before_pruning(tmp_path, plugin, host):
    root = plugin / "skills"
    manifest = root / ds.CORE_SKILLS_LIST
    (plugin / "commands" / "merging-to-main.md").write_text("Merge\n")
    manifest.write_text("alpha\nresearch\nmerge-to-main\n")
    dest = tmp_path / "resident"
    expected = ["alpha", "merging-to-main", "research"]
    assert ds.host_skill_names(root, host) == expected
    assert ds.seed_host_skills(dest, root, host) == expected
    assert (root / "delta" / "SKILL.md").is_file()
    before = {p.name: p.read_bytes() for p in dest.glob("*coordinator-managed")}
    for invalid in ("", "../alpha\n", "gamma\n", "missing\n", None):
        if invalid is None:
            manifest.unlink()
        else:
            manifest.write_text(invalid)
        with pytest.raises(ValueError, match="core skills"):
            ds.host_skill_names(root, host)
        with pytest.raises(ValueError, match="core skills"):
            ds.seed_host_skills(dest, root, host)
        assert {p.name: p.read_bytes() for p in dest.glob("*coordinator-managed")} == before
        assert all((dest / name / "SKILL.md").is_file() for name in expected)


def test_seeded_references_resolve_when_linked(tmp_path: Path, plugin: Path) -> None:
    dest = tmp_path / "skills"
    names = ds.seed_host_skills(dest, plugin / "skills", "mistral")
    if not (dest / "delta").is_symlink():
        pytest.skip("symlink creation unavailable")
    refs = _local_refs(dest, names)
    assert refs
    for path, ref in refs:
        if ref == "${CLAUDE_PLUGIN_ROOT}":
            assert path.relative_to(dest).parts[0] == "delta"
        else:
            assert os.path.exists(os.path.join(path.parent, ref)), (path, ref)


def test_seeded_references_resolve_when_copied(tmp_path: Path, plugin: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*a, **k):
        raise OSError("symlink refused")

    monkeypatch.setattr(ds, "_prefers_junction", lambda: False)
    monkeypatch.setattr(os, "symlink", refuse)
    dest = tmp_path / "skills"
    (plugin / "skills" / ds.CORE_SKILLS_LIST).write_text("delta\nresearch\n")
    names = ds.seed_host_skills(dest, plugin / "skills", "muse")
    assert not (dest / "delta").is_symlink()
    assert _local_refs(dest, names) == []
    prefix = os.path.abspath(plugin).replace(os.sep, "/")
    absolute = []
    for name in names:
        for path in (dest / name).rglob("*"):
            absolute += re.findall(re.escape(prefix) + r"/[\w./-]*[\w]", path.read_text(encoding="utf-8")) if path.is_file() else []
    assert absolute
    assert all(os.path.exists(ref) for ref in absolute), absolute


@pytest.mark.parametrize("junction_available", [True, False])
def test_windows_prefers_a_junction_and_falls_back_to_a_symlink(tmp_path, monkeypatch, junction_available):
    src, dest = tmp_path / "source", tmp_path / "target"
    calls = []

    def junction(source, target):
        calls.append(("junction", source, target))
        if not junction_available:
            raise OSError("junction refused")

    def symlink(source, target, *, target_is_directory):
        assert target_is_directory
        calls.append(("symlink", source, target))

    monkeypatch.setattr(ds, "_prefers_junction", lambda: True)
    monkeypatch.setattr(ds, "_make_junction", junction)
    monkeypatch.setattr(os, "symlink", symlink)
    assert ds._link_dir(src, dest)
    expected = [("junction", src, dest)]
    if not junction_available:
        expected.append(("symlink", src, dest))
    assert calls == expected


@pytest.fixture
def klabauter_mirror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> "Iterator[tuple[ModuleType, Path]]":
    """The installer copied beside its lib/ and seeder under tmp_path (outside every repo), with no global-doctrine sibling.
    The copy's modules and sys.path entries leave with the test: a later file would import from the deleted mirror."""
    import shutil
    bin_dir = tmp_path / "mirror" / "bin"
    bin_dir.mkdir(parents=True)
    for name in ("unimatrix-install.py", "unimatrix-doctrine-seed.py"):
        shutil.copy2(BIN / name, bin_dir / name)
    shutil.copytree(BIN / "lib", bin_dir / "lib")
    shutil.copytree(BIN / "_unimatrix", bin_dir / "_unimatrix")
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    modules, path = dict(sys.modules), list(sys.path)
    spec = importlib.util.spec_from_file_location("unimatrix_install_mirror", bin_dir / "unimatrix-install.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    (mod.SKILLS_ROOT / "required").mkdir(parents=True)
    (mod.SKILLS_ROOT / "required" / "SKILL.md").write_text("# required\n", encoding="utf-8")
    (mod.SKILLS_ROOT / "codex-core-skills.txt").write_text("required\n", encoding="utf-8")
    yield mod, home
    sys.path[:] = path
    for name, loaded in list(sys.modules.items()):
        if str(getattr(loaded, "__file__", None) or "").startswith(str(bin_dir)):
            del sys.modules[name]
            if name in modules:
                sys.modules[name] = modules[name]


def _seed_agy(mod, tmp_path):
    import io
    out = io.StringIO()
    rp = tmp_path / "agy" / "GEMINI.md"
    missing = mod._seed_standing_doctrine(out, False, True, None, rp, None, tmp_path / "agy" / "skills.json")
    return missing, out.getvalue(), rp


def _content_root(tmp_path):
    doe = tmp_path / "doe"
    (doe / "global-doctrine" / "rules").mkdir(parents=True)
    (doe / "global-doctrine" / "CLAUDE.md").write_text("# Doctrine from the DoE root\n", encoding="utf-8")
    (doe / "global-doctrine" / "rules" / "rules.md").write_text("- a rule\n", encoding="utf-8")
    return doe


def test_doctrine_installs_from_content_root_pointer_and_names_rung(tmp_path: Path, klabauter_mirror) -> None:
    mod, home = klabauter_mirror
    doe = _content_root(tmp_path)
    (home / ".claude" / ".coordinator-content-root").write_text(str(doe) + "\n", encoding="utf-8")
    missing, text, rp = _seed_agy(mod, tmp_path)
    assert missing == []
    assert "DoE root pointer" in text and str(doe) in text
    assert "Doctrine from the DoE root" in rp.read_text(encoding="utf-8")


def _seed_codex(mod, tmp_path, home):
    import io
    (home / ".claude" / ".coordinator-content-root").write_text(str(_content_root(tmp_path)) + "\n", encoding="utf-8")
    out = io.StringIO()
    rp = tmp_path / "codex" / "AGENTS.md"
    return out, rp, lambda: mod._seed_standing_doctrine(out, True, False, rp, None, tmp_path / "codex" / "skills", None)


def test_unmanaged_text_is_reported_untouched_and_block_carries_steer(tmp_path: Path, klabauter_mirror) -> None:
    mod, home = klabauter_mirror
    out, rp, run = _seed_codex(mod, tmp_path, home)
    rp.parent.mkdir(parents=True)
    outside = "## Unreal Engine\n\n- hand-written UE rule\n"
    rp.write_text(outside, encoding="utf-8")
    assert run() == []
    text = out.getvalue()
    assert "WARN" in text and str(rp) in text and "2 non-blank line(s)" in text
    seeded = rp.read_text(encoding="utf-8")
    assert seeded.startswith(outside)
    used = mod._doctrine_slots()._seed()  # invariant: a published engine's seeder carries rewritten names
    assert used.PROJECT_STEER in seeded and used.PER_PROJECT_STEER in seeded
    assert ds.split_block(seeded, B, E)[0] == outside + "\n"


def test_block_tracks_the_live_source_on_every_run(tmp_path: Path, klabauter_mirror) -> None:
    mod, home = klabauter_mirror
    out, rp, run = _seed_codex(mod, tmp_path, home)
    assert run() == []
    src = tmp_path / "doe" / "global-doctrine" / "rules" / "rules.md"
    src.write_text(src.read_text(encoding="utf-8") + "\n- a fresh live rule\n", encoding="utf-8")
    assert run() == []
    seeded = rp.read_text(encoding="utf-8")
    assert "a fresh live rule" in seeded
    src.write_text("- only rule\n", encoding="utf-8")
    assert run() == []
    seeded = rp.read_text(encoding="utf-8")
    assert "a fresh live rule" not in seeded and "- only rule" in seeded


def test_clean_file_prints_no_unmanaged_advisory(tmp_path: Path, klabauter_mirror) -> None:
    mod, home = klabauter_mirror
    out, rp, run = _seed_codex(mod, tmp_path, home)
    assert run() == []
    assert "outside the coordinator-doctrine block" not in out.getvalue()
    out.truncate(0)
    out.seek(0)
    assert run() == []
    assert "outside the coordinator-doctrine block" not in out.getvalue()


def test_doctrine_miss_names_the_pointer_files_read(tmp_path: Path, klabauter_mirror) -> None:
    mod, home = klabauter_mirror
    missing, text, rp = _seed_agy(mod, tmp_path)
    assert missing == ["agy coordinator doctrine"]
    assert "beside this install" not in text
    assert str(home / ".claude" / ".coordinator-content-root") in text
    assert str(home / ".claude" / ".coordinator-content-root") in text
    assert not rp.exists()


def test_doctrine_miss_names_a_pointer_value_without_doctrine(tmp_path: Path, klabauter_mirror) -> None:
    mod, home = klabauter_mirror
    empty = tmp_path / "empty-doe"
    empty.mkdir()
    (home / ".claude" / ".coordinator-content-root").write_text(str(empty), encoding="utf-8")
    missing, text, _ = _seed_agy(mod, tmp_path)
    assert missing == ["agy coordinator doctrine"]
    assert str(empty) in text and "no global-doctrine/CLAUDE.md" in text


def test_beside_install_rung_still_resolves_without_pointer(tmp_path: Path, klabauter_mirror) -> None:
    mod, _ = klabauter_mirror
    plugin = tmp_path / "plug"
    (plugin / "bin").mkdir(parents=True)
    (plugin / "global-doctrine").mkdir()
    (plugin / "global-doctrine" / "CLAUDE.md").write_text("x", encoding="utf-8")
    root, rung, _ = mod.resolve_doctrine(plugin)
    assert root == plugin.parent / "plug" and rung == "--plugin-root"


def test_rendered_peer_doctrine_binds_skills_root_and_leaves_no_token(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location("unimatrix_install_for_seed_test", BIN / "unimatrix-install.py")
    ui = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ui)
    skills = tmp_path / "plugin" / "skills"
    block = ui.render_peer_doctrine(tmp_path, skills_root=skills)
    assert f"`{skills}/live-peers/SKILL.md`" in block
    assert "{SKILLS_ROOT}" not in block and "{SEND}" not in block and "{INVOKE}" not in block


def test_main_is_a_refusing_library_entrypoint(capsys: pytest.CaptureFixture[str]) -> None:
    assert ds.main(["--any"]) == 2
    assert "library module" in capsys.readouterr().err


def test_block_write_is_atomic_keeps_mode_and_a_slot_symlink(tmp_path: Path) -> None:
    real = tmp_path / "dots" / "AGENTS.md"
    real.parent.mkdir()
    real.write_bytes(b"user\r\n")
    os.chmod(real, 0o640)
    link = tmp_path / "AGENTS.md"
    try:
        link.symlink_to(real)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        pytest.skip("file symlink privilege unavailable")
    assert ds.seed_block(link, f"{B}\nA\n{E}\n", B, E) == "added"
    assert link.is_symlink()
    assert real.read_bytes().startswith(b"user\r\n")
    if os.name != "nt":
        assert (real.stat().st_mode & 0o777) == 0o640
    assert [p.name for p in real.parent.iterdir()] == ["AGENTS.md"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX umask and mode bits")
def test_a_new_block_file_takes_the_umask_default(tmp_path: Path) -> None:
    previous = os.umask(0o022)
    try:
        f = tmp_path / "AGENTS.md"
        assert ds.seed_block(f, f"{B}\nA\n{E}\n", B, E) == "created"
    finally:
        os.umask(previous)
    assert (f.stat().st_mode & 0o777) == 0o644


def test_write_leaves_the_file_when_it_changed_since_it_was_read(tmp_path: Path) -> None:
    f = tmp_path / "AGENTS.md"
    f.write_bytes(b"read this\n")
    with pytest.raises(OSError):
        ds._write_rules(f, "new\n", expected=b"older bytes\n")
    with pytest.raises(OSError):
        ds._write_rules(tmp_path / "absent.md", "new\n", expected=b"was here\n")
    assert f.read_bytes() == b"read this\n"
    assert not (tmp_path / "absent.md").exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["AGENTS.md"]


def test_seed_and_unseed_raise_when_a_peer_edits_before_the_replace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f = tmp_path / "AGENTS.md"
    f.write_bytes(b"user\n")
    real = ds._managed_parts

    def edit_first(text, begin, end):
        f.write_bytes(b"peer edit\n")
        return real(text, begin, end)

    monkeypatch.setattr(ds, "_managed_parts", edit_first)
    with pytest.raises(OSError):
        ds.seed_block(f, f"{B}\nA\n{E}\n", B, E)
    assert f.read_bytes() == b"peer edit\n"
    monkeypatch.setattr(ds, "_managed_parts", real)
    ds.seed_block(f, f"{B}\nA\n{E}\n", B, E)
    seeded = f.read_bytes()
    monkeypatch.setattr(ds, "_managed_parts", edit_first)
    with pytest.raises(OSError):
        ds.unseed_block(f, B, E)
    assert f.read_bytes() == b"peer edit\n"
    assert seeded.startswith(b"peer edit\n")


def test_check_reports_the_status_and_writes_nothing(tmp_path: Path) -> None:
    f = tmp_path / "AGENTS.md"
    assert ds.seed_block(f, f"{B}\nA\n{E}\n", B, E, check=True) == "created"
    assert not f.exists()
    f.write_bytes(b"user\n")
    assert ds.seed_block(f, f"{B}\nA\n{E}\n", B, E, check=True) == "added"
    assert f.read_bytes() == b"user\n"
    ds.seed_block(f, f"{B}\nA\n{E}\n", B, E)
    assert ds.seed_block(f, f"{B}\nA\n{E}\n", B, E, check=True) == "present"
    before = f.read_bytes()
    assert ds.seed_block(f, f"{B}\nB\n{E}\n", B, E, check=True) == "updated"
    assert f.read_bytes() == before


def test_doctrine_block_from_texts_matches_the_tree_render(tmp_path: Path) -> None:
    (tmp_path / "global-doctrine" / "rules").mkdir(parents=True)
    (tmp_path / "global-doctrine" / "CLAUDE.md").write_text("claude\n\n")
    (tmp_path / "global-doctrine" / "rules" / "rules.md").write_text("rules\n")
    assert ds.render_doctrine_block("claude\n\n", "rules\n", 10000) == ds.render_coordinator_doctrine(tmp_path, 10000)
    with pytest.raises(ValueError):
        ds.render_doctrine_block("claude", "rules", 50)


def test_block_teaches_the_four_observed_send_states_and_the_receipt_rule() -> None:
    block = ds.render_doctrine_block("claude\n", "rules\n", 10000)
    for words in ("handed to", "queued, not seen", "seen at hook", "replied", "receiver-written receipt"):
        assert words in block
    assert block.index(ds.SEND_STATES) < block.index(ds.PER_PROJECT_STEER)
    assert block.endswith(E + "\n")
    with pytest.raises(ValueError):
        ds.render_doctrine_block("claude\n", "rules\n", len(ds.SEND_STATES))


def _pinned_plugin(tmp_path: Path) -> Path:
    import hashlib

    files = {
        "skills/codex-core-skills.txt": "alpha\n",
        "skills/alpha/SKILL.md": "alpha\n",
        "skills/alpha/residue/r.md": "r\n",
        "skills/beta/SKILL.md": "beta\n",
    }
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8", newline="")
    pins = {rel: hashlib.sha1(b"blob %d\0" % len(t.encode()) + t.encode()).hexdigest() for rel, t in files.items()}
    (tmp_path / ".coordinator").mkdir()
    (tmp_path / ".coordinator" / "expected-manifest.json").write_text(json.dumps({"schema": 1, "paths": pins}), encoding="utf-8")
    return tmp_path


def test_pinned_core_seed_projects_only_the_listed_tree_and_refuses_a_mismatch(tmp_path: Path) -> None:
    plugin = _pinned_plugin(tmp_path / "p")
    dest = tmp_path / "dest"
    assert ds.seed_pinned_core_skills(dest, plugin / "skills") == ["alpha"]
    gen = ds.last_verified_generation(dest)
    assert (gen / "alpha" / "residue" / "r.md").read_text(encoding="utf-8") == "r\n"
    assert not (gen / "beta").exists()
    (plugin / "skills" / "alpha" / "SKILL.md").write_text("changed\n", encoding="utf-8")
    with pytest.raises(ds.CoreSkillsRefused) as info:
        ds.seed_pinned_core_skills(tmp_path / "dest2", plugin / "skills")
    assert info.value.reason == "hash-mismatch"
    assert not (tmp_path / "dest2").exists()
    assert ds.seed_codex_skills(tmp_path / "dest3", plugin / "skills") == ["alpha"]


def _git_checkout_plugin(tmp_path: Path) -> Path:
    """A committed git checkout whose coordinator/ ships skills and no expected-manifest.json."""
    files = {
        "coordinator/skills/codex-core-skills.txt": "alpha\n",
        "coordinator/skills/alpha/SKILL.md": "alpha\n",
        "coordinator/skills/alpha/residue/r.md": "r\n",
        "coordinator/skills/beta/SKILL.md": "beta\n",
    }
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8", newline="")
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false"]
    for argv in (["init", "-q"], ["add", "."], [*ident, "commit", "-q", "-m", "seed"]):
        git_setup.run(["git", "-C", str(tmp_path), *argv], check=True, capture_output=True)
    assert not (tmp_path / "coordinator" / ".coordinator").exists()
    return tmp_path / "coordinator"


def test_git_checkout_without_a_manifest_pins_from_tracked_blobs(tmp_path: Path) -> None:
    plugin = _git_checkout_plugin(tmp_path)
    assert ds.verify_core_skill_pins(plugin / "skills").names == ("alpha",)
    assert ds.seed_pinned_core_skills(tmp_path / "dest", plugin / "skills") == ["alpha"]
    gen = ds.last_verified_generation(tmp_path / "dest")
    assert (gen / "alpha" / "residue" / "r.md").read_text(encoding="utf-8") == "r\n"


def test_git_checkout_pin_still_refuses_an_edit_after_commit_and_an_untracked_file(tmp_path: Path) -> None:
    plugin = _git_checkout_plugin(tmp_path)
    (plugin / "skills" / "alpha" / "extra.md").write_text("x", encoding="utf-8")
    with pytest.raises(ds.CoreSkillsRefused) as info:
        ds.verify_core_skill_pins(plugin / "skills")
    assert info.value.reason == "unpinned"
    (plugin / "skills" / "alpha" / "extra.md").unlink()
    (plugin / "skills" / "alpha" / "SKILL.md").write_text("edited\n", encoding="utf-8")
    with pytest.raises(ds.CoreSkillsRefused) as info:
        ds.verify_core_skill_pins(plugin / "skills")
    assert info.value.reason == "hash-mismatch"


def _crlf(path: Path) -> None:
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))


_CRLF_RELS = ("codex-core-skills.txt", "alpha/SKILL.md", "alpha/residue/r.md")


@pytest.mark.parametrize("how", ["autocrlf", "attribute"])
def test_text_normalised_crlf_checkout_projects_the_index_bytes(tmp_path: Path, how: str) -> None:
    plugin = _git_checkout_plugin(tmp_path)
    if how == "autocrlf":
        subprocess.run(["git", "-C", str(tmp_path), "config", "core.autocrlf", "true"], check=True)
    else:
        subprocess.run(["git", "-C", str(tmp_path), "config", "core.autocrlf", "false"], check=True)
        (tmp_path / ".gitattributes").write_text("* text eol=crlf\n", encoding="utf-8", newline="")
    lf_pin = ds.verify_core_skill_pins(plugin / "skills").pin
    for rel in _CRLF_RELS:
        _crlf(plugin / "skills" / rel)
    selection = ds.verify_core_skill_pins(plugin / "skills")
    assert selection.pin == lf_pin
    gen = ds.apply_core_selection(tmp_path / "dest", selection)
    assert (gen / "alpha" / "SKILL.md").read_bytes() == b"alpha\n"
    (plugin / "skills" / "alpha" / "SKILL.md").write_bytes(b"edited\r\n")
    with pytest.raises(ds.CoreSkillsRefused) as info:
        ds.apply_core_selection(tmp_path / "dest2", selection)
    assert info.value.reason == "drift"
    with pytest.raises(ds.CoreSkillsRefused) as info:
        ds.verify_core_skill_pins(plugin / "skills")
    assert info.value.reason == "hash-mismatch"


def test_crlf_bytes_git_would_not_normalise_are_a_mismatch(tmp_path: Path) -> None:
    plugin = _git_checkout_plugin(tmp_path)
    subprocess.run(["git", "-C", str(tmp_path), "config", "core.autocrlf", "true"], check=True)
    (tmp_path / ".gitattributes").write_text("* -text\n", encoding="utf-8", newline="")
    _crlf(plugin / "skills" / "alpha" / "SKILL.md")
    with pytest.raises(ds.CoreSkillsRefused) as info:
        ds.verify_core_skill_pins(plugin / "skills")
    assert info.value.reason == "hash-mismatch"


def test_published_manifest_compares_raw_bytes_inside_a_text_normalised_checkout(tmp_path: Path) -> None:
    plugin = _git_checkout_plugin(tmp_path)
    subprocess.run(["git", "-C", str(tmp_path), "config", "core.autocrlf", "true"], check=True)
    _repin(plugin)
    _crlf(plugin / "skills" / "alpha" / "SKILL.md")
    with pytest.raises(ds.CoreSkillsRefused) as info:
        ds.verify_core_skill_pins(plugin / "skills")
    assert info.value.reason == "hash-mismatch"


def test_list_only_source_is_unverifiable(tmp_path: Path) -> None:
    plugin = _pinned_plugin(tmp_path / "p")
    (plugin / ".coordinator" / "expected-manifest.json").unlink()
    with pytest.raises(ds.CoreSkillsRefused) as info:
        ds.verify_core_skill_pins(plugin / "skills")
    assert info.value.reason == "unverifiable"
    with pytest.raises(ds.CoreSkillsRefused) as info:
        ds.seed_pinned_core_skills(tmp_path / "home" / "skills", plugin / "skills")
    assert info.value.reason == "unverifiable"
    assert not (tmp_path / "home").exists()


def test_malformed_manifest_never_falls_back_to_git_pins(tmp_path: Path) -> None:
    plugin = _git_checkout_plugin(tmp_path)
    (plugin / ".coordinator").mkdir()
    (plugin / ".coordinator" / "expected-manifest.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(ds.CoreSkillsRefused) as info:
        ds.verify_core_skill_pins(plugin / "skills")
    assert info.value.reason == "manifest-missing"


def test_shipped_manifest_costs_no_git_spawn(tmp_path: Path, monkeypatch) -> None:
    plugin = _pinned_plugin(tmp_path / "p")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("git spawned"))
    assert ds.verify_core_skill_pins(plugin / "skills").names == ("alpha",)


def _two_skill_plugin(root: Path, tag: str) -> Path:
    """A manifest-pinned plugin whose handoff and workstream-complete bytes carry `tag`."""
    files = {
        "skills/codex-core-skills.txt": "handoff\nworkstream-complete\n",
        "skills/handoff/SKILL.md": f"handoff {tag}\n",
        "skills/handoff/residue/r.md": f"r {tag}\n",
        "skills/workstream-complete/SKILL.md": f"wc {tag}\n",
    }
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8", newline="")
    _repin(root)
    return root


def _repin(root: Path) -> None:
    pins = {
        p.relative_to(root).as_posix(): ds._blob_sha1(p.read_bytes())
        for p in (root / "skills").rglob("*") if p.is_file()
    }
    (root / ".coordinator").mkdir(exist_ok=True)
    (root / ".coordinator" / "expected-manifest.json").write_text(json.dumps({"schema": 1, "paths": pins}), encoding="utf-8")


def _gen_text(gen: Path, rel: str) -> str:
    return (gen / rel).read_text(encoding="utf-8")


def test_unchanged_selection_projects_verified_set(tmp_path: Path) -> None:
    plugin = _two_skill_plugin(tmp_path / "p", "A")
    selection = ds.verify_core_skill_pins(plugin / "skills", required=("handoff", "workstream-complete"))
    gen = ds.apply_core_selection(tmp_path / "home" / "skills", selection)
    assert gen == (tmp_path / "home" / "skills").resolve() / ".gen" / selection.pin
    assert {p.relative_to(gen).as_posix() for p in gen.rglob("*") if p.is_file()} == {
        "codex-core-skills.txt", "handoff/SKILL.md", "handoff/residue/r.md", "workstream-complete/SKILL.md"}
    assert ds._tree_hashes(gen) == dict(selection.hashes)
    assert ds.apply_core_selection(tmp_path / "home" / "skills", selection) == gen


def test_required_name_missing_from_list_is_stale(tmp_path: Path) -> None:
    plugin = _pinned_plugin(tmp_path / "p")
    with pytest.raises(ds.CoreSkillsRefused) as info:
        ds.verify_core_skill_pins(plugin / "skills", required=("alpha", "handoff"))
    assert info.value.reason == "stale"
    assert "handoff" in info.value.detail and "alpha," not in info.value.detail


def test_list_mutated_after_verify_is_drift_nothing_written(tmp_path: Path) -> None:
    plugin = _two_skill_plugin(tmp_path / "p", "A")
    selection = ds.verify_core_skill_pins(plugin / "skills")
    (plugin / "skills" / "codex-core-skills.txt").write_text("handoff\n", encoding="utf-8", newline="")
    _repin(plugin)
    dest = tmp_path / "home" / "skills"
    with pytest.raises(ds.CoreSkillsRefused) as info:
        ds.apply_core_selection(dest, selection)
    assert info.value.reason == "drift"
    assert not dest.exists() and not (tmp_path / "home").exists()


def test_bytes_and_pin_changes_after_verify_are_drift(tmp_path: Path) -> None:
    plugin = _two_skill_plugin(tmp_path / "p", "A")
    selection = ds.verify_core_skill_pins(plugin / "skills")
    (plugin / "skills" / "handoff" / "SKILL.md").write_text("edited\n", encoding="utf-8", newline="")
    with pytest.raises(ds.CoreSkillsRefused) as info:
        ds.apply_core_selection(tmp_path / "d1", selection)
    assert info.value.reason == "drift"
    _repin(plugin)
    with pytest.raises(ds.CoreSkillsRefused) as info:
        ds.apply_core_selection(tmp_path / "d2", selection)
    assert info.value.reason == "drift"
    assert not (tmp_path / "d1").exists() and not (tmp_path / "d2").exists()


def test_drift_during_a_lock_wait_is_caught_after_the_wait(tmp_path: Path, monkeypatch) -> None:
    plugin = _two_skill_plugin(tmp_path / "p", "A")
    selection = ds.verify_core_skill_pins(plugin / "skills")
    dest = tmp_path / "home" / "skills"
    real = ds._skill_refresh_lock

    class Mutating:
        def __init__(self, root):
            self.inner = real(root)

        def __enter__(self):
            (plugin / "skills" / "handoff" / "SKILL.md").write_text("late\n", encoding="utf-8", newline="")
            return self.inner.__enter__()

        def __exit__(self, *exc):
            return self.inner.__exit__(*exc)

    monkeypatch.setattr(ds, "_skill_refresh_lock", Mutating)
    with pytest.raises(ds.CoreSkillsRefused) as info:
        ds.apply_core_selection(dest, selection)
    assert info.value.reason == "drift"
    assert not (dest / ".gen").exists()


def test_source_mutation_after_seed_leaves_worker_bytes_pinned(tmp_path: Path) -> None:
    plugin = _two_skill_plugin(tmp_path / "p", "A")
    selection = ds.verify_core_skill_pins(plugin / "skills")
    gen = ds.apply_core_selection(tmp_path / "home" / "skills", selection)
    pinned = dict(selection.hashes)
    for rel in ("handoff/SKILL.md", "workstream-complete/SKILL.md"):
        (plugin / "skills" / rel).write_text("mutated\n", encoding="utf-8", newline="")
        assert not ds._is_link(gen / rel.split("/")[0])
        assert ds._blob_sha1((gen / rel).read_bytes()) == pinned[rel]
    assert ds._tree_hashes(gen) == pinned
    assert not any(ds._is_link(d) for d in gen.rglob("*"))


def test_overlapping_starts_each_see_complete_trees(tmp_path: Path) -> None:
    import threading

    plugin = _two_skill_plugin(tmp_path / "p", "A")
    selection = ds.verify_core_skill_pins(plugin / "skills")
    dest = tmp_path / "home" / "skills"
    seen, errors = [], []

    def start():
        try:
            gen = ds.apply_core_selection(dest, selection, wait_seconds=30)
            assert ds._tree_hashes(gen) == dict(selection.hashes)
            seen.append(gen)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=start) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    assert len(seen) == 4 and len(set(seen)) == 1
    assert not list((dest / ".gen").glob("*.tmp-*"))


def test_seed_a_then_b_worker_a_reads_a(tmp_path: Path) -> None:
    plugin_a = _two_skill_plugin(tmp_path / "a", "A")
    plugin_b = _two_skill_plugin(tmp_path / "b", "B")
    home = tmp_path / "home" / "skills"
    sel_a = ds.verify_core_skill_pins(plugin_a / "skills")
    sel_b = ds.verify_core_skill_pins(plugin_b / "skills")
    assert sel_a.pin != sel_b.pin
    gen_a = ds.apply_core_selection(home, sel_a)
    gen_b = ds.apply_core_selection(home, sel_b)
    assert gen_a != gen_b
    assert _gen_text(gen_a, "handoff/SKILL.md") == "handoff A\n"
    assert _gen_text(gen_a, "workstream-complete/SKILL.md") == "wc A\n"
    assert _gen_text(gen_b, "handoff/SKILL.md") == "handoff B\n"
    assert _gen_text(gen_b, "workstream-complete/SKILL.md") == "wc B\n"
    (plugin_a / "skills" / "handoff" / "SKILL.md").write_text("late\n", encoding="utf-8", newline="")
    assert _gen_text(gen_a, "handoff/SKILL.md") == "handoff A\n"


def test_failure_after_first_staged_skill_keeps_prior_generation_and_cleans_partial(tmp_path: Path, monkeypatch) -> None:
    plugin_a = _two_skill_plugin(tmp_path / "a", "A")
    plugin_b = _two_skill_plugin(tmp_path / "b", "B")
    home = tmp_path / "home" / "skills"
    gen_a = ds.apply_core_selection(home, ds.verify_core_skill_pins(plugin_a / "skills"))
    sel_b = ds.verify_core_skill_pins(plugin_b / "skills")
    real, calls = ds._write_synced, []

    def failing(path, data):
        calls.append(path)
        if len(calls) > 2:
            raise PermissionError("injected")
        real(path, data)

    monkeypatch.setattr(ds, "_write_synced", failing)
    with pytest.raises(ds.CoreSkillsRefused) as info:
        ds.apply_core_selection(home, sel_b)
    assert info.value.reason == "failed"
    assert len(calls) == 3
    assert [p.name for p in (home.resolve() / ".gen").iterdir()] == [gen_a.name]
    assert _gen_text(gen_a, "handoff/SKILL.md") == "handoff A\n"
    assert _gen_text(gen_a, "workstream-complete/SKILL.md") == "wc A\n"
    assert ds.last_verified_generation(home) == gen_a


def test_lost_rename_race_is_reuse_of_the_winner_not_failed(tmp_path: Path, monkeypatch) -> None:
    plugin = _two_skill_plugin(tmp_path / "p", "A")
    home = tmp_path / "home" / "skills"
    selection = ds.verify_core_skill_pins(plugin / "skills")
    real = os.replace

    def raced(src, dst):
        if str(dst).endswith(selection.pin):
            for rel, data in selection.contents:
                ds._write_synced(Path(dst).joinpath(*rel.split("/")), data)
            raise PermissionError("lost the rename race")
        return real(src, dst)

    monkeypatch.setattr(os, "replace", raced)
    gen = ds._stage_generation(home.resolve(), home.resolve() / ".gen" / selection.pin, selection)
    assert ds._tree_hashes(gen) == dict(selection.hashes)
    assert not list((home.resolve() / ".gen").glob("*.tmp-*"))


def test_lost_rename_race_to_a_wrong_winner_is_failed(tmp_path: Path, monkeypatch) -> None:
    plugin = _two_skill_plugin(tmp_path / "p", "A")
    home = tmp_path / "home" / "skills"
    selection = ds.verify_core_skill_pins(plugin / "skills")
    real = os.replace

    def raced(src, dst):
        if str(dst).endswith(selection.pin):
            ds._write_synced(Path(dst) / "handoff" / "SKILL.md", b"tampered\n")
            raise PermissionError("lost the rename race")
        return real(src, dst)

    monkeypatch.setattr(os, "replace", raced)
    with pytest.raises(ds.CoreSkillsRefused) as info:
        ds._stage_generation(home.resolve(), home.resolve() / ".gen" / selection.pin, selection)
    assert info.value.reason == "failed"
    assert not list((home.resolve() / ".gen").glob("*.tmp-*"))


def test_a_stray_tmp_generation_is_cleaned_on_the_next_apply(tmp_path: Path) -> None:
    plugin = _two_skill_plugin(tmp_path / "p", "A")
    home = tmp_path / "home" / "skills"
    stray = home / ".gen" / "dead.tmp-1"
    stray.mkdir(parents=True)
    (stray / "x").write_text("x", encoding="utf-8")
    ds.apply_core_selection(home, ds.verify_core_skill_pins(plugin / "skills"))
    assert not stray.exists()


def test_reap_keeps_in_use_generations_and_removes_the_rest(tmp_path: Path) -> None:
    home = tmp_path / "home" / "skills"
    gens = [ds.apply_core_selection(home, ds.verify_core_skill_pins(_two_skill_plugin(tmp_path / t, t).joinpath("skills"))) for t in "AB"]
    assert ds.reap_core_generations(home, in_use=[gens[0]]) == [gens[1].name]
    assert gens[0].is_dir() and not gens[1].exists()
    assert ds.last_verified_generation(home) == gens[0]


_BINARY = b"\xff\xfe\x00\x01${CLAUDE_PLUGIN_ROOT}\x80\x81"


@pytest.fixture
def windows_codex(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ds, "_prefers_junction", lambda: True)


@pytest.fixture
def referencing_skills(skills_root: Path) -> Path:
    (skills_root / "alpha" / "SKILL.md").write_text(
        "# alpha\nroot ${CLAUDE_PLUGIN_ROOT}/scripts\nsee ../beta/SKILL.md\n", encoding="utf-8")
    (skills_root / "alpha" / "blob.bin").write_bytes(_BINARY)
    return skills_root


def test_windows_codex_seed_writes_physical_dirs_with_absolute_references(
        tmp_path: Path, referencing_skills: Path, windows_codex) -> None:
    dest = tmp_path / "skills"
    assert ds.seed_codex_skills(dest, referencing_skills) == ["alpha", "beta"]
    plugin_root = referencing_skills.parent.resolve().as_posix()
    for name in ("alpha", "beta"):
        assert dest.joinpath(name).is_dir() and not ds._is_link(dest / name)
        assert ds._marker(dest / name).read_bytes() in ds._MARKER_BYTES
    text = (dest / "alpha" / "SKILL.md").read_text(encoding="utf-8")
    assert f"root {plugin_root}/scripts" in text
    assert f"see {(referencing_skills / 'beta' / 'SKILL.md').resolve().as_posix()}" in text
    assert "${CLAUDE_PLUGIN_ROOT}" not in text and "../beta" not in text


def test_windows_codex_seed_is_idempotent_on_a_rerun(tmp_path: Path, referencing_skills: Path, windows_codex) -> None:
    dest = tmp_path / "skills"
    ds.seed_codex_skills(dest, referencing_skills)
    before = {p.relative_to(dest).as_posix(): (p.stat().st_mtime_ns, p.read_bytes())
              for p in dest.rglob("*") if p.is_file()}
    assert ds.seed_codex_skills(dest, referencing_skills) == ["alpha", "beta"]
    after = {p.relative_to(dest).as_posix(): (p.stat().st_mtime_ns, p.read_bytes())
             for p in dest.rglob("*") if p.is_file()}
    assert after == before
    assert not list(dest.glob(ds._SKILL_STAGE + "*"))


def test_windows_codex_seed_repairs_a_drifted_physical_entry(
        tmp_path: Path, referencing_skills: Path, windows_codex) -> None:
    dest = tmp_path / "skills"
    ds.seed_codex_skills(dest, referencing_skills)
    (dest / "alpha" / "SKILL.md").write_text("edited", encoding="utf-8")
    assert ds.seed_codex_skills(dest, referencing_skills) == ["alpha", "beta"]
    assert "edited" not in (dest / "alpha" / "SKILL.md").read_text(encoding="utf-8")


def test_non_windows_codex_seed_still_links(tmp_path: Path, referencing_skills: Path, monkeypatch) -> None:
    monkeypatch.setattr(ds, "_prefers_junction", lambda: False)
    dest = tmp_path / "skills"
    ds.seed_codex_skills(dest, referencing_skills)
    if not ds._is_link(dest / "alpha"):
        pytest.skip("symlink creation unavailable")
    assert (dest / "alpha").samefile(referencing_skills / "alpha")
    assert (dest / "alpha" / "SKILL.md").read_text(encoding="utf-8").count("${CLAUDE_PLUGIN_ROOT}") == 1
    assert ds.seed_codex_skills(dest, referencing_skills) == ["alpha", "beta"]
    assert (dest / "beta").samefile(referencing_skills / "beta")


def test_windows_codex_binary_skill_file_is_copied_unchanged(
        tmp_path: Path, referencing_skills: Path, windows_codex) -> None:
    dest = tmp_path / "skills"
    ds.seed_codex_skills(dest, referencing_skills)
    assert (dest / "alpha" / "blob.bin").read_bytes() == _BINARY


def test_windows_codex_seed_migrates_a_managed_link_to_a_physical_dir(
        tmp_path: Path, referencing_skills: Path, monkeypatch) -> None:
    dest = tmp_path / "skills"
    (dest / "mine").mkdir(parents=True)
    (dest / "mine" / "SKILL.md").write_text("user skill")
    monkeypatch.setattr(ds, "_prefers_junction", lambda: False)
    ds.seed_codex_skills(dest, referencing_skills)
    if not ds._is_link(dest / "alpha"):
        pytest.skip("symlink creation unavailable")
    source_before = (referencing_skills / "alpha" / "SKILL.md").read_bytes()
    monkeypatch.setattr(ds, "_prefers_junction", lambda: True)
    assert ds.seed_codex_skills(dest, referencing_skills) == ["alpha", "beta"]
    for name in ("alpha", "beta"):
        assert dest.joinpath(name).is_dir() and not ds._is_link(dest / name)
        assert ds._marker(dest / name).read_bytes() in ds._MARKER_BYTES
    assert "${CLAUDE_PLUGIN_ROOT}" not in (dest / "alpha" / "SKILL.md").read_text(encoding="utf-8")
    assert (referencing_skills / "alpha" / "SKILL.md").read_bytes() == source_before
    assert (referencing_skills / "alpha" / "blob.bin").read_bytes() == _BINARY
    assert (dest / "mine" / "SKILL.md").read_text() == "user skill"
    assert not ds._marker(dest / "mine").exists()


def test_windows_codex_seed_leaves_a_foreign_directory_untouched_and_reports_drift(
        tmp_path: Path, referencing_skills: Path, windows_codex) -> None:
    dest = tmp_path / "skills"
    (dest / "alpha").mkdir(parents=True)
    (dest / "alpha" / "SKILL.md").write_text("user owned")
    with pytest.raises(ValueError, match="foreign destinations.*alpha"):
        ds.seed_codex_skills(dest, referencing_skills)
    assert (dest / "alpha" / "SKILL.md").read_text() == "user owned"
    assert not ds._marker(dest / "alpha").exists()
    assert not (dest / "beta").exists()


def test_doctrine_source_is_host_neutral_and_stays_out_of_the_seed_tuple() -> None:
    assert ds.DOCTRINE_SOURCE == "global-doctrine/AGENTS.md"
    assert ds.SOURCE_NAMES == ("AGENTS.md", "CLAUDE.md")
    assert ds.DOCTRINE_SOURCE not in ds.DOCTRINE_SOURCES
    assert ds.DOCTRINE_SOURCES == ("global-doctrine/rules/rules.md",)


def test_rendered_coordinator_seed_stays_within_the_static_seed_cap(tmp_path: Path) -> None:
    # The seed renders the compact rules entry (real file when this tree carries it) under the shared source.
    rules_real = REPO / "global-doctrine" / "rules" / "rules.md"
    rules = rules_real.read_text(encoding="utf-8") if rules_real.is_file() else "- compact rule.\n"
    (tmp_path / "global-doctrine" / "rules").mkdir(parents=True)
    (tmp_path / "global-doctrine" / "rules" / "rules.md").write_text(rules, encoding="utf-8")
    (tmp_path / "global-doctrine" / "AGENTS.md").write_text("shared\n", encoding="utf-8")
    block = ds.render_coordinator_doctrine(tmp_path, 4500)
    assert len(block.encode("utf-8")) <= 4500
    with pytest.raises(ValueError):
        ds.render_coordinator_doctrine(tmp_path, 100)


def test_the_generator_and_the_seed_name_the_same_doctrine_source() -> None:
    spec = importlib.util.spec_from_file_location("gds_for_source_pin", REPO / "coordinator" / "lib" / "generate-doctrine-surfaces.py")
    gds = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gds)
    assert gds.DOCTRINE_SOURCE == ds.DOCTRINE_SOURCE
    assert gds.GLOBAL_SOURCE_NAMES == ds.SOURCE_NAMES
