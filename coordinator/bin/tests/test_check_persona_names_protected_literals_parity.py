"""Pin: the mirror identity gate's PROTECTED_LITERALS list agrees with the store.

The checker (`dist/mirror-native/agent-klabauter/.github/scripts/check-persona-names.py`)
cannot import `setup/percolate-hooks/percolate-store.yaml` directly -- it must run
standalone against a published mirror with no `agent-klabauter` sibling guaranteed
present -- so its `PROTECTED_LITERALS` tuple is a hand-carried copy of the store's
`base.protected_literals`. This test is the parity mechanism that stops the two from
silently drifting apart (the same role `_repo.py`'s `SKIP_DIR_NAMES` docstring names
for its own hand-agreeing list).
"""
from __future__ import annotations

import importlib.util
import pathlib

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
_CHECKER_PATH = (
    _REPO_ROOT / "dist" / "mirror-native" / "agent-klabauter" / ".github" / "scripts"
    / "check-persona-names.py"
)
_STORE_PATH = _REPO_ROOT / "setup" / "percolate-hooks" / "percolate-store.yaml"


def _load_checker_module():
    spec = importlib.util.spec_from_file_location("check_persona_names", _CHECKER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_protected_literals_match_the_store():
    checker = _load_checker_module()
    store = yaml.safe_load(_STORE_PATH.read_text(encoding="utf-8"))
    store_literals = store["base"]["protected_literals"]
    assert list(checker.PROTECTED_LITERALS) == list(store_literals), (
        "check-persona-names.py's PROTECTED_LITERALS has drifted from "
        "setup/percolate-hooks/percolate-store.yaml base.protected_literals -- "
        "update the hand-carried copy in the checker to match."
    )


def test_scrub_keeps_the_ue_rag_mandate():
    from coordinator_core.ops.dispatch_emit.ue_mandatory_belt import RAG_MANDATE
    from coordinator_core.percolate.protect import mask_protected_literals, restore_protected_literals

    store = yaml.safe_load(_STORE_PATH.read_text(encoding="utf-8"))
    masked, restore_map = mask_protected_literals(RAG_MANDATE, store["base"]["protected_literals"])
    scrubbed = masked.replace("project-rag", "example-retrieval-repo")
    assert scrubbed == masked
    assert restore_protected_literals(scrubbed, restore_map) == RAG_MANDATE


def test_scrub_keeps_every_example_retrieval_repo_line_a_session_reads():
    import ast
    import inspect

    from coordinator_core.hooks import example_retrieval_repo_detect
    from coordinator_core.percolate.protect import mask_protected_literals

    literals = yaml.safe_load(_STORE_PATH.read_text(encoding="utf-8"))["base"]["protected_literals"]
    tree = ast.parse(inspect.getsource(example_retrieval_repo_detect))
    docs = {id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef)) and ast.get_docstring(n) is not None}
    shown = [n.value for n in ast.walk(tree)
             if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs]
    name = "project-" + "rag"
    # A bare "project-rag" path part or executable name is protected in its quoted form.
    renamed = [s for s in shown if s != name and name in mask_protected_literals(s, literals)[0]]
    assert any(name in s for s in shown) and renamed == []
