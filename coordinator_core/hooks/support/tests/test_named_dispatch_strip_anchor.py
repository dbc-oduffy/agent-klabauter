"""The named-dispatch strip message cites the wiki page where production keeps it."""

from __future__ import annotations

from coordinator_core.hooks.support.named_dispatch_strip import compute_named_dispatch_result

_TARGET = "coordinator/docs/wiki/guards/guard-message-concision.md#named-dispatch-strip"


def test_strip_message_cites_the_guards_wiki_path():
    verdict, merged, message = compute_named_dispatch_result(
        {"subagent_type": "coordinator:executor", "name": "worker-a", "prompt": "p", "description": "d"}
    )
    assert verdict == "strip"
    assert "name" not in merged
    assert _TARGET in message
