"""The non-Claude EM section of the unimatrix peer doctrine (installed as ~/.codex/AGENTS.md).

This template, beside unimatrix-install, is the only copy: the installer renders it (G-EM ruling
2026-11-16; the DoE copy and its pins moved here).

A Codex EM submitted a run, never watched it, hand-did the same fix in parallel and committed with
plain git: these pin the three rules that close each step of that.
"""
import re
from pathlib import Path

TEMPLATE = Path(__file__).resolve().parents[2] / "templates" / "unimatrix" / "peer-doctrine.md"


def _em_section() -> str:
    text = TEMPLATE.read_text(encoding="utf-8")
    start = text.index("## When the PM addresses you as EM")
    end = text.find("\n## ", start + 1)
    return text[start:] if end == -1 else text[start:end]


def test_em_watches_a_submitted_run_to_exit_and_never_hand_does_it_in_parallel():
    em = _em_section()
    assert "coordinator-invoke workflow.fire_wait '{\"fire_id\": \"<fire_id>\"}'" in em
    assert "workflow.fire_status" not in em
    assert "`state` is `exited`" in em
    assert "On timeout, keep watching that fire." in em
    assert "Never work in parallel with a live run." in em


def test_explicit_pm_routing_precedes_the_live_run_and_xs_defaults():
    em = _em_section()
    override = em.index("An explicit PM direction overrides this routing")
    assert "use agents or to do it yourself instead of the engine, do so now" in em
    default = em.index("Without one, never hand-do work while a run of the same ask is live")
    revise = em.index("send any changes through `workflow.revise`", default)
    assert override < default < revise < em.index("{SKILLS_ROOT}/../contract/xs-stop-rule.json")


def test_em_commits_only_through_safe_commit_and_escalates_when_it_cannot_run():
    em = _em_section()
    assert '`coordinator-safe-commit "<subject>" -- <path> [<path>...]`' in em
    assert "never a bare `git add` and `git commit`" in em
    assert "inspect its full SHA, `committed_paths` and `porcelain_records`" in em
    assert "the EM responsible for the installed engine" in em and "do not fall back to plain git" in em


def test_a_worker_role_prompt_is_never_a_pm_ask():
    em = _em_section()
    assert "A prompt that begins `WORKER ROLE` assigns one stage." in em
    assert "Never submit, fire or mint from a worker assignment." in em
    assert "A PM ask an agent relays stays `relayed`." in em


def test_the_em_section_opens_with_the_worker_condition_before_any_em_rule():
    # A Codex stage worker obeyed the EM rules before it reached a trailing WORKER ROLE line (06aacf C2).
    em = _em_section()
    worker = em.index("A prompt that begins `WORKER ROLE`")
    assert worker < em.index("engine_ask.submit")
    assert "A row, brief or bounded file assignment is also worker work, even without that prefix." in em
    assert "Workers complete only the assignment and stop." in em
    assert em.count("WORKER ROLE") == 1


def test_halted_work_can_be_resumed_or_completed_with_verification_and_failure_reporting():
    flat = re.sub(r"\s+", " ", _em_section())
    assert "report the failure and use `workflow.revise` or its `owed_next_action` to resume or refire" in flat
    assert "do the work yourself: a halted run holds nothing" in flat
    assert "Verify what you land and report the failure to the engine maintainer." in flat
    assert "reports what ran, what failed and the `owed_next_action` without ending on a question" in flat


def test_repeated_halt_requires_verified_delivery_and_reporting_both_runs():
    flat = re.sub(r"\s+", " ", _em_section())
    assert "If the revised run or refire also halts, do the work yourself, verify it and report both runs and what landed." in flat


def test_the_em_section_states_the_launchers_open_run_exit_code():
    flat = re.sub(r"\s+", " ", _em_section())
    assert "Your launcher exits 3 if you end while a run you fired is neither landed nor halted." in flat


def test_the_em_section_applies_only_under_the_headless_em_token_or_an_interactive_pm():
    # Prose alone did not stop a codex sizing-scout obeying the EM rules (1b attempt 3, run 1712a5); the
    # gate names the env var only headless-em-launch sets, and the executor strips from agent children.
    em = _em_section()
    gate = em.index("`COORDINATOR_ALLOW_HEADLESS_EM_TOKEN` is set")
    assert gate < em.index("A prompt that begins `WORKER ROLE`") < em.index("engine_ask.submit")
    assert "Apply this EM section only when the PM addresses you interactively or" in em


def test_confident_xs_states_the_bounds_and_does_not_send_the_model_to_open_them():
    em = _em_section()
    assert "at most 2 files and 30 lines" in em
    assert "Do not open that file, the sizing skill, or the EM wiki" in em
    assert "not required before a confident XS edit" in em
