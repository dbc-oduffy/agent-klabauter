"""kept_work.checkin_form keeps a CR-bearing file git stores verbatim, and review_prep never prints -1 as a count."""
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import kept_work

CRLF = b"a = 1\r\nb = 2\r\n"


def _repo(tmp_path: Path, autocrlf: str, attrs: str = "") -> Path:
    git_setup.run(["git", "init", "-q", str(tmp_path)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    git_setup.run(["git", "-C", str(tmp_path), "config", "core.autocrlf", autocrlf], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if attrs:
        (tmp_path / ".gitattributes").write_text(attrs)
    return tmp_path


def test_autocrlf_off_no_attribute_keeps_raw_bytes(tmp_path):
    repo = _repo(tmp_path, "false")
    assert kept_work.checkin_form(repo, "f.py", CRLF) == CRLF


def test_autocrlf_on_still_normalises(tmp_path):
    repo = _repo(tmp_path, "true")
    assert kept_work.checkin_form(repo, "f.py", CRLF) == CRLF.replace(b"\r\n", b"\n")


def test_attribute_pinned_path_is_not_taken_raw(tmp_path):
    repo = _repo(tmp_path, "false", "*.py text eol=lf\n")
    form = kept_work.checkin_form(repo, "f.py", CRLF)
    assert form != CRLF


@pytest.mark.parametrize("count", [-1, None])
def test_pre_stage_refusal_never_prints_a_sentinel_count(count):
    why = review_prep._refusal_why("r", {"refused": "pre-stage-dirt", "lines": "all", "unexplained": count}, "")
    assert "-1" not in why and "None" not in why
    assert "cannot be read back" in why


def test_pre_stage_refusal_prints_a_real_count():
    why = review_prep._refusal_why("r", {"refused": "pre-stage-dirt", "lines": "all", "unexplained": 3}, "")
    assert "3 line(s)" in why


def test_a_file_under_a_clean_filter_never_reads_as_its_raw_bytes(tmp_path):
    repo = _repo(tmp_path, "false", "*.bin filter=lfs\n")
    assert kept_work.checkin_form(repo, "asset.bin", b"raw\n") is None
    assert kept_work.checkin_form(repo, "asset.bin", CRLF) is None
    assert kept_work.checkin_form(repo, "f.py", CRLF) == CRLF
