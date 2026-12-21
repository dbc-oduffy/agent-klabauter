"""A plan whose only open row is a publication row: the real prep gate, stage reply and headless fire hand it to the EM with the push command."""
from __future__ import annotations

import asyncio
import json
import shlex
import shutil

import pytest

from coordinator_core.ops.dispatch_emit.ask_gate import gate
from coordinator_core.ops.dispatch_emit.ask_stage import _handler as stage_handler
from coordinator_core.ops.dispatch_emit.spine_read import read_spine
from coordinator_core.ops.dispatch_emit.tests._git_fixture import _git
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL
from coordinator_core.ops.plan_tasks_mutate import _handler as mutate_handler
from coordinator_core.ops.workflow_fire import headless
from coordinator_core.ops.workflow_fire.tests.test_headless import record
from coordinator_core.roadmap import prep_gate as pg

pytestmark = pytest.mark.complete

RUN = 'run-20260101T000000-aaaaaa'
PUSH = 'git push origin HEAD'

_FRONTMATTER = (
    'title: fixture\n'
    'created: 2026-12-20\n'
    'census: []\n'
    'prime_exit_criterion:\n'
    '  statement: the branch is pushed\n'
    '  derived_from: state/sizings/2026-12-20-publication-only.yaml\n'
)

_P1 = (
    '- id: P1\n'
    '  title: Commit and push the current branch\n'
    '  change_kind: verification\n'
    '  writes: []\n'
    '  agent_type: coordinator:executor\n'
    '  body: |\n'
    f'    Run `{PUSH}`.\n'
    '  queue_scope: project\n'
    '  disposition: open\n'
)


def _write_plan(repo):  # noqa: F811
    plan = repo / PLAN_REL
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(f'---\n{_FRONTMATTER}---\n\n## Tasks\n\n```yaml plan-tasks\n{_P1}```\n', encoding='utf-8', newline='\n')
    return plan


def _git_repo(repo):  # noqa: F811
    if (repo / '.git').exists():
        return
    _git(['init', '-q'], repo)
    _git(['config', 'user.email', 't@example.com'], repo)
    _git(['config', 'user.name', 't'], repo)
    _git(['add', '.'], repo)
    _git(['commit', '-q', '-m', 'seed'], repo)


def _fire(repo, halted_by: dict) -> dict:  # noqa: F811
    shutil.rmtree(repo / 'artifacts', ignore_errors=True)  # a second fire reuses the directory
    return headless.execute(record(repo, 'return ' + json.dumps({'run_id': RUN, 'halted_by': halted_by}) + ';'))


def _assert_handed_over(result: dict) -> str:
    assert result['outcome'] == 'handed_over'
    assert result['exit_code'] == 0
    basis = result['outcome_basis']
    assert 'P1' in basis and PLAN_REL in basis and PUSH in basis and 'em-discharge' in basis
    assert 'halted_runs' not in result and 'halt_error' not in result and 'unlanded_halt' not in result
    return basis


def test_a_publication_only_plan_is_handed_to_the_em_end_to_end(repo):  # noqa: F811
    plan = _write_plan(repo)
    _put(repo, tshirt='S', route='spec-dispatch')

    report = pg._spine(plan, plan.read_text(encoding='utf-8'), repo)
    assert report['status'] == 'PASS', report

    _git_repo(repo)
    write_run_scripts(repo, 'r1')
    reply = stage_handler({'run_id': 'r1', 'plan_path': PLAN_REL}, repo_root=repo)
    assert 'error' in reply, reply
    em = reply['em_owed']
    assert em['plan'] == PLAN_REL and em['waiting'] == []
    (row,) = em['rows']
    assert row['id'] == 'P1' and PUSH in row['detail']

    halted = {'halted': 'refusal', 'kind': 'refusal', 'reason': reply['error'], 'plan': PLAN_REL, 'em_owed': em}
    _assert_handed_over(_fire(repo, halted))

    verdict = gate(repo, REL)
    assert verdict.arm is None and verdict.halt['kind'] == 'nothing-executable', verdict.halt
    assert verdict.halt['em_owed'] == em
    _assert_handed_over(_fire(repo, verdict.halt))

    words = shlex.split(row['discharge'])
    assert words[:2] == ['coordinator-invoke', 'plan.tasks.mutate'], row['discharge']
    params = {**json.loads(words[2]), 'text': 'pushed'}
    assert params['verb'] == 'em-discharge' and params['id'] == 'P1'
    assert PUSH in basis_of(row)
    result = asyncio.run(mutate_handler(params, repo_root=repo / '.git'))
    assert result['exit_code'] == 0, (result, params)

    owed = [r for r in read_spine(PLAN_REL) if r.id == 'P1' and r.disposition == 'open']
    assert owed == []


def basis_of(row: dict) -> str:
    return row['detail']
