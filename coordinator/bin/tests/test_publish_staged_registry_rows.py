"""A staged post_rsync through publish.py, the real store and the agent-klabauter row.

Run: python -m pytest coordinator/bin/tests/test_publish_staged_registry_rows.py -q
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import sys
from pathlib import Path

import pytest

_BIN_DIR = Path(__file__).resolve().parent.parent
_TARGET = "agent-klabauter"


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_staged_registry_rows_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()
publish._bootstrap_engine()


@pytest.fixture(autouse=True)
def _mirror_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The target row names its mirror and its own repo key, which a box that never publishes has not set."""
    row = _TARGET.replace("-", "_")
    monkeypatch.setenv(f"MACHINE_LOCAL_PUBLISH_MIRRORS_{row.upper()}_PATH", str(tmp_path / "mirror"))
    monkeypatch.setenv("COORDINATOR_CODENAME_REGISTRY_KEYS", f"repos.{row}")
    # The staged sources are this tree's, so the store must be this tree's too, not the committed one.
    monkeypatch.setattr(publish, "_committed_setup_file", lambda path: None)


def _registering(op: str) -> str:
    return f'from coordinator_core.ipc import register_op\n\n\n@register_op("{op}")\ndef h(p):\n    return p\n'


def _map(*rows: "tuple[str, str]") -> str:
    body = "".join(f'    "{op}": "coordinator_core.{module}",\n' for op, module in rows)
    return f"OP_MODULE_MAP = {{\n{body}}}\n"


def _write(root: Path, rel: str, text: str) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text, encoding="utf-8")


def _dispatch(
    tmp_path: Path, rows: "tuple[tuple[str, str], ...]", removed_rels: "frozenset[str] | None" = None
) -> str:
    root, _rung = publish._resolve_percolate_root_and_rung(override=None)
    store_path = publish.locate_percolate_store(root / "setup")
    from coordinator_core.percolate.store import load_store

    ctx = publish.PercolateEngineContext(
        engine_agent_klabauter=publish._import_agent_klabauter_percolate(), store=load_store(store_path), accepts_written_paths=True
    )
    row = next(
        parsed
        for parsed in (
            publish.parse_target_row(r)
            for r in publish._load_rows(root / "setup", target_filter="", err=io.StringIO())
        )
        if parsed.name == _TARGET
    )
    stage, dest = tmp_path / "stage", tmp_path / "dest"
    _write(stage, "ops/_registry_map.py", _map(*rows))
    _write(dest, "ops/__init__.py", "_EAGER_OP_MODULES = []\n")
    _write(dest, "ops/project_rag_detect.py", _registering("hooks.project_rag_detect"))
    _write(dest, "ops/kept.py", _registering("ops.kept"))
    staged = publish.ResolvedTarget(
        name=row.name, mode=row.mode, source_dir=row.source_dir, dest_dir=stage,
        native_slugs=row.native_slugs, allowlist=row.allowlist, source_map=row.source_map,
    )
    with contextlib.redirect_stdout(io.StringIO()):
        publish.dispatch_percolate_post_rsync(
            ctx, store_path, staged, stage, scope="staged", liveness_root=dest, removed_rels=removed_rels
        )
    return (stage / "ops" / "_registry_map.py").read_text(encoding="utf-8")


_HOOK = ("hooks.project_rag_detect", "ops.project_rag_detect")
_KEPT = ("ops.kept", "ops.kept")
_PERCOLATE = ("percolate.run", "ops.percolate_run")


def test_staged_map_keeps_the_renamed_hook_row_and_loses_the_percolate_rows(tmp_path: Path) -> None:
    published = _dispatch(tmp_path, (_HOOK, _KEPT, _PERCOLATE))

    assert '"hooks.project_rag_detect"' in published
    assert '"ops.kept"' in published
    assert "percolate" not in published


def test_a_shipped_op_without_its_map_row_raises_naming_it(tmp_path: Path) -> None:
    with pytest.raises(publish.EngineUnavailableError, match=r"ops\.kept"):
        _dispatch(tmp_path, (_HOOK,))


def test_an_op_whose_module_this_round_removes_needs_no_map_row(tmp_path: Path) -> None:
    published = _dispatch(tmp_path, (_HOOK,), removed_rels=frozenset({"ops/kept.py"}))

    assert '"hooks.project_rag_detect"' in published
