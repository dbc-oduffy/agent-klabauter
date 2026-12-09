"""Integration pins for `unimatrix-install.py --reproject` / `--undo` over Windows-shaped preimages.

Link-shaped cases run in three variants named by suffix: `_ntfs` creates real NTFS junctions and runs only on
win32; `_seam` drives a recording FakeLinkOps over placeholder directories and runs everywhere; `_posix` uses
real directory symlinks and is skipped on win32. Tests without a suffix run on every platform on the real
filesystem; the `test_lock_*` tests drive the refresh-lock preimage on every box.
"""
import hashlib
import importlib.util
import io
import os
import shlex
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
REPO = Path(__file__).resolve().parents[3]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix import reproject_manifest as rm  # noqa: E402

pytestmark = pytest.mark.complete

_spec = importlib.util.spec_from_file_location("unimatrix_install_reproject_under_test", BIN / "unimatrix-install.py")
ui = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ui)

ntfs = pytest.mark.skipif(sys.platform != "win32", reason="real NTFS junctions exist only on win32")
posix = pytest.mark.skipif(sys.platform == "win32", reason="real directory symlinks need POSIX")

MARKER = b"managed by unimatrix-install\n"
SELECTED = ["handoff", "pickup", "sizing", "workstream-complete"]
SHARED_SCRIPTS = {"unimatrix-send.py": b"# shared script one\n", "unimatrix-autolink.py": b"# shared script two\n"}
AUTHORIZED_KEYS = b'command="/old/python /old/relay.py" ssh-ed25519 AAAAFAKEKEY sentinel\n'
ROUTER_PID = b"4242 1733700000\n"
OPERATOR_HEAD = "# operator rules head\nkeep this operator line\n"
OPERATOR_TAIL = "\n# operator tail\nkeep this too\n"


class FakeLinkOps(rm.LinkOps):
    """Registry-backed link primitives over placeholder directories; real links created by a seed fall through."""

    def __init__(self):
        self.links = {}

    def is_junction(self, path):
        return self.links.get(str(path), (None,))[0] == "junction" and os.path.isdir(path) and not os.path.islink(path)

    def is_symlink(self, path):
        if os.path.islink(path):
            return True
        return self.links.get(str(path), (None,))[0] == "symlink" and os.path.isdir(path)

    def readlink(self, path):
        if str(path) in self.links and not os.path.islink(path):
            return self.links[str(path)][1]
        return os.readlink(path)

    def make_junction(self, link, target):
        Path(link).mkdir()
        self.links[str(link)] = ("junction", str(target))

    def make_symlink(self, link, target, is_dir=None):
        Path(link).mkdir()
        self.links[str(link)] = ("symlink", str(target))

    def remove_link(self, path):
        self.links.pop(str(path), None)
        if os.path.islink(path):
            os.unlink(path)
        else:
            os.rmdir(path)

    def live(self):
        return {p: v for p, v in self.links.items() if self.is_junction(p) or self.is_symlink(p)}


