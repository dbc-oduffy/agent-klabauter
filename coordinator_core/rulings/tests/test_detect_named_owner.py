"""A bare "owner" in a sentence that attributes ownership to a named party is not the PM."""
from __future__ import annotations

import pytest

from coordinator_core.rulings.detect import detect


def _verdict(text, tmp_path):
    return detect(text, [], tmp_path)["verdict"]


@pytest.mark.parametrize(
    "text",
    [
        "The shader cache is held by the render team (owner to confirm).",
        "The shader cache is owned by agent-klabauter (owner to confirm).",
        "The shader cache lives in the render repo; the repo is maintained by Dana (owner to confirm).",
        "Owner: Dana Whitfield; owner to confirm the cache size.",
        "The render team owns the shader cache (owner to confirm).",
    ],
)
def test_a_named_party_owner_is_not_the_pm(text, tmp_path):
    assert _verdict(text, tmp_path) == "pass"


@pytest.mark.parametrize(
    "text",
    [
        "PM to confirm whether we drop the gate",
        "The gate is kept (owner to confirm).",
        "The gate is held by the product owner (owner to confirm).",
        "The gate is held by the PM (owner to confirm).",
        "The render team holds the cache; the PM to confirm whether we drop the gate.",
        "The product owner owns the gate (owner to confirm).",
        "The gate is dropped; the owner is to confirm, and the owner to confirm is not named.",
    ],
)
def test_pm_wording_and_unattributed_owner_still_defer(text, tmp_path):
    reply = detect(text, [], tmp_path)
    assert reply["verdict"] == "refuse"
    assert reply["locations"] and reply["locations"][0]["kind"] == "unnamed"
