"""The XS verdict relay declares the keys its caller reads, so an empty reply is refused at the relay."""

from coordinator_core.ops.dispatch_emit import ask_compose


def test_relay_schema_requires_the_keys_the_caller_reads():
    schema = ask_compose._XS_VERDICT_RELAY_SCHEMA
    assert set(schema["required"]) == {"fast", "verify", "error"} == set(schema["properties"])
