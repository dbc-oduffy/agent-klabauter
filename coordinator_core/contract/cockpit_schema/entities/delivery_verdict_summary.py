"""
DeliveryVerdictSummary — one record under `state/delivery-verdicts/` for the cockpit
(CONTRACT_VERSION 4.18.0). Served through `records.query`, not a SnapshotEnvelope key.

Canonical keys are the nested `delivery.verdict`, `criterion.status` and `tests.status`. `kind`
says which blocks a record carries: `delivery-verdict` always has `delivery`,
`criterion-rejudge` always has `criterion`, `tests-reverify` always has `tests`; every other
block is present-as-null when the record has none. A plan's current criterion is the one on its
newest record (by `recorded_at`) that carries a `criterion`, and likewise for the other blocks.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from coordinator_core.contract.cockpit_schema.common import IsoDateTime

DeliveryVerdictKind = Literal["delivery-verdict", "criterion-rejudge", "tests-reverify"]


class DeliveryVerdictDelivery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verdict: str | None
    """Null when the run made no delivery claim to verify (criterion met, tests passed)."""
    unbacked: list[dict[str, Any]]
    """Rows as the verifier wrote them (usually `{claim, anchor}`, either value may be null); row keys are not schema-enforced. Empty when none."""


class DeliveryVerdictCriterion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str
    observation: str | None
    sidecar: str | None


class DeliveryVerdictTests(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str
    run: int | None
    failed: int | None
    skipped: bool
    """True when a passing run skipped tests; false when the record does not say."""
    sidecar: str | None


class DeliveryVerdictSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    kind: DeliveryVerdictKind
    observed_at: IsoDateTime
    plan_id: str | None
    head_sha: str | None
    recorded_at: str | None
    session_id: str | None
    supersedes: str | None
    """Repo-relative path of the run record a `delivery-verdict` replaces; null on the other kinds."""
    delivery: DeliveryVerdictDelivery | None
    criterion: DeliveryVerdictCriterion | None
    tests: DeliveryVerdictTests | None
    foreign_claims: list[str]
    """Empty when the record states none."""
