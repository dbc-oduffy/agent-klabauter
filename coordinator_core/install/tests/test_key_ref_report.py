"""Tests for the authorized_keys old-path line report."""

from __future__ import annotations

from coordinator_core.install import settings_home_cutover as cut
from coordinator_core.install.key_ref_report import key_ref_lines, shorten_key_blob

OLD = cut.SOURCE_DIR_NAME
BLOB = "AAAAC3NzaC1lZDI1NTE5AAAAIABCDEFGHIJKLMNOPQRSTUVWXYZ12345678"
TAIL = BLOB[-8:]


def test_plain_line_naming_old_path_is_reported_shortened():
    line = f'ssh-ed25519 {BLOB} backup /home/u/{OLD}/x'
    data = f"# {OLD} comment\n{line}\n".encode()
    assert key_ref_lines(data) == [(2, f"ssh-ed25519 ...{TAIL} backup /home/u/{OLD}/x")]


def test_relay_forced_command_is_rewritten_so_not_reported():
    line = f'command="python /h/{OLD}/bin/unimatrix-relay.py",restrict ssh-ed25519 {BLOB} u'
    assert key_ref_lines(line.encode()) == []


def test_non_relay_forced_command_is_reported():
    line = f'command="/h/{OLD}/bin/other.sh" ssh-rsa {BLOB} u'
    got = key_ref_lines(line.encode())
    assert [n for n, _ in got] == [1]
    assert BLOB not in got[0][1] and f"...{TAIL}" in got[0][1]


def test_clean_and_comment_lines_not_reported():
    data = f"ssh-ed25519 {BLOB} u\n# {OLD}\n".encode()
    assert key_ref_lines(data) == []


def test_shorten_leaves_line_without_blob():
    assert shorten_key_blob("nothing here") == "nothing here"
