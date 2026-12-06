"""Tests for coordinator_core.project_doctrine."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core import project_doctrine as pd
from coordinator_core.session import declared_writes

REPO = Path(__file__).resolve().parents[2]
RAW = b"caf\xe9 \xff\xfe not utf-8\r\nline two\r\n"


def _w(root: Path, name: str, data: bytes) -> Path:
    p = root / name
    p.write_bytes(data)
    return p


def _symlink(link: Path, target: str) -> None:
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("host cannot create symlinks")


def _case_insensitive(root: Path) -> bool:
    probe = root / "Probe.tmp"
    probe.write_bytes(b"")
    try:
        return (root / "probe.TMP").exists()
    finally:
        probe.unlink()


def test_absent(tmp_path):
    assert pd.migrate(tmp_path) == "absent"
    assert pd.read_path(tmp_path) is None


def test_present_leaves_agents_alone(tmp_path):
    _w(tmp_path, "AGENTS.md", RAW)
    assert pd.migrate(tmp_path) == "present"
    assert (tmp_path / "AGENTS.md").read_bytes() == RAW
    assert pd.read_path(tmp_path) == tmp_path / "AGENTS.md"


def test_moved_is_byte_for_byte_and_keeps_mode(tmp_path):
    claude = _w(tmp_path, "CLAUDE.md", RAW)
    claude.chmod(0o640)
    assert pd.read_path(tmp_path) == claude
    assert pd.migrate(tmp_path) == "moved"
    assert (tmp_path / "AGENTS.md").read_bytes() == RAW
    assert not (tmp_path / "CLAUDE.md").exists()
    if os.name == "posix":
        assert stat.S_IMODE((tmp_path / "AGENTS.md").stat().st_mode) == 0o640
    assert pd.read_path(tmp_path) == tmp_path / "AGENTS.md"


def test_merged_keeps_both_texts_and_a_rerun_appends_nothing(tmp_path):
    agents = _w(tmp_path, "AGENTS.md", b"agents \xff\r\n")
    _w(tmp_path, "CLAUDE.md", RAW)
    assert pd.migrate(tmp_path) == "merged"
    expect = b"agents \xff\r\n" + b"\r\n" + RAW
    assert agents.read_bytes() == expect
    assert not (tmp_path / "CLAUDE.md").exists()
    assert pd.migrate(tmp_path) == "present"
    assert agents.read_bytes() == expect


@pytest.mark.parametrize(
    "agents,sep",
    [(b"a\n", b"\n"), (b"a\n\n", b""), (b"a", b"\n\n"), (b"a\r\n", b"\r\n"), (b"", b"")],
)
def test_merge_separator_is_one_blank_line(tmp_path, agents, sep):
    _w(tmp_path, "AGENTS.md", agents)
    _w(tmp_path, "CLAUDE.md", b"c\n")
    assert pd.migrate(tmp_path) == "merged"
    assert (tmp_path / "AGENTS.md").read_bytes() == agents + sep + b"c\n"


def test_merge_preserves_file_mode(tmp_path):
    if os.name != "posix":
        pytest.skip("posix modes")
    a = _w(tmp_path, "AGENTS.md", b"a\n")
    a.chmod(0o640)
    _w(tmp_path, "CLAUDE.md", b"c\n")
    assert pd.migrate(tmp_path) == "merged"
    assert stat.S_IMODE(a.stat().st_mode) == 0o640


def test_removed_when_claude_is_only_the_import_line(tmp_path):
    _w(tmp_path, "AGENTS.md", b"a\n")
    _w(tmp_path, "CLAUDE.md", b"@AGENTS.md\r\n")
    assert pd.migrate(tmp_path) == "removed"
    assert (tmp_path / "AGENTS.md").read_bytes() == b"a\n"
    assert not (tmp_path / "CLAUDE.md").exists()


def test_removed_when_claude_is_contained_in_agents(tmp_path):
    _w(tmp_path, "AGENTS.md", b"top\n" + RAW + b"bottom\n")
    _w(tmp_path, "CLAUDE.md", RAW)
    assert pd.migrate(tmp_path) == "removed"
    assert (tmp_path / "AGENTS.md").read_bytes() == b"top\n" + RAW + b"bottom\n"


def test_removed_when_discard_says_so_and_merged_when_it_does_not(tmp_path):
    _w(tmp_path, "AGENTS.md", b"a\n")
    _w(tmp_path, "CLAUDE.md", b"seed\n")
    seen = []

    def no(data):
        seen.append(data)
        return False

    assert pd.migrate(tmp_path, dry_run=True, discard=no) == "merged"
    assert seen == [b"seed\n"]
    assert pd.migrate(tmp_path, discard=lambda b: b == b"seed\n") == "removed"
    assert (tmp_path / "AGENTS.md").read_bytes() == b"a\n"
    assert not (tmp_path / "CLAUDE.md").exists()


def test_removed_when_claude_symlinks_to_agents(tmp_path):
    _w(tmp_path, "AGENTS.md", b"a\n")
    _symlink(tmp_path / "CLAUDE.md", "AGENTS.md")
    assert pd.migrate(tmp_path) == "removed"
    assert (tmp_path / "AGENTS.md").read_bytes() == b"a\n"
    assert not os.path.lexists(tmp_path / "CLAUDE.md")


def test_blocked_claude_symlink_elsewhere_beside_agents(tmp_path):
    _w(tmp_path, "AGENTS.md", b"a\n")
    _w(tmp_path, "other.md", b"o\n")
    _symlink(tmp_path / "CLAUDE.md", "other.md")
    assert pd.migrate(tmp_path) == "blocked"
    assert os.path.islink(tmp_path / "CLAUDE.md")
    assert (tmp_path / "AGENTS.md").read_bytes() == b"a\n"


def test_blocked_directory(tmp_path):
    (tmp_path / "CLAUDE.md").mkdir()
    assert pd.migrate(tmp_path) == "blocked"
    assert (tmp_path / "CLAUDE.md").is_dir()
    _w(tmp_path, "AGENTS.md", b"a\n")
    assert pd.migrate(tmp_path) == "blocked"


def test_blocked_agents_symlink_to_anything_but_claude(tmp_path):
    _w(tmp_path, "other.md", b"o\n")
    _symlink(tmp_path / "AGENTS.md", "other.md")
    _w(tmp_path, "CLAUDE.md", b"c\n")
    assert pd.migrate(tmp_path) == "blocked"
    assert (tmp_path / "CLAUDE.md").read_bytes() == b"c\n"


def test_agents_symlink_to_claude_counts_as_claude_only(tmp_path):
    _w(tmp_path, "CLAUDE.md", RAW)
    _symlink(tmp_path / "AGENTS.md", "CLAUDE.md")
    assert pd.read_path(tmp_path) == tmp_path / "CLAUDE.md"
    assert pd.migrate(tmp_path) == "moved"
    assert not os.path.islink(tmp_path / "AGENTS.md")
    assert (tmp_path / "AGENTS.md").read_bytes() == RAW
    assert not os.path.lexists(tmp_path / "CLAUDE.md")


def test_blocked_lone_claude_symlink_to_agents_is_a_self_loop(tmp_path):
    _symlink(tmp_path / "CLAUDE.md", "AGENTS.md")
    assert pd.migrate(tmp_path) == "blocked"
    assert os.path.islink(tmp_path / "CLAUDE.md")
    assert not os.path.lexists(tmp_path / "AGENTS.md")


def test_blocked_dangling_agents_symlink_to_claude(tmp_path):
    _symlink(tmp_path / "AGENTS.md", "CLAUDE.md")
    assert pd.migrate(tmp_path) == "blocked"
    assert pd.read_path(tmp_path) is None


def test_blocked_case_variant_on_a_case_insensitive_filesystem(tmp_path):
    if not _case_insensitive(tmp_path):
        pytest.skip("case-sensitive filesystem")
    _w(tmp_path, "agents.md", b"lower\n")
    (tmp_path / "Claude.md").write_bytes(b"c\n")
    assert pd.migrate(tmp_path) == "blocked"
    assert (tmp_path / "agents.md").read_bytes() == b"lower\n"
    assert pd.read_path(tmp_path) is None


def test_blocked_case_variant_simulated_on_any_filesystem(tmp_path, monkeypatch):
    _w(tmp_path, "CLAUDE.md", b"c\n")
    monkeypatch.setattr(pd, "_names", lambda root: {"CLAUDE.md", "agents.md"})
    real = os.path.lexists
    monkeypatch.setattr(
        pd, "_lexists", lambda p: Path(p).name == "AGENTS.md" or real(p)
    )
    assert pd.migrate(tmp_path) == "blocked"
    assert (tmp_path / "CLAUDE.md").read_bytes() == b"c\n"


def test_case_variant_beside_exact_name_is_not_a_hazard_on_case_sensitive_fs(tmp_path):
    if _case_insensitive(tmp_path):
        pytest.skip("case-insensitive filesystem")
    _w(tmp_path, "agents.md", b"lower\n")
    _w(tmp_path, "CLAUDE.md", b"c\n")
    assert pd.migrate(tmp_path) == "moved"
    assert (tmp_path / "agents.md").read_bytes() == b"lower\n"


def test_oserror_is_blocked_and_removes_nothing(tmp_path, monkeypatch):
    _w(tmp_path, "AGENTS.md", b"a\n")
    _w(tmp_path, "CLAUDE.md", b"c\n")

    def boom(path):
        raise PermissionError("denied")

    monkeypatch.setattr(pd, "_remove", boom)
    assert pd.migrate(tmp_path) == "blocked"
    assert (tmp_path / "CLAUDE.md").read_bytes() == b"c\n"


def test_filenotfound_from_a_racing_caller_reclassifies(tmp_path, monkeypatch):
    _w(tmp_path, "AGENTS.md", b"a\n")
    claude = _w(tmp_path, "CLAUDE.md", RAW)
    real = pd._remove
    calls = []

    def racing(path):
        calls.append(path)
        if len(calls) == 1:
            real(path)
            raise FileNotFoundError(path)
        real(path)

    monkeypatch.setattr(pd, "_remove", racing)
    assert pd.migrate(tmp_path) == "present"
    assert not claude.exists()
    assert (tmp_path / "AGENTS.md").read_bytes() == b"a\n" + b"\n" + RAW


def test_dry_run_reports_each_outcome_and_writes_nothing(tmp_path):
    assert pd.migrate(tmp_path, dry_run=True) == "absent"
    a = _w(tmp_path, "AGENTS.md", b"a\n")
    c = _w(tmp_path, "CLAUDE.md", b"c\n")
    assert pd.migrate(tmp_path, dry_run=True) == "merged"
    assert (a.read_bytes(), c.read_bytes()) == (b"a\n", b"c\n")
    c.write_bytes(b"@AGENTS.md\n")
    assert pd.migrate(tmp_path, dry_run=True) == "removed"
    assert c.exists()
    c.unlink()
    assert pd.migrate(tmp_path, dry_run=True) == "present"
    a.unlink()
    _w(tmp_path, "CLAUDE.md", b"c\n")
    assert pd.migrate(tmp_path, dry_run=True) == "moved"
    assert (tmp_path / "CLAUDE.md").exists() and not (tmp_path / "AGENTS.md").exists()


def test_changes_declare_both_paths_and_noops_declare_nothing(tmp_path):
    _w(tmp_path, "CLAUDE.md", b"c\n")
    with declared_writes.collecting() as got:
        assert pd.migrate(tmp_path) == "moved"
        assert pd.migrate(tmp_path) == "present"
    assert [Path(p).name for p in got] == ["AGENTS.md", "CLAUDE.md"]


def test_crash_between_write_and_unlink_leaves_both_readable_and_rerun_finishes(
    tmp_path, monkeypatch
):
    agents = _w(tmp_path, "AGENTS.md", b"agents\n")
    claude = _w(tmp_path, "CLAUDE.md", RAW)

    def crash(path):
        raise KeyboardInterrupt

    monkeypatch.setattr(pd, "_remove", crash)
    with pytest.raises(KeyboardInterrupt):
        pd.migrate(tmp_path)
    merged = agents.read_bytes()
    assert merged == b"agents\n\n" + RAW
    assert claude.read_bytes() == RAW
    monkeypatch.undo()
    assert pd.migrate(tmp_path) == "removed"
    assert agents.read_bytes() == merged
    assert not claude.exists()


_READER = (
    "import sys; from pathlib import Path; "
    "from coordinator_core import project_doctrine as pd; "
    "p = pd.read_path(Path(sys.argv[1])); "
    "sys.stdout.buffer.write(p.name.encode() + b'|' + p.read_bytes() + b'|' + "
    "(b'1' if (Path(sys.argv[1]) / 'CLAUDE.md').exists() else b'0'))"
)


def _read_from_second_process(root: Path) -> tuple[bytes, bytes, bytes]:
    env = dict(os.environ, PYTHONPATH=str(REPO))
    out = subprocess.run(
        [sys.executable, "-c", _READER, str(root)],
        capture_output=True,
        check=True,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout
    name, rest = out.split(b"|", 1)
    body, claude_present = rest.rsplit(b"|", 1)
    return name, body, claude_present


def test_a_second_process_reads_a_legal_state_across_the_merge_pause(tmp_path, monkeypatch):
    _w(tmp_path, "AGENTS.md", b"agents\n")
    _w(tmp_path, "CLAUDE.md", RAW)
    real = pd._remove
    during = []

    def paused(path):
        during.append(_read_from_second_process(tmp_path))
        real(path)

    monkeypatch.setattr(pd, "_remove", paused)
    assert pd.migrate(tmp_path) == "merged"
    name, body, claude_present = during[0]
    assert (name, claude_present) == (b"AGENTS.md", b"1")
    assert b"agents\n" in body and RAW in body
    name, body, claude_present = _read_from_second_process(tmp_path)
    assert (name, claude_present) == (b"AGENTS.md", b"0")
    assert body == b"agents\n\n" + RAW


def test_a_second_process_reads_a_legal_state_across_the_move(tmp_path):
    _w(tmp_path, "CLAUDE.md", RAW)
    before = _read_from_second_process(tmp_path)
    assert before[0] == b"CLAUDE.md" and before[1] == RAW
    assert pd.migrate(tmp_path) == "moved"
    after = _read_from_second_process(tmp_path)
    assert after[0] == b"AGENTS.md" and after[1] == RAW
