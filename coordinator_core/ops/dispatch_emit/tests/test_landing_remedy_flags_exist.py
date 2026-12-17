"""Every flag the landing retest remedy names is listed by `emit-dispatch-workflow --help`."""

import re

import pytest

from coordinator_core.ops.dispatch_emit import cli, landing_targeted_tests as ltt


def _help(capsys) -> str:
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    return capsys.readouterr().out


def test_retest_launcher_flag_is_listed_in_help(capsys):
    out = _help(capsys)
    launcher_flag = ltt.RETEST_LAUNCHER.split()[-1]
    assert launcher_flag.startswith("--")
    assert launcher_flag in out


def test_every_flag_in_the_remedy_string_is_listed_in_help(capsys):
    out = _help(capsys)
    remedy = ltt.retest_remedy({"task_output_path": "/tmp/out.json"}, ["a/test_x.py"])
    flags = set(re.findall(r"--[a-z][a-z-]*", remedy))
    assert {"--retest-targeted", "--from-task-output", "--tests"} <= flags
    for flag in flags:
        assert flag in out, flag


@pytest.mark.parametrize("flag", ["--poll", "--isolated-export", "--select-tests"])
def test_other_leading_subcommand_flags_listed(capsys, flag):
    assert flag in _help(capsys)


def test_help_does_not_list_a_flag_the_subcommand_lacks(capsys):
    assert "--nonexistent-retest-flag" not in _help(capsys)