class World:
    """A tmp HOME, settings home, plugin root and legacy skill sources, with link creation per variant."""

    def __init__(self, tmp_path, mode):
        self.mode = mode
        self.root = tmp_path
        self.home = tmp_path / "home"
        self.settings = tmp_path / "settings"
        self.plugin = tmp_path / "plugin"
        self.legacy = tmp_path / "legacy-skills"
        self.skills_dir = self.home / ".agents" / "skills"
        self.rules = self.home / ".codex" / "AGENTS.md"
        self.manifest_root = self.settings / "unimatrix" / "reproject-manifests"
        self.ops = FakeLinkOps() if mode == "seam" else None
        self.link_kind = "symlink" if mode == "posix" else "junction"
        self.build()

    def link(self, path, target):
        path.parent.mkdir(parents=True, exist_ok=True)
        if self.mode == "seam":
            self.ops.make_junction(path, target)
        elif self.mode == "ntfs":
            import _winapi
            _winapi.CreateJunction(str(target), str(path))
        else:
            os.symlink(target, path, target_is_directory=True)

    def build(self):
        skills = self.plugin / "skills"
        for name in SELECTED + ["not-projected"]:
            (skills / name).mkdir(parents=True)
            (skills / name / "SKILL.md").write_text(f"# {name}\nplugin source\n", encoding="utf-8")
        (skills / "codex-core-skills.txt").write_text("\n".join(SELECTED) + "\n", encoding="utf-8")
        doc = self.plugin / "global-doctrine"
        (doc / "rules").mkdir(parents=True)
        (doc / "CLAUDE.md").write_text("# standing doctrine\n", encoding="utf-8")
        (doc / "rules" / "rules.md").write_text("- a rule\n", encoding="utf-8")
        for name in ("pickup", "sizing", "retired-link", "retired-tree"):
            (self.legacy / name).mkdir(parents=True)
            (self.legacy / name / "SKILL.md").write_text(f"# legacy {name}\n", encoding="utf-8")
        self.skills_dir.mkdir(parents=True)
        for name in ("pickup", "sizing", "retired-link"):
            self.link(self.skills_dir / name, self.legacy / name)
            (self.skills_dir / f"{name}.coordinator-managed").write_bytes(MARKER)
        tree = self.skills_dir / "retired-tree"
        (tree / "sub").mkdir(parents=True)
        (tree / "SKILL.md").write_bytes(b"# retired tree\r\nbytes\x00\xff\n")
        (tree / "sub" / "extra.txt").write_bytes(b"extra bytes\n")
        (self.skills_dir / "retired-tree.coordinator-managed").write_bytes(MARKER)
        (self.skills_dir / "my-own-skill").mkdir()
        (self.skills_dir / "my-own-skill" / "SKILL.md").write_text("# mine, unmanaged\n", encoding="utf-8")
        seed = ui._seed()
        old_blocks = (f"{seed.DOCTRINE_BEGIN}\nold coordinator doctrine\n{seed.DOCTRINE_END}\n"
                      f"{ui.DOCTRINE_BEGIN}\nold peer doctrine\n{ui.DOCTRINE_END}\n")
        self.rules.parent.mkdir(parents=True)
        self.rules.write_bytes((OPERATOR_HEAD + old_blocks + OPERATOR_TAIL).encode("utf-8"))
        (self.home / ".ssh").mkdir()
        (self.home / ".ssh" / "authorized_keys").write_bytes(AUTHORIZED_KEYS)
        (self.settings / "unimatrix").mkdir(parents=True)
        (self.settings / "unimatrix" / "router.pid").write_bytes(ROUTER_PID)
        for fname, data in SHARED_SCRIPTS.items():
            (self.settings / "unimatrix" / fname).write_bytes(data)

    def digest(self):
        """Every node under the world: link targets, file sha256, dir presence (links are never followed)."""
        out = {}

        def walk(path):
            for child in sorted(path.iterdir()):
                key = str(child)
                if os.path.islink(child) or (hasattr(os.path, "isjunction") and os.path.isjunction(child)):
                    out[key] = ("link", os.readlink(child))
                elif child.is_dir():
                    out[key] = ("dir",)
                    walk(child)
                else:
                    out[key] = ("file", hashlib.sha256(child.read_bytes()).hexdigest())

        walk(self.root)
        if self.ops is not None:
            out["<fake-links>"] = tuple(sorted(self.ops.live().items()))
        return out

    def sentinels(self):
        pid = self.settings / "unimatrix" / "router.pid"
        keys = self.home / ".ssh" / "authorized_keys"
        shared = {f: (self.settings / "unimatrix" / f).read_bytes() for f in SHARED_SCRIPTS}
        return {"pid": pid.read_bytes(), "pid_birth_ns": pid.stat().st_mtime_ns, "keys": keys.read_bytes(),
                "keys_ns": keys.stat().st_mtime_ns, "shared": shared}

    def reproject(self, check=False, fail_after=None, plugin=None):
        out = io.StringIO()
        rc = ui.reproject_codex(plugin or self.plugin, check, out, skills_dir=self.skills_dir, rules_path=self.rules,
                                fail_after=fail_after, link_ops=self.ops)
        return rc, out.getvalue()

    def undo(self, manifest):
        out = io.StringIO()
        return ui.undo_reproject(Path(manifest), out, self.ops), out.getvalue()

    def manifests(self):
        return sorted(self.manifest_root.glob("*.json")) if self.manifest_root.is_dir() else []


@pytest.fixture(autouse=True)
def _isolated_box(monkeypatch, tmp_path):
    with monkeypatch.context() as mp:
        mp.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
        mp.setenv("HOME", str(tmp_path / "home"))
        mp.setenv("USERPROFILE", str(tmp_path / "home"))
        mp.setenv("COORDINATOR_ENGINE_ROOT", str(REPO))
        mp.setattr(ui, "resolve_engine_root", lambda: (str(REPO), "test-repo"))
        mp.setattr(ui._seed(), "is_scratch_root", lambda path: False)

        def forbidden(name):
            def raiser(*a, **k):
                raise AssertionError(f"--reproject must never call {name}")
            return raiser

        for name in ("install_scripts", "upgrade_installer_copies", "reap_orphan_daemons", "reap_stale_relays",
                     "rewrite_forced_interpreters", "rewrite_forced_relay_paths", "restart_installed_router",
                     "seed_codex_hook", "trust_codex_hook", "seed_codex_status_line", "refresh_live_copy"):
            if hasattr(ui, name):
                mp.setattr(ui, name, forbidden(name))
        yield


