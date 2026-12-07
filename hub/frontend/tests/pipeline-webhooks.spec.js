import { test, expect } from '@playwright/test';

// Pipeline webhooks (internal design notes E9): add a webhook
// with a filter, an input map and a delivery id; the key is shown once; a new
// key; off; delete.

const room = {
  id: '77777777-7777-4777-8777-777777777778',
  name: 'Webhook room',
  type: 'group',
  room_type: 'group',
  state: 'active',
};
const roomPath = `/api/v1/rooms/${room.id}`;
const agent = { id: '99999999-9999-4999-8999-999999999998', name: 'Writer', type: 'agent', is_master: false };
const pipeline = {
  id: 'pl-1', room_id: room.id, name: 'PR digest', description: '', current_version: 1,
  roles: { worker: agent.id }, last_run: null, warnings: [],
  spec: {
    input_schema: { type: 'object', required: ['topic'], properties: { topic: { type: 'string' }, repo: { type: 'string' } } },
    roles: { worker: {} },
    nodes: [{ key: 'write', type: 'agent', role: 'worker', prompt: 'Write about {{input.topic}}' }],
  },
};
const hookPath = `${roomPath}/pipelines/pl-1/webhook/wh-1`;

async function installHarness(page) {
  const state = { triggers: [], created: null, patches: [], rotated: 0, deleted: false };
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

  await page.route('**/api/v1/**', async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();
    if (path === '/api/v1/agents/') return route.fulfill({ json: [{ id: agent.id, nickname: 'Writer', agent_type: 'internal' }] });
    if (path === '/api/v1/users/me') return route.fulfill({ json: { id: 'user-1', full_name: 'QA', timezone: 'UTC' } });
    if (path === '/api/v1/rooms/') return route.fulfill({ json: [room] });
    if (path === `${roomPath}/open`) return route.fulfill({ json: { room, workspace: { status: 'running' } } });
    if (path === `${roomPath}/workspace`) return route.fulfill({ json: { status: 'running' } });
    if (path === `${roomPath}/members`) return route.fulfill({ json: { agents: [agent], users: [] } });
    if (path === `${roomPath}/messages`) return route.fulfill({ json: [] });
    if (path === `${roomPath}/pipelines` && method === 'GET') {
      const { spec, ...rest } = pipeline;
      return route.fulfill({ json: [rest] });
    }
    if (path === `${roomPath}/pipelines/pl-1`) return route.fulfill({ json: pipeline });
    if (path === `${roomPath}/pipelines/pl-1/runs`) return route.fulfill({ json: [] });

    if (path === `${roomPath}/pipelines/pl-1/triggers` && method === 'POST') {
      const body = request.postDataJSON();
      if (body.filters.some(f => f.op === 'regex' && f.value === '(')) {
        return route.fulfill({ status: 422, json: { detail: { message: 'The webhook is not valid', errors: ['filters[0]: the pattern does not compile'] } } });
      }
      state.created = body;
      const trig = {
        id: 'wh-1', pipeline_id: 'pl-1', type: 'webhook', path: hookPath, auth: body.auth,
        filters: body.filters, input_map: body.input_map, input: body.input,
        idempotency_path: body.idempotency_path, max_runs_per_hour: body.max_runs_per_hour,
        enabled: true, has_secret: true,
        last_delivery: { at: '2026-12-06T10:00:00Z', result: 'filtered', detail: 'action eq', run_id: null },
        last_fired_at: null, last_run_id: null, last_error: null,
      };
      state.triggers = [trig];
      return route.fulfill({ status: 201, json: { ...trig, secret: 'lwh_first_key' } });
    }
    if (path === `${roomPath}/pipelines/pl-1/triggers`) return route.fulfill({ json: state.triggers });
    if (path === `${roomPath}/pipelines/pl-1/triggers/wh-1/rotate-secret`) {
      state.rotated += 1;
      return route.fulfill({ json: { ...state.triggers[0], secret: 'lwh_second_key' } });
    }
    if (path === `${roomPath}/pipelines/pl-1/triggers/wh-1` && method === 'PATCH') {
      const body = request.postDataJSON();
      state.patches.push(body);
      state.triggers[0] = { ...state.triggers[0], ...body };
      return route.fulfill({ json: state.triggers[0] });
    }
    if (path === `${roomPath}/pipelines/pl-1/triggers/wh-1` && method === 'DELETE') {
      state.deleted = true;
      state.triggers = [];
      return route.fulfill({ status: 204, body: '' });
    }
    return route.fulfill({ json: [] });
  });
  return state;
}

