"""`catalog_entry_split`: a run's image of a generated catalog holds HEAD plus its own ops only."""

from __future__ import annotations

import subprocess
import time

import pytest

from coordinator_core.contract import catalog_entry_split as ces
from coordinator_core.contract.emit_op_catalog import render_contracts
from coordinator_core.contract.landing_render import _REGISTRY_MAP

_KEYS = ("op-catalog.json", "mcp-tools.json", "op-catalog.md")
CONTRACT_SOURCE = "coordinator_core/contract/op_contract.py"


def op(name: str, doc: str = "doc", module: str = "", timeout: float = 30.0) -> dict:
    return {
        "name": name,
        "description": doc,
        "summary": doc,
        "op_class": "mutating",
        "timeout_s": timeout,
        "module": module or "coordinator_core.ops." + name.replace(".", "_"),
        "params_schema": {"type": "object", "properties": {"name": {"type": "string"}}},
    }


def files(*contracts: dict) -> dict:
    rendered = render_contracts(sorted(contracts, key=lambda c: c["name"]))
    return {path: rendered[key].encode("utf-8") for path, key in zip(ces.GENERATED, _KEYS)}


def src(name: str) -> str:
    return f"coordinator_core/ops/{name}.py"


class Evidence:
    def __init__(self, written=(), declared=(), claims=None, views=None, unnamed=()):
        self._written, self._declared = frozenset(written), frozenset(declared)
        self.claims, self.views, self.unnamed = claims or {}, views or {}, set(unnamed)

    def written(self):
        return self._written

    def declared(self):
        return self._declared

    def claimants(self, path):
        return tuple(self.claims.get(path, ()))

    def may_name(self, owner, path):
        return owner not in self.unnamed

    def own_view(self, path):
        return self.views.get(path)


def images(head: dict, tree: dict, evidence: Evidence) -> dict:
    return {p: ces.own_image(".", "run-a", p, head, tree, evidence=evidence) for p in ces.GENERATED}


def bytes_of(result: dict) -> dict:
    return {p: r["bytes"] for p, r in result.items()}


HEAD = files(op("a.changed"), op("b.removed"), op("c.moved"), op("d.peer"))
A_AFTER = (op("a.changed", "new a"), op("c.moved", module="coordinator_core.ops.elsewhere"), op("e.added"))
A_EVIDENCE = dict(written=[src("a_changed"), src("b_removed"), src("elsewhere"), src("e_added")])


@pytest.mark.parametrize("first", ["a", "b"])
def test_two_runs_compose_to_the_full_render_in_either_order(first) -> None:
    tree = files(*A_AFTER, op("d.peer", "new d"), op("f.peer"))
    runs = {
        "a": Evidence(**A_EVIDENCE, claims={src("d_peer"): ["run-b"], src("f_peer"): ["run-b"]}),
        "b": Evidence(
            written=[src("d_peer"), src("f_peer")],
            claims={src(n): ["run-a"] for n in ("a_changed", "b_removed", "elsewhere", "c_moved", "e_added")},
        ),
    }
    head = HEAD
    for name in (first, "b" if first == "a" else "a"):
        head = bytes_of(images(head, tree, runs[name]))
    assert head == tree


def test_changed_added_removed_and_moved_apply_in_all_three_files_and_peers_stay_out() -> None:
    tree = files(*A_AFTER, op("d.peer", "new d"), op("f.peer"))
    result = images(HEAD, tree, Evidence(**A_EVIDENCE, claims={src("d_peer"): ["run-b"], src("f_peer"): ["run-b"]}))
    assert bytes_of(result) == files(*A_AFTER, op("d.peer"))
    for got in result.values():
        assert [(e["op"], e["owner"]) for e in got["excluded"]] == [("d.peer", "run-b"), ("f.peer", "run-b")]
    assert ces.own_ops(".", "run-a", HEAD[ces.CATALOG], tree[ces.CATALOG], evidence=Evidence(**A_EVIDENCE)) == {
        "a.changed",
        "b.removed",
        "c.moved",
        "e.added",
    }


def test_a_declared_module_is_the_runs() -> None:
    tree = files(op("a.changed", "new"), op("b.removed"), op("c.moved"), op("d.peer"))
    assert bytes_of(images(HEAD, tree, Evidence(declared=[src("a_changed")]))) == tree


def test_an_entry_no_run_recorded_is_excluded_as_unknown() -> None:
    tree = files(op("a.changed", "new"), op("b.removed"), op("c.moved"), op("d.peer"))
    result = images(HEAD, tree, Evidence())
    assert bytes_of(result) == HEAD
    assert result[ces.CATALOG]["excluded"][0]["owner"] == "unknown"
    assert result[ces.CATALOG]["excluded"][0]["lines"]


