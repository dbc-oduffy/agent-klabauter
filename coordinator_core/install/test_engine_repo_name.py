from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

_PATH = Path(__file__).with_name("engine_repo_name.py")
_spec = importlib.util.spec_from_file_location("engine_repo_name_under_test", _PATH)
erm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(erm)


def test_derived_names():
    assert erm.ENGINE_REPO_NAME == "agent-klabauter"
    assert erm.pointer_file_name() == ".agent-klabauter-root"
    assert erm.registry_key() == "repos.agent_klabauter"
    assert erm.upstream_url() == "https://github.com/dbc-oduffy/agent-klabauter"


def test_renaming_the_constant_moves_every_derived_value():
    source = _PATH.read_text(encoding="utf-8")
    source = source.replace('\nENGINE_REPO_NAME = "agent-klabauter"\n', '\nENGINE_REPO_NAME = "next-engine"\n')
    renamed = ModuleType("renamed_engine_repo_name")
    exec(compile(source, str(_PATH), "exec"), vars(renamed))

    assert renamed.pointer_file_name() == ".next-engine-root"
    assert renamed.registry_key() == "repos.next_engine"
    assert renamed.upstream_url() == "https://github.com/dbc-oduffy/next-engine"


def test_no_legacy_name_is_exported():
    assert not [n for n in vars(erm) if "legacy" in n.lower()]
