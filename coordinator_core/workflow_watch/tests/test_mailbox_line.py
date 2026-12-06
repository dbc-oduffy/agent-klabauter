"""mailbox_line.main prints each delivered line, then stamps one arrival receipt per PipeMessage line."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.agent_pipe import inbox_receipts
from coordinator_core.agent_pipe.contract import PipeMessage
from coordinator_core.workflow_watch import mailbox_line


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    return home


def _mailbox(tmp_path: Path, *lines: str) -> Path:
    path = tmp_path / "mb.jsonl"
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    return path


def _msg(i: int) -> PipeMessage:
    return PipeMessage(f"m{i}", "agent", "conv-1", "sess-1", "hi", "2026-12-02T00:00:00Z")


def test_pipe_message_line_is_printed_and_receipted(tmp_path, capsys) -> None:
    line = _msg(1).to_json_line()
    path = _mailbox(tmp_path, line)
    assert mailbox_line.main([str(path), "--from-start"]) == 0
    assert capsys.readouterr().out == line + "\n"
    receipts = inbox_receipts.read("conv-1")
    assert list(receipts) == ["m1"]
    assert receipts["m1"]["receiver"] == "sess-1"
    assert receipts["m1"]["ts"]


def test_every_pipe_message_in_one_delivery_is_receipted(tmp_path, capsys) -> None:
    path = _mailbox(tmp_path, _msg(1).to_json_line(), _msg(2).to_json_line())
    assert mailbox_line.main([str(path), "--from-start"]) == 0
    assert set(inbox_receipts.read("conv-1")) == {"m1", "m2"}


def test_plain_text_line_is_printed_without_receipt(tmp_path, capsys, _home) -> None:
    path = _mailbox(tmp_path, "just words", '{"id": "x"}', "[1, 2]")
    assert mailbox_line.main([str(path), "--from-start"]) == 0
    assert capsys.readouterr().out == 'just words\n{"id": "x"}\n[1, 2]\n'
    assert not (_home / "agent-pipe" / "receipts").exists()


def test_missing_settings_root_still_prints_and_exits_zero(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "absent"))
    line = _msg(1).to_json_line()
    path = _mailbox(tmp_path, line)
    assert mailbox_line.main([str(path), "--from-start"]) == 0
    assert capsys.readouterr().out == line + "\n"


def test_receipt_follows_the_flush(tmp_path, monkeypatch) -> None:
    order: list[str] = []
    real_write = inbox_receipts.write
    monkeypatch.setattr(inbox_receipts, "write", lambda *a: (order.append("receipt"), real_write(*a))[1])

    class _Out:
        def write(self, s: str) -> None:
            order.append("write")

        def flush(self) -> None:
            order.append("flush")

    monkeypatch.setattr(mailbox_line.sys, "stdout", _Out())
    path = _mailbox(tmp_path, _msg(1).to_json_line())
    mailbox_line.main([str(path), "--from-start"])
    assert order == ["write", "flush", "receipt"]


def test_unsafe_sender_id_is_skipped_not_raised(tmp_path, capsys) -> None:
    bad = PipeMessage("m1", "agent", "../evil", "sess-1", "hi", "t").to_json_line()
    path = _mailbox(tmp_path, bad)
    assert mailbox_line.main([str(path), "--from-start"]) == 0
    assert capsys.readouterr().out == bad + "\n"
