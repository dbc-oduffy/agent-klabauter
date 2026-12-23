"""`ssh -G` is asked once per name until a config file ssh reads changes."""
import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


def load():
    spec = importlib.util.spec_from_file_location("unimatrix_roster_cfg", BIN / "unimatrix-roster.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def roster(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("ProgramData", str(tmp_path / "ProgramData"))
    ssh = tmp_path / ".ssh"
    (ssh / "conf.d").mkdir(parents=True)
    (ssh / "config").write_text("Include conf.d/*\nHost *\n", encoding="utf-8")
    (ssh / "conf.d" / "boxes").write_text("Host nobox\n", encoding="utf-8")
    mod = load()
    reads, answer = [], {"out": b"hostname 192.0.2.1\nport 22\n"}

    def run(argv, *a, **k):
        reads.append(argv[:2])
        return subprocess.CompletedProcess(argv, 0, answer["out"], b"")

    monkeypatch.setattr(mod.subprocess, "run", run)
    return mod, reads, answer, ssh


def probe(mod, passes=3):
    def refuse(ep, timeout):
        raise OSError("unreachable")

    for _ in range(passes):
        ok, _why = mod.link_probe("pm@nobox", connect=refuse, route=lambda *a: None)
        assert not ok


def touch(path):
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))


def test_repeated_passes_over_an_unreachable_name_ask_once(roster):
    mod, reads, _answer, _ssh = roster
    probe(mod)
    assert reads == [["ssh", "-G"]]


@pytest.mark.parametrize("changed", ["config", "conf.d/boxes"])
def test_a_changed_config_file_causes_one_new_read(roster, changed):
    mod, reads, _answer, ssh = roster
    probe(mod)
    touch(ssh / changed)
    probe(mod)
    assert len(reads) == 2


def test_a_newly_included_file_causes_one_new_read(roster):
    mod, reads, _answer, ssh = roster
    probe(mod)
    (ssh / "conf.d" / "more").write_text("Host other\n", encoding="utf-8")
    probe(mod)
    assert len(reads) == 2


def test_includes_are_followed_only_to_the_depth_cap(roster):
    mod, reads, _answer, ssh = roster
    depth = mod.SSH_INCLUDE_DEPTH
    (ssh / "config").write_text("Include chain0\n", encoding="utf-8")
    for i in range(depth + 1):
        (ssh / f"chain{i}").write_text(f"Include chain{i + 1}\n", encoding="utf-8")
    probe(mod)
    touch(ssh / f"chain{depth}")
    probe(mod)
    assert len(reads) == 1
    touch(ssh / f"chain{depth - 1}")
    probe(mod)
    assert len(reads) == 2


def test_an_answer_with_no_hostname_is_asked_again(roster):
    mod, reads, answer, _ssh = roster
    answer["out"] = b""
    probe(mod)
    assert len(reads) == 3


def test_a_never_reached_name_is_asked_again_only_after_the_expiry(roster):
    mod, reads, _answer, _ssh = roster
    now = [1000.0]
    ask = lambda: mod.ssh_fields("nobox", clock=lambda: now[0])
    ask()
    now[0] += mod.UNREACHED_ANSWER_TTL_SECONDS - 1
    ask()
    assert len(reads) == 1
    now[0] += 2
    ask()
    assert len(reads) == 2


def test_a_reached_name_that_fails_is_asked_again(roster):
    mod, reads, _answer, _ssh = roster

    class Conn:
        def close(self):
            pass

    def refuse(ep, timeout):
        raise OSError("moved")

    assert mod.link_probe("pm@nobox", connect=lambda ep, timeout: Conn(), route=lambda *a: None)[0]
    assert len(reads) == 1
    assert not mod.link_probe("pm@nobox", connect=refuse, route=lambda *a: None)[0]
    assert len(reads) == 2
