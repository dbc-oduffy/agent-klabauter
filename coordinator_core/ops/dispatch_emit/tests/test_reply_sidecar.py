"""Tests for the reply sidecar handle contract."""

from __future__ import annotations

import json

import jsonschema
import pytest

from coordinator_core.ops.dispatch_emit import grind_commit_contract as gcc
from coordinator_core.ops.dispatch_emit import reply_sidecar as rs
from pathlib import Path


def _manifest(rows: int = 40) -> dict:
    return {
        "rows": [{"id": f"C{i}", "title": f"row {i} caf\u00e9 " + "x" * 80, "writes": [f"src/f{i}.py"]} for i in range(rows)],
        "review_declared_paths": ["a.py", "b.py"],
        "marker_path": "state/warp/run1/marker",
        "test_targets": ["tests/test_a.py"],
        "head_sha": "a" * 40,
    }


def _plain_script(root, run_id: str = "run1") -> None:
    script = root / "scratch" / "warp" / f"{run_id}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("export const meta = { name: 'x' }\nreturn 1;\n", encoding="utf-8")


@pytest.fixture
def sidecar(tmp_path: Path):
    _plain_script(tmp_path)
    path = tmp_path / "state" / "warp" / "run1" / "manifest.json"
    handle = rs.write_reply(tmp_path, path, _manifest())
    return tmp_path, path, handle


def test_forty_row_payload_round_trips_with_tail_fields(sidecar) -> None:
    root, _, handle = sidecar
    assert set(handle) == set(rs.HANDLE_KEYS)
    assert handle["path"] == "state/warp/run1/manifest.json"
    assert rs.read_reply(root, handle) == _manifest()
    assert len(rs.read_reply(root, handle)["rows"]) == 40


def test_sidecar_is_canonical_ascii_json(sidecar) -> None:
    _, path, handle = sidecar
    raw = path.read_bytes()
    assert raw.isascii() and raw.endswith(b"}") and b"\n" not in raw
    assert raw.decode("ascii") == rs.canonical_json(_manifest())
    assert handle["bytes"] == len(raw)


def test_reindented_content_canonicalizes_to_the_written_text(sidecar) -> None:
    _, path, _ = sidecar
    m = {"z": {"b": 1, "a": ["café", " ", "q\"\\"]}, "a": None, "n": "中"}
    reindented = json.dumps(m, indent=4)
    assert rs.canonical_json(json.loads(reindented)) == rs.canonical_json(m)
    assert rs.canonical_json(json.loads(json.dumps(_manifest(), indent=4))) == path.read_text("ascii")


def test_handle_for_matches_write_handle(sidecar) -> None:
    root, path, handle = sidecar
    assert rs.handle_for(root, path) == handle


def test_no_tmp_file_left_behind(sidecar) -> None:
    _, path, _ = sidecar
    assert [p.name for p in path.parent.iterdir()] == ["manifest.json"]


def test_one_flipped_byte_is_refused(sidecar) -> None:
    root, path, handle = sidecar
    raw = bytearray(path.read_bytes())
    raw[10] ^= 0x01
    path.write_bytes(bytes(raw))
    with pytest.raises(rs.ReplySidecarError) as exc:
        rs.read_reply(root, handle)
    assert str(exc.value).startswith(gcc.RELAY_CORRUPT_HEAD)
    assert rs.SIDECAR_CAUSE in str(exc.value)


def test_truncated_sidecar_is_refused(sidecar) -> None:
    root, path, handle = sidecar
    path.write_bytes(path.read_bytes()[:-50])
    with pytest.raises(rs.ReplySidecarError, match=gcc.RELAY_CORRUPT_HEAD):
        rs.read_text(root, handle)


def test_wrong_bytes_value_is_refused(sidecar) -> None:
    root, _, handle = sidecar
    with pytest.raises(rs.ReplySidecarError, match=gcc.RELAY_CORRUPT_HEAD):
        rs.read_text(root, {**handle, "bytes": handle["bytes"] + 1})


def test_non_ascii_sidecar_is_refused(sidecar) -> None:
    root, path, handle = sidecar
    path.write_bytes("caf\u00e9".encode("utf-8"))
    with pytest.raises(rs.ReplySidecarError, match="not ASCII"):
        rs.read_text(root, rs.handle_for(root, path))


