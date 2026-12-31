"""`testing.ssh_keygen` and the real program accept each other's keys and signatures and answer alike."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.testing import process_starts, ssh_keygen

pytestmark = [
    pytest.mark.spawns_process, pytest.mark.cadence,
    pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen required"),
]


def _ours(argv, cwd, given=b""):
    return ssh_keygen.answer(argv, cwd=str(cwd), env=os.environ, given=given)


def _real(argv, cwd, given=b""):
    # trap: OpenSSH for Windows never sees the end of a pipe on its standard input.
    (cwd / "given").write_bytes(given)
    with process_starts._Unseen(), open(cwd / "given", "rb") as feed:
        done = subprocess.run(argv, cwd=cwd, stdin=feed, capture_output=True)
    return done.returncode, done.stdout, done.stderr


@pytest.fixture(params=["ours", "real"])
def folder(request, tmp_path) -> Path:
    """Two keys, minted by either side, and lists that allow the first one."""
    mint = _ours if request.param == "ours" else _real
    for name in ("a", "b"):
        assert mint(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "t", "-f", name], tmp_path)[0] == 0
        kind, body, _comment = (tmp_path / f"{name}.pub").read_text().split()
        (tmp_path / f"{name}.allowed").write_text(f'signer namespaces="ns" {kind} {body}\n')
    return tmp_path


def test_a_minted_key_has_the_same_form_and_fingerprint(folder) -> None:
    show = ["ssh-keygen", "-lf", "a.pub"]
    assert _ours(show, folder) == _real(show, folder)
    assert _real(["ssh-keygen", "-y", "-f", "a"], folder)[1].split() == (folder / "a.pub").read_bytes().split()
    if os.name != "nt":
        assert (folder / "a").stat().st_mode & 0o777 == 0o600


def test_a_signature_is_the_same_bytes(folder) -> None:
    sign = ["ssh-keygen", "-Y", "sign", "-n", "ns", "-f", "a"]
    assert _ours(sign, folder, b"text\n") == _real(sign, folder, b"text\n")


@pytest.mark.parametrize(
    "allowed, identity, namespace, text, code",
    [
        ("a", "signer", "ns", b"text", 0), ("b", "signer", "ns", b"text", 255), ("a", "other", "ns", b"text", 255),
        ("a", "signer", "zz", b"text", 255), ("a", "signer", "ns", b"changed", 255),
    ],
    ids=["good", "other_key", "other_identity", "other_namespace", "changed_text"],
)
def test_a_signature_is_judged_alike(folder, allowed, identity, namespace, text, code) -> None:
    (folder / "sig").write_bytes(_ours(["ssh-keygen", "-Y", "sign", "-n", "ns", "-f", "a"], folder, b"text")[1])
    verify = ["ssh-keygen", "-Y", "verify", "-f", f"{allowed}.allowed", "-I", identity, "-n", namespace, "-s", "sig"]
    ours, real = _ours(verify, folder, text), _real(verify, folder, text)
    assert ours[0] == code and [part.replace(b"\r", b"") for part in ours[1:]] == [part.replace(b"\r", b"") for part in real[1:]]
    assert real[0] == code


@pytest.mark.parametrize(
    "argv",
    [
        ["ssh-keygen", "-q", "-t", "rsa", "-N", "", "-f", "x"], ["ssh-keygen", "-q", "-t", "ed25519", "-N", "secret", "-f", "x"],
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", "a"], ["ssh-keygen", "-Y", "sign", "-n", "ns", "-f", "a.pub"],
        ["ssh-keygen", "-Y", "sign", "-U", "-n", "ns", "-f", "a.pub"], ["ssh-keygen", "-F", "box", "-f", "known"],
    ],
)
def test_the_rest_is_left_to_the_real_program(folder, argv) -> None:
    assert _ours(argv, folder) is None
