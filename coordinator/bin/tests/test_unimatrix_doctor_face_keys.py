"""Pins for unimatrix-doctor's face key probe: a live Unimatrix face row with no key file is a problem line, driven through main() over a tmp sessions directory."""
import json

import pytest

from .test_unimatrix_doctor import box  # noqa: F401  (fixture)

pytestmark = pytest.mark.complete

PID = 4242
ENDPOINT = "/tmp/cc-socks/face.sock"


@pytest.fixture
def sessions(box, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    d = tmp_path / "claude" / "sessions"
    d.mkdir(parents=True)
    return d


def _row(sessions, name, **fields):
    entry = {"pid": PID, "name": name, "messagingSocketPath": ENDPOINT, **fields}
    (sessions / f"{name}.json").write_text(json.dumps(entry))
    return entry


def _key(box, sessions, pid=PID, endpoint=ENDPOINT):
    (sessions / box.al._roster().key_name(pid, endpoint)).write_text("k")


def _face_lines(out):
    return [ln for ln in out.splitlines() if ln.startswith("problem: face ")]


@pytest.mark.parametrize("marker", ["unimatrixMirror", "unimatrixSharedMirror", "unimatrixRouterPid"])
def test_a_live_face_row_with_no_key_file_is_one_problem_naming_face_pid_and_remedy(box, sessions, marker):
    box.live.add(PID)
    _row(sessions, "far-face", **{marker: True if marker != "unimatrixRouterPid" else 77})
    rc, out = box.main()
    (line,) = _face_lines(out)
    assert rc == 1 and "far-face" in line and f"owner pid {PID}" in line and "key file" in line
    assert "the owner restores it at its next refresh" in line and "restart" in line
    assert ("unimatrix-peer-router.py --restart" in line) == (marker == "unimatrixRouterPid")
    assert ("relay's supervisor" in line) == (marker != "unimatrixRouterPid")


def test_the_face_key_probe_runs_before_the_other_checks(box, sessions):
    box.live.add(PID)
    _row(sessions, "far-face", unimatrixMirror=True)
    rc, out = box.main()
    assert out.splitlines()[0].startswith("problem: face far-face")
    assert any("signer pin" in ln for ln in out.splitlines()[1:])


def test_a_face_whose_key_file_exists_is_silent(box, sessions):
    box.live.add(PID)
    _row(sessions, "far-face", unimatrixMirror=True)
    _key(box, sessions)
    assert _face_lines(box.main()[1]) == []


def test_a_face_whose_pid_is_dead_is_not_reported(box, sessions):
    _row(sessions, "far-face", unimatrixMirror=True)
    assert _face_lines(box.main()[1]) == []


def test_a_row_that_is_not_a_unimatrix_face_is_not_reported(box, sessions):
    box.live.add(PID)
    _row(sessions, "plain-session")
    assert _face_lines(box.main()[1]) == []


def test_a_sessions_directory_that_cannot_be_listed_is_a_problem_line_not_a_clean_result(box, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    (tmp_path / "claude").mkdir()
    (tmp_path / "claude" / "sessions").write_text("not a directory")
    rc, out = box.main()
    (line,) = [ln for ln in out.splitlines() if "sessions directory" in ln]
    assert rc == 1 and line.startswith("problem: ") and "unreadable" in line and "remedy" in line


def test_an_absent_sessions_directory_has_no_faces_and_no_problem(box, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "nowhere"))
    out = box.main()[1]
    assert "sessions directory" not in out and _face_lines(out) == []
