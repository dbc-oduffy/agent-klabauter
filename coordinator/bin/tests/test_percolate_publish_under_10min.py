"""A round's end-of-run gates and its shadow-store adopt scale with the changed set, not the mirror.

Falsifier for the percolate-round-under-600s plan: over a mirror of 200 files with 7 changed, the
repo-key-literal, identity and private-name gates visit only the changed set, the field-7
declaration check reports ``mode=skip`` when no declaration or allowlist input changed, and a
cross-volume rename refusal (EXDEV, Windows ERROR_NOT_SAME_DEVICE) still lands a store entry that
``ShadowStore.lookup`` serves. The field-7 legs call the check through the one parameter it takes
beside ``pinned_sha`` and fail by name while it takes none.

Run: python -m pytest coordinator/bin/tests/test_percolate_publish_under_10min.py -q
"""

from __future__ import annotations

import errno
import inspect
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
_BIN_DIR = str(REPO_ROOT / "coordinator" / "bin")
if _BIN_DIR not in sys.path:
    sys.path.insert(0, _BIN_DIR)

import publish  # noqa: E402

from coordinator_core.percolate import shadow_store as ss  # noqa: E402
from coordinator_core.testing import git_setup
from coordinator_core.percolate.shadow_store import ShadowStore  # noqa: E402

# Spawns real git; runs at cadence gates, not per-commit.
# Spawn ratchet: coordinator_core/tests/test_no_new_spawning_tests.py
pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_MIRROR = 200
_CHANGED = 7
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", *args], cwd=str(root), capture_output=True, check=True, creationflags=_NO_WINDOW)


def _changed_rels() -> "set[str]":
    return {f"f{i}.py" for i in range(_CHANGED)}


class _Row:
    """One row over a committed `_MIRROR`-file source; `scopes` is the round's changed set for it."""

    def __init__(self, tmp_path: Path, monkeypatch, *, name: str = "row") -> None:
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
        monkeypatch.setattr(publish, "_gate_state_dir", lambda git_dir: git_dir / "agent-klabauter-gate-result")
        self.tmp = tmp_path
        self.src = tmp_path / "src"
        self.src.mkdir()
        _git(self.src, "init", "-b", "main")
        for key, value in (("user.email", "t@t.test"), ("user.name", "t"), ("commit.gpgsign", "false")):
            _git(self.src, "config", key, value)
        for i in range(_MIRROR):
            (self.src / f"f{i}.py").write_text(f"VALUE = {i}\n", encoding="utf-8")
        self.commit()
        (tmp_path / "dest" / ".git").mkdir(parents=True)
        self.target = SimpleNamespace(name=name, source_dir=self.src, dest_dir=tmp_path / "dest", allowlist="")
        self.section = {"hooks": []}
        self.ctx = SimpleNamespace(engine_agent_klabauter=object())

    def commit(self) -> None:
        _git(self.src, "add", "-A")
        _git(self.src, "commit", "-q", "-m", "x", "--allow-empty")

    def change_the_round_set(self) -> "set[str]":
        for rel in sorted(_changed_rels()):
            (self.src / rel).write_text("VALUE = 'changed'\n", encoding="utf-8")
        self.commit()
        return _changed_rels()

    def scopes(self, changed) -> dict:
        return {self.target.name: (None if changed is None else set(changed), None)}

    def repo_key(self, changed, capsys) -> "tuple[bool, str, int]":
        ok = publish.dispatch_end_of_run_repo_key_literal_gate(
            self.ctx, [(self.target, self.section)], row_scopes=self.scopes(changed)
        )
        return (ok, *_gate_line(capsys, "repo-key"))

    def private_name(self, changed, capsys) -> "tuple[bool, str, int]":
        ok = publish.dispatch_end_of_run_private_name_gate(
            self.ctx, [(self.target, self.section)], [], percolate_root=self.tmp, round_pinned_shas={},
            row_scopes=self.scopes(changed),
        )
        return (ok, *_gate_line(capsys, "private-name"))


def _gate_line(capsys, gate: str) -> "tuple[str, int]":
    out = capsys.readouterr().out
    line = next(ln for ln in out.splitlines() if f" {gate}:" in ln and "[gate]" in ln)
    return re.search(r"mode=(\w+)", line).group(1), int(re.search(r"files=(\d+)", line).group(1))