@pytest.mark.parametrize(
    "bad",
    ["../outside.json", "state/warp/../../etc/x", "/abs/x.json", "C" + ":/x.json", "state\\warp\\x", "docs/plans/x.json", "stateX/x"],
)
def test_path_outside_roots_refused_before_any_read(tmp_path: Path, bad) -> None:
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / "docs" / "plans" / "x.json").write_text("{}\n")
    handle = {"path": bad, "sha256": "0" * 64, "bytes": 3}
    with pytest.raises(rs.ReplySidecarError) as exc:
        rs.read_text(tmp_path, handle)
    assert str(exc.value).startswith(gcc.RELAY_CORRUPT_HEAD)
    assert "arrived as" not in str(exc.value)


def test_write_outside_roots_refused(tmp_path: Path) -> None:
    with pytest.raises(rs.ReplySidecarError):
        rs.write_reply(tmp_path, tmp_path / "docs" / "x.json", {})
    assert not (tmp_path / "docs").exists()


def test_malformed_handle_refused(tmp_path: Path) -> None:
    for bad in ({}, {"path": "scratch/x", "sha256": "0" * 64}, {"path": "scratch/x", "sha256": "0" * 64, "bytes": True}):
        with pytest.raises(rs.ReplySidecarError):
            rs.read_text(tmp_path, bad)


def test_missing_sidecar_refused(tmp_path: Path) -> None:
    with pytest.raises(rs.ReplySidecarError, match=gcc.RELAY_CORRUPT_HEAD):
        rs.read_text(tmp_path, {"path": "scratch/none.json", "sha256": "0" * 64, "bytes": 1})


def _payload_with_reader_bytes(target: int) -> dict:
    base = len(rs.reader_script(rs.canonical_json({"k": ""})))
    return {"k": "x" * (target - base)}


def test_reader_over_cap_is_refused_before_any_file_is_written(tmp_path: Path) -> None:
    payload = _payload_with_reader_bytes(rs.READER_MAX_BYTES + 1)
    assert len(rs.reader_script(rs.canonical_json(payload))) == rs.READER_MAX_BYTES + 1
    path = tmp_path / "state" / "warp" / "run1" / "big.json"
    with pytest.raises(rs.ReplySidecarError, match=gcc.RELAY_CORRUPT_HEAD):
        rs.write_reply(tmp_path, path, payload)
    assert list(tmp_path.rglob("*")) == []


def test_reader_exactly_at_cap_is_written(tmp_path: Path) -> None:
    assert rs.READER_MAX_BYTES == 524288
    payload = _payload_with_reader_bytes(rs.READER_MAX_BYTES)
    path = tmp_path / "state" / "warp" / "run1" / "big.json"
    handle = rs.write_reply(tmp_path, path, payload)
    assert (tmp_path / rs.reader_rel(handle["sha256"])).stat().st_size == rs.READER_MAX_BYTES
    assert rs.read_reply(tmp_path, handle) == payload


def test_handle_for_refuses_an_over_cap_reader_and_writes_no_reader(tmp_path: Path) -> None:
    path = tmp_path / "state" / "warp" / "run1" / "big.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(rs.canonical_json(_payload_with_reader_bytes(rs.READER_MAX_BYTES + 1)).encode("ascii"))
    with pytest.raises(rs.ReplySidecarError, match=gcc.RELAY_CORRUPT_HEAD):
        rs.handle_for(tmp_path, path)
    assert not (tmp_path / rs.READER_ROOT).exists()


def test_stage_reply_schema_carries_the_parked_reply() -> None:
    from coordinator_core.ops.dispatch_emit import ask_contract as ac
    from coordinator_core.ops.dispatch_emit import ask_stage

    assert set(rs.STAGE_REPLY_SCHEMA["properties"]["parked"]["enum"]) == {ac.STOP_AFTER_PLAN, ask_stage.STAGE_WAIT_PARKED}
    assert ac.PARKED_REPLY_KEY in rs.STAGE_REPLY_SCHEMA["properties"]
    waiting = {"blockers": ["ask-20261110T161823-979415"], "deadline": "2026-11-10T18:00:00+00:00"}
    jsonschema.validate(
        {ac.PARKED_REPLY_KEY: ask_stage.STAGE_WAIT_PARKED, "plan_path": "docs/plans/x.md", "waiting": waiting},
        rs.STAGE_REPLY_SCHEMA,
    )
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"parked": "stage-wait", "waiting": {"blockers": [3], "deadline": None}}, rs.STAGE_REPLY_SCHEMA)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"parked": "stage-waitt", "waiting": waiting}, rs.STAGE_REPLY_SCHEMA)
    for path in ("docs/plans/x.md", None):
        jsonschema.validate({ac.PARKED_REPLY_KEY: ac.STOP_AFTER_PLAN, "plan_path": path}, rs.STAGE_REPLY_SCHEMA)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"parked": "size", "plan_path": None}, rs.STAGE_REPLY_SCHEMA)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"parked": "plan", "plan_path": 3}, rs.STAGE_REPLY_SCHEMA)


