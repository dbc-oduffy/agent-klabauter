"""Names a box resolves at run time survive the publish name-scrub.

Each file is rendered with the publish transform and the name is read from the rendered text.
Inside a published copy there is no publish store, so the imported values are checked instead.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_STORE_PATH = _ROOT / "setup" / "percolate-hooks" / "percolate-store.yaml"
_PUBLISHED_COPY = not _STORE_PATH.is_file()
_PLACEHOLDERS = ("example_retrieval_repo", "example-retrieval-repo")

if not _PUBLISHED_COPY:
    # invariant: imported at collection so the server needles resolve outside the isolated settings home.
    # By name, because the publish refuses a file that imports what it does not publish.
    wire_literals = importlib.import_module("coordinator_core.percolate.wire_literals")
    load_store = importlib.import_module("coordinator_core.percolate.store").load_store
    ratchet = importlib.import_module("coordinator_core.percolate.tests.test_published_wire_literals_ratchet")

_needs_store = pytest.mark.skipif(_PUBLISHED_COPY, reason="no publish store in a published copy")

_CONSTANTS = (
    ("coordinator_core/backlog/rag_reads.py", "READ_CONTRACT_MODULE"),
    ("coordinator_core/install/provisioned_interpreter.py", "_INSTALLER_REL"),
    ("coordinator_core/bash_guards/_heavy_command_class.py", "_RAG_CLI_BASES"),
    ("coordinator_core/host_hooks/ue_route.py", "REQUIRED_TOOLS"),
    ("coordinator_core/ops/dispatch_emit/ue_engine_facts.py", "CLAUSE"),
    ("coordinator_core/ops/dispatch_emit/ue_engine_facts.py", "_ADDON_MODULE"),
    ("coordinator_core/tenant_priority.py", "SERVE_LINEAGE_MARKERS"),
    ("coordinator_core/tenant_priority.py", "PRIME_TENANT_KEY"),
    ("coordinator_core/ops/dispatch_emit/rag_use.py", "GATED_ROLES_RELPATH"),
    ("coordinator_core/ops/dispatch_emit/rag_use.py", "_INSTALLED_ROLES_RELPATH"),
    ("coordinator_core/ops/dispatch_emit/run_rag_use_op.py", "_OUTAGE_RE"),
    ("coordinator_core/roadmap/prep_gate.py", "FLEET_REPOS"),
    ("coordinator_core/ops/fleet/consumer_corpus_preflight.py", "FLEET_REPO_KEYS"),
    ("coordinator_core/rulings/challenge.py", "_REPO_NAME_RE"),
    ("scripts/cloud_setup.py", "RETRIEVAL_REPO_SLUG"),
)

_USE_SITES = (
    ("coordinator/bin/publish-repo-bundle-at-ceremony.py", 'shutil.which("project-rag-cli")'),
    ("coordinator/bin/scip-rebuild-at-ceremony.py", 'shutil.which("project-rag-cli")'),
    ("coordinator_core/host_hooks/ue_route.py", '"project-rag-ue-addon"'),
    ("coordinator/bin/claude-ue-bootstrap.py", '"project-rag@project-rag"'),
    ("coordinator/bin/claude-ue-bootstrap.py", '"project-rag-ue-addon@project-rag-ue-addon"'),
    ("coordinator_core/codex_runner/workflow.py", '"MCPTool(project-rag__*)"'),
    ("coordinator_core/install/host_install_agy.py", 'env.get("PROJECT_RAG_HTTP_HOST")'),
    ("coordinator_core/install/host_install_agy.py", 'env.get("PROJECT_RAG_HTTP_PORT")'),
    ("coordinator_core/install/host_install_codex.py", 'env.get("PROJECT_RAG_HTTP_HOST")'),
    ("coordinator_core/install/host_install_codex.py", 'env.get("PROJECT_RAG_HTTP_PORT")'),
    ("coordinator_core/install/host_install_mistral.py", 'env.get("PROJECT_RAG_HTTP_HOST")'),
    ("coordinator_core/install/host_install_mistral.py", 'env.get("PROJECT_RAG_HTTP_PORT")'),
    ("coordinator_core/ops/probe_cwd_example_retrieval_repo_relevance.py", '"project-rag-ue-addon", "data"'),
)

_SCRIPTS = (
    "scripts/cloud_setup.py",
    "scripts/rag_ue_retrieval_install.py",
    "scripts/rag_work_target_index.py",
    "scripts/rag_fleet_register.py",
)

# Log file names and operator-facing prose: nothing resolves them.
_PROSE = (
    "-cloud-install.log",
    "-cloud-install-output.log",
    " repo bundle",
    "resolver cannot use",
    "Every listed repo is a work target",
    "[rag_work_target_index] nothing to do",
)


@pytest.fixture(scope="module")
def store():
    return load_store(_STORE_PATH)


@pytest.fixture
def render(store, tmp_path, monkeypatch):
    monkeypatch.setattr(wire_literals, "_server_needles", lambda: ratchet._REAL_SERVER_NEEDLES)

    def _render(rel_path: str) -> str:
        source = (_ROOT / rel_path).read_text(encoding="utf-8")
        return ratchet._run_transform(store, tmp_path, rel_path, source)

    return _render


def _assignments(tree: ast.Module) -> dict[str, ast.expr]:
    found: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            found.update({t.id: node.value for t in node.targets if isinstance(t, ast.Name)})
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            found[node.target.id] = node.value
    return found


def _constant_strings(source: str, name: str) -> list[str]:
    """Every string that builds module-level `name`, following references to other module constants."""
    assigns = _assignments(ast.parse(source))
    assert name in assigns, f"no module-level {name}"
    pending, seen, strings = [assigns[name]], {name}, []
    while pending:
        for node in ast.walk(pending.pop()):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                strings.append(node.value)
            elif isinstance(node, ast.Name) and node.id in assigns and node.id not in seen:
                seen.add(node.id)
                pending.append(assigns[node.id])
    return strings


def _scrubbed(strings) -> list[str]:
    return [s for s in strings if any(p in s for p in _PLACEHOLDERS)]


@_needs_store
@pytest.mark.parametrize(("rel_path", "name"), _CONSTANTS)
def test_a_rendered_constant_keeps_the_retrieval_name(render, rel_path, name):
    strings = _constant_strings(render(rel_path), name)

    assert strings
    assert not _scrubbed(strings), f"{rel_path}:{name} publishes a placeholder"


@_needs_store
@pytest.mark.parametrize(("rel_path", "literal"), _USE_SITES)
def test_a_rendered_use_site_keeps_the_retrieval_name(render, rel_path, literal):
    assert literal in (_ROOT / rel_path).read_text(encoding="utf-8")
    assert literal in render(rel_path)


@_needs_store
def test_a_rendered_index_plan_keeps_the_module_prefix(render):
    tree = ast.parse(render("coordinator_core/install/rag_fleet_registration.py"))
    values = [
        value
        for node in ast.walk(tree) if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values)
        if isinstance(key, ast.Constant) and key.value == "module_prefix"
    ]

    assert values
    assert not _scrubbed(ast.literal_eval(v) for v in values)


@_needs_store
@pytest.mark.parametrize("rel_path", _SCRIPTS)
def test_a_rendered_cloud_script_names_no_placeholder_outside_prose(render, rel_path):
    out = render(rel_path)
    imports = [ast.unparse(n) for n in ast.walk(ast.parse(out)) if isinstance(n, (ast.Import, ast.ImportFrom))]
    strings = [s for s in ratchet._runtime_strings(out) if not any(p in s for p in _PROSE)]

    assert not _scrubbed(imports + strings)


@_needs_store
def test_the_rendered_addon_opt_in_is_imported_by_its_kept_name(render):
    out = render("coordinator_core/ops/dispatch_emit/ue_engine_facts.py")

    assert "from project_rag_ue_addon.tooling_opt_in import ue_tooling_enabled" in out


def _tool(filename: str):
    spec = importlib.util.spec_from_file_location(filename.replace("-", "_").replace(".", "_"), _ROOT / "coordinator" / "bin" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(not _PUBLISHED_COPY, reason="the rendered-text tests cover a source checkout")
def test_an_imported_name_never_carries_the_placeholder():
    modules = {
        "coordinator_core/backlog/rag_reads.py": "coordinator_core.backlog.rag_reads",
        "coordinator_core/install/provisioned_interpreter.py": "coordinator_core.install.provisioned_interpreter",
        "coordinator_core/bash_guards/_heavy_command_class.py": "coordinator_core.bash_guards._heavy_command_class",
        "coordinator_core/host_hooks/ue_route.py": "coordinator_core.host_hooks.ue_route",
        "coordinator_core/ops/dispatch_emit/ue_engine_facts.py": "coordinator_core.ops.dispatch_emit.ue_engine_facts",
        "coordinator_core/tenant_priority.py": "coordinator_core.tenant_priority",
        "coordinator_core/ops/dispatch_emit/rag_use.py": "coordinator_core.ops.dispatch_emit.rag_use",
        "coordinator_core/ops/dispatch_emit/run_rag_use_op.py": "coordinator_core.ops.dispatch_emit.run_rag_use_op",
        "coordinator_core/roadmap/prep_gate.py": "coordinator_core.roadmap.prep_gate",
        "coordinator_core/ops/fleet/consumer_corpus_preflight.py": "coordinator_core.ops.fleet.consumer_corpus_preflight",
        "coordinator_core/rulings/challenge.py": "coordinator_core.rulings.challenge",
    }
    values = [
        str(getattr(importlib.import_module(modules[rel]), name))
        for rel, name in _CONSTANTS if rel in modules
    ]
    for filename in ("publish-repo-bundle-at-ceremony.py", "scip-rebuild-at-ceremony.py"):
        assert 'shutil.which("project' + '-rag-cli")' in Path(_tool(filename).__file__).read_text(encoding="utf-8")

    assert not _scrubbed(values)
