"""Shared request, receipt, and adapter contract for native task restore."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Protocol


@dataclass(frozen=True)
class ReceiverIdentity:
    """Host and native session ID of the current receiver."""

    host: str
    session_id: str


@dataclass(frozen=True)
class CarriedTask:
    """Normalized open task using the carried block's field names."""

    id: str
    subject: str
    description: str
    status: Literal["pending", "in_progress"]
    blockedBy: tuple[str, ...]


@dataclass(frozen=True)
class TaskRestoreRequest:
    """Restore the effective source artifact's open tasks into one receiver."""

    receiver: ReceiverIdentity
    source_artifact_id: str
    tasks: tuple[CarriedTask, ...]

    def correlation_key(self, task_id: str) -> tuple[ReceiverIdentity, str, str]:
        """Identify the same native task across retries, including lost receipts."""
        return self.receiver, self.source_artifact_id, task_id


class RestoreStatus(StrEnum):
    """Stable outcome values for callers consuming a restore receipt."""

    RESTORED = "restored"
    ALREADY_RESTORED = "already_restored"
    NO_INPUT = "no_input"
    UNSUPPORTED = "unsupported"
    RETRYABLE_FAILURE = "retryable_failure"


@dataclass(frozen=True)
class RestoreReceipt:
    """Outcome scoped to this receiver and source, with source-to-native IDs."""

    receiver: ReceiverIdentity
    source_artifact_id: str
    status: RestoreStatus
    native_ids: Mapping[str, str]
    reason: str | None = None


class NativeTaskAdapter(Protocol):
    """Read and publish through a task-capable host's native session surface."""

    def read_correlations(self, request: TaskRestoreRequest) -> Mapping[str, str]:
        """Read durable source-to-native IDs from the bound receiver's native list."""
        ...

    def publish_missing(self, request: TaskRestoreRequest) -> None:
        """Merge in one batch, publishing tasks and correlation keys together.

        Validate the current receiver and reconcile existing keys at publication
        so a retry after an uncertain write preserves native IDs and progress.
        Callers verify publication through a separate read_correlations call.
        """
        ...
