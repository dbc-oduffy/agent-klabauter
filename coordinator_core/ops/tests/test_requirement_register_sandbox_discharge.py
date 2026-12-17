"""The sandbox_discharge register-row field: constant tuple matches the sizing schema enum."""
from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from coordinator_core.ops import requirement_register as rr

SCHEMA_PATH = (
    Path(rr.__file__).resolve().parents[1] / "frontmatter" / "schemas" / "sizing-object.schema.json"
)


def _row_schema() -> dict:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return schema["properties"]["requirement_register"]["properties"]["rows"]["items"]


def _row(**extra) -> dict:
    row = {"id": "R1", "source_text": "t", "surface": "internal", "status": "open"}
    row.update(extra)
    return row


def test_field_name_constant():
    assert rr.ROW_SANDBOX_DISCHARGE == "sandbox_discharge"


def test_kinds_tuple_equals_schema_enum():
    prop = _row_schema()["properties"][rr.ROW_SANDBOX_DISCHARGE]
    assert tuple(prop["enum"]) == rr.SANDBOX_DISCHARGE_KINDS


@pytest.mark.parametrize("kind", rr.SANDBOX_DISCHARGE_KINDS)
def test_schema_accepts_each_kind(kind):
    jsonschema.validate(_row(sandbox_discharge=kind), _row_schema())


def test_schema_accepts_row_without_field():
    jsonschema.validate(_row(), _row_schema())


@pytest.mark.parametrize("bad", ["unknown_kind", "", "NEEDS_PM", True, None])
def test_schema_refuses_unknown_kind(bad):
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(_row(sandbox_discharge=bad), _row_schema())