def _make_world(tmp_path, mode):
    """Build the Windows-shaped preimage world for one variant."""
    return World(tmp_path, mode)


def _real_mode():
    return "ntfs" if sys.platform == "win32" else "posix"


def _changed(before, after):
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))


def _residual(world, before, after):
    """Changed nodes other than the manifest dir and the seeder's empty refresh-lock file beside the skills dir."""
    lock = str(world.skills_dir.parent / f".{world.skills_dir.name}.unimatrix-skill.lock")
    return [k for k in _changed(before, after) if not k.startswith(str(world.manifest_root)) and k != lock]


def _printed(output, label):
    lines = [ln for ln in output.splitlines() if ln.startswith(label + ": ")]
    assert len(lines) == 1, output
    return lines[0][len(label) + 2:]


def _variants(scenario):
    """Register `scenario(world)` as test_<name>_ntfs, _seam and _posix."""
    base = scenario.__name__.lstrip("_")
    for mode, mark in (("ntfs", ntfs), ("seam", None), ("posix", posix)):
        def test(tmp_path, monkeypatch, _mode=mode):
            world = _make_world(tmp_path, _mode)
            world.monkeypatch = monkeypatch
            scenario(world)
        test.__name__ = test.__qualname__ = f"test_{base}_{mode}"
        test.__doc__ = f"{scenario.__doc__ or base} ({mode})"
        globals()[test.__name__] = mark(test) if mark else test
    return scenario


def _assert_pairs(world):
    """Every NAME.coordinator-managed marker has its NAME entry and every projected entry has its marker."""
    root = world.skills_dir
    for marker in root.glob("*" + rm.MANAGED_SUFFIX):
        assert os.path.lexists(root / marker.name[: -len(rm.MANAGED_SUFFIX)]), f"marker without entry: {marker}"
    for name in SELECTED:
        if os.path.lexists(root / name):
            assert (root / f"{name}{rm.MANAGED_SUFFIX}").is_file(), f"entry without marker: {name}"


def _apply_ok(world):
    rc, out = world.reproject()
    assert rc == 0, out
    return Path(_printed(out, "manifest")), out


@_variants
def _check_lists_every_write_and_writes_nothing(world):
    """--check prints would-write per name and would-prune per stale managed entry, and writes nothing."""
    before, sentinels = world.digest(), world.sentinels()
    rc, out = world.reproject(check=True)
    assert rc == 0, out
    lines = out.splitlines()
    for name in SELECTED:
        assert f"would write: {world.skills_dir / name}" in lines
    assert f"would write: {world.rules}" in lines
    assert f"would prune: {world.skills_dir / 'retired-link'}" in lines
    assert f"would prune: {world.skills_dir / 'retired-tree'}" in lines
    assert lines[-1] == "nothing written (--check)"
    assert "my-own-skill" not in out and "not-projected" not in out
    assert world.digest() == before
    assert world.sentinels() == sentinels
    assert not world.manifest_root.exists()


@_variants
def _apply_touches_only_codex_names_rules_and_one_manifest(world):
    """Apply writes only projected skill names, stale prunes, markers, the rules file and one manifest."""
    before, sentinels = world.digest(), world.sentinels()
    manifest, out = _apply_ok(world)
    after = world.digest()
    assert manifest.parent == world.manifest_root and len(world.manifests()) == 1
    assert _printed(out, "undo").count("--undo") == 1 and str(manifest) in _printed(out, "undo")
    allowed = ([str(world.skills_dir / n) for n in SELECTED + ["retired-link", "retired-tree"]]
               + [str(world.skills_dir / f"{n}{rm.MANAGED_SUFFIX}") for n in SELECTED + ["retired-link", "retired-tree"]]
               + [str(world.rules), str(world.manifest_root),
                str(world.skills_dir.parent / f".{world.skills_dir.name}.unimatrix-skill.lock")])
    for path in _changed(before, after):
        if path == "<fake-links>":
            continue
        assert any(path == a or path.startswith(a + os.sep) for a in allowed), f"unexpected write: {path}"
    assert world.sentinels() == sentinels
    assert (world.skills_dir / "my-own-skill" / "SKILL.md").read_text(encoding="utf-8") == "# mine, unmanaged\n"
    assert not os.path.lexists(world.skills_dir / "my-own-skill.coordinator-managed")
    assert not os.path.lexists(world.skills_dir / "not-projected")
    assert not os.path.lexists(world.skills_dir / "retired-link") and not os.path.lexists(world.skills_dir / "retired-tree")
    for name in SELECTED:
        assert (world.skills_dir / f"{name}{rm.MANAGED_SUFFIX}").read_bytes() == MARKER
    text = world.rules.read_text(encoding="utf-8")
    assert text.startswith(OPERATOR_HEAD) and text.endswith(OPERATOR_TAIL)
    assert "old coordinator doctrine" not in text and "old peer doctrine" not in text
    assert text.count(ui.DOCTRINE_BEGIN) == 1 and text.count(ui._seed().DOCTRINE_BEGIN) == 1
    _assert_pairs(world)


