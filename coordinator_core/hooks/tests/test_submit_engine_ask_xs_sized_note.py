"""An `ask` submission stating em_size XS is told the `{sizing}` door; every other submission is not."""

from __future__ import annotations

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask import _Emit, _hso, _payload, _repo

pytestmark = pytest.mark.complete

_MARK = '{sizing: "<path>"}'


@pytest.fixture(autouse=True)
def _first_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod, "_is_first_turn", lambda _payload: True)
    for name in ("CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID", "CLAUDE_CODE_CONTAINER_ID",
                 "CLAUDE_CODE_ENTRYPOINT"):
        monkeypatch.delenv(name, raising=False)


def _submit(tmp_path, args) -> dict:
    return _hso(mod.evaluate(_payload(_repo(tmp_path), args), emit=_Emit()))


@pytest.mark.parametrize("size", ["XS", " xs "])
def test_an_xs_sized_ask_is_told_the_sizing_door(tmp_path, size) -> None:
    hso = _submit(tmp_path, {"ask": "rename the flag", "em_size": size})
    assert hso["permissionDecision"] == "allow"
    assert _MARK in hso["additionalContext"]


@pytest.mark.parametrize("extra", [{"em_size": "S"}, {"em_size": "M"}, {}])
def test_another_size_or_none_carries_no_such_line(tmp_path, extra) -> None:
    hso = _submit(tmp_path, {"ask": "rename the flag", **extra})
    assert hso["permissionDecision"] == "allow"
    assert _MARK not in hso["additionalContext"]


def test_a_sizing_submission_is_already_through_the_door(tmp_path) -> None:
    hso = _submit(tmp_path, {"sizing": "state/sizings/x.yaml", "em_size": "XS"})
    assert hso["permissionDecision"] == "allow"
    assert _MARK not in str(hso)


def test_a_refused_submission_carries_no_such_line(tmp_path) -> None:
    hso = _submit(tmp_path, {"ask": "rename the flag", "em_size": "XS", "nope": 1})
    assert hso["permissionDecision"] == "deny"
    assert _MARK not in str(hso)
