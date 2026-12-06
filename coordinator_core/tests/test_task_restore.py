from dataclasses import asdict, replace

import pytest

from coordinator_core.task_restore import (
    CarriedTask,
    ReceiverIdentity,
    RestoreReceipt,
    RestoreStatus,
    TaskRestoreRequest,
)


def test_restore_request_preserves_the_carried_task_wire_fields():
    request = TaskRestoreRequest(
        receiver=ReceiverIdentity(host="codex", session_id="receiving-thread"),
        source_artifact_id="source-handoff",
        tasks=(
            CarriedTask(id="1", subject="Write", description="Preserve Unicode ✓",
                        status="in_progress", blockedBy=()),
            CarriedTask(id="2", subject="Read back", description="",
                        status="pending", blockedBy=("1",)),
        ),
    )

    assert asdict(request) == {
        "receiver": {"host": "codex", "session_id": "receiving-thread"},
        "source_artifact_id": "source-handoff",
        "tasks": (
            {"id": "1", "subject": "Write", "description": "Preserve Unicode ✓",
             "status": "in_progress", "blockedBy": ()},
            {"id": "2", "subject": "Read back", "description": "",
             "status": "pending", "blockedBy": ("1",)},
        ),
    }


def test_correlation_is_stable_on_retry_and_scoped_to_receiver_artifact_and_task():
    request = TaskRestoreRequest(
        receiver=ReceiverIdentity("grok", "receiver"),
        source_artifact_id="source",
        tasks=(),
    )
    key = request.correlation_key("1")

    assert replace(request).correlation_key("1") == key
    assert request.correlation_key("2") != key
    assert replace(request, source_artifact_id="other").correlation_key("1") != key
    assert replace(request, receiver=ReceiverIdentity("grok", "other")).correlation_key("1") != key
    assert replace(request, receiver=ReceiverIdentity("claude", "receiver")).correlation_key("1") != key


@pytest.mark.parametrize(
    ("status", "value", "native_ids"),
    [
        (RestoreStatus.RESTORED, "restored", {"1": "native-7"}),
        (RestoreStatus.ALREADY_RESTORED, "already_restored", {"1": "native-7"}),
        (RestoreStatus.NO_INPUT, "no_input", {}),
        (RestoreStatus.UNSUPPORTED, "unsupported", {}),
        (RestoreStatus.RETRYABLE_FAILURE, "retryable_failure", {}),
    ],
)
def test_restore_receipt_has_distinct_wire_outcomes(status, value, native_ids):
    receiver = ReceiverIdentity("claude", "receiver")
    receipt = RestoreReceipt(receiver, "source", status, native_ids)

    assert receipt.status == value
    assert receipt.receiver == receiver
    assert receipt.source_artifact_id == "source"
    assert receipt.native_ids == native_ids
