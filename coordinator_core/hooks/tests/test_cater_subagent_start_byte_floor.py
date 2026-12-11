"""
coordinator_core.hooks.tests.test_cater_subagent_start_byte_floor -- every
catered agent type's SubagentStart text from `compose_catering` against the
real coordinator-content-repo policy stays at or under `INJECTOR_CAP_BYTES`.

The measured text is the delivered shape: a UUID session id and an agent id,
so the sidecar path is the length a live dispatch carries.

Spec backlink: docs/plans/2026-10-28-a8dde4-2-subagentstart-scaffold-block-cut.md (C2)
Module under test: coordinator_core/hooks/cater_subagent_start.py
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from coordinator_core.hooks.cater_subagent_start import compose_catering
from coordinator_core.injector_budget import INJECTOR_CAP_BYTES
from coordinator_core.session import machinery_paths
from coordinator_core.testing.content_root import content_root_and_present

CONTENT_ROOT, CONTENT_ROOT_PRESENT = content_root_and_present()

#: Delivery-shaped ids: the sidecar path a live dispatch carries embeds both.
SESSION_ID = "00000000-0000-4000-8000-0000b17ef100"
AGENT_ID = "a0123456789abcdef"

#: Shrink-only: every catered type stays at or under the injector cap.
CAP_BYTES = INJECTOR_CAP_BYTES


@pytest.mark.skipif(
    not CONTENT_ROOT_PRESENT,
    reason="sibling coordinator-content-repo checkout not resolvable on this machine "
    "(see coordinator_core.testing.content_root.resolve_content_root)",
)
@pytest.mark.spawns_process
@pytest.mark.cadence
def test_no_agent_type_grows_its_subagent_start_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import yaml

    policy_file = Path(CONTENT_ROOT) / "coordinator" / "subagent-sandbox-policy.yaml"
    catered = yaml.safe_load(policy_file.read_text(encoding="utf-8"))["contract_blocks"]
    monkeypatch.setenv("SUBAGENT_SANDBOX_POLICY", str(policy_file))
    # The suite conftest quarantines HOME and stubs the content-root pointer,
    # so unpinned, the blocks and role legs both resolve to nothing and every
    # type measures only its sidecar text -- a cap that can never trip.
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(Path(CONTENT_ROOT) / "coordinator"))
    monkeypatch.setattr(
        "coordinator_core.hooks.cater_subagent_start.read_content_root",
        lambda: str(CONTENT_ROOT),
    )

    # cwd must be the real sibling checkout, so the sidecar writes land in a
    # PEER's tracked tree: remove exactly the share dir this loop mints.
    measured: dict[str, int] = {}
    try:
        for agent_type, block_names in catered.items():
            text = compose_catering(
                {
                    "agent_type": agent_type, "session_id": SESSION_ID, "agent_id": AGENT_ID,
                    "contract_blocks": block_names,
                },
                cwd=CONTENT_ROOT,
            )
            measured[agent_type] = len(text.encode("utf-8"))
    finally:
        shutil.rmtree(machinery_paths.share_dir(CONTENT_ROOT, SESSION_ID), ignore_errors=True)

    over = {t: b for t, b in measured.items() if b > CAP_BYTES}
    assert measured, "no catered type measured"
    assert not over, f"SubagentStart bytes exceed the {CAP_BYTES}-byte injector cap: {over!r}"
