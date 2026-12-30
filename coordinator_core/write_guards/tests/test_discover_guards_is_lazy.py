"""Pins C10 (docs/plans/2026-08-22-the-import-path-costs-nothing.md):
`engine._discover_guards()` no longer imports every guard module up front —
it reads `CLASS`/`MATCHERS`/`PRIORITY` off each module's SOURCE via
`ast.parse` (`_cheap_guard_metadata`, stage one) and defers the real
`importlib.import_module` (`_make_lazy_check`, stage two) until `evaluate()`
actually reaches that guard's `check()` in PRIORITY order.

Covers:
  (a) a guard past the winning hard-deny is never imported for that call
      (observed directly via `sys.modules`, not inferred from timing).
  (b) same, for the first-wins advisory phase (`aggregate=False`).
  (c) `_cheap_guard_metadata` correctly reads a real guard module's
      literal `CLASS`/`MATCHERS`/`PRIORITY` without adding it to
      `sys.modules`.
  (d) `discover_guard_names()` (full introspection, `_discover_guards_full`)
      is untouched by the lazy hot path and still surfaces every guard —
      the manifest test (`test_guard_registry_manifest.py`) already pins
      this; this module only asserts the two functions remain independent.
  (e) an import failure in a guard the call never reaches is not surfaced
      in that call's `skipped_out` — the direct, documented consequence of
      going lazy (negative-spec).
"""

from __future__ import annotations

import sys

from coordinator_core.write_guards import engine
import pytest


def _payload(tool_name: str = "Write", file_path: str = "/repo/some_file.py", session_id: str = ""):
    return {
        "tool_name": tool_name,
        "tool_input": {"file_path": file_path},
        "session_id": session_id,
    }


def _module_key(name: str) -> str:
    return f"coordinator_core.write_guards.{name}"


def _unload(name: str) -> None:
    sys.modules.pop(_module_key(name), None)


class TestHardDenyShortCircuitStopsImporting:
    def test_guard_past_the_winning_hard_deny_is_never_imported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Only a deny_registry guard's deny survives the policy point, and no shipped write
        # guard is both hard-deny and registered, so the winner is a registered name served
        # through the real engine seams (metadata, discovery, import) with fakes.
        calls = []
        deny = {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "no"}}

        def _fake_metadata(name):
            if name == "destructive_rm":
                return ("hard-deny", ["Write"], 10)
            if name == "g_past":
                return ("hard-deny", ["Write"], 20)
            return None

        def _fake_iter_modules(path):
            class _Info:
                def __init__(self, name) -> None:
                    self.name = name

            return [_Info("destructive_rm"), _Info("g_past")]

        def _fake_import(dotted):
            name = dotted.rsplit(".", 1)[-1]
            calls.append(name)

            class _Mod:
                @staticmethod
                def check(payload) -> dict[str, dict[str, str]]:
                    return dict(deny)

            return _Mod()

        monkeypatch.setattr(engine, "_cheap_guard_metadata", _fake_metadata)
        monkeypatch.setattr(engine.pkgutil, "iter_modules", _fake_iter_modules)
        monkeypatch.setattr(engine.importlib, "import_module", _fake_import)

        out = engine.evaluate(_payload())

        assert out is not None and out["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert calls == ["destructive_rm"], (
            "a guard past the winning hard-deny (higher PRIORITY number) "
            "must never be imported for this call"
        )


