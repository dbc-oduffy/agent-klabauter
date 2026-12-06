
from __future__ import annotations

import importlib.util
import pathlib
import sys

import pytest
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

_LIB = pathlib.Path(__file__).resolve().parent.parent / "lib"


@pytest.fixture(scope="module")
def cc() -> ModuleType:
    spec = importlib.util.spec_from_file_location("cc_invoke_under_test", _LIB / "cc_invoke.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _inline_preamble(resolve) -> str:
    agent_klabauter_root = resolve()
    if agent_klabauter_root not in sys.path:
        sys.path.insert(0, agent_klabauter_root)
    return agent_klabauter_root


def test_returns_the_dispatch_ladders_answer(cc, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sentinel = str(tmp_path / "published-engine")
    monkeypatch.setattr(cc, "_resolve_agent_klabauter_root", lambda: sentinel)
    monkeypatch.setattr(sys, "path", list(sys.path))

    assert cc.require_dispatch_engine_on_path() == sentinel


def test_matches_the_inline_body_it_replaces(cc, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sentinel = str(tmp_path / "published-engine")
    monkeypatch.setattr(cc, "_resolve_agent_klabauter_root", lambda: sentinel)

    monkeypatch.setattr(sys, "path", list(sys.path))
    inline_return = _inline_preamble(lambda: sentinel)
    inline_path = list(sys.path)

    monkeypatch.setattr(sys, "path", [p for p in sys.path if p != sentinel])
    seam_return = cc.require_dispatch_engine_on_path()
    seam_path = list(sys.path)

    assert seam_return == inline_return
    assert seam_path == inline_path


def test_inserts_at_the_front(cc, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sentinel = str(tmp_path / "published-engine")
    monkeypatch.setattr(cc, "_resolve_agent_klabauter_root", lambda: sentinel)
    monkeypatch.setattr(sys, "path", ["/some/ambient/site-packages"])

    cc.require_dispatch_engine_on_path()
    assert sys.path[0] == sentinel


def test_is_idempotent(cc, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sentinel = str(tmp_path / "published-engine")
    monkeypatch.setattr(cc, "_resolve_agent_klabauter_root", lambda: sentinel)
    monkeypatch.setattr(sys, "path", list(sys.path))

    cc.require_dispatch_engine_on_path()
    cc.require_dispatch_engine_on_path()
    assert sys.path.count(sentinel) == 1


def test_propagates_runtime_error_like_the_inline_body(cc, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom():
        raise RuntimeError("every rung missed")

    monkeypatch.setattr(cc, "_resolve_agent_klabauter_root", _boom)
    with pytest.raises(RuntimeError, match="every rung missed"):
        cc.require_dispatch_engine_on_path()


def test_takes_no_script_file_argument(cc) -> None:
    import inspect

    params = inspect.signature(cc.require_dispatch_engine_on_path).parameters
    assert not params, f"expected a zero-argument seam, got {list(params)}"

    for locator_seam in ("require_engine_on_path", "require_colocated_engine_on_path"):
        assert "script_file" in inspect.signature(getattr(cc, locator_seam)).parameters, (
            f"{locator_seam} lost its script_file parameter — the axis distinction this "
            "test relies on has changed shape and the collapse needs re-checking"
        )


def test_require_dispatch_module_hot_path_never_touches_the_diff(cc, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """LOAD-BEARING: the failure-path diff (`_dotted_module_names_under`, two
    `rglob` walks -- DR-362's cost shape) must not run when the import
    succeeds. Asserts the hot path stayed clean, not that it merely returned
    fast: the diff helper is made to raise if called at all, so any success-
    path invocation of it fails the test regardless of timing.
    """
    sentinel = str(tmp_path / "published-engine")
    monkeypatch.setattr(cc, "_resolve_agent_klabauter_root", lambda: sentinel)
    monkeypatch.setattr(sys, "path", list(sys.path))

    def _must_not_be_called(root):
        raise AssertionError(f"diff helper ran on the success path (root={root!r})")

    monkeypatch.setattr(cc, "_dotted_module_names_under", _must_not_be_called)
    monkeypatch.setattr(
        cc.importlib, "import_module", lambda name: __import__("sys")
    )

    result = cc.require_dispatch_module("sys")
    assert result is not None


def test_require_dispatch_module_success_returns_the_imported_module(cc, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sentinel = str(tmp_path / "published-engine")
    monkeypatch.setattr(cc, "_resolve_agent_klabauter_root", lambda: sentinel)
    monkeypatch.setattr(sys, "path", list(sys.path))

    assert cc.require_dispatch_module("os") is __import__("os")


def test_require_dispatch_module_reports_stale_mirror_cause_and_remedy(cc, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    source_root = tmp_path / "source"
    dispatch_root = tmp_path / "dispatch"
    (source_root / "coordinator_core" / "session").mkdir(parents=True)
    (source_root / "coordinator_core" / "session" / "__init__.py").write_text("")
    (source_root / "coordinator_core" / "session" / "name_ladder.py").write_text("X = 1\n")
    (dispatch_root / "coordinator_core" / "session").mkdir(parents=True)
    (dispatch_root / "coordinator_core" / "session" / "__init__.py").write_text("")

    monkeypatch.setattr(cc, "require_dispatch_engine_on_path", lambda: str(dispatch_root))
    monkeypatch.setattr(cc, "resolve_engine_root", lambda script_file: str(source_root))

    def _boom(name):
        raise ModuleNotFoundError(
            "No module named 'coordinator_core.session.name_ladder'",
            name="coordinator_core.session.name_ladder",
        )

    monkeypatch.setattr(cc.importlib, "import_module", _boom)

    with pytest.raises(cc.StaleEngineImportError) as excinfo:
        cc.require_dispatch_module("coordinator_core.session.name_ladder")

    message = str(excinfo.value)
    assert "coordinator_core.session.name_ladder" in message
    assert "publish" in message.lower()
    assert excinfo.value.dotted_name == "coordinator_core.session.name_ladder"


def test_require_dispatch_module_reports_not_in_source_either(cc, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    source_root = tmp_path / "source"
    dispatch_root = tmp_path / "dispatch"
    (source_root / "coordinator_core").mkdir(parents=True)
    (dispatch_root / "coordinator_core").mkdir(parents=True)

    monkeypatch.setattr(cc, "require_dispatch_engine_on_path", lambda: str(dispatch_root))
    monkeypatch.setattr(cc, "resolve_engine_root", lambda script_file: str(source_root))

    def _boom(name):
        raise ModuleNotFoundError(
            "No module named 'coordinator_core.nonexistent_thing'",
            name="coordinator_core.nonexistent_thing",
        )

    monkeypatch.setattr(cc.importlib, "import_module", _boom)

    with pytest.raises(cc.StaleEngineImportError) as excinfo:
        cc.require_dispatch_module("coordinator_core.nonexistent_thing")

    message = str(excinfo.value)
    assert "not in source either" in message
    assert "publish" not in message.lower()


def test_require_dispatch_module_reuses_the_dispatch_seam_unchanged(cc, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sentinel = str(tmp_path / "published-engine")
    calls = []
    real = cc.require_dispatch_engine_on_path

    def _spy():
        calls.append(1)
        return real()

    monkeypatch.setattr(cc, "_resolve_agent_klabauter_root", lambda: sentinel)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(cc, "require_dispatch_engine_on_path", _spy)
    monkeypatch.setattr(cc.importlib, "import_module", lambda name: __import__(name))

    cc.require_dispatch_module("os")
    assert calls == [1]


def test_the_two_axes_are_not_the_same_function(cc) -> None:
    assert cc.require_dispatch_engine_on_path is not cc.require_engine_on_path
    dispatch_src = cc.require_dispatch_engine_on_path.__code__.co_names
    assert "_resolve_agent_klabauter_root" in dispatch_src, (
        "the dispatch seam no longer calls the dispatch ladder"
    )
    assert "resolve_engine_root" not in dispatch_src, (
        "the dispatch seam now calls the LOCATOR ladder — this is the exact repointing "
        "the seam exists to prevent"
    )
