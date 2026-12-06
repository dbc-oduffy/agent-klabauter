"""A red whose failing ids also fail at the repo's current HEAD is foreign (`pre_existing`); a HEAD that is the
candidate, or already carries it, or an unmeasured HEAD, excuses nothing."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git, _write
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import (
    READER,
    _SECOND,
    _isolated_system_temp,  # noqa: F401
    _repo,
    _two_commits,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]

_ID = f"{READER}::test_reads_data"


def _commit(root, msg):
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", msg)
    return _git(root, "rev-parse", "HEAD").strip()


def _diverged(tmp_path, *, cand_second: str = "ok\n"):
    """(root, base, candidate, head): candidate and HEAD both branch from base and both break data.txt."""
    root, _init = _repo(tmp_path)
    _write(root, _SECOND, "def test_reads_second():\n    assert open(__file__.replace('test_second.py', 'second.txt')).read().strip() == 'ok'\n")
    _write(root, "t/second.txt", "ok\n")
    base = _commit(root, "second reader")
    _git(root, "checkout", "-q", "--detach", base)
    _write(root, "t/data.txt", "broken\n")
    _write(root, "t/second.txt", cand_second)
    cand = _commit(root, "candidate")
    _git(root, "checkout", "-q", "--detach", base)
    _write(root, "t/data.txt", "broken\n")
    head = _commit(root, "tip")
    return root, base, cand, head


def test_a_red_that_passes_at_base_but_fails_at_head_is_pre_existing_naming_head(tmp_path):
    root, base, cand, head = _diverged(tmp_path)

    out = cov.verify(root, "run1", cand, [READER], base_sha=base)

    assert out.verdict == "pre_existing", out
    assert f"fails at HEAD {head[:12]}" in out.detail


def test_the_head_rerun_applies_when_base_equals_the_candidate(tmp_path):
    root, _base, cand, head = _diverged(tmp_path)

    out = cov.verify(root, "run1", cand, [READER], base_sha=cand)

    assert out.verdict == "pre_existing", out
    assert f"fails at HEAD {head[:12]}" in out.detail


def test_only_the_ids_neither_base_nor_head_cover_decide_red(tmp_path):
    root, base, cand, _head = _diverged(tmp_path, cand_second="bad\n")

    out = cov.verify(root, "run1", cand, [READER, _SECOND], base_sha=base)

    assert out.verdict == "red", out
    assert f"{_SECOND}::test_reads_second" in out.failing


def test_a_head_that_is_the_candidate_excuses_nothing(tmp_path):
    root, base, head = _two_commits(tmp_path, "ok\n", "broken\n")

    assert cov.verify(root, "run1", head, [READER], base_sha=base).verdict == "red"
    assert cov.verify(root, "run2", head, [READER], base_sha=head).verdict == "red"


def test_a_head_that_already_carries_the_candidate_excuses_nothing(tmp_path):
    root, base, cand = _two_commits(tmp_path, "ok\n", "broken\n")
    _write(root, "t/extra.txt", "x\n")
    _commit(root, "later")

    assert cov.verify(root, "run1", cand, [READER], base_sha=base).verdict == "red"


def test_an_unmeasured_head_excuses_nothing(tmp_path, monkeypatch):
    root, base, cand, head = _diverged(tmp_path)
    real = cov._base_failing_body
    monkeypatch.setattr(
        cov, "_base_failing_body",
        lambda dest, mroot, rt, run_id, sha, ids, extra: frozenset() if sha == head else real(dest, mroot, rt, run_id, sha, ids, extra),
    )

    assert cov.verify(root, "run1", cand, [READER], base_sha=base).verdict == "red"
