"""Tests for the registered-band semantic-search builder and one-shot corrected retry."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys

import pytest

from coordinator_core.ops.dispatch_emit import semantic_search_prevet as sp

_REPO_ROOT = Path(__file__).resolve().parents[4]

REG = ("code", "docs")


def test_only_registered_bands():
    args = sp.build_args(REG, "q", requested=["wikis", "code", "decisions"])
    assert args["bands"] == ["code"]


def test_default_is_all_registered():
    assert sp.build_args(REG, "q")["bands"] == ["code", "docs"]


def test_repo_never_with_bands():
    args = sp.build_args(REG, "q", requested=["code"], repo="r", project_root="/x")
    assert "repo" not in args and "project_root" not in args


def test_repo_kept_when_no_registered_band_requested():
    args = sp.build_args(REG, "q", requested=["wikis"], repo="r")
    assert args == {"query": "q", "repo": "r"}


def test_extra_cannot_smuggle_repo_or_bands():
    args = sp.build_args(REG, "q", requested=["code"], limit=3, **{"repo": "r"})
    assert args == {"query": "q", "limit": 3, "bands": ["code"]}


def test_parse_registered_bands_shapes():
    assert sp.parse_registered_bands(["a", "b", "a"]) == ("a", "b")
    assert sp.parse_registered_bands({"bands": [{"band": "a"}, {"name": "b"}]}) == ("a", "b")


def test_registry_read_once():
    calls = []
    reg = sp.BandRegistry(lambda: calls.append(1) or ["code"])
    assert reg.bands() == reg.bands() == ("code",)
    assert reg.reads == 1 and len(calls) == 1


@pytest.mark.parametrize("name,args,reply", sp.RECORDED_REFUSALS)
def test_recorded_refusal_retries_once_corrected(name, args, reply):
    sent, defects = [], []

    def call(a):
        sent.append(a)
        return reply if len(sent) == 1 else {"ok": True}

    out = sp.call_with_one_retry(call, args, REG, defects.append)
    assert out == {"ok": True}
    assert len(sent) == 2 and len(defects) == 1
    corrected = sent[1]
    assert set(corrected.get("bands", ())) <= set(REG)
    assert not (corrected.get("bands") and "repo" in corrected)
    assert defects[0].original == args and defects[0].corrected == corrected


def test_second_input_invalid_is_not_retried_again():
    sent, defects = [], []

    def call(a):
        sent.append(a)
        return {"error": "input_invalid", "message": "repo cannot be combined with bands"}

    out = sp.call_with_one_retry(call, {"query": "q", "repo": "r", "bands": ["code"]}, REG, defects.append)
    assert len(sent) == 2 and len(defects) == 1
    assert sp.is_input_invalid(out)


def test_success_not_retried_and_no_defect():
    sent, defects = [], []
    out = sp.call_with_one_retry(lambda a: sent.append(a) or {"results": []}, {"query": "q", "bands": ["code"]}, REG, defects.append)
    assert out == {"results": []} and len(sent) == 1 and not defects


def test_uncorrectable_args_record_defect_without_retry():
    sent, defects = [], []
    args = {"query": "q", "bands": ["code"]}
    sp.call_with_one_retry(lambda a: sent.append(a) or {"error": "input_invalid", "message": "bad"}, args, REG, defects.append)
    assert len(sent) == 1 and len(defects) == 1 and defects[0].retried is False


def test_self_check_entry_point():
    proc = subprocess.run([sys.executable, "-m", "coordinator_core.ops.dispatch_emit.semantic_search_prevet", "--self-check"],
                          cwd=_REPO_ROOT, capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert proc.returncode == 0, proc.stderr
    assert len(proc.stdout.strip().splitlines()) == len(sp.RECORDED_REFUSALS)
