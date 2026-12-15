"""Function-level tests for the static registration-quad oracle, over in-memory sources."""

from __future__ import annotations

from coordinator_core.authz import registration_quad_static as rqs
from coordinator_core.authz.registration_quad_static import registration_violations
import pytest

CLS = "coordinator_core/authz/classification.py"
SCOPE = "coordinator_core/op_scopes.py"
MAP = "coordinator_core/ops/_registry_map.py"
EAGER = "coordinator_core/ops/__init__.py"
LEDGER = "coordinator_core/authz/registration_quad.py"
OPFILE = "coordinator_core/ops/x/ops.py"


def _tree(ops_complete=(), debt=(), incomplete=None) -> dict[str, bytes]:
    cls = ",\n".join(f'    "{k}": 1' for k in ops_complete)
    scope = ",\n".join(f'    "{k}": "s"' for k in ops_complete)
    mp = ",\n".join(f'    "{k}": "pkg.mod"' for k in ops_complete)
    inc = ",\n".join(f'    "{k}": {tuple(v)!r}' for k, v in (incomplete or {}).items())
    debt_lit = "frozenset({" + ", ".join(f'"{d}"' for d in debt) + "})" if debt else "frozenset()"
    return {
        CLS: f"import types\nOP_CLASSIFICATION: types.MappingProxyType[str, int] = types.MappingProxyType({{\n{cls}\n}})\n".encode(),
        SCOPE: f"_OP_KEY_SCOPE: dict = {{\n{scope}\n}}\n".encode(),
        MAP: f"OP_MODULE_MAP: dict = {{\n{mp}\n}}\n".encode(),
        EAGER: b'_EAGER_OP_MODULES = [\n    ("pkg.mod", "note"),\n]\n',
        LEDGER: (
            f"_KNOWN_UNCLASSIFIED_OPS_DEBT = {debt_lit}\n"
            f"_KNOWN_INCOMPLETE_REGISTRATIONS = {{\n{inc}\n}}\n"
        ).encode(),
    }


def _reader(files: dict[str, bytes]):
    return files.get


def _with_op(files: dict[str, bytes], key: str) -> dict[str, bytes]:
    out = dict(files)
    out[OPFILE] = f'@register_op("{key}")\ndef h(): ...\n'.encode()
    return out


def test_r1_new_op_without_table_entries_refuses() -> None:
    files = _with_op(_tree(), "x.y")
    v = registration_violations(_reader(files), [OPFILE])
    assert v.outcome == "refuse"
    assert [q.op_key for q in v.violations] == ["x.y"]
    assert "x.y" in v.reason and CLS in v.reason


def test_r2_table_edits_left_out_of_paths_refuses() -> None:
    stale_head = _tree()
    files = _with_op(stale_head, "x.y")
    v = registration_violations(_reader(files), [OPFILE])
    assert v.outcome == "refuse"
    assert v.violations[0].surfaces_missing == (
        "OP_CLASSIFICATION",
        "_OP_KEY_SCOPE",
        "OP_MODULE_MAP",
    )


def test_r5_broken_surface_refuses_fail_closed() -> None:
    files = _with_op(_tree(("x.y",)), "x.y")
    files[SCOPE] = b"_OP_KEY_SCOPE = {"
    v = registration_violations(_reader(files), [OPFILE, SCOPE])
    assert v.outcome == "refuse"
    assert SCOPE in v.reason


def test_non_literal_surface_refuses() -> None:
    files = _with_op(_tree(("x.y",)), "x.y")
    files[MAP] = b"OP_MODULE_MAP = build()\n"
    assert registration_violations(_reader(files), [OPFILE]).outcome == "refuse"


def test_name_bound_twice_refuses() -> None:
    files = _with_op(_tree(("x.y",)), "x.y")
    files[SCOPE] = files[SCOPE] + files[SCOPE]
    v = registration_violations(_reader(files), [OPFILE])
    assert v.outcome == "refuse" and "more than once" in v.reason


def test_partially_present_surfaces_refuse() -> None:
    files = _with_op(_tree(("x.y",)), "x.y")
    del files[EAGER]
    v = registration_violations(_reader(files), [OPFILE])
    assert v.outcome == "refuse" and EAGER in v.reason


def test_p1_complete_op_passes() -> None:
    files = _with_op(_tree(("x.y",)), "x.y")
    v = registration_violations(_reader(files), [OPFILE])
    assert v.outcome == "pass" and v.violations == ()


