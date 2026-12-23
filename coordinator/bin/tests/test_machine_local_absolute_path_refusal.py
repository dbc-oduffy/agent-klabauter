"""`machine-local` writes refuse a value that spells an absolute path under a registered repo root."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_ENTRY = Path(__file__).resolve().parents[1] / "machine-local.py"
_REF = "${repos.some_repo}"


@pytest.fixture
def entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reg = tmp_path / "reg"
    reg.mkdir()
    (reg / "registry.toml").write_text("schema = 1\n", encoding="utf-8")
    root = (tmp_path / "some_repo").as_posix()
    (reg / "registry.local.toml").write_text(
        f"schema = 1\n\"repos.some_repo\" = '{root}'\n", encoding="utf-8"
    )
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    for var in ("REPO_SOME_REPO", "ENGINE_WORKING_REPOS_SOME_REPO", "TOOLS_X"):
        monkeypatch.delenv(var, raising=False)
    spec = importlib.util.spec_from_file_location("machine_local_entry_abs", _ENTRY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.root = root
    mod.live = reg / "registry.local.toml"
    return mod


def _assert_refused(entry, capsys, argv: list[str], suggestion: str) -> None:
    before = entry.live.read_bytes()
    assert entry.main(argv) == 1
    assert suggestion in capsys.readouterr().err
    assert entry.live.read_bytes() == before


@pytest.mark.parametrize("verb", ["set", "array-append", "array-set"])
def test_path_under_a_repo_root_is_refused(entry, capsys, verb):
    _assert_refused(entry, capsys, [verb, "tools.x", f"{entry.root}/a/b"], f"{_REF}/a/b")


@pytest.mark.parametrize("drive_root", ["C:\\", "/"])
def test_bare_drive_root_is_refused(entry, capsys, drive_root):
    _assert_refused(entry, capsys, ["set", "tools.x", drive_root], "bare drive root")


def test_key_reference_sets(entry):
    assert entry.main(["set", "tools.x", f"{_REF}/a/b"]) == 0
    assert f"{_REF}/a/b" in entry.live.read_text(encoding="utf-8")


def test_engine_working_repo_takes_the_reference_not_the_root(entry, capsys):
    key = "engine.working_repos.some_repo"
    _assert_refused(entry, capsys, ["set", key, entry.root], _REF)
    assert entry.main(["set", key, _REF]) == 0
    capsys.readouterr()
    assert entry.main(["get", key]) == 0
    assert Path(capsys.readouterr().out.strip()) == Path(entry.root)
