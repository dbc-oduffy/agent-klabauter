"""A compose-time gate that stages the run being recomposed must not start that recompose again."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, halt_resume_build as hrb, launcher_staged_twin as twin
from coordinator_core.ops.dispatch_emit import nested_run_contract as nrc
from coordinator_core.ops.dispatch_emit.tests.test_halt_resume_build import RUN, _halt, repo  # noqa: F401

SHA = "a" * 64
HANDLE = {"path": f"state/warp/{RUN}/manifest.json", "sha256": SHA}
RAW = b'{"rows": []}'


def _twin(root):
    return twin.ensure_twin(root, HANDLE["path"], RAW, HANDLE, max_bytes=10**6, refuse=ValueError)


@pytest.mark.twin_needs_script
def test_the_gate_inside_a_recompose_stages_no_twin_and_the_next_call_does(repo, monkeypatch):  # noqa: F811
    _halt(repo, monkeypatch)
    composes = []

    def compose(**kwargs):
        composes.append(kwargs["run_id"])
        assert len(composes) == 1, "the recompose nested inside itself"
        assert _twin(repo) is None
        return "export const meta = {};\n" + nrc.STAGED_INLINE_SLOT + "\n"

    monkeypatch.setattr(ask_compose, "compose_ask_script", compose)

    assert _twin(repo) == nrc.staged_twin_rel(RUN, SHA)
    assert composes == [RUN]
    assert not hrb.building(repo, RUN)


def test_building_names_only_the_run_in_this_context(repo):  # noqa: F811
    with hrb._building(repo, RUN):
        assert hrb.building(repo, RUN)
        assert not hrb.building(repo, "another-run")
    assert not hrb.building(repo, RUN)