def test_stage_wait_park_reply_with_its_remedy_validates_and_keeps_the_blockers() -> None:
    from coordinator_core.ops.dispatch_emit import ask_contract as ac
    from coordinator_core.ops.dispatch_emit import ask_stage

    blockers = ["ask-20261113T012537-15d3ff", "ask-20261110T161823-979415"]
    reply = {
        ac.PARKED_REPLY_KEY: ask_stage.STAGE_WAIT_PARKED,
        "plan_path": None,
        "waiting": {"blockers": blockers, "deadline": None},
        "remedy": f"A blocker known dead: {ask_stage.release_remedy(blockers)}.",
    }
    jsonschema.validate(reply, rs.STAGE_REPLY_SCHEMA)
    assert all(b in reply["remedy"] for b in blockers)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**reply, "remedy": 3}, rs.STAGE_REPLY_SCHEMA)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**reply, "unknown_key": "x"}, rs.STAGE_REPLY_SCHEMA)


from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import stage_root  # noqa: E402,F401


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_composed_script_ends_parked_on_a_stage_wait_reply(monkeypatch: pytest.MonkeyPatch, stage_root) -> None:  # noqa: F811
    from coordinator_core.ops.dispatch_emit import ask_contract as ac
    from coordinator_core.ops.dispatch_emit import ask_stage
    from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_stage_handle as handle

    reply = {ac.PARKED_REPLY_KEY: ask_stage.STAGE_WAIT_PARKED, "plan_path": handle._PLAN,
             "waiting": {"blockers": ["ask-20261110T161823-979415"], "deadline": None}}
    out = handle._run(handle._script(monkeypatch), reply)
    assert out["result"]["halted_by"]["halted"] == ac.HALT_PARKED
    assert out["workflowCalls"] == []


def test_stage_reply_schema_accepts_already_staged_and_in_flight_replies(sidecar) -> None:
    from coordinator_core.ops.dispatch_emit import ask_stage_receipt as asr

    _, _, handle = sidecar
    assert asr.ALREADY_STAGED_KEY in rs.STAGE_REPLY_SCHEMA["properties"]
    assert asr.STAGE_IN_FLIGHT_KEY in rs.STAGE_REPLY_SCHEMA["properties"]
    jsonschema.validate({"manifest_handle": handle, asr.ALREADY_STAGED_KEY: True}, rs.STAGE_REPLY_SCHEMA)
    jsonschema.validate({asr.STAGE_IN_FLIGHT_KEY: {}}, rs.STAGE_REPLY_SCHEMA)
    jsonschema.validate({asr.STAGE_IN_FLIGHT_KEY: {"digest": "d", "pid": 1}}, rs.STAGE_REPLY_SCHEMA)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"manifest_handle": handle, asr.ALREADY_STAGED_KEY: False}, rs.STAGE_REPLY_SCHEMA)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"manifest_handle": handle, "already_stagedd": True}, rs.STAGE_REPLY_SCHEMA)


def test_stage_reply_schema_carries_the_refused_set_aside_reports(sidecar) -> None:
    _, _, handle = sidecar
    refused = [{"row": "C1", "verdict": "changed", "archive": "a/C1.prior.md", "detail": ""}]
    jsonschema.validate({"manifest_handle": handle, "set_aside_reports": refused}, rs.STAGE_REPLY_SCHEMA)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"manifest_handle": handle, "set_aside_reports": ["C1"]}, rs.STAGE_REPLY_SCHEMA)