@pytest.mark.parametrize("name", ["row", "agent-klabauter-row"])
def test_the_repo_key_literal_gate_visits_only_the_changed_files(tmp_path, monkeypatch, capsys, name):
    row = _Row(tmp_path, monkeypatch, name=name)
    assert row.repo_key(None, capsys) == (True, "full", _MIRROR)
    changed = row.change_the_round_set()
    ok, mode, files = row.repo_key(changed, capsys)
    assert (ok, mode, files) == (True, "paths", _CHANGED)
    assert files < _MIRROR


def test_the_repo_key_literal_gate_scans_the_mirror_when_the_changed_set_is_unknown(tmp_path, monkeypatch, capsys):
    row = _Row(tmp_path, monkeypatch)
    row.repo_key(None, capsys)
    row.change_the_round_set()
    assert row.repo_key(None, capsys) == (True, "full", _MIRROR)


def test_the_private_name_gate_visits_only_the_changed_files(tmp_path, monkeypatch, capsys):
    row = _Row(tmp_path, monkeypatch)
    assert row.private_name(None, capsys) == (True, "full", _MIRROR)
    changed = row.change_the_round_set()
    ok, mode, files = row.private_name(changed, capsys)
    assert (ok, mode, files) == (True, "paths", _CHANGED)
    assert files < _MIRROR


def test_the_private_name_gate_scans_the_mirror_when_the_changed_set_is_unknown(tmp_path, monkeypatch, capsys):
    row = _Row(tmp_path, monkeypatch)
    row.private_name(None, capsys)
    row.change_the_round_set()
    assert row.private_name(None, capsys) == (True, "full", _MIRROR)


class _IdentityEngine:
    """Records which op the identity gate asked for and over which paths."""

    def __init__(self) -> None:
        self.full_roots: "list[str]" = []
        self.path_calls: "list[list[str]]" = []

    def run_identity_check(self, root: str) -> dict:
        self.full_roots.append(root)
        return {"mode": "full", "scanned": _MIRROR, "skipped": False, "exit_code": 0, "findings": ""}

    def run_identity_check_paths(self, root: str, paths) -> dict:
        self.path_calls.append(list(paths))
        return {"mode": "paths", "scanned": len(paths), "skipped": False, "exit_code": 0, "findings": ""}


def _identity_run(tmp_path: Path, monkeypatch, capsys, changed_by_root_for) -> "tuple[_IdentityEngine, str, Path]":
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    for i in range(_MIRROR):
        (mirror / f"f{i}.py").write_text(f"VALUE = {i}\n", encoding="utf-8")
    monkeypatch.setattr(publish, "_resolve_identity_checker_source_script", lambda *a, **k: None)
    monkeypatch.setattr(publish, "_refresh_identity_checker_at_dest", lambda *a, **k: "unchanged")
    engine = _IdentityEngine()
    ctx = SimpleNamespace(engine_agent_klabauter=engine, store=None)
    ok = publish.dispatch_end_of_run_identity_check(
        ctx, [mirror], target_filtered=False, changed_files_by_repo_root=changed_by_root_for(mirror),
    )
    assert ok is True
    return engine, capsys.readouterr().err, mirror


def test_the_identity_check_visits_only_the_changed_files_and_the_checker_seeds(tmp_path, monkeypatch, capsys):
    engine, err, _mirror = _identity_run(
        tmp_path, monkeypatch, capsys,
        lambda mirror: {mirror: {mirror / rel for rel in _changed_rels()}},
    )
    assert engine.full_roots == []
    assert len(engine.path_calls) == 1
    seeds = set(publish._IDENTITY_CHECKER_SEED_RELS)
    assert set(engine.path_calls[0]) - seeds == _changed_rels()
    assert len(engine.path_calls[0]) < _MIRROR
    assert "mode=paths" in err


def test_the_identity_check_scans_the_mirror_when_the_changed_set_is_unknown(tmp_path, monkeypatch, capsys):
    engine, err, _mirror = _identity_run(tmp_path, monkeypatch, capsys, lambda mirror: {mirror: None})
    assert len(engine.full_roots) == 1 and engine.path_calls == []
    assert "mode=full" in err


def test_the_identity_check_scans_the_mirror_when_the_checker_itself_changed(tmp_path, monkeypatch, capsys):
    seed = publish._IDENTITY_CHECKER_SEED_RELS[0]
    engine, _err, _mirror = _identity_run(
        tmp_path, monkeypatch, capsys,
        lambda mirror: {mirror: {mirror / seed, *(mirror / rel for rel in _changed_rels())}},
    )
    assert len(engine.full_roots) == 1 and engine.path_calls == []


