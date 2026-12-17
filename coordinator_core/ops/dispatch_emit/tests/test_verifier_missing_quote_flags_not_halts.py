"""A verify item that omits its `requirement` quote is flagged in the halt line, never refused by the reply schema."""
from coordinator_core.ops.dispatch_emit import ask_compose


def test_verify_item_schema_does_not_require_the_requirement_quote():
    item = ask_compose._LEDGER_CHECK_SCHEMA["properties"]["items"]["items"]
    assert "requirement" in item["properties"]
    assert "requirement" not in item["required"]
    assert set(item["required"]) == {"id", "status"}


def test_unmet_row_detail_flags_a_missing_requirement_quote_instead_of_throwing():
    js = ask_compose.UNMET_ROWS_DETAIL_JS
    assert "requirement text not in the verify item" in js
    assert "_reqText[id] ?? it.requirement ?? ''" in js


def test_refused_deferred_item_backfills_the_requirement_from_the_register():
    assert "i.requirement = i.requirement || (_reqText[i.id] ?? i.id)" in ask_compose.VERIFY_DEFERRED_REFUSE_JS
