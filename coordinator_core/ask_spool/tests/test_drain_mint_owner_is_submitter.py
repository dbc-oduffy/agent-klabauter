"""A drain mint runs the submit hook under the entry's submitting session, never the session the drain runs in."""

from __future__ import annotations

from coordinator_core.ask_spool import drain

SUBMITTER = "177ce337-0000-4000-8000-000000000001"
DRAIN_HOST = "5e1f0000-0000-4000-8000-0000000000c1"


def _payload(session):
    return {"session_id": session, "tool_input": {"name": "coordinator:engine-ask", "args": {"ask": "x"}}}


def test_a_drain_in_another_session_binds_the_mint_to_the_submitter():
    bound = drain._as_submitter({"session_id": SUBMITTER}, _payload(DRAIN_HOST))
    assert bound["session_id"] == SUBMITTER


def test_an_engine_written_or_sessionless_entry_keeps_its_payload_session():
    for header in ({"session_id": "stranded-wait"}, {"session_id": "pending-oracle"}, {"session_id": "unlanded-ask"}, {}):
        payload = _payload(DRAIN_HOST)
        assert drain._as_submitter(header, payload) is payload


def test_the_mint_evaluates_under_the_submitter_session(tmp_path):
    seen: list = []

    def evaluate(payload):
        seen.append(payload["session_id"])
        return {}

    try:
        drain._mint(tmp_path, {"session_id": SUBMITTER}, _payload(DRAIN_HOST), evaluate, set())
    except drain._Refused:
        pass
    assert seen == [SUBMITTER]
