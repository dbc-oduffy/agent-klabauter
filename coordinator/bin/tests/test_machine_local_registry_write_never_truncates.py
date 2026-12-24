"""The machine-local registry write is durable and never drops keys the file held."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

_IMPL = Path(__file__).resolve().parents[2] / "templates" / "bin" / "_machine_local.py"
_NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _load_impl():
    spec = importlib.util.spec_from_file_location("_ml_never_truncates_under_test", _IMPL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _registry_text(n: int = 40) -> str:
    lines = ["schema = 1", "", "[repos]"]
    lines += [f"repo_{i} = '/some/path/{i}'" for i in range(n)]
    lines += ["", "[example_retrieval_repo]", "serve_root = '/srv/rag'", "band = 'ue'", ""]
    return "\n".join(lines)


@pytest.fixture()
def reg(tmp_path, monkeypatch):
    d = tmp_path / "machine-local"
    d.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(d))
    (d / "registry.local.toml").write_text(_registry_text(), encoding="utf-8")
    return d


def _run(reg: Path, *argv: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, MACHINE_LOCAL_REGISTRY_DIR=str(reg))
    return subprocess.run(
        [sys.executable, str(_IMPL), *argv], env=env, capture_output=True, text=True, timeout=60,
        creationflags=_NO_CONSOLE,
    )


def _leftovers(reg: Path) -> list[str]:
    return [p.name for p in reg.iterdir() if ".tmp." in p.name]


def test_set_through_the_cli_keeps_every_existing_key(tmp_path):
    d = tmp_path / "home" / "machine-local"
    d.mkdir(parents=True)
    path = d / "registry.local.toml"
    path.write_text("schema = 1\n\n[a]\nx = 1\n\n[b]\ny = 2\n", encoding="utf-8")
    proc = _run(d, "set", "c.z", "1")
    assert proc.returncode == 0, proc.stderr
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert data["a"]["x"] == 1 and data["b"]["y"] == 2
    assert data["c.z"] == "1"


def test_truncated_content_is_refused_and_original_bytes_survive(reg, capsys):
    mod = _load_impl()
    path = reg / "registry.local.toml"
    before = path.read_bytes()
    text = before.decode("utf-8")
    cut = text.index("[example_retrieval_repo]")
    assert mod._write_registry_file(str(path), text[:cut], False) != 0
    rc = mod._write_registry_file(str(path), text[:949], False)
    assert rc != 0
    assert path.read_bytes() == before
    assert _leftovers(reg) == []
    err = capsys.readouterr().err
    assert "example_retrieval_repo.serve_root" in err


def test_content_that_is_not_toml_is_refused(reg):
    mod = _load_impl()
    path = reg / "registry.local.toml"
    before = path.read_bytes()
    assert mod._write_registry_file(str(path), "schema = 1\n[repos\nbroken", False) != 0
    assert path.read_bytes() == before
    assert _leftovers(reg) == []


@pytest.mark.parametrize("old", [None, b"\xff\xfe not utf-8"], ids=["missing", "not-utf8"])
def test_replace_refuses_non_toml_without_a_readable_old_file(reg, tmp_path, old):
    target = reg / "registry.local.toml"
    if old is None:
        target.unlink()
        expect = "absent"
    else:
        target.write_bytes(old)
        expect = _sha(target)
    src = tmp_path / "new.toml"
    src.write_text("schema = 1\n[repos\nbroken", encoding="utf-8")
    proc = _run(reg, "replace", "--from", str(src), "--expect-sha256", expect)
    assert proc.returncode == 1, proc.stderr
    assert "not valid TOML" in proc.stderr
    assert (target.read_bytes() if target.exists() else None) == old
    assert _leftovers(reg) == []
    src.write_text("schema = 1\n", encoding="utf-8")
    proc = _run(reg, "replace", "--from", str(src), "--expect-sha256", expect)
    assert proc.returncode == 0, proc.stderr
    assert target.read_text(encoding="utf-8") == "schema = 1\n"


@pytest.mark.parametrize("is_new", [True, False])
def test_refused_content_creates_no_directory(tmp_path, is_new):
    mod = _load_impl()
    target = tmp_path / "fresh" / "registry.local.toml"
    assert mod._write_registry_file(str(target), "[broken", is_new) == 1
    assert not target.parent.exists()


def test_bare_cr_in_a_broken_old_file_is_not_carried_into_the_write(reg):
    mod = _load_impl()
    path = reg / "registry.local.toml"
    path.write_bytes(b"schema = 1\rbroken")
    assert mod._write_registry_file(str(path), "schema = 1\nx = 2\n", False) == 0
    assert path.read_bytes() == b"schema = 1\nx = 2\n"


def test_write_that_loses_a_key_is_refused_without_a_declared_removal(reg):
    mod = _load_impl()
    path = reg / "registry.local.toml"
    before = path.read_bytes()
    new = path.read_text(encoding="utf-8").replace("band = 'ue'\n", "")
    assert mod._write_registry_file(str(path), new, False) != 0
    assert path.read_bytes() == before


def test_declared_removal_is_exempt_but_other_losses_still_refused(reg):
    mod = _load_impl()
    path = reg / "registry.local.toml"
    text = path.read_text(encoding="utf-8")
    only_band_gone = text.replace("band = 'ue'\n", "")
    assert mod._write_registry_file(str(path), only_band_gone, False, removes=("example_retrieval_repo.band",)) == 0
    assert "band" not in tomllib.loads(path.read_text(encoding="utf-8"))["project_rag"]
    before = path.read_bytes()
    both_gone = only_band_gone.replace("serve_root = '/srv/rag'\n", "")
    assert mod._write_registry_file(str(path), both_gone, False, removes=("example_retrieval_repo.band",)) != 0
    assert path.read_bytes() == before


def test_unset_through_the_cli_removes_only_the_named_key(reg):
    proc = _run(reg, "unset", "example_retrieval_repo.band")
    assert proc.returncode == 0, proc.stderr
    data = tomllib.loads((reg / "registry.local.toml").read_text(encoding="utf-8"))
    assert "band" not in data["project_rag"]
    assert data["project_rag"]["serve_root"] == "/srv/rag"
    assert len(data["repos"]) == 40


def test_failing_temp_write_leaves_original_and_no_temp_file(reg, monkeypatch):
    mod = _load_impl()
    path = reg / "registry.local.toml"
    before = path.read_bytes()

    real_open = open

    class _Boom:
        def __init__(self, f):
            self._f = f

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self._f.close()
            return False

        def write(self, data):
            self._f.write(data[: len(data) // 2])
            raise OSError("disk full")

        def __getattr__(self, name):
            return getattr(self._f, name)

    def _open(file, mode="r", *a, **k):
        f = real_open(file, mode, *a, **k)
        return _Boom(f) if ".tmp." in str(file) else f

    monkeypatch.setitem(mod._write_registry_file.__globals__, "open", _open)
    new = path.read_text(encoding="utf-8") + "extra = 1\n"
    assert mod._write_registry_file(str(path), new, False) != 0
    assert path.read_bytes() == before
    assert _leftovers(reg) == []


def test_unreadable_existing_file_refuses_the_write(reg, monkeypatch):
    mod = _load_impl()
    path = reg / "registry.local.toml"
    before = path.read_bytes()

    def _denied(_path):
        raise PermissionError("sharing violation")

    monkeypatch.setattr(mod, "_read_bytes_shared", _denied)
    assert mod._write_registry_file(str(path), "schema = 1\n", False) != 0
    assert path.read_bytes() == before
    assert _leftovers(reg) == []


def test_failing_fsync_leaves_original_and_no_temp_file(reg, monkeypatch):
    mod = _load_impl()
    path = reg / "registry.local.toml"
    before = path.read_bytes()

    def _boom(_fd):
        raise OSError("fsync failed")

    monkeypatch.setattr(mod.os, "fsync", _boom)
    new = path.read_text(encoding="utf-8") + "extra = 1\n"
    assert mod._write_registry_file(str(path), new, False) != 0
    assert path.read_bytes() == before
    assert _leftovers(reg) == []


def test_temp_file_is_fsynced_before_replace_and_directory_after(reg, monkeypatch):
    mod = _load_impl()
    path = reg / "registry.local.toml"
    events: list[str] = []
    real_fsync, real_replace = os.fsync, mod._replace_with_retry

    def _fsync(fd):
        st = os.fstat(fd)
        import stat as _stat

        events.append("fsync-dir" if _stat.S_ISDIR(st.st_mode) else "fsync-file")
        real_fsync(fd)

    def _replace(src, dst):
        events.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(mod.os, "fsync", _fsync)
    monkeypatch.setattr(mod, "_replace_with_retry", _replace)
    new = path.read_text(encoding="utf-8") + "extra = 1\n"
    assert mod._write_registry_file(str(path), new, False) == 0
    assert events[:2] == ["fsync-file", "replace"]
    if os.name != "nt":
        assert events[2:] == ["fsync-dir"]
    assert tomllib.loads(path.read_text(encoding="utf-8"))["project_rag"]["extra"] == 1


def test_new_file_is_created_durably(tmp_path):
    mod = _load_impl()
    target = tmp_path / "fresh" / "registry.local.toml"
    assert mod._write_registry_file(str(target), "schema = 1\n", True) == 0
    assert target.read_text(encoding="utf-8") == "schema = 1\n"


def _sha(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_replace_with_matching_hash_swaps_the_file(reg, tmp_path):
    target = reg / "registry.local.toml"
    src = tmp_path / "new.toml"
    src.write_text(_registry_text() + "extra = 1\n", encoding="utf-8")
    proc = _run(reg, "replace", "--from", str(src), "--expect-sha256", _sha(target))
    assert proc.returncode == 0, proc.stderr
    assert tomllib.loads(target.read_text(encoding="utf-8"))["project_rag"]["extra"] == 1


def test_replace_with_stale_hash_exits_5_and_leaves_target(reg, tmp_path):
    target = reg / "registry.local.toml"
    before = target.read_bytes()
    src = tmp_path / "new.toml"
    src.write_text(_registry_text() + "extra = 1\n", encoding="utf-8")
    proc = _run(reg, "replace", "--from", str(src), "--expect-sha256", "0" * 64)
    assert proc.returncode == 5
    assert "stale" in proc.stderr
    assert target.read_bytes() == before


def test_replace_absent_creates_only_when_target_missing(reg, tmp_path):
    src = tmp_path / "new.toml"
    src.write_text("schema = 1\n", encoding="utf-8")
    assert _run(reg, "replace", "--from", str(src), "--expect-sha256", "absent").returncode == 5
    (reg / "registry.local.toml").unlink()
    proc = _run(reg, "replace", "--from", str(src), "--expect-sha256", "absent")
    assert proc.returncode == 0, proc.stderr
    assert (reg / "registry.local.toml").read_text(encoding="utf-8") == "schema = 1\n"


def test_replace_dropping_a_key_is_refused_unless_removed(reg, tmp_path):
    target = reg / "registry.local.toml"
    before = target.read_bytes()
    src = tmp_path / "new.toml"
    src.write_text(_registry_text().replace("band = 'ue'\n", ""), encoding="utf-8")
    proc = _run(reg, "replace", "--from", str(src), "--expect-sha256", _sha(target))
    assert proc.returncode == 1
    assert target.read_bytes() == before
    proc = _run(reg, "replace", "--from", str(src), "--expect-sha256", _sha(target),
                "--remove", "example_retrieval_repo.band")
    assert proc.returncode == 0, proc.stderr
    assert "band" not in tomllib.loads(target.read_text(encoding="utf-8"))["project_rag"]
