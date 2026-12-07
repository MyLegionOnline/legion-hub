import { test, expect } from '@playwright/test';

// Pipelines tab (internal design notes E6): create from the form,
// validator errors under fields, start a run with input, cancel it.

const room = {
  id: '88888888-8888-4888-8888-888888888888',
  name: 'Pipeline room',
  type: 'group',
  room_type: 'group',
  state: 'active',
};
const roomPath = `/api/v1/rooms/${room.id}`;
const agent = { id: '99999999-9999-4999-8999-999999999999', name: 'Writer', type: 'agent', is_master: false };

// A tiny stand-in for the backend validator: enough to show errors by path.
function validate(spec) {
  const errors = [];
  (spec.nodes || []).forEach((n, i) => {
    if ((n.type === 'agent' || n.type === 'approval') && !(n.prompt || '').trim()) errors.push(`nodes[${i}].prompt: required`);
    if (n.type === 'agent' && !n.role) errors.push(`nodes[${i}].role: required`);
  });
  if (!(spec.nodes || []).length) errors.push('nodes: at least one node is required');
  return errors;
}

async function installHarness(page) {
  const state = { pipelines: [], runs: [], created: null, runBody: null, cancelled: false };
  await page.addInitScript(() => {
    localStorage.setItem('token', 'test-token');
    window.__testSockets = [];
    window.WebSocket = class {
      static OPEN = 1;
      static CLOSED = 3;
      constructor(url) {
        this.url = url;
        this.readyState = 1;
        window.__testSockets.push(this);
        setTimeout(() => this.onopen?.(), 0);
      }
      send() {}
      close() { this.readyState = 3; }
    };
  });

  await page.route('**/api/v1/**', async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();
    if (path === '/api/v1/agents/') return route.fulfill({ json: [{ id: agent.id, nickname: 'Writer', agent_type: 'internal' }] });
    if (path === '/api/v1/users/me') return route.fulfill({ json: { id: 'user-1', full_name: 'QA' } });
    if (path === '/api/v1/rooms/') return route.fulfill({ json: [room] });
    if (path === `${roomPath}/open`) return route.fulfill({ json: { room, workspace: { status: 'running' } } });
    if (path === `${roomPath}/workspace`) return route.fulfill({ json: { status: 'running' } });
    if (path === `${roomPath}/members`) return route.fulfill({ json: { agents: [agent], users: [] } });
    if (path === `${roomPath}/messages`) return route.fulfill({ json: [] });

    if (path === `${roomPath}/pipelines/validate`) {
      const errors = validate(request.postDataJSON().spec);
      return route.fulfill({ json: { ok: !errors.length, errors, warnings: [] } });
    }
    if (path === `${roomPath}/pipelines` && method === 'POST') {
      const body = request.postDataJSON();
      const errors = validate(body.spec);
      if (errors.length) {
        return route.fulfill({ status: 422, json: { detail: { message: 'The pipeline spec is not valid', errors, warnings: [] } } });
      }
      state.created = body;
      const def = {
        id: 'pl-1', room_id: room.id, name: body.name, description: body.description,
        current_version: 1, roles: body.roles, spec: body.spec, last_run: null, warnings: [],
      };
      state.pipelines = [def];
      return route.fulfill({ status: 201, json: def });
    }
    if (path === `${roomPath}/pipelines`) return route.fulfill({ json: state.pipelines.map(({ spec, ...rest }) => rest) });
    if (path === `${roomPath}/pipelines/pl-1`) return route.fulfill({ json: state.pipelines[0] });
    if (path === `${roomPath}/pipelines/pl-1/runs` && method === 'POST') {
      state.runBody = request.postDataJSON();
      const run = {
        id: 'run-00000001', pipeline_id: 'pl-1', pipeline_name: state.pipelines[0].name, version: 1,
        room_id: room.id, status: 'queued', waiting_human: false, trigger_type: 'manual',
        input: state.runBody.input, queued_at: new Date().toISOString(), started_at: null, finished_at: null,
        report: null, error: null, nodes: {}, created: true,
      };
      state.runs = [run];
      return route.fulfill({ status: 201, json: run });
    }
    if (path === `${roomPath}/pipelines/pl-1/runs`) return route.fulfill({ json: state.runs });
    if (path === `${roomPath}/pipelines/pl-1/versions`) {
      return route.fulfill({ json: [{ version: 1, created_at: new Date().toISOString(), current: true }] });
    }
    if (path === `${roomPath}/pipelines/pl-1/versions/1`) {
      return route.fulfill({ json: { version: 1, spec: state.pipelines[0].spec, current: true } });
    }
    if (path === `${roomPath}/pipeline-runs/run-00000001/cancel`) {
      state.cancelled = true;
      state.runs[0] = { ...state.runs[0], status: 'cancelled', finished_at: new Date().toISOString() };
      return route.fulfill({ json: state.runs[0] });
    }
    if (path === `${roomPath}/pipeline-runs/run-00000001`) {
      const tasks = state.cancelled ? [] : [{
        id: 'task-1', title: 'Write', state: 'blocked', node_key: 'write', item_index: null,
        stop_reason: null, output: null,
      }];
      return route.fulfill({ json: { ...state.runs[0], tasks } });
    }
    return route.fulfill({ json: [] });
  });
  return state;
}

