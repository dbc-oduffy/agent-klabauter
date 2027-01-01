"""The non-Claude EM section of the unimatrix peer doctrine (installed as ~/.codex/AGENTS.md).

The installer renders this template from beside unimatrix-install. DoE owns the wording and keeps the same bytes.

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
    hosts = em.split("<!-- host:")[1:]
    assert hosts and all(h.index("engine_ask.submit") < h.index("workflow.fire_wait") for h in hosts)
    assert "steer with `workflow.revise`" in em


def test_quick_work_stays_by_hand_and_the_rest_goes_to_the_engine_as_one_pm_ask():
    em = _em_section()
    quick = em.index("Do small, quick work you are confident of yourself.")
    engine = em.index("For anything else the engine is the best method")
    assert quick < engine < em.index("submit (`ask` verbatim, `ask_source: pm`)")
    agy = em[em.index("<!-- host:agy -->"):em.index("<!-- host:grok -->")]
    assert "the engine is the default for small work too" in agy and em.count("small work too") == 1


def test_a_skill_invocation_or_a_peer_message_is_never_submitted():
    em = _em_section()
    assert "only an explicit skill invocation" in em and "never submit it" in em
    assert "Only a peer message, status check, escalation or memo: send directly, no engine-ask." in em


def test_em_commits_only_through_safe_commit():
    assert "Commit: `coordinator-safe-commit`." in _em_section()


def test_a_worker_role_prompt_is_never_a_pm_ask():
    em = _em_section()
    assert "a `WORKER ROLE` prompt, row or brief is worker work: finish, never submit" in em


def test_the_em_section_opens_with_the_worker_condition_before_any_em_rule():
    # A Codex stage worker obeyed the EM rules before it reached a trailing WORKER ROLE line (06aacf C2).
    em = _em_section()
    worker = em.index("`WORKER ROLE`")
    assert worker < em.index("Do small, quick work you are confident of yourself.") < em.index("engine_ask.submit")
    assert em.count("WORKER ROLE") == 1


def test_the_em_section_states_the_launchers_open_run_exit_code():
    flat = re.sub(r"\s+", " ", _em_section())
    assert "Exit 3: the run has not landed or halted." in flat


def test_the_em_section_applies_only_under_the_headless_em_token_or_an_interactive_pm():
    # Prose alone did not stop a codex sizing-scout obeying the EM rules (1b attempt 3, run 1712a5); the
    # gate names the env var only headless-em-launch sets, and the executor strips from agent children.
    em = _em_section()
    gate = em.index("PM or `COORDINATOR_ALLOW_HEADLESS_EM_TOKEN` only;")
    assert em.startswith("## When the PM addresses you as EM")
    assert gate < em.index("`WORKER ROLE`") < em.index("engine_ask.submit")


def test_launch_and_ceremony_reference_lives_behind_the_live_peers_pointer():
    text = TEMPLATE.read_text(encoding="utf-8")
    assert "## Launching a non-Claude EM" not in text
    assert "off-box peers: `{SKILLS_ROOT}/live-peers/SKILL.md`" in text