@_variants
def _manifest_records_kind_target_bytes_markers_and_absences(world):
    """The manifest records junction/symlink with exact target, tree per-file bytes, absence and marker bytes."""
    manifest_path, _ = _apply_ok(world)
    entries = {Path(e["path"]).name: e for e in rm.load_manifest(manifest_path)["entries"]}
    assert set(entries) == set(SELECTED) | {"retired-link", "retired-tree"}
    assert "my-own-skill" not in entries
    for name in ("pickup", "sizing", "retired-link"):
        assert entries[name]["kind"] == world.link_kind
        assert os.path.normcase(entries[name]["target"]) == os.path.normcase(str(world.legacy / name))
        assert rm._unb64(entries[name]["marker"]["bytes"]) == MARKER
    for name in ("handoff", "workstream-complete"):
        assert entries[name]["kind"] == "absent" and entries[name]["marker"]["kind"] == "absent"
    tree = entries["retired-tree"]
    assert tree["kind"] == "tree" and rm._unb64(tree["marker"]["bytes"]) == MARKER
    assert {k: rm._unb64(v) for k, v in tree["files"].items()} == {
        "SKILL.md": b"# retired tree\r\nbytes\x00\xff\n", "sub/extra.txt": b"extra bytes\n"}
    doctrine = rm.load_manifest(manifest_path)["doctrine"]
    assert doctrine["kind"] == "file" and all(span for span in doctrine["block_spans"].values())


@_variants
def _undo_restores_kinds_targets_bytes_markers_and_absences(world):
    """Apply then --undo restores the whole world byte for byte, including created markers and absences."""
    before, sentinels = world.digest(), world.sentinels()
    rules_before = world.rules.read_bytes()
    manifest, _ = _apply_ok(world)
    assert world.digest() != before
    rc, out = world.undo(manifest)
    assert rc == 0, out
    after = world.digest()
    assert _residual(world, before, after) == []
    assert world.rules.read_bytes() == rules_before
    for name in ("handoff", "workstream-complete"):
        assert not os.path.lexists(world.skills_dir / name)
        assert not os.path.lexists(world.skills_dir / f"{name}{rm.MANAGED_SUFFIX}")
    for name in ("pickup", "sizing", "retired-link"):
        if world.ops is not None:
            assert world.ops.live()[str(world.skills_dir / name)] == ("junction", str(world.legacy / name))
        else:
            assert os.path.normcase(os.readlink(world.skills_dir / name).removeprefix("\\\\?\\")) == os.path.normcase(str(world.legacy / name))
    assert world.sentinels() == sentinels
    _assert_pairs_after_undo(world)


def _assert_pairs_after_undo(world):
    for name in ("pickup", "sizing", "retired-link", "retired-tree"):
        assert (world.skills_dir / f"{name}{rm.MANAGED_SUFFIX}").read_bytes() == MARKER


@_variants
def _mid_apply_failure_rolls_back_to_exact_preimage(world):
    """fail_after=1 leaves a written name behind; the rollback restores the exact preimage and sentinels."""
    before, sentinels = world.digest(), world.sentinels()
    rc, out = world.reproject(fail_after=1)
    assert rc == 7 and "rolled back" in out, out
    after = world.digest()
    assert _residual(world, before, after) == []
    assert world.sentinels() == sentinels
    assert len(world.manifests()) == 1
    assert not os.path.lexists(world.skills_dir / "handoff")
    assert not os.path.lexists(world.skills_dir / f"handoff{rm.MANAGED_SUFFIX}")
    _assert_pairs_after_undo(world)


@_variants
def _marker_promotion_failure_leaves_no_entry_without_marker(world):
    """A failure between promoting an entry and promoting its marker is rolled back as one unit."""
    before, sentinels = world.digest(), world.sentinels()
    real_replace = os.replace
    fired = []

    def failing(src, dst, *a, **k):
        if str(dst).endswith(rm.MANAGED_SUFFIX) and Path(src).name == "marker" and not fired:
            fired.append(dst)
            raise OSError("injected failure promoting the marker")
        return real_replace(src, dst, *a, **k)

    with world.monkeypatch.context() as mp:
        mp.setattr(os, "replace", failing)
        rc, out = world.reproject()
    assert fired, "the marker promotion hook never fired"
    assert rc == 7, out
    after = world.digest()
    assert _residual(world, before, after) == []
    assert world.sentinels() == sentinels
    _assert_pairs(world)
    _assert_pairs_after_undo(world)


