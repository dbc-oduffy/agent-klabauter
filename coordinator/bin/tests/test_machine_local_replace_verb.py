"""`machine-local replace` compare-and-swaps a registry file under the write lock; ml_replace_registry retries a stale swap."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_IMPL = _REPO / "coordinator" / "templates" / "bin" / "_machine_local.py"
_NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _ml(reg: Path, *argv: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["MACHINE_LOCAL_REGISTRY_DIR"] = str(reg)
    return subprocess.run(
        [sys.executable, str(_IMPL), *argv],
        env=env, capture_output=True, text=True, timeout=60, creationflags=_NO_CONSOLE,
    )


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def reg(tmp_path):
    (tmp_path / "registry.local.toml").write_bytes(b"schema = 1\na = 'x'\n")
    return tmp_path


def _payload(tmp_path: Path, text: str) -> str:
    p = tmp_path / "payload.toml"
    p.write_text(text, encoding="utf-8")
    return str(p)


def test_stale_hash_exits_5_and_leaves_file_untouched(reg):
    target = reg / "registry.local.toml"
    before = target.read_bytes()
    src = _payload(reg, "schema = 1\na = 'x'\nb = 'y'\n")
    r = _ml(reg, "replace", "--from", src, "--expect-sha256", "0" * 64)
    assert r.returncode == 5
    assert "stale: re-read and retry" in r.stderr
    assert target.read_bytes() == before


def test_matching_hash_with_no_loss_writes(reg):
    target = reg / "registry.local.toml"
    src = _payload(reg, "schema = 1\na = 'x'\nb = 'y'\n")
    r = _ml(reg, "replace", "--from", src, "--expect-sha256", _sha(target))
    assert r.returncode == 0, r.stderr
    assert tomllib.loads(target.read_text(encoding="utf-8")) == {"schema": 1, "a": "x", "b": "y"}


def test_key_loss_is_refused_naming_the_key_and_file_is_byte_identical(reg):
    target = reg / "registry.local.toml"
    before = target.read_bytes()
    src = _payload(reg, "schema = 1\n")
    r = _ml(reg, "replace", "--from", src, "--expect-sha256", _sha(target))
    assert r.returncode == 1
    assert "a" in r.stderr and "drop" in r.stderr
    assert target.read_bytes() == before


def test_declared_removal_is_allowed_but_undeclared_loss_still_refused(reg):
    target = reg / "registry.local.toml"
    src = _payload(reg, "schema = 1\n")
    r = _ml(reg, "replace", "--from", src, "--expect-sha256", _sha(target), "--remove", "a")
    assert r.returncode == 0, r.stderr
    assert tomllib.loads(target.read_text(encoding="utf-8")) == {"schema": 1}
    before = target.read_bytes()
    src2 = _payload(reg, "b = 'y'\n")
    r2 = _ml(reg, "replace", "--from", src2, "--expect-sha256", _sha(target), "--remove", "a")
    assert r2.returncode == 1
    assert target.read_bytes() == before


def test_absent_creates_and_refuses_when_target_exists(tmp_path):
    src = _payload(tmp_path, "schema = 1\nk = 'v'\n")
    r = _ml(tmp_path, "replace", "--from", src, "--expect-sha256", "absent")
    assert r.returncode == 0, r.stderr
    target = tmp_path / "registry.local.toml"
    assert tomllib.loads(target.read_text(encoding="utf-8"))["k"] == "v"
    again = _ml(tmp_path, "replace", "--from", src, "--expect-sha256", "absent")
    assert again.returncode == 5


def test_global_targets_registry_toml(reg):
    src = _payload(reg, "schema = 1\ng = '1'\n")
    r = _ml(reg, "replace", "--global", "--from", src, "--expect-sha256", "absent")
    assert r.returncode == 0, r.stderr
    assert (reg / "registry.toml").is_file()
    assert (reg / "registry.local.toml").read_bytes() == b"schema = 1\na = 'x'\n"


def test_helper_retries_after_a_concurrent_set_and_both_keys_survive(reg, monkeypatch):
    from coordinator_core.install import _shared

    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    calls = {"n": 0}

    def text_fn(old: str) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            assert _ml(reg, "set", "concurrent", "kept").returncode == 0
        return old + "mine = 'yes'\n"

    ok, reason = _shared.ml_replace_registry(text_fn, registry_dir=str(reg), plugin_root=str(_REPO / "coordinator"))
    assert ok, reason
    data = tomllib.loads((reg / "registry.local.toml").read_text(encoding="utf-8"))
    assert data["concurrent"] == "kept" and data["mine"] == "yes" and data["a"] == "x"
    assert calls["n"] == 2
    assert [p.name for p in reg.iterdir() if p.name.startswith(".replace-payload-")] == []


def test_helper_reports_key_loss_without_raising(reg):
    from coordinator_core.install import _shared

    before = (reg / "registry.local.toml").read_bytes()
    ok, reason = _shared.ml_replace_registry(
        lambda old: "schema = 1\n", registry_dir=str(reg), plugin_root=str(_REPO / "coordinator"),
    )
    assert not ok and "a" in reason
    assert (reg / "registry.local.toml").read_bytes() == before
    ok2, _ = _shared.ml_replace_registry(
        lambda old: "schema = 1\n", removes_fn=lambda old: ["a"],
        registry_dir=str(reg), plugin_root=str(_REPO / "coordinator"),
    )
    assert ok2
