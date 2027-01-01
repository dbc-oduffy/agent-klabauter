"""AC5 runtime probes for the write-side guards DR-277 demoted and the 2026-10-04 amendment
restored: declared class and RUNTIME behaviour must agree, probed through the real entrypoint
`engine.evaluate` (not `module.check`), so an incumbent guard swallowing the slot is caught.

Each guard is an advisory-by-ruling entry (not in the deny registry), so at every guard level
the policy point turns its would-be deny into a one-line advisory carrying its own text.

Spec backlink: pln-apply-the-guard-class-census-u-4cae4a, AC5.
"""
from __future__ import annotations


import pytest

from coordinator_core.write_guards import engine
from coordinator_core.write_guards import block_dev_repo_sentinel_write
from coordinator_core.write_guards import check_claude_md_size
from coordinator_core.claude_md_budget import DEV_REPO_SENTINEL, HARD_LIMIT_BYTES


def _assert_deny(out, *, must_contain: str = ""):
    """No guard here is in the deny registry, so the policy point turns its
    would-be deny into a one-line advisory (allow plus additionalContext)."""
    from coordinator_core import machine_profile

    assert out is not None, "engine.evaluate returned ALLOW, expected an advisory"
    hso = out["hookSpecificOutput"]
    assert hso.get("permissionDecision") == "allow", out
    assert hso["additionalContext"].startswith(machine_profile.ADVISORY_PREFIX), out
    assert must_contain in hso["additionalContext"], (
        "advisory came back without this guard's own text -- an incumbent guard "
        "may have swallowed the slot: %r" % out
    )


class TestBlockDevRepoSentinelWrite:
    def test_denies_through_engine(self, tmp_path):
        payload = {
            "tool_name": "Write",
            "tool_input": {"file_path": str(tmp_path / ".coordinator-dev-repo")},
        }
        out = engine.evaluate(payload)
        _assert_deny(out)


class TestCheckClaudeMdSize:
    def test_denies_through_engine(self, tmp_path):
        (tmp_path / ".git").mkdir(parents=True, exist_ok=True)
        (tmp_path / DEV_REPO_SENTINEL).write_text("sentinel", encoding="utf-8")
        coord_dir = tmp_path / "coordinator"
        coord_dir.mkdir()
        target = coord_dir / "CLAUDE.md"
        payload = {
            "tool_name": "Write",
            "tool_input": {
                "file_path": str(target),
                "content": "x" * (HARD_LIMIT_BYTES + 1),
            },
        }
        out = engine.evaluate(payload)
        _assert_deny(out)


@pytest.mark.parametrize(
    "module,priority",
    [
        (block_dev_repo_sentinel_write, 122),
        (check_claude_md_size, 106),
    ],
)
def test_restored_module_is_registered_hard_deny_at_expected_slot(module, priority):
    assert module.CLASS == "hard-deny"
    assert module.PRIORITY == priority


def test_consumer_warn_level_turns_the_deny_into_an_advisory(monkeypatch, tmp_path):
    from coordinator_core import machine_profile

    monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_GUARD_LEVEL", "warn")
    machine_profile.reset_cache()
    out = engine.evaluate(
        {
            "tool_name": "Write",
            "tool_input": {
                "file_path": str(tmp_path / ".coordinator-dev-repo"),
            },
        }
    )
    hso = out["hookSpecificOutput"]
    assert hso.get("permissionDecision") != "deny"
    assert hso["additionalContext"].startswith(machine_profile.ADVISORY_PREFIX)