@_variants
def _rollback_failure_prints_receipt_with_undo_argv_and_undo_recovers(world):
    """A failed rollback prints ROLLBACK FAILED with the exact undo argv; that argv's undo restores the preimage."""
    before, sentinels = world.digest(), world.sentinels()
    def broken(manifest, ops=None):
        raise rm.RestoreFailed([manifest["doctrine"]["path"]], ["injected restore failure"])

    with world.monkeypatch.context() as mp:
        mp.setattr(rm, "restore", broken)
        rc, out = world.reproject(fail_after=1)
    assert rc == 6, out
    line = next(ln for ln in out.splitlines() if ln.startswith("ROLLBACK FAILED"))
    assert "injected restore failure" in line
    argv = shlex.split(line.split("run: ", 1)[1], posix=(sys.platform != "win32"))
    assert "--undo" in argv
    manifest = Path(argv[argv.index("--undo") + 1])
    assert manifest.parent == world.manifest_root and manifest.is_file()
    rc, out = world.undo(manifest)
    assert rc == 0, out
    after = world.digest()
    assert _residual(world, before, after) == []
    assert world.sentinels() == sentinels


@_variants
def _foreign_unmarked_link_rejects_apply_with_nothing_written(world):
    """A legacy link with no marker pointing away from the plugin source refuses apply: no manifest, no change."""
    marker = world.skills_dir / f"pickup{rm.MANAGED_SUFFIX}"
    marker.unlink()
    before, sentinels = world.digest(), world.sentinels()
    rc, out = world.reproject()
    assert rc == 2 and "REFUSE" in out and str(world.skills_dir / "pickup") in out, out
    assert world.manifests() == [] and not world.manifest_root.exists()
    assert world.digest() == before
    assert world.sentinels() == sentinels
    rc, out = world.reproject(check=True)
    assert rc == 2 and world.digest() == before


@_variants
def _uncapturable_prune_preimage_refuses_before_any_write(world):
    """A would-be-pruned entry whose preimage cannot be recorded refuses apply and check with nothing written."""
    nested = world.skills_dir / "retired-tree" / "sub" / "inner-link"
    if world.mode == "seam":
        nested.mkdir()
        world.ops.links[str(nested)] = ("symlink", str(world.legacy))
    elif world.mode == "ntfs":
        import _winapi
        _winapi.CreateJunction(str(world.legacy), str(nested))
    else:
        os.symlink(world.legacy, nested, target_is_directory=True)
    before, sentinels = world.digest(), world.sentinels()
    for check in (False, True):
        rc, out = world.reproject(check=check)
        assert rc == 2 and "REFUSE" in out and "inner-link" in out, out
        assert world.digest() == before
    assert not world.manifest_root.exists()
    assert world.sentinels() == sentinels


def test_unmarked_sentinel_skill_is_never_adopted_pruned_or_listed():
    """An unmarked skill dir survives check, apply and undo untouched and appears in no manifest entry."""
    world = _make_world(Path(os.environ["COORDINATOR_SETTINGS_HOME"]).parent, "seam")
    sentinel = world.skills_dir / "my-own-skill"
    snapshot = {p.relative_to(sentinel).as_posix(): p.read_bytes() for p in sentinel.rglob("*") if p.is_file()}
    rc, out = world.reproject(check=True)
    assert rc == 0 and "my-own-skill" not in out
    manifest, _ = _apply_ok(world)
    assert all(Path(e["path"]).name != "my-own-skill" for e in rm.load_manifest(manifest)["entries"])
    assert world.undo(manifest)[0] == 0
    assert {p.relative_to(sentinel).as_posix(): p.read_bytes() for p in sentinel.rglob("*") if p.is_file()} == snapshot
    assert not os.path.lexists(world.skills_dir / "my-own-skill.coordinator-managed")