class TestAdvisoryFirstWinsStopsImporting:
    def test_lower_priority_advisory_never_imported_once_one_fires(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = []

        def _fake_metadata(name):
            if name == "g-high":
                return ("advisory", ["Write"], 10)
            if name == "g-low":
                return ("advisory", ["Write"], 20)
            return None

        def _fake_iter_modules(path):
            class _Info:
                def __init__(self, name) -> None:
                    self.name = name

            return [_Info("g-high"), _Info("g-low")]

        def _fake_import(dotted):
            name = dotted.rsplit(".", 1)[-1]
            calls.append(name)

            class _Mod:
                @staticmethod
                def check(payload) -> dict[str, dict[str, str]]:
                    return {"hookSpecificOutput": {"additionalContext": f"fired:{name}"}}

            return _Mod()

        monkeypatch.setattr(engine, "_cheap_guard_metadata", _fake_metadata)
        monkeypatch.setattr(engine.pkgutil, "iter_modules", _fake_iter_modules)
        monkeypatch.setattr(engine.importlib, "import_module", _fake_import)

        out = engine.evaluate(_payload())

        assert out == {"hookSpecificOutput": {"additionalContext": "fired:g-high"}}
        assert calls == ["g-high"], "g-low must never be imported once g-high fires first"


class TestRealDiscoveryImportsNoGuardBody:
    def test_real_discovery_scan_leaves_every_guard_module_unimported(self) -> None:
        guard_keys = [
            k for k in list(sys.modules)
            if k.startswith("coordinator_core.write_guards.")
            and k.rsplit(".", 1)[-1] not in ("engine", "__main__")
            and not k.rsplit(".", 1)[-1].startswith("_")
            and ".tests" not in k
        ]
        for k in guard_keys:
            sys.modules.pop(k, None)

        guards, _failed = engine._discover_guards()

        assert len(guards) > 10, "real discovery must surface the shipped guards"
        imported = [
            k for k in sys.modules
            if k in {_module_key(g.name) for g in guards}
        ]
        assert imported == [], f"stage-one discovery imported guard bodies: {imported}"

    def test_real_evaluate_imports_the_firing_guard_only_on_reach(self) -> None:
        _unload("block_dev_repo_sentinel_write")

        out = engine.evaluate(_payload(file_path="/repo/.coordinator-dev-repo"))

        assert out is not None, "expected block_dev_repo_sentinel_write to fire"
        assert _module_key("block_dev_repo_sentinel_write") in sys.modules


class TestCheapMetadataReadsRealGuardWithoutImporting:
    def test_reads_class_matchers_priority_from_source_only(self) -> None:
        _unload("block_dev_repo_sentinel_write")

        meta = engine._cheap_guard_metadata("block_dev_repo_sentinel_write")

        assert meta is not None
        cls, matchers, priority = meta
        assert cls == "hard-deny"
        assert "Write" in matchers
        assert isinstance(priority, int)
        assert _module_key("block_dev_repo_sentinel_write") not in sys.modules, (
            "reading metadata via AST must not import the module"
        )


class TestFullDiscoveryUnaffectedByLazyHotPath:
    def test_discover_guard_names_still_uses_the_full_eager_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = []
        real_full = engine._discover_guards_full

        def _spy():
            calls.append(1)
            return real_full()

        monkeypatch.setattr(engine, "_discover_guards_full", _spy)

        names, import_failed = engine.discover_guard_names()

        assert calls == [1]
        assert "block_dev_repo_sentinel_write" in names
        assert import_failed == []


class TestSkippedOutOnlyReflectsGuardsActuallyReached:
    def test_import_failure_past_a_winning_hard_deny_is_not_surfaced(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _fake_metadata(name):
            if name == "g-deny":
                return ("hard-deny", ["Write"], 5)
            if name == "g-broken":
                return ("hard-deny", ["Write"], 50)
            return None

        def _fake_iter_modules(path):
            class _Info:
                def __init__(self, name) -> None:
                    self.name = name

            return [_Info("g-deny"), _Info("g-broken")]

        def _fake_import(dotted):
            name = dotted.rsplit(".", 1)[-1]
            if name == "g-broken":
                raise ImportError("boom")

            class _Mod:
                @staticmethod
                def check(payload) -> dict[str, dict[str, str]]:
                    return {
                        "hookSpecificOutput": {
                            "permissionDecision": "deny",
                            "permissionDecisionReason": "denied",
                        }
                    }

            return _Mod()

        monkeypatch.setattr(engine, "_cheap_guard_metadata", _fake_metadata)
        monkeypatch.setattr(engine.pkgutil, "iter_modules", _fake_iter_modules)
        monkeypatch.setattr(engine.importlib, "import_module", _fake_import)

        skipped = []
        out = engine.evaluate(_payload(session_id=""), skipped_out=skipped)

        assert out is not None
        assert skipped == [], (
            "g-broken is short-circuited past by g-deny firing first -- its "
            "import failure must not appear in THIS call's skipped_out"
        )