def test_stage_reply_schema_accepts_both_shapes_and_refuses_manifest_key(sidecar) -> None:
    _, _, handle = sidecar
    jsonschema.validate({"manifest_handle": handle}, rs.STAGE_REPLY_SCHEMA)
    jsonschema.validate({"error": "x", "owed_em_ids": ["a"], "owed_plan": None}, rs.STAGE_REPLY_SCHEMA)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"manifest_handle": handle, "manifest": {}}, rs.STAGE_REPLY_SCHEMA)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"manifest_handle": {**handle, "sha256": "zz"}}, rs.STAGE_REPLY_SCHEMA)


def test_js_names_no_runtime_decoder() -> None:
    for banned in ("atob", "Buffer", "TextDecoder", "_canonJson"):
        assert banned not in rs.VERIFY_REPLY_JS


def _reader_file(root, handle):
    return root / rs.reader_rel(handle["sha256"])


def test_reader_rel_refuses_bad_sha_before_any_filesystem_access() -> None:
    for bad in ("", "abc", "A" * 64, "g" * 64, "a" * 63, "a" * 65, None, 5):
        with pytest.raises(rs.ReplySidecarError):
            rs.reader_rel(bad)
    assert rs.reader_rel("a" * 64) == f"scratch/stage-readers/{'a' * 64}.js"


def test_reader_script_is_pure_ascii_single_return() -> None:
    text = 'q"\\   café\n'
    body = rs.reader_script(text)
    assert body.startswith(rs.READER_META)
    body = body[len(rs.READER_META):]
    assert body.isascii() and body.startswith("return ") and body.endswith(";\n")
    assert json.loads(body[len("return "):-2]) == text


def test_write_reply_leaves_reader_and_handle_for_remints_it(sidecar) -> None:
    root, path, handle = sidecar
    reader = _reader_file(root, handle)
    assert reader.read_bytes() == rs.reader_script(path.read_text("ascii")).encode("ascii")
    reader.unlink()
    assert rs.handle_for(root, path) == handle
    assert reader.read_bytes() == rs.reader_script(path.read_text("ascii")).encode("ascii")
    assert not list(reader.parent.glob("*.tmp"))


def test_second_write_of_same_payload_leaves_reader_mtime_unchanged(sidecar) -> None:
    root, path, handle = sidecar
    reader = _reader_file(root, handle)
    before = reader.stat().st_mtime_ns
    assert rs.write_reply(root, path, _manifest()) == handle
    assert rs.handle_for(root, path) == handle
    assert reader.stat().st_mtime_ns == before


def test_read_stage_sidecar_js_names_no_runtime_decoder() -> None:
    for banned in ("atob", "Buffer", "TextDecoder", "agent("):
        assert banned not in rs.READ_STAGE_SIDECAR_JS


def _slotted_script(root, run_id: str = "run1"):
    from coordinator_core.ops.dispatch_emit import nested_run_contract as nrc

    script = root / "scratch" / "warp" / f"{run_id}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(f"export const meta = {{ name: 'x' }}\n{nrc.STAGED_INLINE_SLOT}\n", encoding="utf-8")
    return nrc.staged_twin_rel


def test_write_reply_and_handle_for_leave_the_staged_twin_beside_a_slotted_script(tmp_path: Path) -> None:
    twin_rel = _slotted_script(tmp_path)
    path = tmp_path / "state" / "warp" / "run1" / "manifest.json"
    handle = rs.write_reply(tmp_path, path, _manifest())
    twin = tmp_path / twin_rel("run1", handle["sha256"])
    assert str(handle["sha256"]) in twin.name
    assert handle["sha256"] in twin.read_text(encoding="utf-8")
    twin.unlink()
    assert rs.handle_for(tmp_path, path) == handle
    assert twin.is_file()


def test_write_reply_refuses_by_name_when_the_twin_cannot_be_written(tmp_path: Path) -> None:
    twin_rel = _slotted_script(tmp_path)
    path = tmp_path / "state" / "warp" / "run1" / "manifest.json"
    handle = rs.write_reply(tmp_path, path, _manifest())
    twin = tmp_path / twin_rel("run1", handle["sha256"])
    twin.unlink()
    twin.mkdir()
    with pytest.raises(rs.ReplySidecarError, match="staged twin write failed"):
        rs.write_reply(tmp_path, path, _manifest())
    with pytest.raises(rs.ReplySidecarError, match="staged twin write failed"):
        rs.handle_for(tmp_path, path)


