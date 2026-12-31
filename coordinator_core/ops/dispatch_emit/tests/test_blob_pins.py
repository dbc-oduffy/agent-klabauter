"""Tests for blob_pins: parsing, blob SHA, and tree-mismatch refusal."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.blob_pins import (
    BlobPinMismatchError,
    check_blob_pins,
    git_blob_sha,
    parse_blob_pins,
)

HELLO_SHA = "ce013625030ba8dba906f756967f9e9ca394464a"


def test_git_blob_sha_known_value():
    assert git_blob_sha(b"hello\n") == HELLO_SHA


def test_full_and_abbreviated_sha_pass(tmp_path):
    (tmp_path / "a.txt").write_bytes(b"hello\n")
    check_blob_pins(tmp_path, {"a.txt": HELLO_SHA})
    check_blob_pins(tmp_path, {"a.txt": HELLO_SHA[:7]})
    check_blob_pins(tmp_path, {"a.txt": HELLO_SHA[:12].upper()})


def test_differing_bytes_refuse_naming_both_shas(tmp_path):
    (tmp_path / "a.txt").write_bytes(b"hello!\n")
    with pytest.raises(BlobPinMismatchError) as err:
        check_blob_pins(tmp_path, {"a.txt": HELLO_SHA})
    text = str(err.value)
    assert "a.txt" in text and HELLO_SHA in text and git_blob_sha(b"hello!\n") in text


def test_missing_path_refuses(tmp_path):
    with pytest.raises(BlobPinMismatchError, match="gone.txt"):
        check_blob_pins(tmp_path, {"gone.txt": HELLO_SHA})


@pytest.mark.parametrize(
    "bad", ["../a.txt", "/abs/a.txt", "C:/a.txt", "x/../../a.txt", ".", "./", "x/a.txt:stream", "x/\0"]
)
def test_unsafe_path_refuses(tmp_path, bad):
    with pytest.raises(BlobPinMismatchError):
        check_blob_pins(tmp_path, {bad: HELLO_SHA})
    with pytest.raises(BlobPinMismatchError):
        parse_blob_pins([f"{bad}={HELLO_SHA}"])


def test_symlink_cannot_pin_the_referents_blob(tmp_path):
    target = tmp_path / "target.txt"
    target.write_bytes(b"hello\n")
    link = tmp_path / "link.txt"
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    with pytest.raises(BlobPinMismatchError, match="regular file"):
        check_blob_pins(tmp_path, {"link.txt": HELLO_SHA})


@pytest.mark.parametrize("bad", ["abc123", "zzzzzzzz", HELLO_SHA + "0", ""])
def test_bad_sha_refuses(tmp_path, bad):
    (tmp_path / "a.txt").write_bytes(b"hello\n")
    with pytest.raises(BlobPinMismatchError):
        check_blob_pins(tmp_path, {"a.txt": bad})
    with pytest.raises(BlobPinMismatchError):
        parse_blob_pins([f"a.txt={bad}"])


def test_parse_normalises_posix_and_lowercases():
    assert parse_blob_pins([f"dir\\sub\\a.txt={HELLO_SHA.upper()}"]) == {"dir/sub/a.txt": HELLO_SHA}


def test_parse_rejects_missing_equals():
    with pytest.raises(BlobPinMismatchError):
        parse_blob_pins(["a.txt"])


@pytest.mark.parametrize(
    ("autocrlf", "attributes", "converts"),
    [
        ("true", None, True),
        ("false", None, False),
        ("true", "*.txt -text\n", False),
        ("false", "*.txt text=auto eol=lf\n", True),
    ],
)
def test_crlf_worktree_matches_only_the_configured_checkin_form(
    tmp_path, autocrlf, attributes, converts
):
    git_dir = tmp_path / ".git"
    # git itself is asked when the environment carries a GIT_CONFIG_* override, so this is a repository to git too
    for part in ("objects", "refs"):
        (git_dir / part).mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (git_dir / "config").write_text(f"[core]\n\tautocrlf = {autocrlf}\n", encoding="utf-8")
    if attributes is not None:
        (tmp_path / ".gitattributes").write_text(attributes, encoding="utf-8")
    crlf = b"hello\r\n"
    (tmp_path / "a.txt").write_bytes(crlf)
    raw_sha = git_blob_sha(crlf)
    canonical, other = (HELLO_SHA, raw_sha) if converts else (raw_sha, HELLO_SHA)

    check_blob_pins(tmp_path, {"a.txt": canonical})
    with pytest.raises(BlobPinMismatchError) as err:
        check_blob_pins(tmp_path, {"a.txt": other})
    assert f"a.txt: pinned {other}, tree {canonical}" in str(err.value)


def test_crlf_worktree_with_unrelated_pin_refuses(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "a.txt").write_bytes(b"hello\r\n")
    with pytest.raises(BlobPinMismatchError, match="a.txt"):
        check_blob_pins(tmp_path, {"a.txt": "1234567890abcdef1234567890abcdef12345678"})


@pytest.mark.parametrize("pinned", [HELLO_SHA, "1234567"])
def test_filter_driven_path_refuses_unverifiable(tmp_path, pinned):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".gitattributes").write_text("*.bin filter=lfs\n", encoding="utf-8")
    (tmp_path / "a.bin").write_bytes(b"hello\n")
    (tmp_path / "a.txt").write_bytes(b"hello\n")
    with pytest.raises(BlobPinMismatchError, match="filter-driven"):
        check_blob_pins(tmp_path, {"a.bin": pinned})
    check_blob_pins(tmp_path, {"a.txt": HELLO_SHA})


def test_unmodelled_encoding_refuses_raw_match(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".gitattributes").write_text("*.txt working-tree-encoding=UTF-16\n", encoding="utf-8")
    data = "hello\n".encode("utf-16")
    (tmp_path / "a.txt").write_bytes(data)
    with pytest.raises(BlobPinMismatchError, match="working-tree-encoding"):
        check_blob_pins(tmp_path, {"a.txt": git_blob_sha(data)})
