"""Check the source validator against the declared plan task checks."""

from __future__ import annotations

import pytest

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_FRONTMATTER = (
    "---\ntitle: Test plan\ncreated: 2026-07-29\nauthor: test\nstatus: draft\n---\n\n"
    "# Plan\n\n## Tasks\n"
)

_CLEAN = (
    "```yaml plan-tasks\n"
    "- id: C1\n"
    "  title: Do a thing\n"
    "  change_kind: script-edit\n"
    "  surface: coordinator/bin/foo\n"
    "```\n"
)


class TestSpineLegDeclarationDesyncRegression:
    _EXPECTED = {
        "check_plan_tasks_source": (
            ("ordering", "grouping_approval", "per_row"),
            (),
        ),
    }

    def test_check_plan_tasks_source_actual_declaration_matches_expected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import coordinator_core.frontmatter.schema_validate as sv

        real = sv.plan_tasks_spine_errors
        captured = {}

        def _spy(*args, **kwargs):
            captured["legs"] = tuple(kwargs.get("legs", ()))
            captured["legs_out_of_band"] = tuple(kwargs.get("legs_out_of_band", ()))
            return real(*args, **kwargs)

        monkeypatch.setattr(sv, "plan_tasks_spine_errors", _spy, raising=True)
        sv.check_plan_tasks_source(_FRONTMATTER + _CLEAN)
        assert captured, "check_plan_tasks_source never reached the driver"
        expected_legs, expected_out_of_band = self._EXPECTED["check_plan_tasks_source"]
        assert captured["legs"] == expected_legs
        assert captured["legs_out_of_band"] == expected_out_of_band


    def test_check_plan_tasks_source_omits_integrity_deliberately(self) -> None:
        legs, out_of_band = self._EXPECTED["check_plan_tasks_source"]
        assert "integrity" not in legs
        assert "integrity" not in out_of_band

    @pytest.mark.parametrize("site_name", list(_EXPECTED))
    def test_declared_names_are_known_legs(self, site_name) -> None:
        from coordinator_core.frontmatter.schema_validate import PLAN_TASKS_SPINE_SEQUENCE

        known = frozenset(name for name, _ in PLAN_TASKS_SPINE_SEQUENCE)
        legs, out_of_band = self._EXPECTED[site_name]
        for name in (*legs, *out_of_band):
            assert name in known, f"{site_name} declares unknown leg {name!r}"
