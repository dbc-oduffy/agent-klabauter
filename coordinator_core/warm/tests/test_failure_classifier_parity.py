"""The door's C failure classifier and hook_http's Python one agree on the selftest's detail strings."""
import re
from pathlib import Path

from coordinator_core.warm import hook_http

_SELFTEST = Path(__file__).resolve().parents[1] / "door" / "door_core_selftest.c"
_KIND_TO_CAUSE = {
    "DOOR_FAIL_NOT_GIT": hook_http.CAUSE_NOT_GIT,
    "DOOR_FAIL_NOT_FOUND": hook_http.CAUSE_NOT_FOUND,
    "DOOR_FAIL_BROKEN": hook_http.CAUSE_BROKEN,
    "DOOR_FAIL_TIMEOUT": hook_http.CAUSE_TIMEOUT,
}
_ROW = re.compile(r'check_int\("kind/[^"]*", door_hook_failure_kind\("((?:[^"\\]|\\.)*)"\), (DOOR_FAIL_\w+)\)')


def _rows():
    return [
        (detail.encode().decode("unicode_escape"), kind)
        for detail, kind in _ROW.findall(_SELFTEST.read_text(encoding="utf-8"))
        if kind in _KIND_TO_CAUSE
    ]


def test_the_selftest_table_is_found():
    assert len(_rows()) >= 4


def test_python_classifier_gives_the_cause_the_c_classifier_is_pinned_to():
    for detail, kind in _rows():
        assert hook_http.classify_failure(detail) == _KIND_TO_CAUSE[kind], detail
