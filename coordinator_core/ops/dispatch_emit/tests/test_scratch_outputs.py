"""scratch_outputs.parse refuses malformed entries; resolve keeps a path under its root."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import scratch_outputs as so
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow, _overlap_profile


_DRIVE = "Q" + ":"


def test_parse_accepts_both_roots() -> None:
    got = so.parse("C0", ["run_dir:replay/in.json", "scratch_root:7bda19\\m.json"])
    assert got == (so.ScratchOutput("run_dir", "replay/in.json"), so.ScratchOutput("scratch_root", "7bda19/m.json"))


def test_parse_none_is_empty() -> None:
    assert so.parse("C0", None) == ()


@pytest.mark.parametrize(
    "entry",
    [
        "in.json",
        "other:in.json",
        "run_dir:",
        "run_dir:/abs",
        "run_dir:\\abs",
        "run_dir:" + _DRIVE + "\\x",
        "run_dir:" + _DRIVE + "/x",
        "run_dir:a/../b",
        "run_dir:..\\b",
        "run_dir:dir/",
        7,
    ],
)
def test_parse_refuses_naming_row_and_entry(entry: object) -> None:
    with pytest.raises(so.ScratchOutputError) as ei:
        so.parse("C9", [entry])
    assert "C9" in str(ei.value)
    assert repr(entry) in str(ei.value)


def test_parse_refuses_a_non_list() -> None:
    with pytest.raises(so.ScratchOutputError):
        so.parse("C0", "run_dir:x")


def test_resolve_run_dir(tmp_path: Path) -> None:
    out = so.resolve(so.ScratchOutput("run_dir", "a/b.json"), run_dir=tmp_path)
    assert out == (tmp_path.resolve() / "a" / "b.json")


def test_resolve_scratch_root_through_get(tmp_path: Path) -> None:
    seen = []

    def get(key: str):
        seen.append(key)
        return str(tmp_path)

    out = so.resolve(so.ScratchOutput("scratch_root", "x.json"), run_dir=Path("unused"), get=get)
    assert seen == ["paths.scratch_root"]
    assert out == tmp_path.resolve() / "x.json"


def test_resolve_unset_scratch_root_names_the_key(tmp_path: Path) -> None:
    with pytest.raises(so.ScratchOutputError, match="settings-key-missing: paths.scratch_root"):
        so.resolve(so.ScratchOutput("scratch_root", "x"), run_dir=tmp_path, get=lambda k: None)


def test_resolve_unset_key_in_both_registries_names_both(monkeypatch, tmp_path: Path) -> None:
    base = tmp_path / "home"
    canonical = base / ".agent-coordinator-settings" / "machine-local"
    legacy = base / ".coordinator-claude-settings" / "machine-local"
    canonical.mkdir(parents=True)
    legacy.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HOME", str(base))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(legacy.parent))
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    monkeypatch.delenv("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", raising=False)
    with pytest.raises(so.ScratchOutputError) as exc:
        so.resolve(so.ScratchOutput("scratch_root", "x"), run_dir=tmp_path)
    msg = str(exc.value)
    assert msg.startswith("settings-key-missing: paths.scratch_root; checked: ")
    assert str(canonical) in msg and str(legacy) in msg


def test_resolve_scratch_root_only_in_canonical_under_legacy_home(monkeypatch, tmp_path: Path) -> None:
    base = tmp_path / "home"
    canonical = base / ".agent-coordinator-settings" / "machine-local"
    legacy = base / ".coordinator-claude-settings" / "machine-local"
    canonical.mkdir(parents=True)
    legacy.mkdir(parents=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (canonical / "registry.local.toml").write_text(f'"paths.scratch_root" = "{scratch.as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HOME", str(base))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(legacy.parent))
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    monkeypatch.delenv("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", raising=False)
    out = so.resolve(so.ScratchOutput("scratch_root", "x.json"), run_dir=tmp_path)
    assert out == scratch.resolve() / "x.json"


def test_resolve_refuses_a_symlink_escaping_the_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    try:
        os.symlink(outside, root / "link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(so.ScratchOutputError):
        so.resolve(so.ScratchOutput("run_dir", "link/x.json"), run_dir=root)


def test_scratch_outputs_never_join_the_write_overlap_profile() -> None:
    row = WaveRow(
        id="C0", title="t", surface="s", writes=[], reads=[], depends_on=[],
        scratch_outputs=so.parse("C0", ["run_dir:a.json"]),
    )
    paths, above = _overlap_profile((*row.writes, *row.writes_under))
    assert not paths and not above
    assert row.scratch_outputs


@pytest.mark.parametrize("rel", [".", "a/.", "./"])
def test_dot_only_rel_is_refused(rel: str) -> None:
    with pytest.raises(so.ScratchOutputError):
        so.parse("C0", [f"run_dir:{rel}"])


def test_dotted_file_name_is_still_accepted() -> None:
    assert so.parse("C0", ["run_dir:a/./b.json", "run_dir:.hidden"])