class _Generator:
    """Stands in for publish-allowlist-generate.py: counts `--check` runs."""

    _ROWS = (("agent-klabauter", "src"),)

    def __init__(self) -> None:
        self.checks = 0

    def main(self, argv) -> int:
        self.checks += 1
        return 0


def _field7(monkeypatch, changed: "set[str]", capsys) -> "tuple[tuple, int, str]":
    extra = [p for p in inspect.signature(publish._field7_declaration_check).parameters if p != "pinned_sha"]
    assert extra, "_field7_declaration_check takes no changed-set parameter beside pinned_sha"
    generator = _Generator()
    monkeypatch.setattr(publish, "_load_allowlist_generator", lambda: generator)
    monkeypatch.setattr(publish, "_FIELD7_DECLARATION_CHECK", None)
    result = publish._field7_declaration_check(**{extra[0]: changed})
    seen = capsys.readouterr()
    return result, generator.checks, seen.out + seen.err


def test_the_field7_check_skips_when_no_declaration_or_allowlist_input_changed(monkeypatch, capsys):
    result, checks, seen = _field7(monkeypatch, {f"coordinator/bin/mod{i}.py" for i in range(_CHANGED)}, capsys)
    assert checks == 0
    assert result[0] is True
    assert "mode=skip" in seen


@pytest.mark.parametrize(
    "rel", ["setup/publish-allowlist-declarations.yaml", "setup/publish-targets.portable"]
)
def test_the_field7_check_runs_when_a_declaration_or_allowlist_input_changed(monkeypatch, capsys, rel):
    result, checks, seen = _field7(monkeypatch, {rel, *(f"coordinator/bin/mod{i}.py" for i in range(_CHANGED))}, capsys)
    assert checks == 1
    assert result[0] is True
    assert "mode=skip" not in seen


class _NotSameDevice(OSError):
    """Windows ERROR_NOT_SAME_DEVICE (winerror 17) on any host; its errno is not EXDEV."""

    winerror = 17


def _refuse_the_extracted_rename(monkeypatch, extracted: Path, exc: OSError) -> "list[str]":
    real, refused = os.replace, []

    def replace(src, dst, *args, **kwargs):
        if Path(src) == extracted:
            refused.append(str(dst))
            raise exc
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(ss.os, "replace", replace)
    return refused


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(OSError(errno.EXDEV, "Invalid cross-device link"), id="exdev"),
        pytest.param(_NotSameDevice(errno.EINVAL, "not the same device"), id="winerror17"),
    ],
)
def test_a_cross_volume_adopt_lands_an_entry_the_next_lookup_serves(tmp_path, monkeypatch, exc):
    store = ShadowStore(tmp_path / "repo", root=tmp_path / "store")
    key = ShadowStore.key("/repo", "a" * 40, ("coordinator",), "")
    extracted = tmp_path / "ext"
    (extracted / "pkg").mkdir(parents=True)
    (extracted / "pkg" / "mod.py").write_text("x", encoding="utf-8")
    refused = _refuse_the_extracted_rename(monkeypatch, extracted, exc)

    entry = store.adopt(key, extracted)

    assert refused, "the fixture never reached the cross-volume rename"
    assert store.lookup(key) == entry
    assert ShadowStore(tmp_path / "repo", root=store.root).lookup(key) == entry
    assert (entry / "pkg" / "mod.py").read_text(encoding="utf-8") == "x"


def test_a_rename_refusal_that_is_not_cross_volume_still_refuses(tmp_path, monkeypatch):
    store = ShadowStore(tmp_path / "repo", root=tmp_path / "store")
    key = ShadowStore.key("/repo", "a" * 40, ("coordinator",), "")
    extracted = tmp_path / "ext"
    (extracted / "pkg").mkdir(parents=True)
    _refuse_the_extracted_rename(monkeypatch, extracted, PermissionError(errno.EACCES, "denied"))
    with pytest.raises(ss.ShadowStoreError):
        store.adopt(key, extracted)
    assert extracted.exists()
    assert store.lookup(key) is None


def _mirror_registry(monkeypatch, values: "dict[str, str]") -> None:
    from coordinator_core import machine_resolver

    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, *a, **k: values.get(key))


def test_a_warm_mirror_clone_is_refused_when_no_warm_mirror_is_registered(tmp_path, monkeypatch):
    _mirror_registry(monkeypatch, {})
    dest = tmp_path / "dest"
    assert publish._clone_round_mirror_from_warm("k", "https://example.invalid/r.git", "main", dest) is False
    assert not dest.exists()