def test_over_cap_twin_refuses_with_its_own_head_not_the_corrupt_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import nested_run_contract as nrc

    _slotted_script(tmp_path)
    script = tmp_path / "scratch" / "warp" / "run1.workflow.mjs"
    script.write_text(script.read_text(encoding="utf-8") + "//" + "x" * 600_000 + "\n", encoding="utf-8")
    path = tmp_path / "state" / "warp" / "run1" / "manifest.json"
    with pytest.raises(rs.ReplySidecarError) as err:
        rs.write_reply(tmp_path, path, _manifest())
    assert isinstance(err.value, rs.StagedTwinOverCapError)
    assert str(err.value).startswith(nrc.STAGED_TWIN_OVER_CAP_HEAD)
    assert not str(err.value).startswith(gcc.RELAY_CORRUPT_HEAD)


def test_write_reply_for_a_slotless_script_writes_with_no_twin_and_no_refusal(tmp_path: Path) -> None:
    _plain_script(tmp_path)
    path = tmp_path / "state" / "warp" / "run1" / "manifest.json"
    handle = rs.write_reply(tmp_path, path, _manifest())
    assert path.is_file() and handle["path"].endswith("manifest.json")
    assert not list(tmp_path.glob("scratch/warp/*staged*"))


def test_write_reply_for_a_non_run_sidecar_needs_no_script(tmp_path: Path) -> None:
    path = tmp_path / "scratch" / "other" / "x.json"
    handle = rs.write_reply(tmp_path, path, _manifest())
    assert path.is_file() and handle["path"] == "scratch/other/x.json"


@pytest.mark.absent_run_script_live
def test_write_reply_and_handle_for_without_a_run_script_refuse_by_name(tmp_path: Path) -> None:
    path = tmp_path / "state" / "warp" / "runx" / "manifest.json"
    with pytest.raises(rs.ReplySidecarError, match="staged twin write failed: run script 'runx.workflow.mjs' is absent"):
        rs.write_reply(tmp_path, path, _manifest())
    with pytest.raises(rs.ReplySidecarError, match="staged twin write failed"):
        rs.handle_for(tmp_path, path)
    assert not list(tmp_path.glob("scratch/warp/*staged*"))


def test_check_relay_default_cause_unchanged() -> None:
    msg = gcc.check_relay("record-urlenc", "abc", "9", "0" * 64)
    assert msg.endswith("the agent's copy of the pieces is damaged")


def test_stage_reply_schema_carries_every_key_the_stage_ops_reply_with() -> None:
    """A key the stage ops return but this schema omits never reaches the run script (additionalProperties is False)."""
    import inspect

    from coordinator_core.ops.dispatch_emit import ask_gate, ask_stage, reply_sidecar

    props = reply_sidecar.STAGE_REPLY_SCHEMA["properties"]
    assert reply_sidecar.STAGE_REPLY_SCHEMA["additionalProperties"] is False
    for mod in (ask_stage, ask_gate):
        if '"twin_path"' in inspect.getsource(mod):
            assert "twin_path" in props, f"{mod.__name__} replies with twin_path; the stage reply schema drops it"


def _run_ask_stage_reply_keys() -> set[str]:
    """Top-level reply keys `_run_ask_stage` can return, read from its source: keys of a returned dict literal,
    of the `reply`/`again`/`source_receipt` dicts it builds, and `reply["k"] = ...` stores."""
    import ast
    import inspect

    from coordinator_core.ops.dispatch_emit import ask_stage

    tree = ast.parse(inspect.getsource(ask_stage))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_run_ask_stage")

    def key_name(k: ast.expr) -> str:
        if isinstance(k, ast.Constant) and isinstance(k.value, str):
            return k.value
        if isinstance(k, ast.Name):
            return getattr(ask_stage, k.id)
        if isinstance(k, ast.Attribute) and isinstance(k.value, ast.Name):
            return getattr(getattr(ask_stage, k.value.id), k.attr)
        raise AssertionError(f"unresolvable reply key at line {k.lineno}")

    def dicts(value: ast.expr) -> list[ast.Dict]:
        if isinstance(value, ast.Dict):
            return [value]
        if isinstance(value, ast.IfExp):
            return dicts(value.body) + dicts(value.orelse)
        return []

    keys: set[str] = set()
    for node in ast.walk(fn):
        found: list[ast.Dict] = []
        if isinstance(node, ast.Return) and node.value is not None:
            found = dicts(node.value)
        elif isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id in {"reply", "again", "source_receipt"} for t in node.targets
        ):
            found = dicts(node.value)
        elif (
            isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Subscript)
            and isinstance(node.targets[0].value, ast.Name)
            and node.targets[0].value.id == "reply"
        ):
            keys.add(key_name(node.targets[0].slice))
        for d in found:
            keys.update(key_name(k) for k in d.keys if k is not None)
    return keys