def test_main_check_apply_undo_pair_through_public_argv():
    """The public argv: --check lists, apply prints manifest: and undo:, and --undo <that manifest> restores."""
    tmp = Path(os.environ["COORDINATOR_SETTINGS_HOME"]).parent
    world = _make_world(tmp, _real_mode())
    before, sentinels = world.digest(), world.sentinels()
    base = ["--reproject", "--hosts", "codex", "--plugin-root", str(world.plugin)]
    kwargs = {"codex_skills": world.skills_dir, "codex_rules": world.rules, "dest_dir": world.settings / "unimatrix"}

    out = io.StringIO()
    assert ui.main(base + ["--check"], out=out, **kwargs) == 0, out.getvalue()
    assert out.getvalue().splitlines()[-1] == "nothing written (--check)"
    assert world.digest() == before

    out = io.StringIO()
    assert ui.main(base, out=out, **kwargs) == 0, out.getvalue()
    manifest = Path(_printed(out.getvalue(), "manifest"))
    undo_argv = _printed(out.getvalue(), "undo")
    assert manifest.parent == world.manifest_root and "--undo" in undo_argv and str(manifest) in undo_argv
    assert world.digest() != before

    out = io.StringIO()
    assert ui.main(["--undo", str(manifest)], out=out, **kwargs) == 0, out.getvalue()
    assert _residual(world, before, world.digest()) == []
    assert world.sentinels() == sentinels


@pytest.mark.parametrize("hosts", ["codex,agy", "agy", "codex,grok,vibe"])
def test_rejected_host_names_it_exits_nonzero_and_writes_nothing(hosts, tmp_path, capsys):
    """Any non-codex host is refused by name before any write; sentinels and the whole tree stay identical."""
    world = _make_world(tmp_path, _real_mode())
    before, sentinels = world.digest(), world.sentinels()
    out = io.StringIO()
    rc = ui.main(["--reproject", "--hosts", hosts, "--plugin-root", str(world.plugin)], out=out,
                 codex_skills=world.skills_dir, codex_rules=world.rules, dest_dir=world.settings / "unimatrix")
    assert rc != 0
    refused = [h for h in hosts.split(",") if h != "codex"]
    for host in refused:
        assert f"REFUSE: --reproject supports codex only; {host} needs shared steps" in out.getvalue()
    assert world.digest() == before
    assert world.sentinels() == sentinels
    assert not world.manifest_root.exists()


def test_reproject_calls_no_shared_step_and_undo_refuses_unreadable_manifest(tmp_path):
    """The forbidden shared steps are armed by the autouse fixture; an unreadable manifest refuses with rc 2."""
    world = _make_world(tmp_path, _real_mode())
    manifest, _ = _apply_ok(world)
    assert world.undo(manifest)[0] == 0
    bogus = tmp_path / "bogus.json"
    bogus.write_text("{not json", encoding="utf-8")
    before = world.digest()
    rc, out = world.undo(bogus)
    assert rc == 2 and "REFUSE" in out
    assert world.digest() == before


def test_doctrine_undo_refuses_when_operator_edited_outside_the_blocks(tmp_path):
    """Undo never clobbers operator edits made outside the managed blocks after apply."""
    world = _make_world(tmp_path, _real_mode())
    manifest, _ = _apply_ok(world)
    edited = world.rules.read_text(encoding="utf-8") + "operator added this after apply\n"
    world.rules.write_text(edited, encoding="utf-8")
    rc, out = world.undo(manifest)
    assert rc == 6 and "UNDO FAILED" in out and str(world.rules) in out
    assert world.rules.read_text(encoding="utf-8") == edited


LOCK_HOLDER = (
    "import sys\n"
    "sys.path.insert(0, sys.argv[2])\n"
    "from _unimatrix import transport\n"
    "fh = open(sys.argv[1], 'r+b')\n"
    "assert transport.lock_file(fh, windows=sys.platform == 'win32')\n"
    "print('ready', flush=True)\n"
    "sys.stdin.readline()\n"
)


