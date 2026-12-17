"""The non-Claude EM section of the unimatrix peer doctrine (installed as ~/.codex/AGENTS.md).

This template, beside unimatrix-install, is the only copy: the installer renders it (G-EM ruling
2026-11-16; the DoE copy and its pins moved here).

A Codex EM submitted a run, never watched it, hand-did the same fix in parallel and committed with
plain git: these pin the rules that close each step of that, in the compact per-host template.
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
    assert "then `workflow.fire_wait`" in em
    assert "steer with `workflow.revise`" in em


def test_em_submits_each_pm_ask_once_before_any_probe_as_a_pm_ask():
    em = _em_section()
    assert em.index("Before any probe") < em.index("submit each new PM ask once from the repo root") < em.index("`ask_source: pm`")
    assert "(`ask` verbatim, `ask_source: pm`)" in em


def test_em_commits_only_through_safe_commit():
    assert "commit with `coordinator-safe-commit`" in _em_section()


def test_a_worker_role_prompt_is_never_a_pm_ask():
    em = _em_section()
    assert "a `WORKER ROLE` prompt, row or brief is worker work: finish and stop, never submit" in em


def test_the_em_section_opens_with_the_worker_condition_before_any_em_rule():
    # A Codex stage worker obeyed the EM rules before it reached a trailing WORKER ROLE line (06aacf C2).
    em = _em_section()
    worker = em.index("`WORKER ROLE`")
    assert worker < em.index("submit each new PM ask") < em.index("engine_ask.submit")
    assert em.count("WORKER ROLE") == 1


def test_the_em_section_states_the_launchers_open_run_exit_code():
    flat = re.sub(r"\s+", " ", _em_section())
    assert "Your launcher exits 3 if you end while a fired run is neither landed nor halted." in flat


def test_the_em_section_applies_only_under_the_headless_em_token_or_an_interactive_pm():
    # Prose alone did not stop a codex sizing-scout obeying the EM rules (1b attempt 3, run 1712a5); the
    # gate names the env var only headless-em-launch sets, and the executor strips from agent children.
    em = _em_section()
    gate = em.index("`COORDINATOR_ALLOW_HEADLESS_EM_TOKEN` is set")
    assert em.startswith("## When the PM addresses you as EM")
    assert "Only when the PM addresses you interactively or" in em
    assert gate < em.index("`WORKER ROLE`") < em.index("engine_ask.submit")


def test_launch_and_ceremony_reference_lives_behind_the_live_peers_pointer():
    text = TEMPLATE.read_text(encoding="utf-8")
    assert "## Launching a non-Claude EM" not in text
    assert "EM launch: `{SKILLS_ROOT}/live-peers/SKILL.md`" in text
