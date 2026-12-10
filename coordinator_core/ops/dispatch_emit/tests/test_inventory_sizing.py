"""inventory_plan_sizings binds each plan to its own sizing_object and refuses a missing or cross-plan one."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.inventory_sizing import inventory_plan_sizings


def _plan(root, rel, fm_lines):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\n" + "\n".join(fm_lines) + "\n---\n\n# Plan\n", encoding="utf-8")


def _sizing(root, rel, plan=None):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["schema: sizing-object"] + ([f'plan: "{plan}"'] if plan else [])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _two_plans(root):
    _plan(root, "docs/plans/a.md", ["title: A", "sizing_object: state/sizings/a.yaml"])
    _plan(root, "docs/plans/b.md", ["title: B", 'sizing_object: "state/sizings/b.yaml"'])
    _sizing(root, "state/sizings/a.yaml", "docs/plans/a.md")
    _sizing(root, "state/sizings/b.yaml", "docs/plans/b.md")


def test_two_plans_map_to_their_own_sizings(tmp_path):
    _two_plans(tmp_path)
    got = inventory_plan_sizings(tmp_path, ["docs/plans/a.md", "docs/plans/b.md", "docs/plans/a.md"])
    assert got == {
        "docs/plans/a.md": "state/sizings/a.yaml",
        "docs/plans/b.md": "state/sizings/b.yaml",
    }


def test_record_without_plan_field_is_accepted(tmp_path):
    _plan(tmp_path, "docs/plans/a.md", ["sizing_object: state/sizings/a.yaml"])
    _sizing(tmp_path, "state/sizings/a.yaml")
    assert inventory_plan_sizings(tmp_path, ["docs/plans/a.md"]) == {"docs/plans/a.md": "state/sizings/a.yaml"}


@pytest.mark.parametrize("fm", [["title: C"], ["title: C", "sizing_object: null"], ["title: C", "sizing_object:"]])
def test_plan_without_sizing_is_refused_naming_it(tmp_path, fm):
    _two_plans(tmp_path)
    _plan(tmp_path, "docs/plans/c.md", fm)
    with pytest.raises(ValueError) as exc:
        inventory_plan_sizings(tmp_path, ["docs/plans/a.md", "docs/plans/c.md"])
    msg = str(exc.value)
    assert msg == "emit refused: inventory plan(s) without sizing_object: docs/plans/c.md"
    assert "docs/plans/a.md" not in msg


def test_every_missing_plan_is_named_and_unreadable_counts_as_missing(tmp_path):
    _plan(tmp_path, "docs/plans/c.md", ["title: C"])
    with pytest.raises(ValueError, match=r"docs/plans/c\.md, docs/plans/gone\.md"):
        inventory_plan_sizings(tmp_path, ["docs/plans/c.md", "docs/plans/gone.md"])


def test_windows_shaped_path_normalises_to_posix_key(tmp_path):
    _two_plans(tmp_path)
    assert inventory_plan_sizings(tmp_path, ["docs\\plans\\a.md"]) == {"docs/plans/a.md": "state/sizings/a.yaml"}
    _plan(tmp_path, "docs/plans/c.md", ["title: C"])
    with pytest.raises(ValueError, match=r"docs/plans/c\.md"):
        inventory_plan_sizings(tmp_path, ["docs\\plans\\c.md"])


def test_sizing_record_absent_on_disk_is_refused_naming_plan(tmp_path):
    _two_plans(tmp_path)
    (tmp_path / "state/sizings/b.yaml").unlink()
    with pytest.raises(ValueError) as exc:
        inventory_plan_sizings(tmp_path, ["docs/plans/a.md", "docs/plans/b.md"])
    assert "docs/plans/b.md" in str(exc.value)
    assert "state/sizings/b.yaml" in str(exc.value)
    assert "docs/plans/a.md" not in str(exc.value)


def test_record_naming_another_plan_is_refused(tmp_path):
    _two_plans(tmp_path)
    _sizing(tmp_path, "state/sizings/b.yaml", "docs/plans/a.md")
    with pytest.raises(ValueError) as exc:
        inventory_plan_sizings(tmp_path, ["docs/plans/a.md", "docs/plans/b.md"])
    msg = str(exc.value)
    assert "docs/plans/b.md" in msg and "belongs to plan docs/plans/a.md" in msg


def test_shared_sizing_path_names_both_plans(tmp_path):
    _two_plans(tmp_path)
    _plan(tmp_path, "docs/plans/b.md", ["title: B", "sizing_object: state/sizings/a.yaml"])
    with pytest.raises(ValueError) as exc:
        inventory_plan_sizings(tmp_path, ["docs/plans/a.md", "docs/plans/b.md"])
    msg = str(exc.value)
    assert "docs/plans/a.md" in msg and "docs/plans/b.md" in msg and "share sizing_object" in msg


def test_all_offenders_in_one_error(tmp_path):
    _two_plans(tmp_path)
    _plan(tmp_path, "docs/plans/c.md", ["title: C"])
    _sizing(tmp_path, "state/sizings/b.yaml", "docs/plans/a.md")
    with pytest.raises(ValueError) as exc:
        inventory_plan_sizings(tmp_path, ["docs/plans/a.md", "docs/plans/b.md", "docs/plans/c.md"])
    msg = str(exc.value)
    assert "docs/plans/c.md" in msg and "docs/plans/b.md" in msg


_OWNER = "warp-owner-run"
_CARRY = "defer-0123456789ab"
_OPAQUE = {
    "provider_identities": [{"plugin": "alpha-plug", "agent_type": "alpha-plug:scout"}, {"plugin": "beta-plug", "agent_type": "beta-plug:scout"}],
    "receipt_bytes": "e30=",
    "claims": {"plans": ["docs/plans/a.md", "docs/plans/b.md"]},
    "approval_scope": ["docs/plans/a.md"],
}


def _carried_inventory_emit(tmp_path, monkeypatch):
    """A bound carry for an inventory emit, and the `dispatch.emit` body replaced by a recorder."""
    from coordinator_core.ops.dispatch_emit import op

    (tmp_path / "state" / "warp" / _OWNER).mkdir(parents=True)
    inventory = (tmp_path / "inv.md").as_posix()
    bound = {"target_root": tmp_path.as_posix(), "launcher_child": True, "inventory_path": inventory}
    op._bind_chain_carry(bound, {"run_id": _OWNER, "fire_args": {"repoRoot": tmp_path.as_posix()}}, _CARRY)
    reached: list[dict] = []
    monkeypatch.setattr(op, "_dispatch_emit_body", lambda params, *a, **k: reached.append(params) or {"ok": True, "run_id": "r"})
    return op, {"target_root": tmp_path.as_posix(), "inventory_path": inventory}, reached


def test_inventory_emit_continues_only_under_its_own_bound_carry(tmp_path, monkeypatch):
    op, params, reached = _carried_inventory_emit(tmp_path, monkeypatch)
    reply = op._dispatch_emit({**params, "_chain_carry": {"id": _CARRY, "owner": _OWNER}})
    assert reply == {"ok": True, "run_id": "r"}
    assert [r["inventory_path"] for r in reached] == [params["inventory_path"]]
    assert reached[0]["launcher_child"] is True


@pytest.mark.parametrize(
    "ref",
    [
        {"id": _CARRY, "owner": "another-run"},
        {"id": "defer-ffffffffffff", "owner": _OWNER},
        {"id": "../untrusted", "owner": _OWNER},
        {"id": _CARRY, "owner": _OWNER, "run_json_parent": "unrelated-run"},
    ],
)
def test_reemit_with_a_mismatched_prior_fire_carrier_is_refused_before_any_row_starts(tmp_path, monkeypatch, ref):
    op, params, reached = _carried_inventory_emit(tmp_path, monkeypatch)
    reply = op._dispatch_emit({**params, "_chain_carry": ref})
    assert "chain carry" in reply["error"]
    assert reached == []
    assert not (tmp_path / "scratch").exists()


def test_reemit_writes_the_deferred_script_with_every_param_and_a_receipt_of_its_bytes(tmp_path, monkeypatch):
    import json

    from coordinator_core.ops.dispatch_emit import reemit

    emit_params = {"inventory_path": (tmp_path / "inv.md").as_posix(), "target_root": tmp_path.as_posix(), **_OPAQUE}
    reply = reemit._handler({"params": emit_params}, tmp_path / ".git")
    assert reply["ok"] is True, reply
    script = tmp_path / reply["script_path"]
    spills = sorted((tmp_path / "scratch" / "warp").glob("defer-params-*.headless.json"))
    assert len(spills) == 1
    carried = json.loads(spills[0].read_text(encoding="utf-8"))
    assert {k: carried[k] for k in emit_params} == emit_params
    assert carried["_bind_chain_carry"] == script.name.removesuffix(".workflow.mjs")
    receipt = json.loads(script.with_name(script.name + ".emitted.json").read_text(encoding="utf-8"))
    import hashlib

    assert hashlib.sha256(script.read_bytes()).hexdigest() in json.dumps(receipt)
