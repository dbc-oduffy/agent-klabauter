from coordinator_core.rulings import detect, store
from coordinator_core.rulings.contract import Ruling


def test_title_scope_drops_function_words() -> None:
    scope = store._title_scope("The publish lane is not the close ceremony", "DR-350-the-publish-lane-is-not-the-close-ceremony")
    assert "the" not in scope and "not" not in scope
    assert {"publish", "lane", "close", "ceremony"} <= set(scope)


def test_a_follow_up_mention_does_not_defer_a_ruling_it_shares_only_function_words_with() -> None:
    ruling = Ruling(
        id="DR-350-the-publish-lane-is-not-the-close-ceremony", pm_turn="t", text="x",
        scope=tuple(store._title_scope("The publish lane is not the close ceremony")), recorded="2026-08-21",
    )
    text = "workflow.revise is refused by an engine bug, so this is the follow-up ask route the guard names."
    assert detect._followup_deferred(text, [ruling], set(), detect._Where(text)) == []