@pytest.fixture
def held_lock():
    """Hold the refresh lock at a path from a second process until the test ends."""
    import subprocess
    procs = []

    def hold(path):
        proc = subprocess.Popen([sys.executable, "-c", LOCK_HOLDER, str(path), str(BIN)], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        procs.append(proc)
        assert proc.stdout.readline().strip() == "ready"
        return proc

    yield hold
    for proc in procs:
        proc.stdin.write("\n")
        proc.stdin.flush()
        proc.wait(timeout=10)


def _lock_path(world):
    return world.skills_dir.parent / f".{world.skills_dir.name}.unimatrix-skill.lock"


def test_lock_fresh_profile_check_says_would_create_apply_creates_undo_removes(tmp_path):
    """Lock absent: --check lists would create and writes nothing; apply creates it; undo removes it, tree identical."""
    world = _make_world(tmp_path, "seam")
    lock = _lock_path(world)
    assert not lock.exists()
    before, sentinels = world.digest(), world.sentinels()
    rc, out = world.reproject(check=True)
    assert rc == 0 and f"{lock}: would create" in out.splitlines()
    assert world.digest() == before and not lock.exists()
    manifest, _ = _apply_ok(world)
    assert lock.is_file() and lock.stat().st_size == 0
    assert rm.load_manifest(manifest)["lock"]["kind"] == "absent"
    rc, out = world.undo(manifest)
    assert rc == 0 and "residual" not in out, out
    assert not os.path.lexists(lock)
    assert [k for k in _changed(before, world.digest()) if not k.startswith(str(world.manifest_root))] == []
    assert world.sentinels() == sentinels


def test_lock_existing_empty_keeps_name_bytes_and_inode_through_apply_and_undo(tmp_path):
    """Lock present and empty: --check says present, unchanged; apply and undo leave the same file in place."""
    world = _make_world(tmp_path, "seam")
    lock = _lock_path(world)
    lock.write_bytes(b"")
    ino = lock.stat().st_ino
    before = world.digest()
    rc, out = world.reproject(check=True)
    assert rc == 0 and f"{lock}: present, unchanged" in out.splitlines()
    manifest, _ = _apply_ok(world)
    assert lock.read_bytes() == b"" and lock.stat().st_ino == ino
    assert rm.load_manifest(manifest)["lock"]["kind"] == "file"
    rc, out = world.undo(manifest)
    assert rc == 0 and "residual" not in out, out
    assert lock.is_file() and lock.read_bytes() == b"" and lock.stat().st_ino == ino
    assert _changed(before, world.digest()) == [k for k in _changed(before, world.digest()) if k.startswith(str(world.manifest_root))]


def test_lock_held_by_another_process_during_undo_is_left_with_named_residual(tmp_path, held_lock):
    """A lock another process holds survives undo untouched; undo exits 0 and prints the residual."""
    world = _make_world(tmp_path, "seam")
    lock = _lock_path(world)
    manifest, _ = _apply_ok(world)
    assert lock.is_file()
    proc = held_lock(lock)
    stat_before = lock.stat()
    rc, out = world.undo(manifest)
    assert rc == 0, out
    residual = [ln for ln in out.splitlines() if ln.startswith("residual: ") and "lock busy" in ln]
    assert len(residual) == 1 and "lock held by" in residual[0] and "left in place" in residual[0], out
    assert lock.is_file() and lock.read_bytes() == b"" and lock.stat().st_ino == stat_before.st_ino
    assert proc.poll() is None


def test_lock_replaced_at_same_path_before_undo_is_left_with_replaced_residual(tmp_path):
    """The apply-created lock was swapped for a new file: identity mismatch, file left, residual named."""
    world = _make_world(tmp_path, "seam")
    lock = _lock_path(world)
    manifest, _ = _apply_ok(world)
    keep = tmp_path / "keep-inode"
    keep.write_bytes(b"")
    lock.unlink()
    lock.write_bytes(b"")
    recorded = rm.load_manifest(manifest)["lock"]["identity"]
    if [lock.stat().st_dev, lock.stat().st_ino] == recorded:
        pytest.skip("filesystem reused the inode; identity cannot differ")
    rc, out = world.undo(manifest)
    assert rc != 0, out
    assert any(ln.startswith("residual: ") and "lock replaced" in ln for ln in out.splitlines()), out
    assert lock.is_file()


def test_lock_non_empty_apply_created_lock_is_left_with_not_empty_residual(tmp_path):
    """An apply-created lock that gained content is never removed; residual names it."""
    world = _make_world(tmp_path, "seam")
    lock = _lock_path(world)
    manifest, _ = _apply_ok(world)
    lock.write_bytes(b"owner 4242\n")
    rc, out = world.undo(manifest)
    assert rc == 0, out
    assert any(ln.startswith("residual: ") and "lock not empty" in ln for ln in out.splitlines()), out
    assert lock.read_bytes() == b"owner 4242\n"


def test_lock_mid_apply_failure_rolls_back_the_created_lock(tmp_path):
    """A failed apply on a fresh profile removes the lock it created along with the rest of the preimage."""
    world = _make_world(tmp_path, "seam")
    lock = _lock_path(world)
    before, sentinels = world.digest(), world.sentinels()
    rc, out = world.reproject(fail_after=1)
    assert rc == 7, out
    assert not os.path.lexists(lock)
    assert [k for k in _changed(before, world.digest()) if not k.startswith(str(world.manifest_root))] == []
    assert world.sentinels() == sentinels


def _core_file(world):
    return world.plugin / "skills" / "codex-core-skills.txt"


def test_source_listed_but_missing_tree_refuses_and_prunes_nothing(tmp_path):
    """A pinned skill whose directory is missing is refused (check and apply) and nothing is pruned."""
    import shutil
    world = _make_world(tmp_path, "seam")
    shutil.rmtree(world.plugin / "skills" / "sizing")
    before = world.digest()
    for check in (True, False):
        rc, out = world.reproject(check=check)
        assert rc == 2 and "reproject-source-incomplete" in out and "sizing" in out, out
        assert "would prune" not in out
        assert world.digest() == before
    assert not world.manifest_root.exists()


def test_source_listed_with_skill_md_missing_refuses(tmp_path):
    """A pinned skill directory without SKILL.md is refused as source-incomplete."""
    world = _make_world(tmp_path, "seam")
    (world.plugin / "skills" / "handoff" / "SKILL.md").unlink()
    before = world.digest()
    rc, out = world.reproject()
    assert rc == 2 and "reproject-source-incomplete" in out and "handoff" in out, out
    assert world.digest() == before


def test_source_removed_from_list_prunes_the_managed_destination(tmp_path):
    """A name dropped from the core list (tree still present) is an intentional removal: it is pruned."""
    world = _make_world(tmp_path, "seam")
    _apply_ok(world)
    assert (world.skills_dir / "sizing.coordinator-managed").is_file()
    _core_file(world).write_text("handoff\npickup\nworkstream-complete\n", encoding="utf-8")
    rc, out = world.reproject(check=True)
    assert rc == 0 and f"would prune: {world.skills_dir / 'sizing'}" in out.splitlines(), out
    _apply_ok(world)
    assert not os.path.lexists(world.skills_dir / "sizing")
    assert not os.path.lexists(world.skills_dir / "sizing.coordinator-managed")


def test_complete_source_applies_with_destination_parity(tmp_path):
    """A complete source applies and the managed destinations equal the listed set."""
    world = _make_world(tmp_path, "seam")
    manifest, _ = _apply_ok(world)
    managed = sorted(m.name[: -len(rm.MANAGED_SUFFIX)] for m in world.skills_dir.glob("*" + rm.MANAGED_SUFFIX))
    assert managed == SELECTED
    assert sorted(Path(e["path"]).name for e in rm.load_manifest(manifest)["entries"] if Path(e["path"]).name in SELECTED) == SELECTED


def _apply_after_preflight(world, mutate):
    """Run reproject with `mutate()` fired between the captured preflight and the apply."""
    real = ui._reproject_preflight

    def wrapped(*a, **k):
        plan = real(*a, **k)
        mutate()
        return plan

    world.monkeypatch.setattr(ui, "_reproject_preflight", wrapped)
    return world.reproject()


def test_inventory_source_list_changed_after_capture_is_refused_before_writes(tmp_path, monkeypatch):
    """The core list swapping one name for another after capture is refused with nothing mutated."""
    world = _make_world(tmp_path, "seam")
    world.monkeypatch = monkeypatch
    (world.plugin / "skills" / "extra").mkdir()
    (world.plugin / "skills" / "extra" / "SKILL.md").write_text("# extra\n", encoding="utf-8")
    before = world.digest()
    rc, out = _apply_after_preflight(
        world, lambda: _core_file(world).write_text("handoff\npickup\nextra\nworkstream-complete\n", encoding="utf-8"))
    assert rc == 7 and "reproject-inventory-stale" in out, out
    assert [k for k in _residual(world, before, world.digest()) if k.startswith(str(world.home))] == []
    assert not os.path.lexists(world.skills_dir / "extra")


def test_inventory_tree_byte_change_after_capture_is_refused_before_writes(tmp_path, monkeypatch):
    """A byte change inside a selected source tree after capture is refused with nothing mutated."""
    world = _make_world(tmp_path, "seam")
    world.monkeypatch = monkeypatch
    before = world.digest()
    rc, out = _apply_after_preflight(
        world, lambda: (world.plugin / "skills" / "sizing" / "SKILL.md").write_text("# changed\n", encoding="utf-8"))
    assert rc == 7 and "reproject-inventory-stale" in out, out
    assert [k for k in _residual(world, before, world.digest()) if k.startswith(str(world.home))] == []


def test_inventory_unchanged_applies_with_mutation_set_equal_to_manifest_set(tmp_path):
    """An unchanged inventory applies; every changed skill name is in the manifest."""
    world = _make_world(tmp_path, "seam")
    before = world.digest()
    manifest, _ = _apply_ok(world)
    recorded = {e["path"] for e in rm.load_manifest(manifest)["entries"]}
    skills = str(world.skills_dir)
    touched = {k for k in _changed(before, world.digest()) if k.startswith(skills + os.sep)
               and Path(k).parent == world.skills_dir and not k.endswith(rm.MANAGED_SUFFIX)}
    assert touched <= recorded, touched - recorded
