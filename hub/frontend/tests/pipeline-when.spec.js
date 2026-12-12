import { test, expect } from '@playwright/test';

// Pipeline `when` conditions (internal design notes E3):
// the editor's "Run only when" field with errors under it, the condition label
// on the graph, and a run whose not taken steps show dimmed / "not taken".

const room = {
  id: '77777777-7777-4777-8777-777777777777',
  name: 'When room',
  type: 'group',
  room_type: 'group',
  state: 'active',
};
const roomPath = `/api/v1/rooms/${room.id}`;
const agent = { id: '66666666-6666-4666-8666-666666666666', name: 'Ops', type: 'agent', is_master: false };

const okSchema = {
  type: 'object', required: ['ok', 'problems'],
  properties: { ok: { type: 'boolean' }, problems: { type: 'array', items: { type: 'string' } } },
};

function baseSpec() {
  return {
    input_schema: { type: 'object', properties: {} },
    roles: { ops: { description: '' } },
    settings: { final_review: false, run_timeout_min: 480, inputs_token_limit: 30000 },
    nodes: [
      { key: 'check', type: 'agent', role: 'ops', prompt: 'Check the server.', output_schema: okSchema },
      { key: 'notify', type: 'agent', role: 'ops', prompt: 'Server is up.', depends_on: ['check'] },
      { key: 'repair', type: 'agent', role: 'ops', prompt: 'Fix it.', depends_on: ['check'], when: 'not nodes.check.output.ok' },
      {
        key: 'per_problem', type: 'group', for_each: 'nodes.check.output.problems', depends_on: ['check'],
        nodes: [{ key: 'triage', type: 'agent', role: 'ops', prompt: 'Look at {{item}}', when: 'item != "noise"' }],
      },
    ],
  };
}

// A stand-in for the backend validator: only what the test needs.
function validate(spec) {
  const errors = [];
  const warnings = [];
  (spec.nodes || []).forEach((n, i) => {
    if (typeof n.when === 'string' && n.when.includes('== "yes"')) {
      errors.push(`nodes[${i}].when: nodes.check.output.ok is true or false; compare with true or false without quotes, not "yes"`);
    }
  });
  if ((spec.nodes || []).some(n => n.when)) warnings.push('nodes[1].when: a sample warning for the condition');
  return { errors, warnings };
}

async function installHarness(page, { run = null } = {}) {
  const state = { saved: null, spec: baseSpec() };
  await page.addInitScript(() => {
    localStorage.setItem('token', 'test-token');
    window.WebSocket = class {
      static OPEN = 1;
      static CLOSED = 3;
      constructor() { this.readyState = 1; setTimeout(() => this.onopen?.(), 0); }
      send() {}
      close() { this.readyState = 3; }
    };
  });
  const def = () => ({
    id: 'pl-w', room_id: room.id, name: 'Server check', description: '', current_version: 1,
    roles: { ops: agent.id }, spec: state.spec, last_run: null, warnings: [],
  });

  await page.route('**/api/v1/**', async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();
    if (path === '/api/v1/agents/') return route.fulfill({ json: [{ id: agent.id, nickname: 'Ops', agent_type: 'internal' }] });
    if (path === '/api/v1/users/me') return route.fulfill({ json: { id: 'user-1', full_name: 'QA' } });
    if (path === '/api/v1/rooms/') return route.fulfill({ json: [room] });
    if (path === `${roomPath}/open`) return route.fulfill({ json: { room, workspace: { status: 'running' } } });
    if (path === `${roomPath}/workspace`) return route.fulfill({ json: { status: 'running' } });
    if (path === `${roomPath}/members`) return route.fulfill({ json: { agents: [agent], users: [] } });
    if (path === `${roomPath}/messages`) return route.fulfill({ json: [] });

    if (path === `${roomPath}/pipelines/validate`) {
      const { errors, warnings } = validate(request.postDataJSON().spec);
      return route.fulfill({ json: { ok: !errors.length, errors, warnings } });
    }
    if (path === `${roomPath}/pipelines`) {
      const { spec, ...rest } = def();
      return route.fulfill({ json: [rest] });
    }
    if (path === `${roomPath}/pipelines/pl-w` && method === 'PATCH') {
      const body = request.postDataJSON();
      state.saved = body.spec;
      state.spec = body.spec;
      return route.fulfill({ json: { ...def(), current_version: 2 } });
    }
    if (path === `${roomPath}/pipelines/pl-w/roles`) return route.fulfill({ json: { ops: agent.id } });
    if (path === `${roomPath}/pipelines/pl-w`) return route.fulfill({ json: def() });
    if (path === `${roomPath}/pipelines/pl-w/runs`) return route.fulfill({ json: run ? [run] : [] });
    if (path === `${roomPath}/pipelines/pl-w/versions/1`) return route.fulfill({ json: { version: 1, spec: state.spec, current: true } });
    if (path === `${roomPath}/pipelines/pl-w/versions`) {
      return route.fulfill({ json: [{ version: 1, created_at: new Date().toISOString(), current: true }] });
    }
    if (run && path === `${roomPath}/pipeline-runs/${run.id}`) return route.fulfill({ json: run });
    return route.fulfill({ json: [] });
  });
  return state;
}