def test_p2_no_coordinator_core_skips() -> None:
    files = {"tools/x.py": b'@register_op("x.y")\n'}
    assert registration_violations(_reader(files), ["tools/x.py"]).outcome == "skip"


def test_no_surfaces_in_tree_skips() -> None:
    files = {OPFILE: b'@register_op("x.y")\ndef h(): ...\n'}
    assert registration_violations(_reader(files), [OPFILE]).outcome == "skip"


def test_no_keys_and_no_surface_path_skips_without_reading_surfaces() -> None:
    seen: list[str] = []

    def read(p):
        seen.append(p)
        return b"x = 1\n"

    assert registration_violations(read, ["coordinator_core/util.py"]).outcome == "skip"
    assert seen == ["coordinator_core/util.py"]


def test_p3_baselined_op_restaged_passes() -> None:
    files = _with_op(_tree(debt=("x.y",)), "x.y")
    files[SCOPE] = _tree(("x.y",))[SCOPE]
    files[MAP] = _tree(("x.y",))[MAP]
    assert registration_violations(_reader(files), [OPFILE]).outcome == "pass"


def test_baseline_forgives_only_recorded_surface() -> None:
    files = _tree(incomplete={"x.y": ("OP_MODULE_MAP",)})
    files[CLS] = _tree(("x.y",))[CLS]
    files = _with_op(files, "x.y")
    v = registration_violations(_reader(files), [OPFILE])
    assert v.outcome == "refuse"
    assert v.violations[0].surfaces_missing == ("_OP_KEY_SCOPE",)


def test_surface_edit_without_register_op_key_passes() -> None:
    files = _tree(("a.b",))
    assert registration_violations(_reader(files), [CLS]).outcome == "pass"


def test_backslash_paths_are_normalised() -> None:
    files = _with_op(_tree(("x.y",)), "x.y")
    assert registration_violations(_reader(files), [OPFILE.replace("/", "\\")]).outcome == "pass"


def test_module_not_in_eager_list_refuses() -> None:
    files = _with_op(_tree(("x.y",)), "x.y")
    files[EAGER] = b'_EAGER_OP_MODULES = [("other.mod", "n")]\n'
    v = registration_violations(_reader(files), [OPFILE])
    assert v.violations[0].surfaces_missing == ("_EAGER_OP_MODULES",)


def test_verdict_ignores_importing_packages_own_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    import coordinator_core.authz.classification as live

    files = _with_op(_tree(("x.y",)), "x.y")
    before = registration_violations(_reader(files), [OPFILE])
    monkeypatch.setattr(live, "OP_CLASSIFICATION", {})
    assert registration_violations(_reader(files), [OPFILE]) == before
    assert before.outcome == "pass"