test('add a webhook, see its key once, rotate it, turn it off, delete it', async ({ page }) => {
  const state = await installHarness(page);
  page.on('dialog', dialog => dialog.accept());
  await page.goto('/');
  await page.getByRole('button', { name: room.name, exact: true }).click();
  await page.getByRole('button', { name: 'Pipelines', exact: true }).click();
  await page.getByTestId('pipeline-row').getByText('PR digest').click();
  await page.getByRole('button', { name: 'Triggers', exact: true }).click();
  const hooks = page.getByTestId('pipeline-webhooks');
  await expect(hooks.getByText('No webhooks yet.')).toBeVisible();
  await expect(page.getByTestId('pipeline-triggers').getByText('No schedules yet.')).toBeVisible();

  await hooks.getByRole('button', { name: 'Add webhook' }).click();
  const form = page.getByTestId('pipeline-webhook-form');

  // A filter that does not compile: the server says why.
  await form.getByRole('button', { name: '+ condition' }).click();
  await form.getByLabel('Filter path').fill('pull_request.title');
  await form.getByLabel('Filter operator').selectOption('regex');
  await form.getByLabel('Filter value').fill('(');
  await form.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(form.getByTestId('webhook-error')).toContainText('does not compile');
  expect(state.created).toBeNull();

  await form.getByLabel('Filter value').fill('^feat');
  await form.getByRole('button', { name: '+ condition' }).click();
  await form.getByLabel('Filter path').nth(1).fill('$headers.X-GitHub-Event');
  await form.getByLabel('Filter value').nth(1).fill('pull_request');
  await form.getByRole('button', { name: '+ field' }).click();
  await form.getByLabel('Input field').fill('topic');
  await form.getByLabel('Payload path').fill('pull_request.title');
  await form.getByLabel('Fixed input', { exact: false }).fill('{"repo": "site"}');
  await form.getByLabel('Delivery id', { exact: false }).fill('$headers.X-GitHub-Delivery');
  await form.getByLabel('Runs per hour', { exact: false }).fill('10');
  await form.getByRole('button', { name: 'Save', exact: true }).click();

  expect(state.created).toEqual({
    type: 'webhook', auth: 'hmac',
    filters: [
      { path: 'pull_request.title', op: 'regex', value: '^feat' },
      { path: '$headers.X-GitHub-Event', op: 'eq', value: 'pull_request' },
    ],
    input_map: { topic: 'pull_request.title' },
    input: { repo: 'site' },
    idempotency_path: '$headers.X-GitHub-Delivery',
    max_runs_per_hour: 10,
  });

  // The key, once, with the URL in the recipe.
  const secret = page.getByTestId('pipeline-webhook-secret');
  await expect(secret.getByTestId('pipeline-webhook-secret-value')).toHaveText('lwh_first_key');
  await expect(secret).toContainText(hookPath);
  await secret.getByRole('button', { name: 'Close' }).click();
  await expect(secret).toHaveCount(0);

  const row = hooks.getByTestId('pipeline-webhook-row');
  await expect(row.getByTestId('pipeline-webhook-url')).toContainText(hookPath);
  await expect(row).toContainText('pull_request.title ~ /^feat/');
  await expect(row).toContainText('topic ← pull_request.title');
  await expect(row).toContainText('up to 10 runs/hour');
  await expect(row.getByTestId('pipeline-webhook-last')).toContainText('filtered out');
  await expect(row).not.toContainText('lwh_first_key');

  // A new key: shown once again.
  await row.getByRole('button', { name: 'New key' }).click();
  await expect(page.getByTestId('pipeline-webhook-secret-value')).toHaveText('lwh_second_key');
  expect(state.rotated).toBe(1);

  await row.getByLabel('Webhook enabled').click();
  await expect(row).toContainText('off');
  expect(state.patches).toEqual([{ enabled: false }]);

  await row.getByRole('button', { name: 'Remove' }).click();
  await expect(hooks.getByText('No webhooks yet.')).toBeVisible();
  expect(state.deleted).toBe(true);
});