async function openPipeline(page) {
  await page.goto('/');
  await page.getByRole('button', { name: room.name, exact: true }).click();
  await page.getByRole('button', { name: 'Pipelines', exact: true }).click();
  await page.getByTestId('pipeline-row').getByText('Server check').click();
  await expect(page.getByTestId('pipeline-view')).toBeVisible();
}

test('the editor sets a when condition, shows its errors and labels the graph', async ({ page }) => {
  const state = await installHarness(page);
  page.on('dialog', dialog => dialog.accept());
  await openPipeline(page);
  await page.getByTestId('pipeline-view').getByRole('button', { name: 'Edit' }).click();
  const editor = page.getByTestId('pipeline-editor');

  // An existing condition is shown, and on the graph.
  await expect(editor.getByTestId('when-repair').getByLabel('Run only when')).toHaveValue('not nodes.check.output.ok');
  await expect(editor.getByTestId('pipeline-graph-when-repair')).toContainText('if not nodes.check');
  await expect(editor.getByTestId('pipeline-graph-node-notify')).not.toHaveAttribute('data-when', /.+/);
  // A group child's condition: its own field.
  await expect(editor.getByTestId('when-triage').getByLabel('Run only when')).toHaveValue('item != "noise"');

  // {{ }} is caught on the client, before the validator.
  const notifyWhen = editor.getByTestId('when-notify');
  await notifyWhen.getByLabel('Run only when').fill('{{nodes.check.output.ok}}');
  await expect(notifyWhen.getByTestId('field-error')).toContainText('without {{ }}');

  // The validator's error lands under the field.
  await notifyWhen.getByLabel('Run only when').fill('nodes.check.output.ok == "yes"');
  await expect(notifyWhen.getByTestId('field-error')).toContainText('compare with true or false');
  await expect(notifyWhen.getByTestId('field-warning')).toContainText('sample warning');

  // A reference chip sets the condition; the error clears.
  await notifyWhen.getByRole('button', { name: 'nodes.check.output.ok', exact: true }).click();
  await expect(notifyWhen.getByLabel('Run only when')).toHaveValue('nodes.check.output.ok');
  await expect(editor.getByTestId('pipeline-errors')).toHaveCount(0);
  await expect(editor.getByTestId('pipeline-graph-when-notify')).toContainText('if nodes.check.output.ok');

  // Clearing a condition drops the field from the saved spec.
  await editor.getByTestId('when-repair').getByLabel('Run only when').fill('   ');
  await editor.getByRole('button', { name: 'Save', exact: true }).click();
  await expect.poll(() => state.saved).not.toBeNull();
  expect(state.saved.nodes[1].when).toBe('nodes.check.output.ok');
  expect(state.saved.nodes[2]).not.toHaveProperty('when');
  expect(state.saved.nodes[3].nodes[0].when).toBe('item != "noise"');
});

test('a run shows not taken steps on the graph and in the task list', async ({ page }) => {
  const now = new Date().toISOString();
  const run = {
    id: 'run-when-0001', pipeline_id: 'pl-w', pipeline_name: 'Server check', version: 1, room_id: room.id,
    status: 'running', waiting_human: false, trigger_type: 'manual', input: {}, queued_at: now, started_at: now,
    finished_at: null, report: null, error: null,
    nodes: {
      check: { status: 'done' },
      notify: { status: 'not_taken', reason: 'when nodes.check.output.ok was false' },
      repair: { status: 'running' },
      per_problem: { status: 'running' },
    },
    tasks: [
      { id: 't-check', title: 'Check', state: 'completed', node_key: 'check', item_index: null, stop_reason: null, output: { ok: false, problems: ['noise'] } },
      { id: 't-repair', title: 'Repair', state: 'in_progress', node_key: 'repair', item_index: null, stop_reason: null, output: null },
      { id: 't-triage', title: 'Triage noise', state: 'completed', node_key: 'triage', item_index: 0, stop_reason: 'not_taken', output: null },
    ],
  };
  await installHarness(page, { run });
  await openPipeline(page);
  await page.getByTestId('pipeline-run-row').click();
  const detail = page.getByTestId('pipeline-run-detail');

  // A top-level step not taken: dimmed on the graph, listed without a task.
  await expect(detail.getByTestId('pipeline-graph-node-notify')).toHaveAttribute('data-status', 'not_taken');
  await expect(detail.getByTestId('pipeline-run-taskless')).toHaveAttribute('data-status', 'not_taken');
  await expect(detail.getByTestId('pipeline-run-taskless')).toContainText('notify — not taken (when nodes.check.output.ok was false)');
  // The other branch runs.
  await expect(detail.getByTestId('pipeline-graph-node-repair')).toHaveAttribute('data-status', 'running');
  // A group whose only copy was not taken: the group is not taken; its task row says so.
  await expect(detail.getByTestId('pipeline-graph-node-per_problem')).toHaveAttribute('data-status', 'not_taken');
  const triage = detail.getByTestId('pipeline-run-task').filter({ hasText: 'triage' });
  await expect(triage.getByTestId('pipeline-task-not-taken')).toHaveText('not taken');
  await expect(detail.getByTestId('pipeline-graph-node-check')).toHaveAttribute('data-status', 'completed');
});
