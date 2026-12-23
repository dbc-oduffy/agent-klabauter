"""The ported hook ops resolve by name and stay silent on an empty payload."""

from __future__ import annotations

import pytest

from coordinator_core.ipc import get_op_handler

PORTED_OPS = (
    "hooks.em_engine_nag",
    "hooks.session_start_codex_windowsapps_heal",
    "hooks.em_presubmit_advisory",
    "hooks.guard_corpus_first",
    "hooks.guard_git_merge_dirty_tree",
    "hooks.example_retrieval_repo_abort_banner",
    "hooks.preuse_python_thread_caps",
)


@pytest.mark.parametrize("op", PORTED_OPS)
def test_op_resolves_and_is_silent_on_an_empty_payload(op: str, monkeypatch: pytest.MonkeyPatch) -> None:
    handler = get_op_handler(op)
    assert handler is not None, f"{op} is not registered"
    if op == "hooks.session_start_codex_windowsapps_heal":
        # The heal acts on this host's PATH whatever the payload holds.
        monkeypatch.setattr(f"{handler.__module__}.heal", lambda **_kwargs: None)
    assert handler({"payload": {}}) == {}