def test_an_ended_run_that_holds_nothing_is_excluded_and_not_named() -> None:
    tree = files(op("a.changed", "new"), op("b.removed"), op("c.moved"), op("d.peer"))
    evidence = Evidence(written=[CONTRACT_SOURCE], claims={src("a_changed"): ["run-dead"]}, unnamed=["run-dead"])
    result = images(HEAD, tree, evidence)
    assert bytes_of(result) == HEAD
    assert result[ces.CATALOG]["excluded"][0]["owner"] == "unknown"


def test_a_run_that_changed_a_contract_source_owns_unclaimed_changes_only() -> None:
    tree = files(op("a.changed", timeout=5), op("b.removed", timeout=5), op("c.moved"), op("d.peer"), op("f.new"))
    evidence = Evidence(written=[CONTRACT_SOURCE], claims={src("b_removed"): ["run-b"]})
    assert bytes_of(images(HEAD, tree, evidence)) == files(
        op("a.changed", timeout=5), op("b.removed"), op("c.moved"), op("d.peer")
    )


@pytest.mark.parametrize("peer_wrote_map", [False, True])
def test_a_registry_map_only_removal_needs_to_be_the_only_map_writer(peer_wrote_map) -> None:
    tree = files(op("a.changed"), op("c.moved"), op("d.peer"))
    claims = {_REGISTRY_MAP: ["run-b"]} if peer_wrote_map else {}
    result = images(HEAD, tree, Evidence(written=[_REGISTRY_MAP], claims=claims))
    assert bytes_of(result) == (HEAD if peer_wrote_map else tree)


def test_one_module_changed_by_two_runs_is_judged_on_the_own_view() -> None:
    module, path = "coordinator_core.ops.shared", src("shared")
    ops = ("s.mine", "s.theirs", "s.both", "s.their_add", "s.my_add")
    head = files(*(op(n, "old", module) for n in ops[:3]))
    tree = files(
        op("s.mine", "mine", module),
        op("s.theirs", "theirs", module),
        op("s.both", "merged", module),
        op("s.their_add", "x", module),
        op("s.my_add", "added", module),
    )
    docs = {"s.mine": "mine", "s.theirs": "old", "s.both": "my half", "s.my_add": "added"}
    view = "".join(
        f'@register_op("{name}")\ndef h{i}(p):\n    """{doc}"""\n' for i, (name, doc) in enumerate(docs.items())
    )
    evidence = Evidence(written=[path], claims={path: ["run-b"]}, views={path: view.encode()})
    expected = files(
        op("s.mine", "mine", module),
        op("s.theirs", "old", module),
        op("s.both", "my half", module),
        op("s.my_add", "added", module),
    )
    assert bytes_of(images(head, tree, evidence)) == expected


@pytest.mark.parametrize("path", ces.GENERATED)
def test_head_in_another_layout_is_unsplittable(path) -> None:
    head = dict(HEAD)
    head[path] = b'{"ops": [], "tools": []}\n'
    with pytest.raises(ces.CatalogUnsplittable, match="emit_op_catalog --write"):
        ces.own_image(".", "run-a", path, head, HEAD, evidence=Evidence())


def test_a_tree_that_does_not_parse_is_unsplittable() -> None:
    tree = dict(HEAD)
    tree[ces.CATALOG] = HEAD[ces.CATALOG].replace(b'"doc"', b"<<<<<<<", 1)
    with pytest.raises(ces.CatalogUnsplittable):
        ces.own_image(".", "run-a", ces.MCP, HEAD, tree, evidence=Evidence())


def test_claim_records_name_only_runs_that_wrote_the_path(tmp_path) -> None:
    prints = tmp_path / "state" / "warp" / "run-p" / "write_prints.json"
    journal = tmp_path / "state" / "warp" / "run-j" / "own-edits.jsonl"
    for f in (prints, journal):
        f.parent.mkdir(parents=True)
    prints.write_text('{"a/b.py": "0"}')
    journal.write_text('{"path": "c.py", "new": "a/b.py"}\n')
    found = {rid: ces._record_names_path(p, j, "a/b.py") for rid, p, j in ces._claim_records(tmp_path)}
    assert found == {"run-p": True, "run-j": False}


def test_a_700_op_catalog_splits_for_all_three_paths_under_budget_without_spawn(monkeypatch) -> None:
    def refuse(*a, **k):
        raise AssertionError("spawned")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    base = [op(f"ns.op{i:03d}", "word " * 250) for i in range(700)]
    head = files(*base)
    tree = files(*(op(base[0]["name"], "new"), *base[1:]))
    ces._split_json.cache_clear()
    ces._split_doc.cache_clear()
    ces._check_parses.cache_clear()
    started = time.process_time()
    result = images(head, tree, Evidence(written=[src("ns_op000")]))
    assert time.process_time() - started < 0.5
    assert bytes_of(result) == tree
