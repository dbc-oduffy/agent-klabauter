"""The vendored sizing-object and handoff schemas sit at the research-by-value-class versions; byte parity with DoE is schema_drift_watch's job via vendored-from.json."""

from __future__ import annotations

import json
import re
from pathlib import Path

from coordinator_core.frontmatter.schema_validate import validate_frontmatter

_SCHEMAS = Path(__file__).resolve().parents[1] / "schemas"
_SIZING = _SCHEMAS / "sizing-object.schema.json"
_HANDOFF = _SCHEMAS / "handoff.schema.json"
_PLAN_TASKS = _SCHEMAS / "plan-tasks.schema.json"


def _version(path: Path) -> str:
    return json.loads(path.read_text(encoding="utf-8"))["x-schema-version"]


def _sizing(**overrides) -> dict:
    fm = {
        "schema": "sizing-object",
        "intent": "Example PM ask, verbatim.",
        "estimate": {"tshirt": "M", "provisional": True},
        "route": "plan",
        "detents": [],
        "fork": None,
        "xl_exit": None,
        "status": "routed",
        "premise": {"provenance": "unrecorded"},
    }
    fm.update(overrides)
    return fm


def _research_errors(research: dict) -> list[dict]:
    errors = validate_frontmatter(_sizing(research=research), _SIZING)
    return [e for e in errors if e["field"].startswith("research")]


def test_vendored_versions() -> None:
    # plan-tasks pin is forward-only: agent-klabauter-authored bumps are live engine inputs, never re-vendored down.
    # 3.20 -> 3.21: pinned forward per PM ruling; no re-vendor of 3.20.0.
    # 3.21 -> 3.22: pinned forward per PM ruling.
    # 3.22 -> 3.23: pinned forward per PM ruling.
    # 3.23 -> 3.24: bump authored here first, adding optional `expect_partial`; pinned at 3.24.0.
    # test_register_rows_shape tracks 3.24.0 too (minItems dropped).
    # 3.24 -> 3.25: vendored from DoE (d64b482ea9), adopting `test_criterion`.
    assert _version(_SIZING) == "1.57.0"
    assert _version(_HANDOFF) == "11.7.1"
    # 3.25 -> 3.26: bump authored here, adding optional row key `box_requires`.
    assert _version(_PLAN_TASKS) == "3.26.0"


def _find_key(node, key):
    if isinstance(node, dict):
        if key in node:
            yield node[key]
        for v in node.values():
            yield from _find_key(v, key)
    elif isinstance(node, list):
        for v in node:
            yield from _find_key(v, key)


def test_register_rows_shape() -> None:
    # 3.24.0 dropped minItems: an empty list declares a row resting on no register row.
    spec = json.loads(_PLAN_TASKS.read_text(encoding="utf-8"))["properties"]["register_rows"]
    assert "minItems" not in spec and spec["uniqueItems"] is True
    pattern = re.compile(spec["items"]["pattern"])
    assert pattern.fullmatch("R1.a-b_c")
    assert not any(pattern.fullmatch(s) for s in ("../x", "", "R1\n"))


def test_sizing_unrelated_turns_and_visual_surface() -> None:
    schema = json.loads(_SIZING.read_text(encoding="utf-8"))
    (turns,) = list(_find_key(schema, "unrelated_turns"))
    assert turns["items"]["additionalProperties"] is False
    assert turns["items"]["required"] == ["turn", "reason"]
    assert turns["items"]["properties"]["turn"]["minimum"] == 0
    surfaces = [s for s in _find_key(schema, "surface") if isinstance(s, dict) and "enum" in s]
    assert surfaces and all("visual" in s["enum"] for s in surfaces)


def test_research_block_accepts_repo_deep_target() -> None:
    research = {"value_class": "unblock", "sources": ["repo"], "targets": [{"source": "repo", "ref": "agent-klabauter"}]}
    assert _research_errors(research) == []


def test_research_block_accepts_spike_value_class() -> None:
    assert _research_errors({"value_class": "spike"}) == []


def test_research_block_rejects_unknown_value_class() -> None:
    assert _research_errors({"value_class": "bogus"})
