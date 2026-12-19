"""The peer-handoff worker prompt resolves a far name through the router roster and records `unregistered` only on a refusal."""
import re

from coordinator_core.ops.dispatch_emit import ask_compose

FAR_NAME = "agent-klabauter-d8.machine-a-lan"


def _prompt() -> str:
    js = ask_compose._coordination_delivery_js("delivery_route", f"send hi to {FAR_NAME}", run_id="r1", guard_js="true")
    start = js.index("Perform the requested peer message or handoff.")
    end = js.index("Write no files.", start)
    return js[start:end].replace("\\'", "'")


def test_name_missing_from_local_roster_resolves_through_router_roster():
    prompt = _prompt()
    local = prompt.index("session.peer_roster '{}'")
    far = prompt.index("python3 coordinator/bin/unimatrix-send.py --list")
    assert "this box's local sessions only" in prompt
    assert "resolve any name it lacks through" in prompt
    assert local < far
    assert "Send once per recipient that either roster lists" in prompt


def test_unregistered_only_on_nonzero_send_refusal_never_on_local_miss():
    prompt = _prompt()
    assert re.search(
        r"A name absent from session\.peer_roster is never `unregistered` on that miss alone: "
        r"record `unregistered` only when unimatrix-send exits non-zero refusing the name as unknown",
        prompt,
    )
    assert "with that stderr as the receipt" in prompt
    assert prompt.count("`unregistered`") == 2