def test_stage_reply_schema_names_every_key_run_ask_stage_returns() -> None:
    keys = _run_ask_stage_reply_keys()
    assert {"research_belt", "manifest_handle", "error", "twin_path", "owed_memo_rows"} <= keys, keys
    props = rs.STAGE_REPLY_SCHEMA["properties"]
    assert keys <= set(props), sorted(keys - set(props))
    assert all("type" in props[k] for k in keys)


def test_stage_reply_schema_relays_a_research_belt_error_reply() -> None:
    reply = {"error": "research belt commissions still need answers", "research_belt": {"verdict": "research_leg"}}
    jsonschema.validate(reply, rs.STAGE_REPLY_SCHEMA)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**reply, "research_belt": "x"}, rs.STAGE_REPLY_SCHEMA)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**reply, "research_belts": {}}, rs.STAGE_REPLY_SCHEMA)


#: Verbatim first-time dispatch.ask_stage reply that run ask-20261114T133823-7a3cdc's relay refused
#: (Machine-b, 2026-11-16): a family-routed stage carries `family_routes`, never `already_staged`.
_FRESH_FAMILY_ROUTED_REPLY = {
    "manifest_handle": {
        "path": "state/warp/ask-20261114T133823-7a3cdc/manifest.json",
        "sha256": "14204d22952560db2a20f0db14f3b4c81a48e2f07fc49774d9258c43b45bf6e9",
        "bytes": 6160,
    },
    "family_routes": {"LR1-2": "agy", "LR2-2": "agy", "LR3-3": "agy", "EM1": "agy"},
    "twin_path": "scratch/warp/ask-20261114T133823-7a3cdc.staged-"
    "14204d22952560db2a20f0db14f3b4c81a48e2f07fc49774d9258c43b45bf6e9.workflow.mjs",
}


def test_stage_reply_schema_relays_a_fresh_and_an_already_staged_family_routed_reply_whole() -> None:
    jsonschema.validate(_FRESH_FAMILY_ROUTED_REPLY, rs.STAGE_REPLY_SCHEMA)
    jsonschema.validate({**_FRESH_FAMILY_ROUTED_REPLY, "already_staged": True}, rs.STAGE_REPLY_SCHEMA)
    jsonschema.validate(
        {**_FRESH_FAMILY_ROUTED_REPLY, "warnings": ["w"], "interpreter_pin_defect": "d"}, rs.STAGE_REPLY_SCHEMA
    )
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**_FRESH_FAMILY_ROUTED_REPLY, "family_routes": {"C1": 1}}, rs.STAGE_REPLY_SCHEMA)


def test_stage_reply_schema_names_every_key_the_family_report_emits() -> None:
    from coordinator_core.ops.dispatch_emit import ask_stage

    report = ask_stage._family_routing_report("agy", {"C1": "claude"})
    report.update(ask_stage._family_routing_report("agy", {"C1": "agy"}))
    assert set(report) <= set(rs.STAGE_REPLY_SCHEMA["properties"]), set(report) - set(rs.STAGE_REPLY_SCHEMA["properties"])


@pytest.mark.parametrize("stamp", [
    {"plan": "docs/plans/status.md", "outcome": "stamped"},
    {"plan": "docs/plans/status.md", "outcome": "refused", "error": "locked"},
])
def test_stage_reply_relays_plan_executing_stamp(stamp):
    import jsonschema

    from coordinator_core.ops.dispatch_emit import ask_stage_plan

    reply = {ask_stage_plan.PLAN_EXECUTING_STAMP_KEY: stamp}
    jsonschema.validate(reply, rs.STAGE_REPLY_SCHEMA)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**reply, "unknown_field": True}, rs.STAGE_REPLY_SCHEMA)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(
            {ask_stage_plan.PLAN_EXECUTING_STAMP_KEY: {**stamp, "outcome": "bad"}},
            rs.STAGE_REPLY_SCHEMA,
        )