test('create a pipeline from the form, see validator errors, run it and cancel the run', async ({ page }) => {
  const state = await installHarness(page);
  page.on('dialog', dialog => dialog.accept());
  await page.goto('/');
  await page.getByRole('button', { name: room.name, exact: true }).click();
  await page.getByRole('button', { name: 'Pipelines', exact: true }).click();
  await expect(page.getByText('No pipelines in this room yet', { exact: false })).toBeVisible();

  await page.getByRole('button', { name: 'New pipeline' }).click();
  const editor = page.getByTestId('pipeline-editor');
  await editor.getByLabel('Name', { exact: true }).fill('Digest');

  // Run input: one text field.
  const input = editor.getByTestId('input-schema');
  await input.getByRole('button', { name: 'Add field' }).click();
  await input.getByLabel('field', { exact: true }).fill('topic');

  // A step without a prompt: the validator's error shows under the field.
  await editor.getByTestId('add-step').click();
  const step = editor.getByTestId('pipeline-node-step');
  await step.getByLabel('Key', { exact: true }).fill('write');
  await step.getByLabel('Key', { exact: true }).blur();
  const node = editor.getByTestId('pipeline-node-write');
  await expect(node.getByTestId('field-error')).toContainText('required');
  await expect(editor.getByTestId('pipeline-errors')).toContainText('nodes[0].prompt: required');

  // Save is refused with the same errors.
  await editor.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(editor.getByTestId('pipeline-errors')).toContainText('nodes[0].prompt');
  expect(state.created).toBeNull();

  // Fix it: prompt with a reference chip, bind the role to the room agent.
  await node.getByLabel('Prompt', { exact: true }).fill('Write about ');
  await node.getByRole('button', { name: '{{input.topic}}' }).click();
  await editor.getByLabel('Role worker').selectOption(agent.id);
  await expect(editor.getByTestId('pipeline-errors')).toHaveCount(0);
  await expect(editor.getByTestId('pipeline-graph-node-write')).toBeVisible();

  await editor.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.getByTestId('pipeline-view')).toBeVisible();
  expect(state.created.name).toBe('Digest');
  expect(state.created.roles).toEqual({ worker: agent.id });
  expect(state.created.spec.input_schema.properties.topic).toEqual({ type: 'string' });
  expect(state.created.spec.nodes[0]).toMatchObject({ key: 'write', type: 'agent', role: 'worker', prompt: 'Write about {{input.topic}}' });

  // Run with input.
  await page.getByTestId('pipeline-view').getByRole('button', { name: 'Run', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Start a run' });
  await dialog.getByLabel('topic').fill('pipelines');
  await dialog.getByRole('button', { name: 'Start', exact: true }).click();
  expect(state.runBody).toEqual({ input: { topic: 'pipelines' } });
  const detail = page.getByTestId('pipeline-run-detail');
  await expect(detail.getByTestId('run-status')).toHaveAttribute('data-status', 'queued');
  await expect(detail.getByTestId('pipeline-run-task')).toContainText('write');

  // Cancel.
  await detail.getByRole('button', { name: 'Cancel run' }).click();
  await expect(detail.getByTestId('run-status')).toHaveAttribute('data-status', 'cancelled');
  expect(state.cancelled).toBe(true);

  // Run again: the form is filled with the last input (R22).
  await detail.getByRole('button', { name: 'Run again' }).click();
  await expect(page.getByRole('dialog', { name: 'Start a run' }).getByLabel('topic')).toHaveValue('pipelines');
});
