"""trap: the drain tests use bare `tmp_path` roots; each gets a real `.git/HEAD` under the registered pytest basetemp, never a patched `repo_root_is_checkout`, so test_recovery_root_missing_park keeps the strict predicate."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head


@pytest.fixture(autouse=True)
def _tmp_path_is_a_checkout(tmp_path):
    write_checkout_head(tmp_path)
