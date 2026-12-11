"""resolve_worker_scope: flags and env, unresolved-root fail-safe."""

import logging

from coordinator_core.ops.workflow_fire.worker_scope import resolve_worker_scope


def test_resolved_root_gives_project_sources_and_plugin_dir(tmp_path):
    root = tmp_path / "plugin"
    root.mkdir()
    scope = resolve_worker_scope(plugin_root_resolver=lambda: str(root))
    assert scope.argv == ["--setting-sources", "project", "--plugin-dir", str(root)]
    assert "--settings" not in scope.argv and "--bare" not in scope.argv
    assert scope.env == {"COORDINATOR_WORKER_SCOPE": "1"}
    assert scope.advisory == ""


def test_no_plugin_root_gives_empty_scope_and_advisory(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        scope = resolve_worker_scope(plugin_root_resolver=lambda: None)
    assert scope.argv == [] and scope.env == {}
    assert "no coordinator plugin root" in scope.advisory
    assert "worker scope not applied" in caplog.text


def test_root_that_is_not_a_directory_gives_empty_scope(tmp_path):
    scope = resolve_worker_scope(plugin_root_resolver=lambda: str(tmp_path / "missing"))
    assert scope.argv == [] and scope.env == {}
    assert "not a directory" in scope.advisory
