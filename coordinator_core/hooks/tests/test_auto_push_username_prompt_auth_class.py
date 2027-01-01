"""A disabled-prompt credential failure classifies as auth, never unknown."""

from __future__ import annotations

import pytest

from coordinator_core.git import push_policy

pytestmark = pytest.mark.cadence


@pytest.mark.parametrize(
    "stderr",
    [
        "git push: fatal: could not read Username for 'https://github.com': terminal prompts disabled",
        "fatal: could not read Username for https://github.com: terminal prompts disabled",
        "fatal: could not read Password for 'https://x@github.com': terminal prompts disabled",
    ],
)
def test_credential_prompt_failure_is_auth(stderr: str) -> None:
    assert push_policy.classify_error(stderr) == "auth"


def test_timeout_message_still_classifies_as_timeout() -> None:
    stderr = (
        "fatal: push exceeded 60s and was killed\n"
        "fatal: could not read Username for 'https://github.com': terminal prompts disabled"
    )
    assert push_policy.classify_error(stderr) == "timeout"


def test_spawn_error_still_classifies_as_spawn_error() -> None:
    stderr = (
        "fatal: git push failed to spawn: FileNotFoundError: x\n"
        "fatal: could not read Username for 'https://github.com'"
    )
    assert push_policy.classify_error(stderr) == "spawn-error"


def test_unrelated_stderr_stays_unknown() -> None:
    assert push_policy.classify_error("fatal: something else entirely") == "unknown"
