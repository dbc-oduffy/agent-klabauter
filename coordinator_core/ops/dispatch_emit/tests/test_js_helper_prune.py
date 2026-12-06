"""Tests for js_helper_prune.prune: transitive closure of referenced top-level helpers."""
from coordinator_core.ops.dispatch_emit.js_helper_prune import declared_names, prune

A = "const _PF1 = 'alpha';"
B = "const _PF2 = _PF1 + 'beta';"
C = "function _helper(x) { return _PF2 + x; }"
D = "const _unused = 5;"


def test_keeps_transitive_closure_and_drops_rest():
    out = prune([A, B, C, D], "await _helper(1);")
    assert out == [A, B, C]


def test_string_literal_mention_is_not_a_reference():
    assert prune([A, D], "log('uses _PF1 here'); log(\"_unused\"); log(`_unused`);") == []


def test_comment_and_regex_mentions_are_not_references():
    body = "// _PF1\n/* _unused */ const r = /_PF1/g; x(r);"
    assert prune([A, D], body) == []


def test_template_expression_is_a_reference():
    assert prune([A, D], "log(`v=${_PF1}`);") == [A]


def test_member_access_is_not_a_reference():
    assert prune([A], "obj._PF1.run();") == []
    assert prune([A], "f(...rest, _PF1);") == [A]


def test_unreferenced_helper_cycle_dropped_and_referenced_cycle_kept():
    f = "function _f() { return _g(); }"
    g = "function _g() { return _f(); }"
    assert prune([f, g], "noop();") == []
    assert prune([f, g], "_f();") == [f, g]


def test_multi_declarator_const_and_multi_function_chunk():
    chunk = "const _a = () => 1,\n_b = () => _a();"
    assert declared_names(chunk) == {"_a", "_b"}
    assert prune([chunk, D], "_b();") == [chunk]
    funcs = "function _one() {}\nasync function _two() { return _one(); }"
    assert declared_names(funcs) == {"_one", "_two"}
    assert prune([funcs, D], "await _two();") == [funcs]


def test_order_preserved_and_nameless_chunk_kept():
    raw = "globalThis.x = 1;"
    assert prune([D, raw, A], "_PF1;") == [raw, A]


def test_real_composer_helper_pruned_when_unused():
    from coordinator_core.ops.dispatch_emit.wake_digest import CAP_HELPER_JS, RECOVERED_COMMIT_HELPER_JS

    assert prune([CAP_HELPER_JS, RECOVERED_COMMIT_HELPER_JS], "x = _cap(a, 3);") == [CAP_HELPER_JS]
    assert prune([CAP_HELPER_JS, RECOVERED_COMMIT_HELPER_JS], "await _recoverStructuredReply(e, r);") == [
        RECOVERED_COMMIT_HELPER_JS
    ]


def test_division_after_a_string_or_template_is_not_a_regex():
    assert prune([A, D], "x = 'a' / 2; y = _PF1; z = 3 / 4;") == [A]
    assert prune([A, D], "x = `t` / 2; y = _PF1; z = 3 / 4;") == [A]
    assert prune([A, D], "x = (1) / 2 + _PF1 / 2;") == [A]