def test_a_warm_mirror_clone_that_fails_removes_dest_and_falls_back(tmp_path, monkeypatch):
    warm = tmp_path / "warm"
    (warm / ".git").mkdir(parents=True)
    key = f"{publish._PUBLISH_MIRRORS_PREFIX}k{publish._PUBLISH_MIRROR_PATH_SUFFIX}"
    _mirror_registry(monkeypatch, {key: str(warm)})
    dest = tmp_path / "dest"
    seen: "list[tuple]" = []

    def fake_git(*step, **_kw):
        seen.append(step)
        dest.mkdir(exist_ok=True)
        return SimpleNamespace(returncode=0 if len(seen) == 1 else 1, stderr="boom")

    monkeypatch.setattr(publish, "_run_git_streaming", fake_git)
    assert publish._clone_round_mirror_from_warm("k", "https://example.invalid/r.git", "main", dest) is False
    assert not dest.exists()
    assert [s[0] if s[0] != "-C" else s[2] for s in seen] == ["clone", "remote"]


def test_a_warm_mirror_clone_that_succeeds_reports_seeded(tmp_path, monkeypatch):
    warm = tmp_path / "warm"
    (warm / ".git").mkdir(parents=True)
    key = f"{publish._PUBLISH_MIRRORS_PREFIX}k{publish._PUBLISH_MIRROR_PATH_SUFFIX}"
    _mirror_registry(monkeypatch, {key: str(warm)})
    steps: "list[tuple]" = []
    monkeypatch.setattr(
        publish, "_run_git_streaming", lambda *s, **_kw: steps.append(s) or SimpleNamespace(returncode=0, stderr="")
    )
    assert publish._clone_round_mirror_from_warm("k", "https://example.invalid/r.git", "main", tmp_path / "d") is True
    assert len(steps) == 4
    assert [s[0] if s[0] != "-C" else s[2] for s in steps] == ["clone", "remote", "fetch", "checkout"]


def _git_out(cwd: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _commit(cwd: Path, name: str) -> None:
    (cwd / name).write_text(name, encoding="utf-8")
    _git_out(cwd, "add", "-A")
    _git_out(cwd, "-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "-q", "-m", name)


def test_a_warm_mirror_ahead_of_the_remote_seeds_a_clone_at_the_remote_tip(tmp_path, monkeypatch):
    remote = tmp_path / "remote.git"
    _git_out(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    warm = tmp_path / "warm"
    _git_out(tmp_path, "clone", "-q", str(remote), str(warm))
    _git_out(warm, "checkout", "-q", "-B", "main")
    _commit(warm, "one")
    _git_out(warm, "push", "-q", "origin", "main")
    remote_tip = _git_out(warm, "rev-parse", "HEAD")
    _commit(warm, "unpublished")
    assert _git_out(warm, "rev-parse", "HEAD") != remote_tip
    key = f"{publish._PUBLISH_MIRRORS_PREFIX}k{publish._PUBLISH_MIRROR_PATH_SUFFIX}"
    _mirror_registry(monkeypatch, {key: str(warm)})
    dest = tmp_path / "dest"

    assert publish._clone_round_mirror_from_warm("k", str(remote), "main", dest) is True

    assert _git_out(dest, "rev-parse", "HEAD") == remote_tip
    assert not (dest / "unpublished").exists()


def test_a_door_is_not_current_without_an_engine_stamp_or_door_source(tmp_path):
    assert publish._door_current_at_head(tmp_path, tmp_path, None) is False
    assert publish._door_current_at_head(tmp_path, tmp_path, "stamp") is False


def test_a_phase_switch_from_a_worker_thread_does_not_move_the_clock():
    import threading

    clock = publish._RoundPhaseClock(0.0, "base")
    out: "list[str]" = []
    worker = threading.Thread(target=lambda: out.append(clock.switch("other")))
    worker.start()
    worker.join()
    assert out == ["base"]
    assert [name for name, _w, _c in clock.spans()] == ["base"]
    assert clock.switch("next") == "base"


def test_the_tracked_listing_memo_is_ended_in_the_round_teardown():
    source = inspect.getsource(publish._run_round)
    teardown = source[source.index('_round_clock_switch("teardown")'):]
    assert "_tracked_listing_memo_end()" in teardown.split("abort_end_of_run_unimatrix_inbound_gate", 1)[0]