def test_module_spawns_nothing() -> None:
    import ast

    tree = ast.parse(open(rqs.__file__, encoding="utf-8").read())
    imported = {
        a.name.split(".")[0]
        for n in ast.walk(tree)
        if isinstance(n, ast.Import)
        for a in n.names
    } | {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert "subprocess" not in imported


def test_docstring_placeholder_is_not_an_op_key() -> None:
    from coordinator_core.bash_guards.commit_tripwires import _REGISTER_OP_KEY_RE

    assert _REGISTER_OP_KEY_RE.match('@register_op("...") async def _handler(params)') is None
    assert _REGISTER_OP_KEY_RE.match('@register_op("ping")').group(1) == "ping"
    assert _REGISTER_OP_KEY_RE.match('@register_op("distill.scope")').group(1) == "distill.scope"


_CONTRACT_PATH = "coordinator_core/ops/x/contract.py"
_CONSTANT_SHAPES = {
    "imported_constant": (
        "from coordinator_core.ops.x.contract import OP_X\n\n@register_op(OP_X)\ndef h(): ...\n"
    ),
    "module_attribute": (
        "from coordinator_core.ops.x import contract\n\n@register_op(contract.OP_X)\ndef h(): ...\n"
    ),
    "local_constant": 'OP_X = "a.b"\n\n@register_op(OP_X, params_schema={})\ndef h(): ...\n',
    "alias_of_module_attribute": (
        "from coordinator_core.ops.x import contract\nOP_NAME = contract.OP_X\n\n"
        "@register_op(OP_NAME)\ndef h(): ...\n"
    ),
    "literal_with_kwargs":'@register_op("a.b", params_schema={})\nasync def h(): ...\n',
}


def _shape_tree(shape: str, mapped: bool) -> dict[str, bytes]:
    files = _tree(("a.b",)) if mapped else _tree()
    files[OPFILE] = _CONSTANT_SHAPES[shape].encode()
    files[_CONTRACT_PATH] = b'OP_X = "a.b"\n'
    return files


@pytest.mark.parametrize("shape", sorted(_CONSTANT_SHAPES))
def test_constant_op_name_without_map_row_refuses(shape: str) -> None:
    v = registration_violations(_reader(_shape_tree(shape, mapped=False)), [OPFILE])
    assert v.outcome == "refuse"
    assert [q.op_key for q in v.violations] == ["a.b"]


@pytest.mark.parametrize("shape", sorted(_CONSTANT_SHAPES))
def test_constant_op_name_with_map_row_passes(shape: str) -> None:
    v = registration_violations(_reader(_shape_tree(shape, mapped=True)), [OPFILE])
    assert v.outcome == "pass"


def test_unresolvable_op_name_refuses_naming_it() -> None:
    files = _tree(("a.b",))
    files[OPFILE] = b"@register_op(make_name())\ndef h(): ...\n"
    v = registration_violations(_reader(files), [OPFILE])
    assert v.outcome == "refuse"
    assert "make_name()" in v.reason and OPFILE in v.reason


def test_imported_constant_from_absent_module_refuses() -> None:
    files = _shape_tree("imported_constant", mapped=True)
    del files[_CONTRACT_PATH]
    v = registration_violations(_reader(files), [OPFILE])
    assert v.outcome == "refuse"
    assert "OP_X" in v.reason


def test_register_op_inside_docstring_is_not_a_key() -> None:
    files = _tree()
    files[OPFILE] = b'"""fires @register_op(OP_GHOST)"""\n'
    assert registration_violations(_reader(files), [OPFILE]).outcome == "skip"


CATALOG = "coordinator_core/contract/op-catalog.json"
MCP = "coordinator_core/contract/mcp-tools.json"
PKG_MOD = "pkg/mod.py"


def _registry_tree(**extra) -> dict[str, bytes]:
    files = _tree(("x.y",))
    files[PKG_MOD] = b"X = 1\n"
    files[CATALOG] = b'{"ops": [{"name": "x.y", "module": "pkg.mod"}]}'
    files[MCP] = b'{"tools": [{"name": "x__y"}]}'
    files.update(extra)
    return files


def test_registry_module_absences_pass_when_modules_present() -> None:
    assert rqs.registry_module_absences(_reader(_registry_tree())) == []


def test_registry_module_absences_package_init_counts() -> None:
    files = _registry_tree()
    del files[PKG_MOD]
    files["pkg/mod/__init__.py"] = b""
    assert rqs.registry_module_absences(_reader(files)) == []


def test_untracked_registered_module_refuses() -> None:
    files = _registry_tree()
    del files[PKG_MOD]
    assert rqs.registry_module_absences(_reader(files)) == ["pkg.mod"]


def test_unparseable_registered_module_is_reported() -> None:
    files = _registry_tree(**{PKG_MOD: b"def (:\n"})
    assert rqs.registry_module_absences(_reader(files), [PKG_MOD]) == ["pkg.mod: does not parse"]
    assert rqs.registry_module_absences(_reader(files)) == []


def test_catalog_key_without_module_map_entry_is_reported() -> None:
    files = _registry_tree(**{CATALOG: b'{"ops": [{"name": "x.y"}, {"name": "q.r"}]}'})
    assert rqs.registry_module_absences(_reader(files)) == ["q.r: no OP_MODULE_MAP entry"]


def test_mcp_tool_name_maps_back_to_op_key() -> None:
    files = _registry_tree(**{MCP: b'{"tools": [{"name": "q__r"}]}'})
    assert rqs.registry_module_absences(_reader(files)) == ["q.r: no OP_MODULE_MAP entry"]


def test_registry_module_absences_defer_to_quad_on_broken_surface() -> None:
    files = _registry_tree()
    files[MAP] = b"OP_MODULE_MAP = build()\n"
    assert rqs.registry_module_absences(_reader(files)) == []


def test_unparseable_contract_json_is_reported() -> None:
    files = _registry_tree(**{CATALOG: b"{not json"})
    assert rqs.registry_module_absences(_reader(files)) == [f"{CATALOG}: does not parse"]
